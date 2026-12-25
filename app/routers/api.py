"""Machine-to-machine endpoints.

- POST /api/nfc/tap — NFC daemon posts here on every card tap.
- POST /api/buy/{drink_id} — touchscreen buys a drink (debit + relay pulse).
"""

from __future__ import annotations

import logging
import time
from typing import NoReturn

from fastapi import APIRouter, HTTPException, Request

# `time` is used by the leaderboard endpoint below.
from pydantic import BaseModel

from config import price_to_sats, sats_to_usd
from db import Drink, User
from payments import pay_and_confirm
from purchase import Event, State, can_afford, ledger_event, step
from state import AppState, GiftBannerEntry

log = logging.getLogger("espresso.api")
router = APIRouter(prefix="/api")


class TapEvent(BaseModel):
    uid: str


@router.post("/nfc/tap")
async def nfc_tap(event: TapEvent, request: Request):
    state = request.app.state.app_state

    # Look up the user by their card and start a session.
    user = state.db.get_user_by_nfc(event.uid)
    if not user:
        await state.record_unknown_tap(event.uid)
        await state.clear_session(
            message="👋 New card! Tap below to join the club.",
            join_card_uid=event.uid,
        )
        return {"status": "unknown", "uid": event.uid}

    # Stash the known tap too so /onboard's waiting view can warn anyone
    # trying to register the card that it's already taken.
    await state.record_known_tap(event.uid, user.name)

    balance = await state.ln.wallet_balance_sats(invoice_key=user.lnbits_invoice_key)

    # New / empty wallet: don't bother starting a session — there's nothing
    # they could buy. Show a top-up prompt instead, with the CTA wired to
    # their /topup page so they don't have to copy a URL.
    if balance == 0:
        await state.clear_session(
            message=f"Hi {user.name}! Your wallet is empty. Top up to start drinking.",
            topup_user_id=user.id,
        )
        log.info("tap: %s (empty wallet — showing topup CTA)", user.name)
        return {"status": "needs_topup", "user": user.name, "user_id": user.id}

    # Pull any unread gifts and build a banner. Acknowledge them in the same
    # tap so they don't re-appear; the banner is held for the session
    # lifetime, then disappears with the session.
    banner: list[GiftBannerEntry] = []
    for gift, sender_name in state.db.unacknowledged_gifts_for(user.id):
        banner.append(GiftBannerEntry(
            sender_name=sender_name,
            drink_name=gift.drink_name,
            amount_usd=gift.amount_usd,
        ))
    if banner:
        state.db.acknowledge_gifts_for(user.id)

    await state.set_session(user.id, user.name, balance, gift_banner=banner)
    log.info("tap: %s (balance %d sats / $%.2f) — %d unread gift(s)",
             user.name, balance, sats_to_usd(balance), len(banner))
    return {"status": "ok", "user": user.name, "balance_sats": balance,
            "unread_gifts": len(banner)}


# ---- paying (shared by buy and gift) --------------------------------------
#
# A purchase claims the session before touching the network, so one tap can
# pay at most once. From then on the routes use only post_message: another
# member may tap while the payment is in progress.

async def _fail(state: AppState, status: int, message: str) -> NoReturn:
    await state.post_message(message)
    raise HTTPException(status, message)


def _price_or_400(drink: Drink) -> int:
    try:
        return price_to_sats(drink.price_usd)
    except ValueError as e:
        raise HTTPException(400, str(e))


async def _claim(state: AppState, session, drink: Drink) -> None:
    if not await state.claim_session(
            session, message=f"⏳ Paying for your {drink.name}… please wait."):
        raise HTTPException(409, "no active session — tap your card first")


async def _unexpected(state: AppState, user: User) -> NoReturn:
    """Call from an except block. The write-ahead row, if any, stays."""
    log.exception("unexpected error during an order for %s", user.name)
    await _fail(state, 500, f"{user.name}: something went wrong with your order. "
                            "Please don't try again. See the operator.")


