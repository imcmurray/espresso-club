"""Buy/gift concurrency and failures (AC 1-16), pay_and_confirm and the
LNbits client's error classification."""

from __future__ import annotations

import asyncio
import itertools
import json
import logging

import httpx
import pytest

import payments
from lnbits_client import (Invoice, LNbitsClient, LNbitsError, PaymentRejected,
                           PaymentStatus)
from purchase import Event

from .conftest import Fault
from .flow_helpers import ESPRESSO_SATS, START_SATS, run_app

PAID_SATS = START_SATS - ESPRESSO_SATS


@pytest.fixture
def run(monkeypatch, tmp_path, fake_ln):
    return lambda scenario: run_app(monkeypatch, tmp_path, fake_ln, scenario)


async def _setup(env):
    await env.member("Ann")
    await env.member("Bob")
    await env.tap("Ann")


def _assert_error(env, response, status, *fragments):
    assert response.status_code == status, response.text
    assert env.state.last_message == response.json()["detail"]
    for fragment in fragments:
        assert fragment in env.state.last_message


# ---- AC 1-4: one tap, one payment -----------------------------------------

LN_CALLS = ["create_invoice", "pay_invoice", "is_invoice_paid",
            "wallet_balance_sats"]


@pytest.mark.parametrize("paused", LN_CALLS)
def test_second_press_while_paused_is_409_and_changes_nothing(run, fake_ln, paused):
    async def scenario(env):
        await _setup(env)
        gate = asyncio.Event()
        if paused == "is_invoice_paid":
            fake_ln.faults["pay_invoice"] = Fault(after=TimeoutError())
        fake_ln.faults[paused] = Fault(gate=gate)

        winner = asyncio.create_task(env.buy())
        await env.wait_until(lambda: paused in fake_ln.calls)
        during = env.screen()
        loser = await asyncio.wait_for(env.buy(), 10)
        assert loser.status_code == 409
        assert env.screen() == during
        assert during[0] == "⏳ Paying for your Espresso… please wait."
        gate.set()
        won = await asyncio.wait_for(winner, 10)
        assert won.status_code == 200, won.text

        after = env.screen()
        assert (await env.buy()).status_code == 409
        assert env.screen() == after
        assert fake_ln.calls.count("pay_invoice") == 1
        assert env.relay.pulse_count == 1
        assert [r["kind"] for r in env.rows()] == ["purchase"]
        assert env.wallet("Ann").balance_sats == PAID_SATS

    run(scenario)


@pytest.mark.parametrize("first,second", [
    ("buy", "buy"), ("buy", "gift"), ("gift", "buy"), ("gift", "gift")])
def test_simultaneous_requests_from_one_tap(run, fake_ln, first, second):
    async def scenario(env):
        await _setup(env)
        actions = {"buy": env.buy, "gift": lambda: env.gift("Bob")}
        gate = asyncio.Event()
        fake_ln.faults["pay_invoice"] = Fault(gate=gate)
        tasks = [asyncio.create_task(actions[first]()),
                 asyncio.create_task(actions[second]())]
        done, _ = await asyncio.wait(tasks, timeout=10,
                                     return_when=asyncio.FIRST_COMPLETED)
        assert done and next(iter(done)).result().status_code == 409
        gate.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert sorted(r.status_code for r in results) == [200, 409]
        assert fake_ln.calls.count("pay_invoice") == 1
        assert env.wallet("Ann").balance_sats == PAID_SATS

    run(scenario)


def test_second_members_session_survives_first_purchase(run, fake_ln):
    async def scenario(env):
        await _setup(env)
        gate = asyncio.Event()
        fake_ln.faults["pay_invoice"] = Fault(gate=gate)
        task = asyncio.create_task(env.buy())
        await env.wait_until(lambda: "pay_invoice" in fake_ln.calls)
        r = await env.client.post("/api/nfc/tap", json={"uid": "CARD-Bob"})
        assert r.status_code == 200
        session = env.state.session_or_none()
        assert session.user_id == env.users["Bob"].id
        gate.set()
        assert (await asyncio.wait_for(task, 10)).status_code == 200
        assert env.state.session_or_none() is session

    run(scenario)


