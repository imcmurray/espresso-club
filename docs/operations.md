# Operations runbook

Day-to-day ops for running the espresso club.

## Onboarding a new member

**Self-serve (recommended):**

1. They visit `http://<pi-ip>:8080/onboard` on their phone (or scan the QR
   posted near the machine).
2. They enter their name and submit.
3. They have 30 seconds to tap their NFC card on the office reader.
4. They scan the top-up QR shown on the screen with a Lightning wallet
   (Wallet of Satoshi, Strike, Phoenix, Alby, Cash App).

**Slack-driven:**

1. They DM the bot: `/espresso join`.
2. The bot replies with a link to the onboarding page.
3. Same as above from step 2.

## Topping up

Three flows:

1. **At the machine**: tap card → "low balance" message → scan QR.
2. **From phone**: bookmark `/topup/<id>`, scan QR with LN wallet.
3. **Slack**: `/espresso topup [amount]` returns a link.

Lightning Address top-up (no QR needed):

If the user wants the simplest possible path, configure their LN wallet to
auto-pay your operator address (`espresso@yourdomain.com`) on a schedule. Most
wallets support this via "scheduled payments" or zaps.

## Refilling consumables

The system doesn't track physical inventory — that's overkill. But a couple of
optional niceties:

- **`/refill` Slack command** (TODO): logs "Bean refill — date, weight, cost"
  to the ledger as an `adjustment` entry. Useful for analyzing whether the
  flat per-drink price is covering actual costs.
- **Calendar reminder**: every Friday, check bean level. Order if < 1kg left.

## Withdrawing the operator wallet

Money flows: user wallets → operator wallet (on every drink) → your personal
Lightning wallet (when you sweep).

To sweep:

1. In LNbits admin, open the operator wallet.
2. Generate or paste an invoice from your personal LN wallet (or use
   "Send via Lightning Address" if the LNbits SendBack extension is enabled).
3. Pay it. Funds land in your personal wallet within seconds.

Cadence: monthly is fine. The operator wallet doesn't need to be empty —
keep ~$50–100 there for liquidity.

## Pricing tweaks

Edit `/project/bitcoin-idea/app/drinks.yaml`. Restart the app:

```bash
docker compose -f /docker/espresso-club/docker-compose.yml restart espresso-app
```

No DB migration needed — drinks are read fresh from the YAML at boot.

## Adjusting the BTC/USD rate

In dev mode the rate is hardcoded (`BTC_USD_RATE` env var, default $50,000).
For production you should:

- Either set it manually whenever it drifts more than 10% (espresso prices
  aren't sensitive to exchange-rate noise).
- Or wire in a real price feed — easiest is to hit Mempool.space's
  `https://mempool.space/api/v1/prices` endpoint every 5 min in a tiny
  background task. Left as a future enhancement; not required for v1.

## Auditing

- **Per-user history**: `SELECT * FROM ledger WHERE user_id = ?` in the
  espresso DB (sqlite at `/var/lib/docker/volumes/espresso-club_espresso-data/_data/espresso.sqlite3`).
- **Monthly summary**: `/admin` shows leaderboards and recent activity.
- **LNbits source of truth**: every wallet's balance and transaction history
  is in LNbits. The espresso DB is a convenience cache for analytics, not the
  authoritative ledger.

## Payment problems

`/admin` lists what needs you under **Refunds owed**, **Payments to check** and
**Paid, not confirmed served**. A heading appears only when it has entries. A
purchase that is still in progress may show under "Payments to check" or "Paid,
not confirmed served" for a few seconds; reload before acting. Nothing is
retried or reconciled automatically.

Each time you open `/admin`, unclear payments and refunds are looked up again and
the card shows LNbits's current answer: "paid", "unpaid so far", or that it gave
no answer. The page changes nothing: no rows are updated and no money moves.
"Unpaid" may still change while the invoice is valid, which is one hour; check
again after that before treating it as final.

### Ledger events (`meta.event`)

| Event | Meaning | What to do |
|---|---|---|
| `payment_unknown` | We couldn't tell whether the payment went through (or the app stopped mid-payment). No drink or gift was recorded. | Look up the hash, then repay if needed and mark `payment_checked`. |
| `refund_owed` | The grinder didn't start and the refund didn't go through, or couldn't be confirmed. `meta.refund_outcome` is `unpaid` or `unknown`; if it is missing, treat it as `unknown`. | Check the refund hash, repay if needed and mark `refund_settled`. |
| `delivery_unconfirmed` | Paid, but the app stopped before the grinder confirmed. | Ask the member whether they got the coffee, then clear the row (below). |
| `relay_failed_refund` | The grinder didn't start and the member was refunded. | Check the relay (power, Wi-Fi, `SHELLY_HOST`). |
| `payment_not_charged` | LNbits refused the payment or reported it as failed for good (0 sats; `meta.attempted_sats` holds the price). | Nothing. If a member says they were charged, look up the hash. |
| `gift_sent` / `gift_received` | A completed gift. | Nothing. |

### What the customer was told

| Message on the screen | Meaning |
|---|---|
| "the payment didn't go through and you were not charged. Tap your card to try again." | `payment_not_charged`, or the invoice couldn't be created (no row). |
| "we couldn't confirm your payment … You may have been charged, so please don't pay again." | `payment_unknown`. |
| "the grinder didn't start, so your $X was refunded." | `relay_failed_refund`. |
| "the grinder didn't start and we couldn't confirm your $X refund." | `refund_owed`. |
| "something went wrong with your order. Please don't try again." | An unexpected error. Check `docker logs espresso-app`, then `/admin` and Recent activity: the payment row, if one was written, is still there. |

If a purchase appears both under "Paid, not confirmed served" and under "Refunds
owed" (match the purchase payment hash), it is one debt: repay it once, then
clear both rows.

### Looking up a hash in LNbits

The payment is visible in both wallets' transaction history in the LNbits UI.
By API, use the invoice key of the wallet that **received** it — the operator
wallet for a purchase, the member's wallet for a refund, the recipient's for a
gift (member keys are in the `lnbits_invoice_key` column of the espresso DB's
`users` table):

```bash
curl -H "X-Api-Key: <invoice key>" http://<host>:5000/api/v1/payments/<hash>
```

`"paid": true` means the money moved. A 404 or `"paid": false` means it has not
arrived *yet*, which is not proof that it never will: check again once the
invoice has expired (one hour) before treating it as final.

### Repaying a member

1. Create an invoice on the member's wallet for the sats shown on `/admin`:

   ```bash
   curl -X POST http://<host>:5000/api/v1/payments \
     -H "X-Api-Key: <member's invoice key>" \
     -H "Content-Type: application/json" \
     -d '{"out": false, "amount": <sats>, "memo": "espresso refund"}'
   ```

2. In LNbits, open the operator wallet, choose **Send**, and paste the
   `payment_request` from the response.

For an unconfirmed **gift** that did go through, the money is in the
recipient's wallet, not the operator's, and no gift banner was recorded: tell
both members, or move the sats back by hand.

### Clearing an entry

Once dealt with, change the row's event so it leaves the list. Use the row
number shown on `/admin`, against the espresso DB (path under "Auditing"):

```sql
-- a refund you have paid (or confirmed had already arrived)
UPDATE ledger SET meta = json_set(meta, '$.event', 'refund_settled') WHERE id = <row>;

-- an unconfirmed payment you have checked
UPDATE ledger SET meta = json_set(meta, '$.event', 'payment_checked') WHERE id = <row>;

-- paid, not confirmed served: the member did get the coffee
UPDATE ledger SET kind = 'purchase', meta = json_remove(meta, '$.event') WHERE id = <row>;

-- paid, not confirmed served: not served, and you have repaid them by hand
UPDATE ledger SET meta = json_set(meta, '$.event', 'refund_settled') WHERE id = <row>;
```

## Disaster recovery

| Failure                              | Recovery                                                    |
|--------------------------------------|-------------------------------------------------------------|
| SD card dies                         | Reflash, restore the three Docker volumes from backup        |
| Phoenixd container's volume corrupts | Restore volume from backup; if no backup, restore from seed |
| LNbits DB corrupts                   | Restore from backup; balances are authoritative there       |
| Forgotten Phoenixd seed              | Channel funds are recoverable via ACINQ's static_remote_key |
| Espresso DB corrupts                 | LNbits balances still intact; rebuild ledger as desired     |

The seed is the only thing whose loss is permanent. Everything else can be
rebuilt.

## Security notes

- LNbits admin UI exposes all sub-wallet keys to anyone who reaches it.
  Bind it to localhost only (`127.0.0.1:5000`) or put it behind a reverse
  proxy with auth.
- The espresso app's `/admin` route is unauthenticated — fine on a LAN, but
  add HTTP basic auth if you expose it.
- Phoenixd's REST API password is in `phoenix.conf` — don't commit `.env`
  with the password to git.
- NFC cards are MIFARE Classic, which is *trivially* clonable. Treat the
  card UID as identifying, not authenticating. For an office honor system
  this is fine — the social cost of cloning a coworker's card is much higher
  than the financial gain ($0.40 espresso). Don't use this design for
  high-value transactions.