async def _pay(state: AppState, *, payer: User, drink: Drink, cost_sats: int,
               dest_invoice_key: str, memo: str,
               extra_meta: dict | None = None) -> tuple[int, str, dict]:
    """Pay for a drink, leaving a ledger row whatever happens.

    Returns (ledger entry id, payment hash, meta) once payment is confirmed;
    otherwise shows the customer why and raises.
    """
    not_charged = (f"{payer.name}: the payment didn't go through and you were "
                   "not charged. Tap your card to try again.")
    try:
        invoice = await state.ln.create_invoice(
            invoice_key=dest_invoice_key, amount_sats=cost_sats, memo=memo,
        )
        # Written before paying, so a crash mid-payment leaves a record.
        meta = {"event": ledger_event(State.CLAIMED),
                "payment_hash": invoice.payment_hash,
                "drink_name": drink.name,
                **(extra_meta or {})}
        entry_id = state.db.record(
            user_id=payer.id, kind="adjustment", drink_id=drink.id,
            amount_sats=cost_sats, amount_usd=drink.price_usd,
            meta=meta, payment_hash=invoice.payment_hash,
        )
    except Exception:
        log.exception("could not set up a payment for %s — nothing was paid",
                      payer.name)
        await _fail(state, 502, not_charged)

    outcome = step(State.CLAIMED, await pay_and_confirm(
        state.ln, source_admin_key=payer.lnbits_admin_key,
        dest_invoice_key=dest_invoice_key, invoice=invoice,
    ))

    if outcome is State.UNPAID:
        # Keep the hash: a payment that settles unusually late stays traceable.
        state.db.settle_entry(
            entry_id, kind="adjustment",
            meta={**meta, "event": ledger_event(outcome),
                  "attempted_sats": cost_sats},
            amount_sats=0, amount_usd=0.0,
        )
        log.warning("payment %s for %s did not go through",
                    invoice.payment_hash, payer.name)
        await _fail(state, 502, not_charged)

    if outcome is State.UNKNOWN:
        log.error("payment %s for %s is unconfirmed — check it in LNbits",
                  invoice.payment_hash, payer.name)
        await _fail(state, 504,
                    f"{payer.name}: we couldn't confirm your payment for "
                    f"{drink.name}. You may have been charged, so please don't "
                    "pay again. See the operator.")

    return entry_id, invoice.payment_hash, meta


def _settle_purchase(state: AppState, entry_id: int, drink: Drink,
                     payment_hash: str) -> None:
    state.db.settle_entry(
        entry_id, kind="purchase",
        meta={"drink_name": drink.name, "payment_hash": payment_hash},
    )


async def _refund(state: AppState, *, user: User, drink: Drink, cost_sats: int,
                  purchase_entry_id: int, purchase_hash: str) -> State:
    """Give the money back after the relay failed. Returns REFUNDED, or
    REFUND_OWED if the refund did not (or may not have) gone through."""
    outcome = State.REFUND_OWED
    meta = {"event": ledger_event(outcome),
            "drink_name": drink.name,
            "purchase_entry_id": purchase_entry_id,
            "purchase_payment_hash": purchase_hash}
    # The debt is on record before the refund is attempted.
    entry_id = state.db.record(
        user_id=user.id, kind="adjustment", drink_id=drink.id,
        amount_sats=cost_sats, amount_usd=drink.price_usd, meta=meta,
    )
    # Only now does the paid row leave the operator's list, so a power cut in
    # between shows both rows rather than neither.
    _settle_purchase(state, purchase_entry_id, drink, purchase_hash)

    try:
        invoice = await state.ln.create_invoice(
            invoice_key=user.lnbits_invoice_key, amount_sats=cost_sats,
            memo=f"Refund for {user.name}: {drink.name}",
        )
        meta["refund_payment_hash"] = invoice.payment_hash
        state.db.settle_entry(entry_id, kind="adjustment", meta=meta,
                              payment_hash=invoice.payment_hash)
    except Exception:
        log.exception("could not set up the refund for %s", user.name)
        payment = Event.PAYMENT_REJECTED
    else:
        payment = await pay_and_confirm(
            state.ln, source_admin_key=state.ln.admin_key,
            dest_invoice_key=user.lnbits_invoice_key, invoice=invoice,
        )

    outcome = step(outcome, Event.REFUND_CONFIRMED
                   if payment is Event.PAYMENT_CONFIRMED
                   else Event.REFUND_FAILED)
    if outcome is State.REFUNDED:
        meta["event"] = ledger_event(outcome)
    else:
        meta["refund_outcome"] = (
            "unpaid" if payment is Event.PAYMENT_REJECTED else "unknown")
        log.error("refund owed to %s: %d sats (outcome %s, refund hash %s, "
                  "ledger row %d)", user.name, cost_sats, meta["refund_outcome"],
                  meta.get("refund_payment_hash"), entry_id)
    state.db.settle_entry(entry_id, kind="adjustment", meta=meta)
    return outcome


