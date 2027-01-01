# Office Espresso Club

Lightning-powered, fair, prepaid coffee accounting for a privately-owned office espresso machine.

See [`espresso-club.md`](./espresso-club.md) for the full design spec.

## Screenshots

Captured against the dev stack (`docker compose up -d` — FakeWallet funding
source, simulated NFC taps, seeded demo members). The touchscreen shots are
800px wide, matching the official Pi 7" panel the kiosk targets.

### Touchscreen

The screen next to the machine. Idle until a card is tapped; the tap opens a
30-second session, and the whole purchase is one more touch.

<table>
<tr>
<td width="50%"><img src="docs/screenshots/menu-idle.png" alt="Idle screen reading 'Tap your card to begin'"><br><em>Idle — waiting for a card</em></td>
<td width="50%"><img src="docs/screenshots/menu-session.png" alt="Session screen showing a member's balance and the drink grid"><br><em>Tapped in — balance + one-touch drinks</em></td>
</tr>
<tr>
<td><img src="docs/screenshots/menu-gift-recipient.png" alt="Gift flow, picking a teammate"><br><em>Gifting — pick a teammate…</em></td>
<td><img src="docs/screenshots/menu-gift-drink.png" alt="Gift flow, picking a drink for the chosen teammate"><br><em>…then pick their drink</em></td>
</tr>
<tr>
<td><img src="docs/screenshots/onboard.png" alt="Join page with a detected card UID and a name field"><br><em><code>/onboard</code> — tap an unregistered card, add a name</em></td>
<td><img src="docs/screenshots/topup-invoice.png" alt="Top-up page showing a Lightning invoice QR code"><br><em><code>/topup</code> — scan with any Lightning wallet</em></td>
</tr>
</table>

### Operator dashboard

`/admin` — members and balances, who's drinking what, and the live drink menu.
Card UIDs are reassignable here when someone loses a fob.

<img src="docs/screenshots/admin.png" alt="Admin dashboard showing members, balances, a 30-day leaderboard, and recent activity" width="100%">

<img src="docs/screenshots/admin-drinks.png" alt="Drinks admin page for adding and editing menu items and prices" width="100%">

## What happens when you buy

One card tap buys at most one drink or gift, however many times the button is
pressed. The payment is written to the ledger before it is made, so money that
may have moved always ends up as one of:

- **served** — the drink is recorded and the grinder switched on (or the gift
  recorded for the recipient);
