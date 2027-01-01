# Hardware deployment (Raspberry Pi)

End-to-end guide from "I have a Pi in a box" to "espresso machine accepts taps."

## Bill of materials

| Item                                 | Cost       | Notes                                       |
|--------------------------------------|------------|---------------------------------------------|
| Raspberry Pi 4 (4 GB)                | ~$55       | 2GB works but tight; 8GB if you can         |
| [Raspberry Pi Touch Display 2, 7"][1] | ~$60      | 720×1280 DSI — see [Touchscreen](#touchscreen) |
| Pi case + PSU + 32 GB microSD        | ~$30       | Argon NEO if mounting under shelf           |
| [Elechouse PN532 USB Type-C][2]      | ~$30       | USB-CDC serial — see [NFC reader](#nfc-reader) |
| Shelly Plus 1 smart relay            | ~$20       | Wi-Fi controlled, 16 A capable               |
| NTAG213 PVC cards (10-pack)          | ~$20       | ~$2 each — see [NFC cards](#nfc-cards)      |
| Misc cables                          | ~$10       |                                              |
| **Total**                            | **~$225**  |                                              |

[1]: https://www.raspberrypi.com/products/touch-display-2/
[2]: https://www.elechouse.com/product/pn532-nfc-usb-module/

> The reader and card choices are **constrained by software**, not preference:
> `nfc_daemon/requirements.txt` pins **nfcpy 1.0.4**, which speaks to a specific
> set of chipsets and tag types. Read [NFC reader](#nfc-reader) before
> substituting parts — several popular readers do not work.

## Wiring the grinder relay

> ⚠️ Mains voltage. If you've never wired a UK/US/EU plug before, ask someone who has, or use a smart plug with built-in mains (Shelly Plus Plug US/UK/EU) instead of the bare relay.

Standard Shelly Plus 1 inline-relay wiring:

```
   Wall outlet (mains L) ───► Shelly L (in) ───► Shelly O (out) ───► Grinder L
   Wall outlet (mains N) ───────────────────────────────────────────► Grinder N
   Wall outlet (mains E) ───────────────────────────────────────────► Grinder E
                                  │
                                  └─ Shelly N (in) for relay logic power
```

The relay opens/closes the live (L) wire only. Neutral and earth pass through.

Test before mounting: with the Shelly running, hit the test endpoint:

```
http://<shelly-ip>/rpc/Switch.Toggle?id=0
```

You should hear a click and the grinder should power on. Toggle again — off.

## NFC reader

### What the software supports

The daemon talks to the reader through **nfcpy 1.0.4** (pinned in
`nfc_daemon/requirements.txt`). That pin decides everything below:

- **Transports:** `usb:`, `tty:`, and `udp:` only. There is **no I²C or SPI
  driver** — `nfc/clf/device.py` handles those three and nothing else.
- **Tags:** NFC Forum Types 1–4. ISO 15693 / Type 5 (vicinity) tags are not
  implemented.

> ⚠️ **Earlier revisions of this guide told you to set
> `NFC_DEVICE=i2c:/dev/i2c-1`. That never worked** — nfcpy has no I²C driver and
> will reject the path. If you want a wired (non-USB) mount, use the board's
> UART/HSU mode and a `tty:` path, as described under *Budget alternative*.

### Recommended: Elechouse PN532 USB Type-C (~$30)

<https://www.elechouse.com/product/pn532-nfc-usb-module/>

A genuine NXP PN532 — nfcpy's best-supported chipset — that enumerates as a
**USB CDC serial device**. No soldering, no GPIO wiring, no PC/SC daemon to
fight, and it sits on a USB cable so the tap surface can be mounted away from
the Pi. Roughly 3–6 cm read range on a PVC card.

```bash
# Confirm the Pi sees it (should appear as /dev/ttyACM0)
ls -l /dev/ttyACM*
dmesg | tail -20

# Verify nfcpy can drive it before touching the app. --search-tty makes nfcpy
# probe serial devices, which a plain `python3 -m nfc` skips.
python3 -m nfc --search-tty

# Confirm the exact path the daemon will use
python3 -c "import nfc; print(nfc.ContactlessFrontend('tty:ACM0:pn532'))"
```

Then in `.env`:

```bash
TAP_SIMULATOR=false
NFC_DEVICE=tty:ACM0:pn532    # NOT the default "usb"
```

`usb` is nfcpy's scan-for-native-USB-readers mode. This module is a serial
device, so it needs the explicit `tty:` form. nfcpy accepts `ACM0` here — its
port regex is `^(S|ACM|AMA|USB)\d+$`.

**The container needs the device passed through.** `docker-compose.yml` ships
`devices: []` on the `nfc-daemon` service so that simulator-only deploys work on
machines with no reader attached. The daemon runs as uid 10001, so it also needs
the group that owns the device node. On the Pi, add the device and that group,
and build with reader support:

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

Get the group number on the host with `stat -c '%g' /dev/ttyACM0`. See
[Reader access from the container](../README.md#reader-access-from-the-container)
for the full steps, including what to do if it prints `0` and how to pass
through a native USB reader.

Keep the device out of the committed default — Compose fails to start the service if a
listed device doesn't exist, which would break every dev and CI deploy.

### Budget alternative: PN532 breakout in UART mode (~$24)

The [Elechouse PN532 V4](https://www.elechouse.com/product/pn532-nfc-rfid-module-v4/)
breakout ships in HSU (UART) mode by default. Two ways to wire it:

- **Via a USB-TTL adapter** — simplest. `NFC_DEVICE=tty:USB0:pn532`.
- **Via the Pi's GPIO UART** — TXD → GPIO 15 (RXD), RXD → GPIO 14 (TXD),
  3V3 → 3V3, GND → GND, then `NFC_DEVICE=tty:AMA0:pn532`. You must first free
  the port: `sudo raspi-config` → *Interface Options* → *Serial Port* →
  **disable** the login shell, **enable** the hardware port.

It's a bare board, so plan an enclosure — though the PN532 reads through a few
mm of non-metal, so it can hide under the countertop with no visible reader.

### Readers to avoid

Both of these look like obvious buys and are not:

- **ACS ACR122U** — nfcpy's own documentation says "it cannot be overstated that
  the ACR122U is not a good choice for nfcpy." It's a CCID device, so it
  contends with `pcscd`; ACS no longer manufactures it, so current listings are
  clones with differing internals; and it runs ~$75.
- **Sony RC-S380** — nfcpy's *best*-supported reader, but discontinued by Sony.
  Its replacement, the **RC-S300, is not supported** (nfcpy issue #240 is open
  with no driver written). Don't start here in 2026.

## NFC cards

**The app only ever reads the UID.** `nfc_daemon/daemon.py` does
`tag.identifier.hex().upper()` and nothing else — it never writes to card
memory. So the cheapest compliant tag is the right tag, and storage capacity is
irrelevant.

**Buy: NTAG213 PVC cards.** ISO 14443A, 7-byte factory-locked UID, ~$2 each in
10-packs from [Elechouse][3] or cheaper per-card in bulk from
[Tagstand](https://www.tagstand.com/products/bulk-pvc-cards-pack-of-25) or
[GoToTags](https://store.gototags.com/nfc-pvc-card-ntag213/). Order one per
member plus ~30% spares; people lose them, and onboarding is self-service so
spares cost nothing to hold.

[3]: https://www.elechouse.com/product/n8654-13-56mhz-white-pvc-nfc-cards-10pcs/

Also fine, since only the UID matters: MIFARE Classic 1K, MIFARE Ultralight,
NTAG215/216, and any 13.56 MHz ISO 14443A keyfob or phone-case sticker. Members
can enroll a spare tag they already carry. Keep building-access badges out of
it.

**Do not buy:**

- **ISO 15693 / NFC Type 5 tags** (TI Tag-it HF-I, ICODE). nfcpy implements
  Types 1–4 only — the reader will never see them. Watch for this: vendors
  often list ISO 15693 as one option in the same card dropdown as NTAG.
- **"Magic" / UID-changeable cards.** Sold for cloning; you want fixed UIDs.
- **No-name clone batches**, which can ship duplicate UIDs. Not dangerous —
  `app/routers/onboard.py` refuses the second enrollment with a 409 rather than
  hijacking the first person's account — but it's a confusing thing to debug
  while standing at the machine.

> UID-only identification is trivially cloneable by anyone with a phone and
> intent. That's an accepted trade-off for an honor-system coffee club, not an
> oversight — the balances are a few dollars each. Don't reuse this scheme for
> anything that matters.

## Touchscreen

The BOM specifies the **[Raspberry Pi Touch Display 2, 7"][1]** (~$60):
720×1280 native, five-point capacitive, DSI ribbon plus 5 V from the GPIO
header. Two connections total.

Use it in preference to the original 800×480 Touch Display — at 480px of height
the session menu and the gift picker both overflow and scroll, which is a poor
experience when someone is standing at the machine holding a portafilter.

- Compatible with Pi 4 and Pi 5; **not** the Zero line (no DSI connector).
- Pi 4 and Pi 5 use different DSI connectors (15-pin vs 22-pin) — check which
  cable is in the box for the Pi you're using.
- Also sold in **5" (~$40)** and **10" (~$80)**. The 10" is **Pi 5 / Compute
  Module only**.
- The panel is natively portrait, so the kiosk needs rotating to landscape.
  Under Wayland (Pi OS Bookworm and later), set this per-output in the compositor
  config rather than with the legacy `display_rotate` in `config.txt`.

## Mounting on the wall

The touchscreen stand sits next to the espresso machine. Pi mounts behind the
screen. Two cables leave the cluster:

- USB-C cable to the PN532 reader (mounted on a flat surface where people will
  tap — or hidden under it; the PN532 reads through a few mm of non-metal)
- Power cable to the Shelly relay's outlet

The Shelly itself sits inside a junction box on the wall, controlling the
grinder's outlet.

## Software install on the Pi

Assuming Raspberry Pi OS (Bookworm) 64-bit, freshly imaged:

```bash
# 1. Update + install Docker
sudo apt update && sudo apt full-upgrade -y
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker pi
newgrp docker  # or log out + back in

# 2. Clone the repo
git clone <your-repo-url> /opt/espresso-club
cd /opt/espresso-club

# 3. Configure
cp /docker/espresso-club/.env.example /docker/espresso-club/.env
${EDITOR:-nano} /docker/espresso-club/.env
# - set RELAY_DRIVER=shelly
# - set SHELLY_HOST=192.168.1.50  (or whatever your Shelly's IP is)
# - set TAP_SIMULATOR=false
# - set NFC_DEVICE=tty:ACM0:pn532   (see "NFC reader" above — NOT "usb")
# - set LNBITS_BACKEND_WALLET_CLASS=PhoenixdWallet (if going live)

# 3b. Pass the reader through to the container (see "NFC reader" above).
#     Not in the committed compose file, because Compose refuses to start a
#     service whose listed device is absent.
stat -c '%g' /dev/ttyACM0           # group number for group_add, usually 20
${EDITOR:-nano} docker-compose.yml   # nfc-daemon, all three:
#   devices: ["/dev/ttyACM0:/dev/ttyACM0"]
#   group_add: ["20"]
#   build -> args: WITH_HARDWARE: "1"

# 4. Build + start
cd /docker/espresso-club
docker compose --profile phoenixd up -d --build

# 5. Boot the touchscreen UI in kiosk mode
sudo apt install chromium-browser unclutter
mkdir -p ~/.config/autostart
cat > ~/.config/autostart/espresso-kiosk.desktop <<EOF
[Desktop Entry]
Type=Application
Name=Espresso Kiosk
Exec=chromium-browser --kiosk --noerrdialogs --disable-infobars http://localhost:8080/menu
EOF
```

## Daily operations

- **First time setup**: each staff member visits `http://<pi-ip>:8080/onboard`
  on their phone (Pi's LAN-local IP), enters their name, then taps a card on
  the office reader within 30s.
- **Top-ups**: `http://<pi-ip>:8080/topup/<their-id>` — bookmarkable.
- **Refilling beans/milk**: nothing to do in the system. Optional: post a
  `/refill` Slack command that logs the date in the admin dashboard.
- **Withdrawing the kitty**: log into LNbits (`:5000`), pay yourself an invoice
  from the operator wallet to your personal Lightning wallet, use the funds to
  buy beans.

## Backup checklist

- **Phoenixd seed (12 words)**: written offline, in a safe. Most important.
- **`/var/lib/docker/volumes/espresso-club_phoenixd-data`**: full snapshot,
  daily, encrypted offsite.
- **`/var/lib/docker/volumes/espresso-club_lnbits-data`**: same.
- **`/var/lib/docker/volumes/espresso-club_espresso-data`**: same; this is the
  ledger.

The cron `scripts/backup.sh` (TODO: write me) tars all three volumes nightly.

## Troubleshooting

- **Touchscreen blank** — check the DSI ribbon is seated at both ends and that
  you're using the right cable for your Pi (15-pin on Pi 4, 22-pin on Pi 5).
  Run `vcgencmd get_config int` to verify display config.
- **NFC not detected** — work outwards from the kernel:
  1. `ls -l /dev/ttyACM*` — if absent, the Pi isn't seeing the reader at all;
     re-seat the USB-C cable and check `dmesg | tail`.
  2. `python3 -m nfc --search-tty` — nfcpy's own diagnostic. Run it on the
     **host**, outside Docker, to isolate driver problems from container ones.
  3. If it works on the host but not in the container, either the device isn't
     passed through, or the `group_add` number is missing or wrong (permission
     denied) — see [NFC reader](#nfc-reader).
- **`nfcpy` errors on the device path** — `usb` only finds native-USB readers,
  and there is **no `i2c:` support at all**. The USB-C PN532 needs
  `tty:ACM0:pn532`.
- **Cards read on a phone but not on the reader** — check they aren't ISO 15693
  (Type 5); nfcpy implements Types 1–4 only. See [NFC cards](#nfc-cards).
- **Shelly unreachable** — ping it; it should be on the office Wi-Fi with a
  static lease. Check the Shelly app.
- **LNbits fails to connect to Phoenixd** — verify the password in
  `phoenix.conf` matches `PHOENIXD_API_PASSWORD` in `.env`. Restart both
  containers in order: phoenixd, then lnbits.
- **"insufficient balance" when user has just topped up** — LNbits balance
  reads have a small lag; wait 2–3 seconds, retry.
- **Build fails with apparmor errors** — only seen on some LXC hosts; real
  Raspberry Pi OS doesn't hit this. Do **not** try `"apparmor": false` in
  `/etc/docker/daemon.json` — it isn't a valid daemon directive and Docker will
  refuse to start. See *Known issues* in the [README](../README.md) for what
  actually fixes it (short version: build elsewhere and pull the images).