def test_claim_rejects_replaced_or_expired_session(run):
    async def scenario(env):
        await _setup(env)
        stale = env.state.session_or_none()
        await env.tap("Bob")
        before = env.screen()
        assert await env.state.claim_session(stale, message="x") is False
        assert env.screen() == before
        current = env.state.session_or_none()
        current.expires_at = 0
        assert await env.state.claim_session(current, message="x") is False
        assert env.screen() == before

    run(scenario)


# ---- AC 5-8, 14: payment failures, for buy and gift -----------------------

async def _act(env, action):
    return await (env.buy() if action == "buy" else env.gift("Bob"))


def _assert_nothing_delivered(env):
    assert env.relay.pulse_count == 0
    assert env.gifts() == []
    assert env.state.session_or_none() is None


@pytest.mark.parametrize("action", ["buy", "gift"])
@pytest.mark.parametrize("error", [
    RuntimeError("no invoice"), httpx.ReadTimeout("t")])
def test_invoice_creation_failure(run, fake_ln, action, error):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["create_invoice"] = Fault(before=error)
        r = await _act(env, action)
        _assert_error(env, r, 502, "you were not charged")
        assert env.rows() == []
        assert "pay_invoice" not in fake_ln.calls
        assert env.wallet("Ann").balance_sats == START_SATS
        _assert_nothing_delivered(env)
        assert (await _act(env, action)).status_code == 409

    run(scenario)


