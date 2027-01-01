"""Top-up flow: generate a Lightning invoice for a chosen amount."""

from __future__ import annotations

import io
import logging
from base64 import b64encode

import qrcode
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pathlib import Path

from config import sats_to_usd, topup_amount_ok, usd_to_sats

log = logging.getLogger("espresso.topup")
router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _qr_data_url(payload: str) -> str:
    img = qrcode.make(payload)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + b64encode(buf.getvalue()).decode()


@router.get("/topup/{user_id}", response_class=HTMLResponse)
async def topup_page(request: Request, user_id: int, amount: str | None = None):
    state = request.app.state.app_state
    user = state.db.get_user(user_id)
    if not user:
        raise HTTPException(404, "user not found")

    amounts = state.drinks.topup_amounts_usd
    # A string, so that junk shows the normal page instead of a 422.
    try:
        chosen = float(amount or "")
    except ValueError:
        chosen = None
    if chosen is not None and topup_amount_ok(chosen):
        chosen = round(chosen, 2)
        if chosen > 0:
            amounts = [chosen] + [a for a in amounts if a != chosen]

    balance_sats = await state.ln.wallet_balance_sats(invoice_key=user.lnbits_invoice_key)
    return templates.TemplateResponse(
        request,
        "topup.html",
        {
            "user": user,
            "balance_usd": sats_to_usd(balance_sats),
            "amounts": [a for a in amounts if topup_amount_ok(a)],
        },
    )


@router.post("/topup/{user_id}/{amount_usd}", response_class=HTMLResponse)
async def topup_invoice(request: Request, user_id: int, amount_usd: float):
    state = request.app.state.app_state
    user = state.db.get_user(user_id)
    if not user:
        raise HTTPException(404, "user not found")
    if not topup_amount_ok(amount_usd):
        settings = state.settings
        raise HTTPException(
            400, f"top-up must be between ${settings.topup_min_usd:.2f} "
                 f"and ${settings.topup_max_usd:.2f}")

    sats = usd_to_sats(amount_usd)
    invoice = await state.ln.create_invoice(
        invoice_key=user.lnbits_invoice_key,
        amount_sats=sats,
        memo=f"Espresso Club top-up for {user.name} — ${amount_usd:.2f}",
    )

    return templates.TemplateResponse(
        request,
        "_topup_invoice.html",
        {
            "user": user,
            "amount_usd": amount_usd,
            "amount_sats": sats,
            "bolt11": invoice.payment_request,
            "payment_hash": invoice.payment_hash,
            "qr": _qr_data_url(invoice.payment_request.upper()),
        },
    )


@router.get("/topup/{user_id}/check/{payment_hash}", response_class=HTMLResponse)
async def topup_check(request: Request, user_id: int, payment_hash: str):
    """HTMX poll target — returns 'paid' fragment when the invoice settles.

    While the invoice is unpaid, return an empty body with HX-Reswap: none.
    HTMX honors that header by skipping the swap entirely, so the existing
    QR card stays mounted and the user can keep scanning. The hx-trigger on
    the card ('every 2s') is preserved, so polling continues. Only once the
    invoice is paid do we return real content that replaces the card.

    The amount recorded is the one LNbits reports, never one from the URL,
    and each payment hash is recorded once however often this is polled.
    """
    state = request.app.state.app_state
    user = state.db.get_user(user_id)
    if not user:
        raise HTTPException(404, "user not found")

    status = await state.ln.get_payment(
        invoice_key=user.lnbits_invoice_key, payment_hash=payment_hash,
    )
    if not status.paid:
        return HTMLResponse("", headers={"HX-Reswap": "none"})
    if status.amount_sats is None:
        log.error("payment %s is paid but LNbits gave no amount — not recorded",
                  status.payment_hash)
        raise HTTPException(502, "payment amount unavailable")
    if status.amount_sats <= 0:   # an outgoing payment, not a top-up
        raise HTTPException(404, "no such top-up")

    try:
        balance_sats = await state.ln.wallet_balance_sats(
            invoice_key=user.lnbits_invoice_key)
    except Exception:
        log.exception("could not read %s's balance after a top-up", user.name)
        balance_sats = None

    entry = state.db.record_topup(
        user_id=user.id, payment_hash=status.payment_hash,
        amount_sats=status.amount_sats,
        amount_usd=sats_to_usd(status.amount_sats),
        balance_after_sats=balance_sats,
    )
    # The hash may already belong to a gift, a refund or another member.
    if entry.kind != "topup" or entry.user_id != user.id:
        raise HTTPException(404, "no such top-up")

    # First-time topup → show the welcome explainer alongside the success
    # message. Reloading that first payment shows it again.
    return templates.TemplateResponse(
        request,
        "_topup_paid.html",
        {"user": user,
         "balance_usd": (sats_to_usd(balance_sats)
                         if balance_sats is not None else None),
         "is_first_topup": state.db.is_first_topup(user.id, status.payment_hash)},
    )