- **refunded** — the grinder didn't start and the money went back;
- **on `/admin`** — a refund that is owed, or a payment that couldn't be
  confirmed. See [Payment problems](./docs/operations.md#payment-problems).

Top-ups are limited to $1–$200 each by default (`TOPUP_MIN_USD`,
`TOPUP_MAX_USD`), and are recorded once, with the amount LNbits reports.

## What's in here

```
bitcoin-idea/
├── espresso-club.md         # Full design spec
├── README.md                # this file
├── app/                     # FastAPI/HTMX espresso webapp
│   ├── main.py
│   ├── db.py                # SQLite users + ledger
│   ├── lnbits_client.py     # LNbits REST client
│   ├── purchase.py          # Purchase/gift state machine (pure)
│   ├── payments.py          # Pay an invoice, resolve unclear outcomes
│   ├── relay.py             # Shelly + simulator drivers
│   ├── routers/             # /onboard, /menu, /buy, /topup, /admin
│   ├── templates/           # Jinja2/HTMX
│   └── static/              # CSS, JS
├── nfc_daemon/              # PN532 reader (real + simulator)
├── slack_bot/               # Onboarding + low-balance pings + leaderboard
├── scripts/
│   ├── make_sign.py         # Phase 0 printable QR sign generator
│   ├── smoke_test.sh        # End-to-end smoke test
│   └── seed_demo_users.py   # Insert a few users for quick demos
├── signs/                   # Output directory for printable signs
├── docs/                    # hardware, operations, Lightning testing
│   └── screenshots/         # README screenshots
└── tests/                   # pytest

../docker/espresso-club/
└── docker-compose.yml       # LNbits + Phoenixd + app stack
```

## Quick start

### Use prebuilt images (recommended — and the only path on environments where local builds fail, like AppArmor-restricted LXCs)

Multi-arch images for `amd64` and `arm64` are published to GHCR by the
`build-and-push` workflow on every push to `main`. The Pi deployment
(`docs/hardware.md`) targets arm64; LXCs and dev laptops target amd64.

```bash
git clone https://github.com/imcmurray/espresso-club.git
cd espresso-club
cp .env.example .env

# Pull first, then run. The pull step is explicit so we never silently fall
# back to a local build (which is the failure mode on AppArmor-restricted LXCs).
docker compose pull
docker compose up -d

# Seed demo users (optional)
python3 scripts/seed_demo_users.py
```

Pin a specific build for production by setting `ESPRESSO_TAG=<git-sha>` in
`.env` instead of the default `latest`.

### Build locally (dev environments where AppArmor doesn't get in the way)

```bash
docker compose up -d --build
```

Inside their containers, the app, the NFC daemon and the Slack bot each run as
the unprivileged user `espresso` (uid 10001).

### Verify the stack

```
http://localhost:8080/menu    — touchscreen UI
http://localhost:8080/admin   — operator dashboard
http://localhost:5000         — LNbits (you usually don't need to log in here)

# Simulate an NFC tap (no hardware needed)
curl -X POST http://localhost:9999/tap \
     -H 'Content-Type: application/json' \
     -d '{"uid":"DEMO-SARAH"}'
```

### Do I need to log into LNbits?

For day-to-day operation: **no**. The espresso app talks to LNbits over its
API. Onboarding, top-ups, drink purchases, balances — none of these require
you to touch LNbits' UI.

You'd only log in if you want to:
- Inspect wallet balances directly
- Sweep the operator wallet to your personal Lightning wallet
- Install another LNbits extension
- Change LNbits site settings

LNbits doesn't have username/password login — it uses URL-as-credential. The
admin (super-user) URL is auto-generated on first boot. To find it (and the
matching admin API key, useful if the espresso-app's auto-bootstrap fails):

```bash
# From the docker host, with the repo checked out:
./scripts/lnbits-admin-url.sh

# Or from inside the lnbits container (no host access required):
docker exec -i espresso-lnbits python3 < scripts/get-lnbits-admin-key.py

# Or piped straight from GitHub (no local checkout):
curl -fsSL https://raw.githubusercontent.com/imcmurray/espresso-club/main/scripts/get-lnbits-admin-key.py \
  | docker exec -i espresso-lnbits python3
```

Bookmark the URL it prints. That's your admin "login." The API key it prints
is what you'd paste as `LNBITS_ADMIN_KEY` env on the espresso-app service if
the auto-bootstrap can't read the lnbits-data volume.

## Switching to real Lightning (Phoenixd)

See [`docs/phoenixd.md`](./docs/phoenixd.md) for the full procedure.
TL;DR: `docker compose --profile phoenixd up -d`, copy the API key, update LNbits funding source.

## Hardware deployment (Raspberry Pi)

See [`docs/hardware.md`](./docs/hardware.md).

### Reader access from the container

With a real NFC reader, the `nfc-daemon` container keeps running as uid 10001.
The reader's device node belongs to a group on the host, and `group_add` gives
the container user that group. [`docs/hardware.md`](./docs/hardware.md#nfc-reader)
covers choosing and testing a reader.

1. Find the group number on the host:

   ```bash
   stat -c '%g' /dev/ttyACM0
   ```

   Use the number, not the name: Compose looks names up inside the container,
   where they can differ. On Debian and Raspberry Pi OS it is usually `20`
   (`dialout`).

2. Edit the `nfc-daemon` service in `docker-compose.yml`:

   ```yaml
     nfc-daemon:
       build:
         context: .
         dockerfile: nfc_daemon/Dockerfile
         args:
           WITH_HARDWARE: "1"
       devices:                # replaces "devices: []"
         - "/dev/ttyACM0:/dev/ttyACM0"
       group_add:
         - "20"                # the number printed by stat
   ```

3. Set these in `.env`:

   ```bash
   TAP_SIMULATOR=false
   NFC_DEVICE=tty:ACM0:pn532
   ```

4. Build and start:

   ```bash
   docker compose up -d --build nfc-daemon
   ```

   The prebuilt image is built without `WITH_HARDWARE=1`, so it has no reader
   support, and a later `docker compose pull` replaces the local build with it.

If `stat` prints `0`, the node belongs to root. Add a udev rule on the host that
gives it another group; do not add group 0 and do not set `user: root`.

For a native USB reader (`NFC_DEVICE=usb`), pass `/dev/bus/usb:/dev/bus/usb`
instead. Those nodes normally belong to root, so the host needs a udev rule that
gives the reader a group with read and write access; put that group's number in
`group_add`.

## Phases

- **Phase 0** — `scripts/make_sign.py` produces a printable QR sign. Tape it up. No tech needed.
- **Phase 1** — `docker compose up`. Full software MVP, simulators stand in for hardware.
- **Phase 2** — Real PN532 + Shelly relay on a Pi. Flip `TAP_SIMULATOR=false` and `RELAY_DRIVER=shelly`.
- **Phase 3–4** — Soft launch with coworkers, then office-wide. Operational, not code.
- **Phase 5** — Slack bot, leaderboard, e-ink display niceties. Most are already in here.

## First-time setup after enabling the workflow

GHCR creates each new package as **private** by default, even when the source
repo is public. After the first successful run of `build-and-push`, flip
visibility to public for each of the three images so anyone can `docker pull`:

1. Visit https://github.com/imcmurray?tab=packages
2. For each of `espresso-club/app`, `espresso-club/nfc`, `espresso-club/slack`:
   - Click the package → **Package settings** → **Change visibility** → **Public**
3. (Once per package, lifetime of the project.)

## Documentation

- [`deploy/dockge/`](./deploy/dockge/) — drop-in [Dockge](https://github.com/louislam/dockge) stack file
- [`docs/lightning-testing.md`](./docs/lightning-testing.md) — **switching to real Lightning** (Phoenixd) and end-to-end testing the topup → drink → gift → sweep flow with real BTC.
- [`docs/release-pipeline.md`](./docs/release-pipeline.md) — push → GHA → GHCR → LXC pull-and-run loop, plus the monthly LNbits-unpin routine. **Start here if you're returning to the project after a break.**
- [`docs/phoenixd.md`](./docs/phoenixd.md) — older Phoenixd reference (superseded by lightning-testing.md but kept for context)
- [`docs/hardware.md`](./docs/hardware.md) — Pi assembly, wiring, kiosk setup
- [`docs/operations.md`](./docs/operations.md) — onboarding, topping up, refilling, auditing

## Tests

```bash
cd /project/bitcoin-idea
python3 -m pytest tests/    # unit tests (fast, hermetic)
./scripts/smoke_test.sh     # end-to-end against running stack
```

## Pinned dependencies & known upstream quirks

- **LNbits**: pinned to `lnbits-legend:0.10.10`. Newer images (`lnbits:latest`,
  `lnbits-legend:0.11.x`) have a migration bug where the startup code runs
  `SELECT * FROM information_schema.tables` (PostgreSQL syntax) regardless of
  the actual database backend, so SQLite deployments crash on first boot.
  0.10.10 works as long as `LNBITS_DATABASE_URL` is left unset and LNbits
  picks the default SQLite path under `LNBITS_DATA_FOLDER`. Setting an
  explicit `sqlite://` URL re-triggers the bug.

- **LNbits User Manager extension**: auto-installed on first boot via
  `LNBITS_EXTENSIONS_MANIFESTS` + `LNBITS_EXTENSIONS_DEFAULT_INSTALL=usermanager`.
  Required for the espresso app's onboarding flow (`/onboard` creates a
  sub-wallet per staff member via the User Manager API). Without this, every
  onboarding submission 404s on `/usermanager/api/v1/users`. If you're seeing
  that error on an existing deploy, either redeploy the stack so the env vars
  take effect, or open the LNbits admin UI → Manage Extensions → install
  User Manager manually as a one-time fix.

- **LNbits super-user**: an `lnbits-init` one-shot service generates a UUID
  on first boot and writes it to `/data/.super_user` before LNbits starts.
  LNbits picks up that ID and creates a wallet for it as super-admin
  automatically. The espresso-app's auto-bootstrap then discovers the wallet
  adminkey from LNbits' SQLite DB without any manual env-var paste. The init
  service is idempotent — on subsequent boots it sees the file already
  exists and no-ops.

## Known issues

### Building Docker images inside an LXC with broken AppArmor

If `docker compose build` fails with one of:

```
apparmor_parser: Access denied. You need policy admin privileges to manage profiles.
```

```
runc run failed: ... unable to apply apparmor profile:
write fsmount:fscontext:proc/thread-self/attr/apparmor/exec: no such file or directory
```

…that's an LXC-host config issue, not a project bug. The kernel exposes
AppArmor as enabled but the LXC namespace doesn't have access to write the
required `/proc/<pid>/attr/apparmor/exec` interface, so every intermediate
build container fails to start.

**What does *not* fix it (don't bother trying):**
- Adding `"apparmor": false` to `/etc/docker/daemon.json` — that's not a valid
  daemon directive and Docker refuses to start.
- `DOCKER_BUILDKIT=0 docker compose build` — the legacy builder hits the same
  `apparmor_parser` error because the daemon, not the builder, is what tries
  to apply the profile.
- `docker buildx build --security-opt apparmor=unconfined` — runc still tries
  to write to the missing `/proc/.../attr/apparmor/` interface and fails.

**What actually fixes it (host-side, requires Proxmox/LXC config access):**
- Configure the LXC to either disable AppArmor entirely (`lxc.apparmor.profile = unconfined` plus passing through the apparmor securityfs), or grant the
  LXC the `lxc.cap.keep` / `mount` capabilities it needs to write to
  `/proc/.../attr/apparmor/`.
- Or, simplest: build images on a non-LXC machine and push them to a registry
  the LXC can pull from.

Container **runtime** works fine in this LXC because every service uses
`security_opt: [apparmor=unconfined]` — that flag bypasses the runtime
profile load. The problem is build-time only, where there's no equivalent
escape hatch.

Real Raspberry Pi OS / VM deployments don't encounter this at all; it is
specific to Proxmox-style LXC containers with restricted AppArmor access.