def test_write_ahead_insert_failure_pays_nothing(run, fake_ln, monkeypatch):
    async def scenario(env):
        await _setup(env)

        def boom(**kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(env.state.db, "record", boom)
        _assert_error(env, await env.buy(), 502, "you were not charged")
        assert "pay_invoice" not in fake_ln.calls
        assert env.rows() == []

    run(scenario)


@pytest.mark.parametrize("action", ["buy", "gift"])
@pytest.mark.parametrize("error", [
    PaymentRejected("nope"), TimeoutError(), httpx.ReadError("dropped")])
def test_payment_that_did_not_move_money(run, fake_ln, action, error, caplog):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["pay_invoice"] = Fault(before=error)
        r = await _act(env, action)
        _assert_error(env, r, 502, "you were not charged", "Tap your card")
        [row] = env.rows()
        assert (row["kind"], row["meta"]["event"]) == (
            "adjustment", "payment_not_charged")
        assert (row["amount_sats"], row["amount_usd"]) == (0, 0)
        assert row["meta"]["attempted_sats"] == ESPRESSO_SATS
        assert row["payment_hash"] == row["meta"]["payment_hash"]
        assert row["payment_hash"]
        assert any(rec.levelno == logging.WARNING
                   and row["payment_hash"] in rec.getMessage()
                   for rec in caplog.records)
        assert fake_ln.calls.count("pay_invoice") == 1
        if isinstance(error, PaymentRejected):
            assert "is_invoice_paid" not in fake_ln.calls
        assert env.wallet("Ann").balance_sats == START_SATS
        _assert_nothing_delivered(env)
        assert (await _act(env, action)).status_code == 409

    run(scenario)


@pytest.mark.parametrize("action", ["buy", "gift"])
@pytest.mark.parametrize("error", [
    TimeoutError(), httpx.ReadTimeout("t"),
    httpx.RemoteProtocolError("dropped"), LNbitsError("500", status_code=500)])
def test_payment_that_moved_money_then_failed(run, fake_ln, action, error):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["pay_invoice"] = Fault(after=error)
        r = await _act(env, action)
        assert r.status_code == 200, r.text
        assert fake_ln.calls.count("pay_invoice") == 1
        assert env.wallet("Ann").balance_sats == PAID_SATS
        if action == "buy":
            assert env.relay.pulse_count == 1
            assert [x["kind"] for x in env.rows()] == ["purchase"]
        else:
            assert env.relay.pulse_count == 0
            assert len(env.gifts()) == 1
            assert env.events() == [("adjustment", "gift_sent"),
                                    ("adjustment", "gift_received")]
        assert (await _act(env, action)).status_code == 409

    run(scenario)


@pytest.mark.parametrize("action", ["buy", "gift"])
@pytest.mark.parametrize("moved", [True, False])
def test_unresolvable_payment(run, fake_ln, action, moved, caplog):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["pay_invoice"] = (
            Fault(after=TimeoutError()) if moved
            else Fault(before=TimeoutError()))
        fake_ln.faults["is_invoice_paid"] = Fault(before=httpx.ReadTimeout("t"))
        r = await _act(env, action)
        _assert_error(env, r, 504, "don't pay again", "may have been charged")
        [row] = env.rows()
        assert (row["kind"], row["meta"]["event"]) == (
            "adjustment", "payment_unknown")
        assert row["amount_sats"] == ESPRESSO_SATS
        assert row["payment_hash"] == row["meta"]["payment_hash"]
        assert fake_ln.calls.count("pay_invoice") == 1
        assert fake_ln.calls.count("is_invoice_paid") == 3
        assert not any(c.startswith("refund:") for c in fake_ln.calls)
        assert any(rec.levelno >= logging.ERROR
                   and row["payment_hash"] in rec.getMessage()
                   for rec in caplog.records)
        _assert_nothing_delivered(env)
        assert (await _act(env, action)).status_code == 409

    run(scenario)


@pytest.mark.parametrize("action", ["buy", "gift"])
def test_cancelled_payment_leaves_a_record(run, fake_ln, action):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["pay_invoice"] = Fault(gate=asyncio.Event())
        task = asyncio.create_task(_act(env, action))
        await env.wait_until(lambda: "pay_invoice" in fake_ln.calls)
        task.cancel()
        await asyncio.wait_for(
            asyncio.gather(task, return_exceptions=True), 10)
        [row] = env.rows()
        assert row["meta"]["event"] == "payment_unknown"
        assert row["payment_hash"]
        assert env.gifts() == []

    run(scenario)


# ---- served: AC 9, 10, 16 --------------------------------------------------

def test_balance_read_failure_after_payment(run, fake_ln):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["wallet_balance_sats"] = Fault(before=TimeoutError())
        r = await env.buy()
        assert r.status_code == 200, r.text
        assert r.json()["new_balance_sats"] is None
        assert "balance unavailable right now" in env.state.last_message
        assert env.relay.pulse_count == 1
        [row] = env.rows()
        assert row["kind"] == "purchase" and row["balance_after_sats"] is None
        assert (await env.buy()).status_code == 409

    run(scenario)


def test_balance_write_failure_is_cosmetic(run, monkeypatch):
    async def scenario(env):
        await _setup(env)

        def boom(*args):
            raise OSError("disk")

        monkeypatch.setattr(env.state.db, "set_balance_after", boom)
        r = await env.buy()
        assert r.status_code == 200, r.text
        assert r.json()["new_balance_sats"] is None

    run(scenario)


def test_purchase_row_exists_when_relay_is_called(run):
    async def scenario(env):
        await _setup(env)
        seen = []

        class Spy:
            async def pulse(self, seconds):
                seen.extend(env.rows())

        env.state.relay = Spy()
        r = await env.buy()
        assert r.status_code == 200, r.text
        assert [x["kind"] for x in seen] == ["purchase"]
        assert set(seen[0]["meta"]) == {"drink_name", "payment_hash"}
        assert seen[0]["balance_after_sats"] is None
        [row] = env.rows()
        assert row["balance_after_sats"] == PAID_SATS
        assert r.json()["new_balance_sats"] == PAID_SATS

    run(scenario)


# ---- AC 11, 12: relay failure and refund -----------------------------------

@pytest.mark.parametrize("fault", [None, Fault(after=TimeoutError())])
def test_relay_failure_is_refunded(run, fake_ln, fault):
    async def scenario(env):
        await _setup(env)
        env.relay.fault = Fault(before=RuntimeError("relay"))
        if fault:
            fake_ln.faults["refund:pay_invoice"] = fault
        r = await env.buy()
        _assert_error(env, r, 503, "was refunded", "$0.40")
        assert env.wallet("Ann").balance_sats == START_SATS
        assert env.events() == [("purchase", None),
                                ("adjustment", "relay_failed_refund")]
        purchase_row, refund = env.rows()
        assert refund["meta"]["purchase_entry_id"] == purchase_row["id"]
        assert (refund["meta"]["purchase_payment_hash"]
                == purchase_row["payment_hash"])
        assert refund["meta"]["refund_payment_hash"] == refund["payment_hash"]
        assert fake_ln.calls.count("refund:pay_invoice") == 1
        assert (await env.buy()).status_code == 409

    run(scenario)


REFUND_FAILURES = {
    "no_invoice": ({"refund:create_invoice": Fault(before=TimeoutError())},
                   "unpaid"),
    "rejected": ({"refund:pay_invoice": Fault(before=PaymentRejected("no"))},
                 "unpaid"),
    "checks_say_unpaid": ({"refund:pay_invoice": Fault(before=TimeoutError())},
                          "unpaid"),
    "unconfirmed": ({"refund:pay_invoice": Fault(after=TimeoutError()),
                     "refund:is_invoice_paid": Fault(before=TimeoutError())},
                    "unknown"),
}


@pytest.mark.parametrize("name", list(REFUND_FAILURES))
def test_refund_owed(run, fake_ln, name, caplog):
    faults, outcome = REFUND_FAILURES[name]

    async def scenario(env):
        await _setup(env)
        env.relay.fault = Fault(before=RuntimeError("relay"))
        fake_ln.faults.update(faults)
        r = await env.buy()
        _assert_error(env, r, 503, "see the operator")
        assert env.events() == [("purchase", None),
                                ("adjustment", "refund_owed")]
        refund = env.rows()[1]
        assert refund["amount_sats"] == ESPRESSO_SATS
        assert refund["meta"]["refund_outcome"] == outcome
        assert any(rec.levelno >= logging.ERROR for rec in caplog.records)
        assert (await env.buy()).status_code == 409

    run(scenario)


def test_debt_and_refund_hash_are_on_record_before_paying(run, fake_ln):
    async def scenario(env):
        await _setup(env)
        env.relay.fault = Fault(before=RuntimeError("relay"))
        gate = asyncio.Event()
        fake_ln.faults["refund:pay_invoice"] = Fault(gate=gate)
        task = asyncio.create_task(env.buy())
        await env.wait_until(lambda: "refund:pay_invoice" in fake_ln.calls)
        refund = env.rows()[1]
        assert refund["meta"]["event"] == "refund_owed"
        assert refund["payment_hash"]
        assert refund["meta"]["refund_payment_hash"] == refund["payment_hash"]
        gate.set()
        assert (await asyncio.wait_for(task, 10)).status_code == 503

    run(scenario)


# ---- AC 15: every combination ----------------------------------------------

def test_money_is_never_lost_in_any_combination(run, fake_ln):
    def boom():
        return RuntimeError("boom")

    pay = {
        "ok": {}, "no_invoice": {"create_invoice": Fault(before=boom())},
        "rejected": {"pay_invoice": Fault(before=PaymentRejected("no"))},
        "lost_before": {"pay_invoice": Fault(before=boom())},
        "lost_after": {"pay_invoice": Fault(after=boom())},
    }
    check = {"answers": {}, "fails": {"is_invoice_paid": Fault(before=boom())}}
    relay = {"ok": None, "fails": Fault(before=boom())}
    refund = {
        "ok": {}, "no_invoice": {"refund:create_invoice": Fault(before=boom())},
        "rejected": {"refund:pay_invoice": Fault(before=PaymentRejected("no"))},
        "lost_before": {"refund:pay_invoice": Fault(before=boom())},
        "lost_after": {"refund:pay_invoice": Fault(after=boom())},
    }
    refund_check = {
        "answers": {},
        "fails": {"refund:is_invoice_paid": Fault(before=boom())}}

    async def scenario(env):
        await env.member("Ann")
        bad = []
        for combo in itertools.product(pay, check, relay, refund, refund_check):
            p, c, rl, rf, rc = combo
            env.wallet("Ann").balance_sats = START_SATS
            fake_ln.faults = {}
            env.relay.fault = None
            await env.tap("Ann")
            fake_ln.faults = {**pay[p], **check[c], **refund[rf],
                              **refund_check[rc]}
            env.relay.fault = relay[rl]
            last = max((x["id"] for x in env.rows()), default=0)
            pulses = env.relay.pulse_count
            r = await env.buy()
            pulsed = env.relay.pulse_count - pulses
            open_rows = [e for _, e in env.events(last)
                         if e in ("refund_owed", "payment_unknown")]
            lower = env.wallet("Ann").balance_sats < START_SATS
            if r.status_code not in (200, 502, 503, 504):
                bad.append((combo, "status", r.status_code))
            if pulsed > 1 or fake_ln.calls.count("pay_invoice") > 1:
                bad.append((combo, "repeated"))
            if lower and not (pulsed == 1 or open_rows):
                bad.append((combo, "money lost", env.events(last)))
            if (await env.buy()).status_code != 409:
                bad.append((combo, "repeat not 409"))
        assert bad == []

    run(scenario)


# ---- pre-claim and unexpected errors ---------------------------------------

def test_insufficient_balance_claims_and_keeps_topup_cta(run, fake_ln):
    async def scenario(env):
        await env.member("Ann", sats=10)
        await env.tap("Ann")
        r = await env.buy()
        assert r.status_code == 402
        assert r.json()["detail"] == "insufficient balance"
        assert env.state.last_message == "Ann: balance too low for Espresso ($0.40)."
        assert env.state.topup_user_id_or_none() == env.users["Ann"].id
        assert fake_ln.calls == [] and env.rows() == []
        assert (await env.buy()).status_code == 409

    run(scenario)


def test_missing_treasury_key(run, fake_ln):
    async def scenario(env):
        await _setup(env)
        fake_ln.admin_key = ""
        r = await env.buy()
        assert r.status_code == 500
        assert r.json()["detail"] == "no treasury_key available"
        assert env.rows() == []
        assert (await env.buy()).status_code == 409

    run(scenario)


def test_unexpected_error_after_payment_keeps_record(run, monkeypatch, caplog):
    async def scenario(env):
        await _setup(env)

        def boom(*args, **kwargs):
            raise OSError("disk")

        monkeypatch.setattr(env.state.db, "settle_entry", boom)
        r = await env.buy()
        _assert_error(env, r, 500, "something went wrong", "don't try again")
        assert env.events() == [("adjustment", "payment_unknown")]
        assert any(rec.exc_info for rec in caplog.records)
        assert (await env.buy()).status_code == 409

    run(scenario)


def test_gift_recording_is_all_or_nothing(run):
    async def scenario(env):
        await _setup(env)
        with env.state.db.connect() as conn:
            conn.execute("DROP TABLE gifts")
        r = await env.gift("Bob")
        _assert_error(env, r, 500, "something went wrong")
        assert env.events() == [("adjustment", "payment_unknown")]

    run(scenario)


def test_gift_rows_keep_meta_and_only_sender_holds_hash(run):
    async def scenario(env):
        await _setup(env)
        assert (await env.gift("Bob")).status_code == 200
        sent, received = env.rows()
        assert sent["user_id"] == env.users["Ann"].id
        assert sent["payment_hash"] == sent["meta"]["payment_hash"]
        assert sent["meta"]["recipient_name"] == "Bob"
        assert received["user_id"] == env.users["Bob"].id
        assert received["payment_hash"] is None

    run(scenario)


# ---- pay_and_confirm -------------------------------------------------------

class ScriptedLN:
    def __init__(self, pay_error, readings):
        self.pay_error, self.readings = pay_error, list(readings)
        self.pays = self.checks = 0

    async def pay_invoice(self, **kwargs):
        self.pays += 1
        if self.pay_error:
            raise self.pay_error
        return {}

    async def is_invoice_paid(self, **kwargs):
        self.checks += 1
        reading = self.readings.pop(0)
        if reading == "hang":
            await asyncio.sleep(60)
        if reading is None:
            raise RuntimeError("no answer")
        return reading


@pytest.mark.parametrize("pay_error,readings,event,checks", [
    (None, [], Event.PAYMENT_CONFIRMED, 0),
    (PaymentRejected("no"), [], Event.PAYMENT_REJECTED, 0),
    (ValueError("body"), [True], Event.PAYMENT_CONFIRMED, 1),
    (ValueError("body"), [False, None, True], Event.PAYMENT_CONFIRMED, 3),
    (ValueError("body"), [None, None, False], Event.PAYMENT_REJECTED, 3),
    (ValueError("body"), [False, False, None], Event.PAYMENT_UNRESOLVED, 3),
    (ValueError("body"), ["hang", "hang", "hang"], Event.PAYMENT_UNRESOLVED, 3),
])
def test_pay_and_confirm(monkeypatch, pay_error, readings, event, checks):
    monkeypatch.setattr(payments, "CHECK_DELAY_SECONDS", 0)
    if "hang" in readings:
        monkeypatch.setattr(payments, "CHECK_TIMEOUT_SECONDS", 0.01)
    ln = ScriptedLN(pay_error, readings)
    got = asyncio.run(payments.pay_and_confirm(
        ln, source_admin_key="a", dest_invoice_key="i",
        invoice=Invoice("h", "lnbc", "h")))
    assert got is event
    assert (ln.pays, ln.checks) == (1, checks)


# ---- LNbitsClient ----------------------------------------------------------

def _client_call(handler, method, **kwargs):
    async def main():
        client = LNbitsClient("http://ln", "k")
        await client._client.aclose()
        client._client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler))
        try:
            return await getattr(client, method)(**kwargs)
        finally:
            await client.aclose()
    return asyncio.run(main())


