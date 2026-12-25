"""Test fixtures for the espresso app.

We use a fake LNbits client and an in-memory SQLite to keep tests fast and
hermetic. Real LN integration is exercised by scripts/smoke_test.sh against a
running stack.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))


@dataclass
class Fault:
    """How one fake call misbehaves. Set any combination."""
    gate: asyncio.Event | None = None      # pause until this is set
    before: BaseException | None = None    # raise without taking effect
    after: BaseException | None = None     # take effect, then raise
    gate_after: asyncio.Event | None = None  # take effect, then pause


async def _with_fault(fault: Fault | None, effect):
    if fault and fault.gate:
        await fault.gate.wait()
    if fault and fault.before:
        raise fault.before
    result = effect()
    if fault and fault.gate_after:
        await fault.gate_after.wait()
    if fault and fault.after:
        raise fault.after
    return result


@dataclass
class FakeWallet:
    id: str
    invoice_key: str
    admin_key: str
    name: str
    balance_sats: int = 0


class FakeLNbits:
    """In-memory stand-in for LNbitsClient.

    Captures wallet creates, balance reads, internal transfers, and invoices.

    Misbehaviour is set per call name in `faults`, e.g.
    faults["pay_invoice"] = Fault(after=TimeoutError()). Calls belonging to a
    refund look up "refund:<name>" instead, so the two are controlled apart.
    A raised TimeoutError (or httpx.ReadTimeout) stands for a timeout.
    """

    def __init__(self):
        self.wallets: dict[str, FakeWallet] = {}
        self.invoices: dict[str, tuple[str, int]] = {}  # hash -> (invoice_key, sats)
        self._next_id = 1
        # Mirrors LNbitsClient.admin_key — the operator wallet's adminkey,
        # used as the treasury "destination" by the buy_drink flow.
        self.admin_key: str = "adm-treasury"
        # hash -> (payer invoice_key or None if external, dest key, sats)
        self.payments: dict[str, tuple[str | None, str, int]] = {}
        self.refund_hashes: set[str] = set()
        self.failed_hashes: set[str] = set()  # reported as failed for good
        self.faults: dict[str, Fault] = {}
        self.calls: list[str] = []   # names, "refund:" prefixed for refunds

    async def _call(self, name, effect, *, refund=False):
        name = f"refund:{name}" if refund else name
        self.calls.append(name)
        return await _with_fault(self.faults.get(name), effect)

    async def aclose(self):
        pass

    async def create_user_and_wallet(self, *, user_name, wallet_name=None):
        # Mirrors POST /api/v1/account in LNbits v1.5+: anonymous, no auth,
        # returns a single wallet keyed for the implicit new user. The
        # production code also calls a best-effort admin endpoint to set
        # the LNbits username + external_id, but tests don't exercise that.
        wid = f"w{self._next_id}"
        self._next_id += 1
        w = FakeWallet(
            id=wid,
            invoice_key=f"inv-{wid}",
            admin_key=f"adm-{wid}",
            name=wallet_name or f"{user_name}'s tab",
        )
        self.wallets[wid] = w
        return type("WalletInfo", (), dict(
            id=w.id, name=w.name, balance_sats=0,
            admin_key=w.admin_key, invoice_key=w.invoice_key,
            user_id=f"u{wid}",
        ))

    async def update_user_metadata(self, user_id, *,
                                    display_name=None, external_id=None):
        """No-op stub matching the production client's interface so call
        sites can hit it unconditionally in tests."""
        return True

    def _wallet_by_invoice(self, invoice_key) -> FakeWallet:
        for w in self.wallets.values():
            if w.invoice_key == invoice_key:
                return w
        raise KeyError(invoice_key)

    def _wallet_by_admin(self, admin_key) -> FakeWallet:
        for w in self.wallets.values():
            if w.admin_key == admin_key:
                return w
        raise KeyError(admin_key)

    async def wallet_balance_sats(self, *, invoice_key):
        return await self._call(
            "wallet_balance_sats",
            lambda: self._wallet_by_invoice(invoice_key).balance_sats)

    async def create_invoice(self, *, invoice_key, amount_sats, memo=""):
        refund = memo.startswith("Refund")

        def effect():
            h = f"hash-{len(self.invoices) + len(self.payments) + 1}"
            self.invoices[h] = (invoice_key, amount_sats)
            if refund:
                self.refund_hashes.add(h)
            return type("Invoice", (), dict(
                payment_hash=h,
                payment_request=f"lnbc{amount_sats}n1p{h}",
                checking_id=h,
            ))

        return await self._call("create_invoice", effect, refund=refund)

    async def get_payment(self, *, invoice_key, payment_hash):
        return await self._call(
            "get_payment",
            lambda: self._status(invoice_key, payment_hash),
            refund=payment_hash in self.refund_hashes)

    async def is_invoice_paid(self, *, invoice_key, payment_hash):
        return await self._call(
            "is_invoice_paid",
            lambda: self._status(invoice_key, payment_hash).paid,
            refund=payment_hash in self.refund_hashes)

    def _status(self, invoice_key, payment_hash):
        from lnbits_client import PaymentStatus
        if payment_hash not in self.payments:
            if payment_hash in self.failed_hashes:
                dest_key, sats = self.invoices[payment_hash]
                return PaymentStatus(
                    False, sats if invoice_key == dest_key else -sats,
                    payment_hash, failed=True)
            return PaymentStatus(False, None, payment_hash)
        _, dest_key, sats = self.payments[payment_hash]
        return PaymentStatus(
            True, sats if invoice_key == dest_key else -sats, payment_hash)

    async def pay_invoice(self, *, admin_key, bolt11):
        # Find the matching invoice. In real flow LNbits decodes bolt11; here
        # we look it up by the hash embedded in the fake bolt11 string.
        h = bolt11.split("p")[-1]

        def effect():
            inv = self.invoices.get(h)
            if not inv:
                raise RuntimeError("invoice not found / already paid")
            dest_invoice_key, sats = inv
            src = self._wallet_by_admin(admin_key)
            if src.balance_sats < sats:
                raise RuntimeError("insufficient")
            dst = self._wallet_by_invoice(dest_invoice_key)
            src.balance_sats -= sats
            dst.balance_sats += sats
            del self.invoices[h]
            self.payments[h] = (src.invoice_key, dest_invoice_key, sats)
            return {"ok": True}

        return await self._call("pay_invoice", effect,
                                refund=h in self.refund_hashes)

    # test helpers ------------------------------------------------------
    def mark_paid(self, payment_hash: str):
        """Settle an invoice from outside, as a Lightning top-up would."""
        dest_key, sats = self.invoices.pop(payment_hash)
        self.fund_wallet(dest_key, sats)
        self.payments[payment_hash] = (None, dest_key, sats)

    def fund_wallet(self, invoice_key: str, sats: int):
        self._wallet_by_invoice(invoice_key).balance_sats += sats


class FakeRelay:
    """Controllable relay; install as app.state.app_state.relay."""

    def __init__(self):
        self.pulse_count = 0
        self.fault: Fault | None = None

    async def pulse(self, seconds):
        def effect():
            self.pulse_count += 1
        await _with_fault(self.fault, effect)


@pytest.fixture
def fake_ln():
    return FakeLNbits()


@pytest.fixture
def fake_relay():
    return FakeRelay()


@pytest.fixture
def tmp_db(tmp_path):
    from db import Database
    return Database(str(tmp_path / "test.sqlite3"))
