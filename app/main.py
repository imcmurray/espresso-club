"""Espresso Club — FastAPI/HTMX app.

UI surfaces:
- /            — auto-redirects to /menu (touchscreen)
- /menu        — touchscreen UI; reacts to NFC taps
- /onboard     — register a new user + tap their card
- /topup/{user_id} — generate a Lightning invoice QR for top-up
- /admin       — operator dashboard

Machine-to-machine:
- POST /api/nfc/tap        — NFC daemon posts here on every tap
- GET  /api/state          — current touchscreen state (HTMX polls this)
- POST /api/buy/{drink_id} — touchscreen buttons hit this
- GET  /healthz            — liveness
"""

from __future__ import annotations

import base64
import json
import logging
import re
import secrets
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import RedirectResponse, Response

from config import get_drinks, get_settings
from db import Database, Drink
from lnbits_client import LNbitsClient
from phoenixd_client import PhoenixdClient, discover_password as discover_phoenixd_password
from relay import make_relay
from routers import admin, api, menu, onboard, topup
from state import AppState

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("espresso")


def _bootstrap_lnbits_admin_key() -> str | None:
    """Discover the LNbits super-user's wallet admin API key by reading the
    mounted lnbits-data volume.

    Why: the espresso app needs an admin key to call the User Manager
    extension's POST /usermanager/api/v1/users (which creates per-staff
    sub-wallets). Forcing operators to log into LNbits, find the key, and
    paste it into env makes "clone the repo and deploy" significantly less
    smooth. Instead, we read /lnbits-data/.super_user (LNbits writes this on
    first boot when LNBITS_ADMIN_UI=true) and look up that user's wallet's
    admin key in LNbits' own SQLite. Read-only — we never mutate LNbits' DB.

    Returns None if the mount or files are missing; caller falls back to the
    LNBITS_ADMIN_KEY env var (which still wins if set explicitly).
    """
    mount_root = Path("/lnbits-data")
    su_path = mount_root / ".super_user"
    db_path = mount_root / "database.sqlite3"
    if not mount_root.is_dir():
        log.warning("LNbits admin-key bootstrap: %s isn't a directory — "
                    "is the lnbits-data:/lnbits-data:ro mount missing from "
                    "this service in compose?", mount_root)
        return None
    if not su_path.exists():
        log.warning("LNbits admin-key bootstrap: %s missing. LNbits writes "
                    "this on first boot when LNBITS_ADMIN_UI=true; if you "
                    "see this on a fresh stack, check that LNbits actually "
                    "started (check 'docker logs espresso-lnbits').", su_path)
        return None
    if not db_path.exists():
        log.warning("LNbits admin-key bootstrap: %s missing. LNbits' SQLite "
                    "DB should be in the same data folder.", db_path)
        return None
    try:
        super_user_id = su_path.read_text().strip()
        if not super_user_id:
            log.warning("LNbits admin-key bootstrap: %s is empty", su_path)
            return None
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                'SELECT adminkey FROM wallets WHERE "user" = ? LIMIT 1',
                (super_user_id,),
            ).fetchone()
            if row and row["adminkey"]:
                return row["adminkey"]
            log.warning("LNbits admin-key bootstrap: super-user %s has no "
                        "wallet row in %s yet. This usually self-resolves "
                        "after the first request to LNbits forces wallet "
                        "creation; restart this container to retry.",
                        super_user_id, db_path)
            return None
        finally:
            conn.close()
    except sqlite3.Error as e:
        log.warning("LNbits admin-key bootstrap query failed: %s", e)
        return None