@router.post("/buy/{drink_id}")
async def buy_drink(drink_id: str, request: Request):
    state = request.app.state.app_state
    session = state.session_or_none()
    if not session:
        raise HTTPException(409, "no active session — tap your card first")

    drink = state.get_drink(drink_id)
    if not drink:
        raise HTTPException(404, "unknown drink")

    user = state.db.get_user(session.user_id)
    if not user:
        raise HTTPException(500, "session user vanished")

    cost_sats = _price_or_400(drink)
    await _claim(state, session, drink)

    try:
        if not can_afford(session.balance_sats, cost_sats):
            await state.post_message(
                f"{user.name}: balance too low for {drink.name} (${drink.price_usd:.2f}).",
                topup_user_id=user.id,
            )
            raise HTTPException(402, "insufficient balance")

        # Sink wallet: the operator's main LNbits wallet (the super-user's
        # wallet, auto-discovered or set via LNBITS_ADMIN_KEY env).
        # state.ln.admin_key is whatever the lifespan settled on after the
        # auto-bootstrap, so it works whether the operator set the env
        # explicitly or relied on discovery. LNbits accepts the admin key in
        # place of an invoice key for inbound invoice creation.
        treasury_key = state.ln.admin_key
        if not treasury_key:
            await state.post_message(
                "Operator wallet key not configured — see espresso-app logs"
            )
            raise HTTPException(500, "no treasury_key available")

        entry_id, payment_hash, meta = await _pay(
            state, payer=user, drink=drink, cost_sats=cost_sats,
            dest_invoice_key=treasury_key, memo=f"{user.name}: {drink.name}",
        )

        # Paid but not yet served: stays on the operator's list until the
        # pulse returns, so a shutdown or cancellation leaves a trace.
        state.db.settle_entry(
            entry_id, kind="adjustment",
            meta={**meta, "event": ledger_event(State.PAID)},
        )
        try:
            await state.relay.pulse(state.settings.grinder_pulse_seconds)
            delivery = Event.DELIVERED
        except Exception:
            log.exception("relay pulse failed for %s", user.name)
            delivery = Event.DELIVERY_FAILED

        if step(State.PAID, delivery) is State.REFUND_OWED:
            refund = await _refund(
                state, user=user, drink=drink, cost_sats=cost_sats,
                purchase_entry_id=entry_id, purchase_hash=payment_hash,
            )
            if refund is State.REFUNDED:
                await _fail(state, 503,
                            f"{user.name}: the grinder didn't start, so your "
                            f"${drink.price_usd:.2f} was refunded. Please tell "
                            "the operator.")
            await _fail(state, 503,
                        f"{user.name}: the grinder didn't start and we couldn't "
                        f"confirm your ${drink.price_usd:.2f} refund. It's on "
                        "record. Please see the operator.")

        try:
            _settle_purchase(state, entry_id, drink, payment_hash)
        except Exception:
            # The coffee was delivered; the row just stays listed.
            log.exception("served %s but could not settle ledger row %d",
                          user.name, entry_id)

        # The drink is served: a failure from here on is only cosmetic.
        new_balance = None
        try:
            balance = await state.ln.wallet_balance_sats(
                invoice_key=user.lnbits_invoice_key)
            state.db.set_balance_after(entry_id, balance)
            new_balance = balance
        except Exception:
            log.exception("could not record the balance after %s's purchase",
                          user.name)

        balance_text = (f"balance ${sats_to_usd(new_balance):.2f}"
                        if new_balance is not None
                        else "balance unavailable right now")
        await state.post_message(
            f"☕ Enjoy your {drink.name}, {user.name}! (-${drink.price_usd:.2f}, "
            f"{balance_text})"
        )
    except HTTPException:
        raise
    except Exception:
        await _unexpected(state, user)

    return {
        "status": "ok",
        "drink": drink.name,
        "charged_usd": drink.price_usd,
        "charged_sats": cost_sats,
        "new_balance_sats": new_balance,
    }