def _raising(error_type):
    def handler(request):
        raise error_type("x", request=request)
    return handler


def _status(code, body="{}"):
    return lambda request: httpx.Response(code, content=body.encode())


@pytest.mark.parametrize("handler", [
    _raising(httpx.ConnectError), _raising(httpx.ConnectTimeout),
    _raising(httpx.PoolTimeout), _status(400), _status(401), _status(403),
    _status(404), _status(422), _status(429),
])
def test_pay_invoice_definite_rejections(handler):
    with pytest.raises(PaymentRejected):
        _client_call(handler, "pay_invoice", admin_key="a", bolt11="lnbc")


@pytest.mark.parametrize("handler", [
    _raising(httpx.ReadTimeout), _raising(httpx.WriteTimeout),
    _raising(httpx.ReadError), _raising(httpx.WriteError),
    _raising(httpx.RemoteProtocolError), _status(408), _status(500),
    _status(502), _status(520), _status(200, "<html>"),
])
def test_pay_invoice_ambiguous_failures(handler):
    with pytest.raises(Exception) as info:
        _client_call(handler, "pay_invoice", admin_key="a", bolt11="lnbc")
    assert not isinstance(info.value, PaymentRejected)


@pytest.mark.parametrize("msat,sats", [
    (800_000, 800), (-800_000, -800), (None, None)])
def test_get_payment_reads_details(msat, sats):
    details = {"payment_hash": "canonical"}
    if msat is not None:
        details["amount"] = msat
    got = _client_call(
        _status(200, json.dumps({"paid": True, "details": details})),
        "get_payment", invoice_key="i", payment_hash="asked")
    assert got == PaymentStatus(True, sats, "canonical")


def test_get_payment_404_is_unpaid_and_500_raises():
    got = _client_call(_status(404), "get_payment",
                       invoice_key="i", payment_hash="h")
    assert got == PaymentStatus(False, None, "h")
    assert _client_call(_status(404), "is_invoice_paid",
                        invoice_key="i", payment_hash="h") is False
    with pytest.raises(LNbitsError) as info:
        _client_call(_status(500), "get_payment",
                     invoice_key="i", payment_hash="h")
    assert info.value.status_code == 500
