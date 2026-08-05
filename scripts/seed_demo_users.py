#!/usr/bin/env python3
"""Insert a few demo users into the espresso DB for quick UI demos.

Talks to a running espresso-app over HTTP. Useful before you have NFC cards
in hand. These are the members shown in the README screenshots.

Order matters: /onboard only accepts a submission whose nfc_uid came from a
*recent unknown tap* (see app/routers/onboard.py). So each user is seeded by
tapping the simulated card first, then posting the form with that UID.

Usage:
    python3 scripts/seed_demo_users.py
"""

from __future__ import annotations

import argparse
import sys
import time

import httpx


DEMO_USERS = [
    ("Sarah Chen", "DEMO-CARD-SARAH"),
    ("Marcus Webb", "DEMO-CARD-MARCUS"),
    ("Priya Raman", "DEMO-CARD-PRIYA"),
    ("Diego Alvarez", "DEMO-CARD-DIEGO"),
]


def seed(app: str, nfc: str) -> None:
    created = skipped = 0
    with httpx.Client(timeout=10.0) as c:
        for name, uid in DEMO_USERS:
            print(f"creating {name}…", flush=True)

            # 1. Tap the card. The app records it as an unknown tap, which is
            #    what opens the onboarding window.
            c.post(f"{nfc}/tap", json={"uid": uid}).raise_for_status()
            time.sleep(0.3)

            # 2. Submit the form with that UID, well inside the 30s window.
            #    On success the app answers 303 -> /topup/<user_id>, so don't
            #    follow it (we only want the id) and don't use
            #    raise_for_status(), which treats an unfollowed 3xx as an error.
            r = c.post(f"{app}/onboard", data={"name": name, "nfc_uid": uid},
                       follow_redirects=False)
            if r.status_code == 409:
                # Already seeded — the card is claimed. Safe to re-run.
                print(f"  → already registered, skipping ({uid})")
                skipped += 1
                continue
            if not (r.is_success or r.is_redirect):
                raise SystemExit(
                    f"  !! onboarding {name} failed: {r.status_code} "
                    f"{r.text[:200]}")

            user_id = r.headers.get("location", "").rsplit("/", 1)[-1]
            print(f"  → registered card {uid} as user {user_id or '?'}")
            created += 1
            time.sleep(0.3)

    print(f"\nDone — {created} created, {skipped} already present.")
    print("Try a tap:")
    print(f"  curl -X POST {nfc}/tap -d '{{\"uid\":\"DEMO-CARD-SARAH\"}}' "
          "-H 'Content-Type: application/json'")
    print("\nNote: members start at a zero balance. Top one up at "
          f"{app}/topup/<user_id>, or from the Top up links on {app}/admin.")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", default="http://localhost:8080")
    ap.add_argument("--nfc", default="http://localhost:9999")
    args = ap.parse_args()
    seed(args.app, args.nfc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
