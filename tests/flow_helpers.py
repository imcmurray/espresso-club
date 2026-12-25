"""Shared harness for the async end-to-end tests (no pytest-asyncio needed)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx

from .conftest import FakeRelay

APP_DIR = Path(__file__).resolve().parents[1] / "app"

ESPRESSO_SATS = 800     # $0.40 at 50000 USD/BTC
START_SATS = 5000


class WatchedRelay(FakeRelay):
    """FakeRelay that also says when pulse() was entered."""

    def __init__(self):
        super().__init__()
        self.entered = 0

    async def pulse(self, seconds):
        self.entered += 1
        await super().pulse(seconds)


class Env:
    def __init__(self, client, state, ln, relay):
        self.client, self.state, self.ln, self.relay = client, state, ln, relay
        self.users = {}

    async def member(self, name, sats=START_SATS):
        info = await self.ln.create_user_and_wallet(user_name=name)
        user = self.state.db.create_user(
            name=name, lnbits_wallet_id=info.id,
            lnbits_admin_key=info.admin_key,
            lnbits_invoice_key=info.invoice_key, nfc_uid=f"CARD-{name}",
        )
        self.ln.wallets[info.id].balance_sats = sats
        self.users[name] = user
        return user

    def wallet(self, name):
        return self.ln.wallets[self.users[name].lnbits_wallet_id]

    async def tap(self, name):
        r = await self.client.post("/api/nfc/tap", json={"uid": f"CARD-{name}"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "ok", r.text
        self.ln.calls.clear()

    async def buy(self, drink="espresso"):
        return await self.client.post(f"/api/buy/{drink}")

    async def gift(self, recipient, drink="espresso"):
        return await self.client.post(
            f"/api/gift/{self.users[recipient].id}/{drink}")

    def rows(self, after=0):
        with self.state.db.connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM ledger WHERE id > ? ORDER BY id", (after,))]
        for row in rows:
            row["meta"] = json.loads(row["meta"]) if row["meta"] else {}
        return rows

    def events(self, after=0):
        """(kind, meta.event) for each ledger row."""
        return [(r["kind"], r["meta"].get("event")) for r in self.rows(after)]

    def gifts(self):
        with self.state.db.connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM gifts")]

    def screen(self):
        s = self.state
        return (s.last_message, s.last_message_join_card_uid,
                s.last_message_topup_user_id, s.last_message_expires_at)

    async def wait_until(self, predicate, timeout=10.0):
        async def poll():
            while not predicate():
                await asyncio.sleep(0.001)
        await asyncio.wait_for(poll(), timeout)


def run_app(monkeypatch, tmp_path, ln, scenario, *, env=None):
    """Boot the app with the fakes and run `await scenario(env)` against it."""
    settings = {
        "DATABASE_PATH": str(tmp_path / "espresso.sqlite3"),
        "DRINKS_CONFIG": str(APP_DIR / "drinks.yaml"),
        "RELAY_DRIVER": "simulator",
        "LNBITS_URL": "http://fake",
        "LNBITS_ADMIN_KEY": "adm-treasury",
        "BTC_USD_RATE": "50000",
        "TOPUP_MIN_USD": "1",
        "TOPUP_MAX_USD": "200",
        **(env or {}),
    }
    for key, value in settings.items():
        monkeypatch.setenv(key, value)

    import config
    import lnbits_client
    import payments

    monkeypatch.setattr(lnbits_client, "LNbitsClient", lambda *a, **kw: ln)
    monkeypatch.setattr(payments, "CHECK_DELAY_SECONDS", 0)
    # Generous, so a test that pauses a status check never trips it.
    monkeypatch.setattr(payments, "CHECK_TIMEOUT_SECONDS", 30.0)
    config.get_settings.cache_clear()
    config.get_drinks.cache_clear()
    sys.modules.pop("main", None)
    from main import app

    async def main():
        await ln.create_user_and_wallet(user_name="treasury")
        treasury = next(iter(ln.wallets.values()))
        treasury.invoice_key = "adm-treasury"
        treasury.admin_key = "adm-treasury"
        async with app.router.lifespan_context(app):
            relay = WatchedRelay()
            app.state.app_state.relay = relay
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport,
                                         base_url="http://test") as client:
                await scenario(Env(client, app.state.app_state, ln, relay))

    try:
        asyncio.run(asyncio.wait_for(main(), 120))
    finally:
        config.get_settings.cache_clear()
        config.get_drinks.cache_clear()
