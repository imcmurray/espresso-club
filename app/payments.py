"""Pay an LNbits invoice and work out what happened when the answer is unclear."""

from __future__ import annotations

import asyncio
import logging

from lnbits_client import Invoice, PaymentRejected
from purchase import Event, resolve_checks

log = logging.getLogger("espresso.payments")

CHECK_ATTEMPTS = 3
CHECK_DELAY_SECONDS = 1.0     # between attempts
CHECK_TIMEOUT_SECONDS = 3.0   # per attempt


async def read_status(ln, *, dest_invoice_key: str,
                      payment_hash: str) -> bool | None:
    """True paid, False unpaid, None no answer. Never raises except on
    cancellation."""
    try:
        return await asyncio.wait_for(
            ln.is_invoice_paid(invoice_key=dest_invoice_key,
                               payment_hash=payment_hash),
            CHECK_TIMEOUT_SECONDS,
        )
    except Exception as e:
        log.warning("status check for %s failed: %r", payment_hash, e)
        return None


async def _failed_for_good(ln, *, source_admin_key: str,
                           payment_hash: str) -> bool:
    """True only if the payer's wallet holds this outgoing payment as failed."""
    try:
        status = await asyncio.wait_for(
            ln.get_payment(invoice_key=source_admin_key,
                           payment_hash=payment_hash),
            CHECK_TIMEOUT_SECONDS,
        )
        return (status.failed and status.amount_sats is not None
                and status.amount_sats < 0)
    except Exception as e:
        log.warning("failure lookup for %s failed: %r", payment_hash, e)
        return False


async def pay_and_confirm(ln, *, source_admin_key: str, dest_invoice_key: str,
                          invoice: Invoice) -> Event:
    """Pay `invoice` exactly once and return one of the PAYMENT_* events.

    The payment is never retried. If the call fails in a way that may still
    have moved money, the destination wallet is asked whether it arrived, and
    if it has not, the payer's wallet whether it failed for good.
    """
    try:
        await ln.pay_invoice(admin_key=source_admin_key,
                             bolt11=invoice.payment_request)
        return Event.PAYMENT_CONFIRMED
    except PaymentRejected as e:
        log.warning("payment %s rejected: %s", invoice.payment_hash, e)
        return Event.PAYMENT_REJECTED
    except Exception as e:
        log.warning("payment %s outcome unclear (%r) — checking",
                    invoice.payment_hash, e)

    checks: list[bool | None] = []
    for attempt in range(CHECK_ATTEMPTS):
        if attempt:
            await asyncio.sleep(CHECK_DELAY_SECONDS)
        paid = await read_status(ln, dest_invoice_key=dest_invoice_key,
                                 payment_hash=invoice.payment_hash)
        checks.append(paid)
        if paid:
            break
    failed = not any(checks) and await _failed_for_good(
        ln, source_admin_key=source_admin_key,
        payment_hash=invoice.payment_hash)
    return resolve_checks(tuple(checks), failed_for_good=failed)