def load_admin_credentials(path: str) -> tuple[str, str] | None:
    """(username, password) from the JSON file at path; None if there is no such file.
    Raises RuntimeError, naming the path and none of the content, if the file is unusable."""
    # "from None" keeps the file's content out of the startup traceback.
    try:
        raw = Path(path).read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        raise RuntimeError(f"{path}: cannot be read") from None
    try:
        creds = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise RuntimeError(f"{path}: not valid JSON") from None
    if isinstance(creds, dict):
        username = creds.get("username")
        password = creds.get("password")
        if (isinstance(username, str) and username
                and isinstance(password, str) and password):
            return username, password
    raise RuntimeError(f"{path}: no username or password")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    drinks_cfg = get_drinks()

    # Optional admin username/password for admin-only LNbits endpoints (e.g.
    # PUT /users/api/v1/user/{id} to set usernames on auto-created accounts
    # so they show up named in the LNbits user list) and for the /admin login.
    # Written by lnbits-init to admin.json on first boot. Loaded before
    # anything else is opened: an unusable file stops the startup.
    admin_username, admin_password = None, None
    creds = load_admin_credentials(settings.lnbits_credentials_file)
    if creds:
        admin_username, admin_password = creds
        log.info("loaded LNbits admin credentials from %s",
                 settings.lnbits_credentials_file)

    db = Database(settings.database_path)

    # If the operator didn't set LNBITS_ADMIN_KEY explicitly, try to discover
    # it from the mounted lnbits-data volume so onboarding works out of the
    # box on a fresh deploy.
    admin_key = settings.lnbits_admin_key
    if not admin_key:
        discovered = _bootstrap_lnbits_admin_key()
        if discovered:
            admin_key = discovered
            log.info("bootstrapped LNbits admin key from /lnbits-data "
                     "(super-user wallet); set LNBITS_ADMIN_KEY env to override")
        else:
            log.warning("LNBITS_ADMIN_KEY is empty and bootstrap failed (see "
                        "warnings above) — onboarding will fail with 401. "
                        "Either: (a) mount lnbits-data:/lnbits-data:ro on "
                        "this service in compose, or (b) set LNBITS_ADMIN_KEY "
                        "env (run scripts/lnbits-admin-url.sh on the host to "
                        "fetch the value).")

    ln = LNbitsClient(
        settings.lnbits_url, admin_key,
        admin_username=admin_username,
        admin_password=admin_password,
    )
    relay = make_relay(settings.relay_driver, settings.shelly_host)

    # Optional Phoenixd client for the /admin/node status page. Password is
    # auto-discovered from phoenix.conf (PHOENIXD_CONF_FILE). If there is no
    # such file (FakeWallet deployment) the client is created with no password
    # and the status page will say "Phoenixd not configured."
    phoenixd_password = discover_phoenixd_password(settings.phoenixd_conf_file)
    phoenixd = PhoenixdClient(settings.phoenixd_url, phoenixd_password)
    if phoenixd_password:
        log.info("Phoenixd client configured (url=%s)", settings.phoenixd_url)
    else:
        log.info("Phoenixd password not found at %s — "
                 "/admin/node will show as unconfigured",
                 settings.phoenixd_conf_file)

    # First-boot seed: if the drinks table is empty, populate it from the
    # YAML. After that, the YAML is ignored — the admin UI is the source of
    # truth. To re-seed (e.g. blow away your edits), delete the drinks table.
    if db.count_drinks() == 0:
        db.seed_drinks([
            Drink(id=d.id, name=d.name, emoji=d.emoji,
                  price_usd=d.price_usd, description=d.description,
                  sort_order=i, active=True)
            for i, d in enumerate(drinks_cfg.drinks)
        ])
        log.info("seeded %d drinks from %s", len(drinks_cfg.drinks),
                 settings.drinks_config)

    state = AppState(settings=settings, drinks=drinks_cfg, db=db, ln=ln,
                      relay=relay, phoenixd=phoenixd,
                      admin_auth_username=admin_username,
                      admin_auth_password=admin_password)
    app.state.app_state = state

    if admin_username and admin_password:
        log.info("/admin protected by Basic auth (username=%s)", admin_username)
    else:
        log.warning("/admin is UNAUTHENTICATED — no admin.json found at "
                    "%s. Anyone on the network can "
                    "edit drinks, see users, reassign cards. Fine for tests, "
                    "not fine for prod.", settings.lnbits_credentials_file)

    log.info("Espresso app starting — relay=%s lnbits=%s",
             settings.relay_driver, settings.lnbits_url)
    try:
        yield
    finally:
        await ln.aclose()
        await phoenixd.aclose()


app = FastAPI(title="Espresso Club", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")),
          name="static")
app.include_router(menu.router)
app.include_router(onboard.router)
app.include_router(topup.router)
app.include_router(admin.router)
app.include_router(api.router)


@app.middleware("http")
async def admin_basic_auth(request: Request, call_next):
    """Gate /admin* with HTTP Basic Auth using the LNbits-init-generated
    credentials from LNBITS_CREDENTIALS_FILE. If there is no such file
    (test env, dev with no LNbits), /admin is open — a warning gets
    logged at startup so it's not silent. An unusable file stops the
    startup instead."""
    path = request.url.path
    if not (path == "/admin" or path.startswith("/admin/")):
        return await call_next(request)

    state = getattr(request.app.state, "app_state", None)
    if state is None:
        return await call_next(request)
    expected_user = state.admin_auth_username
    expected_pass = state.admin_auth_password
    if not (expected_user and expected_pass):
        return await call_next(request)

    auth = request.headers.get("authorization", "")
    if auth.startswith("Basic "):
        try:
            decoded = base64.b64decode(auth[6:].encode()).decode()
            user, _, password = decoded.partition(":")
            if (secrets.compare_digest(user, expected_user)
                    and secrets.compare_digest(password, expected_pass)):
                return await call_next(request)
        except (ValueError, UnicodeDecodeError):
            pass
    return Response(
        "Authentication required.\n", status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="Espresso Club Admin"'},
    )


def _host_port(authority: str, default_port: int) -> tuple[str, int] | None:
    """(lower-cased host, port) of "host" or "host:port"; None if malformed."""
    match = re.fullmatch(
        r"([A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\])(?::([0-9]{1,5}))?", authority)
    if match is None:
        return None
    host, digits = match.groups()
    port = default_port if digits is None else int(digits)
    if port > 65535:
        return None
    return host.lower(), port


def _is_own_origin(origin: str, host: str) -> bool:
    """True if the Origin header names the same host and port as the Host header."""
    match = re.fullmatch(r"([A-Za-z]+)://(.+)", origin)
    if match is None:
        return False
    default_port = {"http": 80, "https": 443}.get(match[1].lower())
    if default_port is None:
        return False
    theirs = _host_port(match[2], default_port)
    return theirs is not None and theirs == _host_port(host, default_port)


# Must stay below admin_basic_auth: the middleware registered last runs first.
@app.middleware("http")
async def own_pages_only(request: Request, call_next):
    """Refuse a write that the browser says came from somewhere other than this
    app's own pages. Requests with neither Sec-Fetch-Site nor Origin pass."""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return await call_next(request)

    sites = request.headers.getlist("sec-fetch-site")
    origins = request.headers.getlist("origin")
    hosts = request.headers.getlist("host")
    own_site = all(site in ("same-origin", "none") for site in sites)
    own_origin = not origins or (
        len(origins) == 1 and len(hosts) == 1
        and _is_own_origin(origins[0], hosts[0]))
    if own_site and own_origin:
        return await call_next(request)
    return Response("Request refused.\n", status_code=403,
                    media_type="text/plain")


@app.get("/")
async def root():
    return RedirectResponse(url="/menu")


@app.get("/healthz")
async def healthz():
    return {"ok": True}
