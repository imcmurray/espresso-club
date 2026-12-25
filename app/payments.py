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


async def pay_and_confirm(ln, *, source_admin_key: str, dest_invoice_key: str,
                          invoice: Invoice) -> Event:
    """Pay `invoice` exactly once and return one of the PAYMENT_* events.

    The payment is never retried. If the call fails in a way that may still
    have moved money, the destination wallet is asked whether it arrived.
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
        try:
            paid = await asyncio.wait_for(
                ln.is_invoice_paid(invoice_key=dest_invoice_key,
                                   payment_hash=invoice.payment_hash),
                CHECK_TIMEOUT_SECONDS,
            )
        except Exception as e:
            log.warning("status check for %s failed: %r", invoice.payment_hash, e)
            paid = None
        checks.append(paid)
        if paid:
            break
    return resolve_checks(tuple(checks))