# ---- gift flow ------------------------------------------------------------

@router.post("/gift/{recipient_user_id}/{drink_id}")
async def send_gift(recipient_user_id: int, drink_id: str, request: Request):
    """Sender (current session) gifts a specific drink to recipient.

    Funds flow sender_wallet → recipient_wallet via the same internal
    transfer used for normal purchases. A gift row is recorded so the
    recipient sees a banner the next time they tap.
    """
    state = request.app.state.app_state
    session = state.session_or_none()
    if not session:
        raise HTTPException(409, "no active session — tap your card first")

    sender = state.db.get_user(session.user_id)
    if not sender:
        raise HTTPException(500, "session user vanished")

    if recipient_user_id == sender.id:
        raise HTTPException(400, "you can't gift yourself")

    recipient = state.db.get_user(recipient_user_id)
    if not recipient:
        raise HTTPException(404, "recipient not found")

    drink = state.get_drink(drink_id)
    if not drink:
        raise HTTPException(404, "unknown drink")

    cost_sats = _price_or_400(drink)
    await _claim(state, session, drink)

    try:
        if not can_afford(session.balance_sats, cost_sats):
            await state.post_message(
                f"{sender.name}: not enough to gift {drink.name} "
                f"(${drink.price_usd:.2f}).",
                topup_user_id=sender.id,
            )
            raise HTTPException(402, "insufficient balance")

        # Move sats from sender's wallet to recipient's wallet via LNbits
        # internal transfer. Same primitive as a drink purchase — just a
        # different sink.
        entry_id, payment_hash, _ = await _pay(
            state, payer=sender, drink=drink, cost_sats=cost_sats,
            dest_invoice_key=recipient.lnbits_invoice_key,
            memo=f"🎁 from {sender.name}: {drink.name}",
            extra_meta={"recipient_user_id": recipient.id,
                        "recipient_name": recipient.name},
        )

        # Gift row (the recipient's banner) and ledger entries for both sides,
        # all or nothing. Gifts never pulse the relay.
        state.db.complete_gift(
            entry_id, sender=sender, recipient=recipient, drink=drink,
            amount_sats=cost_sats, payment_hash=payment_hash,
        )
        await state.post_message(
            f"🎁 You gifted {recipient.name} a {drink.name}! "
            f"They'll see it on their next tap."
        )
    except HTTPException:
        raise
    except Exception:
        await _unexpected(state, sender)

    return {
        "status": "ok",
        "recipient": recipient.name,
        "drink": drink.name,
        "charged_sats": cost_sats,
    }


@router.get("/state")
async def state_json(request: Request):
    state = request.app.state.app_state
    s = state.session_or_none()
    return {
        "session": (
            {"user_name": s.user_name, "balance_sats": s.balance_sats}
            if s else None
        ),
        "message": state.last_message,
    }


# ---- endpoints used by the Slack bot --------------------------------------

@router.get("/slack/user/{slack_user_id}")
async def slack_user(slack_user_id: str, request: Request):
    state = request.app.state.app_state
    user = state.db.get_user_by_slack(slack_user_id)
    if not user:
        return {"found": False}
    bal = await state.ln.wallet_balance_sats(invoice_key=user.lnbits_invoice_key)
    return {
        "found": True,
        "id": user.id,
        "name": user.name,
        "balance_sats": bal,
        "balance_usd": sats_to_usd(bal),
    }


@router.get("/leaderboard")
async def leaderboard(request: Request):
    state = request.app.state.app_state
    since = int(time.time()) - 30 * 86400
    rows = state.db.leaderboard(since_ts=since)
    return [{"name": n, "drinks": d, "sats": s, "usd": sats_to_usd(s)}
            for (n, d, s) in rows]


@router.get("/low-balance")
async def low_balance(request: Request, threshold_usd: float = 2.0):
    state = request.app.state.app_state
    out = []
    for u in state.db.list_users():
        try:
            bal = await state.ln.wallet_balance_sats(invoice_key=u.lnbits_invoice_key)
        except Exception:
            continue
        if sats_to_usd(bal) < threshold_usd:
            out.append({
                "id": u.id, "name": u.name,
                "slack_user_id": u.slack_user_id,
                "balance_sats": bal, "balance_usd": sats_to_usd(bal),
            })
    return out
