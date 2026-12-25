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
@pytest.mark.parametrize("error", [PaymentRejected("nope")])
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
        assert "is_invoice_paid" not in fake_ln.calls
        assert "get_payment" not in fake_ln.calls
        assert env.wallet("Ann").balance_sats == START_SATS
        _assert_nothing_delivered(env)
        assert (await _act(env, action)).status_code == 409

    run(scenario)


@pytest.mark.parametrize("action", ["buy", "gift"])
@pytest.mark.parametrize("error", [TimeoutError(), httpx.ReadError("dropped")])
def test_unclear_then_unpaid_goes_to_the_operator(run, fake_ln, action, error):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["pay_invoice"] = Fault(before=error)
        r = await _act(env, action)
        _assert_error(env, r, 504, "don't pay again", "See the operator")
        [row] = env.rows()
        assert (row["kind"], row["meta"]["event"]) == (
            "adjustment", "payment_unknown")
        assert row["amount_sats"] == ESPRESSO_SATS
        assert row["payment_hash"] == row["meta"]["payment_hash"]
        _assert_nothing_delivered(env)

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
        [during] = seen
        assert (during["kind"], during["meta"]["event"]) == (
            "adjustment", "delivery_unconfirmed")
        assert during["amount_sats"] == ESPRESSO_SATS
        assert during["payment_hash"] == during["meta"]["payment_hash"]
        assert during["balance_after_sats"] is None
        [row] = env.rows()
        assert row["kind"] == "purchase"
        assert set(row["meta"]) == {"drink_name", "payment_hash"}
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
                          "unknown"),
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
                         if e in ("refund_owed", "payment_unknown",
                                  "delivery_unconfirmed")]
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
    (ValueError("body"), [None, None, False], Event.PAYMENT_UNRESOLVED, 3),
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


@pytest.mark.parametrize("paid,details,failed", [
    (False, {"status": "failed"}, True),
    (False, {"status": "pending"}, False),
    (False, {"status": "success"}, False),
    (False, {"status": "weird"}, False),
    (False, {}, False),
    (False, None, False),
    (True, {"status": "failed"}, False),
    (True, {"status": "success"}, False),
])
def test_get_payment_failed_flag(paid, details, failed):
    body = {"paid": paid}
    if details is not None:
        body["details"] = details
    got = _client_call(_status(200, json.dumps(body)), "get_payment",
                       invoice_key="i", payment_hash="h")
    assert got.failed is failed


def test_get_payment_404_is_not_failed():
    got = _client_call(_status(404), "get_payment",
                       invoice_key="i", payment_hash="h")
    assert got.failed is False


# ---- delivery (spec AC 1, 6-8; behaviour 1-10) -----------------------------

def _listed(env):
    return [e for e, _ in env.state.db.unresolved_payments()]


def test_row_is_listed_while_the_relay_is_pulsing(run):
    async def scenario(env):
        await _setup(env)
        gate = asyncio.Event()
        env.relay.fault = Fault(gate=gate)
        task = asyncio.create_task(env.buy())
        await env.wait_until(lambda: env.relay.entered == 1)
        [row] = env.rows()
        assert (row["kind"], row["meta"]["event"]) == (
            "adjustment", "delivery_unconfirmed")
        assert row["meta"]["drink_name"] == "Espresso"
        assert row["amount_sats"] == ESPRESSO_SATS
        assert row["amount_usd"] == pytest.approx(0.40)
        assert row["payment_hash"] == row["meta"]["payment_hash"]
        assert [e.id for e in _listed(env)] == [row["id"]]
        # Not a purchase yet, so not on the leaderboard.
        assert env.state.db.leaderboard(since_ts=0) == []
        gate.set()
        assert (await asyncio.wait_for(task, 10)).status_code == 200
        [row] = env.rows()
        assert row["kind"] == "purchase"
        assert set(row["meta"]) == {"drink_name", "payment_hash"}
        assert _listed(env) == []
        assert len(env.state.db.leaderboard(since_ts=0)) == 1

    run(scenario)


def test_purchase_is_settled_before_any_further_await(run, monkeypatch):
    async def scenario(env):
        await _setup(env)
        yielded, seen = [], []

        class Relay:
            async def pulse(self, seconds):
                asyncio.get_running_loop().call_soon(yielded.append, True)

        env.state.relay = Relay()
        real = env.state.db.settle_entry

        def spy(entry_id, **kwargs):
            if kwargs["kind"] == "purchase":
                seen.append(bool(yielded))
            return real(entry_id, **kwargs)

        monkeypatch.setattr(env.state.db, "settle_entry", spy)
        assert (await env.buy()).status_code == 200
        assert seen == [False]

    run(scenario)


def test_gift_is_recorded_without_waiting_after_payment(run, fake_ln):
    """Behaviour 8: nothing, not even the state lock, between confirmation
    and complete_gift."""
    async def scenario(env):
        await _setup(env)
        gate = asyncio.Event()
        fake_ln.faults["pay_invoice"] = Fault(gate=gate)
        task = asyncio.create_task(env.gift("Bob"))
        await env.wait_until(lambda: "pay_invoice" in fake_ln.calls)
        async with env.state._lock:
            gate.set()
            await env.wait_until(lambda: len(env.gifts()) == 1)
        assert (await asyncio.wait_for(task, 10)).status_code == 200

    run(scenario)


def test_failed_settle_after_pulse_is_still_served(run, monkeypatch, caplog):
    async def scenario(env):
        await _setup(env)
        real = env.state.db.settle_entry

        def settle(entry_id, **kwargs):
            if kwargs["kind"] == "purchase":
                raise OSError("disk")
            return real(entry_id, **kwargs)

        monkeypatch.setattr(env.state.db, "settle_entry", settle)
        r = await env.buy()
        assert r.status_code == 200, r.text
        assert "Enjoy your Espresso" in env.state.last_message
        assert env.relay.pulse_count == 1
        [row] = _listed(env)
        assert row.meta["event"] == "delivery_unconfirmed"
        assert any(rec.levelno >= logging.ERROR
                   and str(row.id) in rec.getMessage()
                   for rec in caplog.records)

    run(scenario)


def test_failed_delivery_unconfirmed_write_never_pulses(run, fake_ln,
                                                        monkeypatch):
    async def scenario(env):
        await _setup(env)
        real = env.state.db.settle_entry

        def settle(entry_id, **kwargs):
            if kwargs["meta"].get("event") == "delivery_unconfirmed":
                raise OSError("disk")
            return real(entry_id, **kwargs)

        monkeypatch.setattr(env.state.db, "settle_entry", settle)
        r = await env.buy()
        _assert_error(env, r, 500, "something went wrong")
        assert env.relay.entered == 0
        assert env.events() == [("adjustment", "payment_unknown")]
        assert len(_listed(env)) == 1

    run(scenario)


def test_failed_debt_insert_leaves_delivery_unconfirmed(run, fake_ln,
                                                        monkeypatch):
    async def scenario(env):
        await _setup(env)
        env.relay.fault = Fault(before=RuntimeError("relay"))
        real = env.state.db.record

        def record(**kwargs):
            if kwargs["meta"].get("event") == "refund_owed":
                raise OSError("disk")
            return real(**kwargs)

        monkeypatch.setattr(env.state.db, "record", record)
        _assert_error(env, await env.buy(), 500, "something went wrong")
        assert env.events() == [("adjustment", "delivery_unconfirmed")]
        assert not any(c.startswith("refund:") for c in fake_ln.calls)

    run(scenario)


def test_failed_settle_in_refund_attempts_no_refund(run, fake_ln, monkeypatch):
    async def scenario(env):
        await _setup(env)
        env.relay.fault = Fault(before=RuntimeError("relay"))
        real = env.state.db.settle_entry

        def settle(entry_id, **kwargs):
            if kwargs["kind"] == "purchase":
                raise OSError("disk")
            return real(entry_id, **kwargs)

        monkeypatch.setattr(env.state.db, "settle_entry", settle)
        _assert_error(env, await env.buy(), 500, "something went wrong")
        assert env.events() == [("adjustment", "delivery_unconfirmed"),
                                ("adjustment", "refund_owed")]
        assert len(_listed(env)) == 2
        assert not any(c.startswith("refund:") for c in fake_ln.calls)

    run(scenario)


# ---- unclear payments (spec AC 10, 11; behaviour 12-16) --------------------

def _payer_lookup(monkeypatch, fake_ln, *, result):
    """Replace get_payment, which only the payer-side lookup goes through
    (the fake's is_invoice_paid does not call it)."""
    seen = []

    async def get_payment(*, invoice_key, payment_hash):
        fake_ln.calls.append("get_payment")
        seen.append((invoice_key, payment_hash))
        if result == "hang":
            await asyncio.sleep(60)
        if isinstance(result, BaseException):
            raise result
        paid, amount, failed = result
        return PaymentStatus(paid, amount, payment_hash, failed=failed)

    monkeypatch.setattr(fake_ln, "get_payment", get_payment)
    return seen


@pytest.mark.parametrize("action", ["buy", "gift"])
@pytest.mark.parametrize("checks_answer", [True, False])
def test_failed_for_good_is_not_charged(run, fake_ln, monkeypatch, action,
                                        checks_answer):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["pay_invoice"] = Fault(before=TimeoutError())
        if not checks_answer:
            fake_ln.faults["is_invoice_paid"] = Fault(before=TimeoutError())
        seen = _payer_lookup(monkeypatch, fake_ln,
                             result=(False, -ESPRESSO_SATS, True))
        r = await _act(env, action)
        _assert_error(env, r, 502, "not charged")
        [row] = env.rows()
        assert row["meta"]["event"] == "payment_not_charged"
        assert (row["amount_sats"], row["amount_usd"]) == (0, 0)
        assert row["meta"]["attempted_sats"] == ESPRESSO_SATS
        assert seen == [(env.wallet("Ann").admin_key, row["payment_hash"])]
        assert fake_ln.calls.count("pay_invoice") == 1
        assert fake_ln.calls.count("is_invoice_paid") == 3
        assert _listed(env) == []
        _assert_nothing_delivered(env)

    run(scenario)


@pytest.mark.parametrize("action", ["buy", "gift"])
@pytest.mark.parametrize("result", [
    (False, ESPRESSO_SATS, True),       # incoming invoice
    (False, None, True),                # no amount
    (False, 0, True),                   # not outgoing
    (False, -ESPRESSO_SATS, False),     # pending / unrecognised
    (True, -ESPRESSO_SATS, False),      # payer says paid: still unresolved
    (False, None, False),               # 404
    RuntimeError("500"), TimeoutError(), "hang",
], ids=["incoming", "no-amount", "zero", "pending", "payer-paid", "404",
        "error", "timeout", "hang"])
def test_lookup_that_is_not_proof_stays_unresolved(run, fake_ln, monkeypatch,
                                                   action, result):
    async def scenario(env):
        await _setup(env)
        if result == "hang":
            monkeypatch.setattr(payments, "CHECK_TIMEOUT_SECONDS", 0.2)
        fake_ln.faults["pay_invoice"] = Fault(before=TimeoutError())
        seen = _payer_lookup(monkeypatch, fake_ln, result=result)
        r = await _act(env, action)
        _assert_error(env, r, 504, "don't pay again", "See the operator")
        [row] = env.rows()
        assert row["meta"]["event"] == "payment_unknown"
        assert row["amount_sats"] == ESPRESSO_SATS
        assert len(seen) == 1
        assert len(_listed(env)) == 1
        _assert_nothing_delivered(env)

    run(scenario)


@pytest.mark.parametrize("action", ["buy", "gift"])
def test_paid_check_skips_the_payer_lookup(run, fake_ln, action):
    async def scenario(env):
        await _setup(env)
        fake_ln.faults["pay_invoice"] = Fault(after=TimeoutError())
        assert (await _act(env, action)).status_code == 200
        assert fake_ln.calls.count("is_invoice_paid") == 1
        assert "get_payment" not in fake_ln.calls

    run(scenario)


def test_refund_that_failed_for_good_is_unpaid(run, fake_ln):
    class Everything:
        def __contains__(self, item):
            return True

    async def scenario(env):
        await _setup(env)
        env.relay.fault = Fault(before=RuntimeError("relay"))
        fake_ln.faults["refund:pay_invoice"] = Fault(before=TimeoutError())
        fake_ln.failed_hashes = Everything()
        _assert_error(env, await env.buy(), 503, "see the operator")
        refund = env.rows()[1]
        assert refund["meta"]["refund_outcome"] == "unpaid"
        assert fake_ln.calls.count("refund:get_payment") == 1

    run(scenario)


# ---- cancellation at every await (spec AC 2-4, 7) --------------------------

def _lost():
    return Fault(before=TimeoutError())


def _moved():
    return Fault(after=TimeoutError())


def _cancel_cases(prefix, pay_key):
    """(faults, where to pause) for the awaits of one payment."""
    p = prefix
    no_answer = {p + "is_invoice_paid": _lost()}
    cases = {
        "create_invoice": ({}, ("gate", p + "create_invoice")),
        "create_invoice_after": ({}, ("gate_after", p + "create_invoice")),
        "pay_before": ({}, ("gate", p + "pay_invoice")),
        "pay_after": ({}, ("gate_after", p + "pay_invoice")),
    }
    for how, fault in (("lost", _lost), ("moved", _moved)):
        cases[f"check_{how}"] = (
            {p + pay_key: fault()}, ("gate", p + "is_invoice_paid"))
        cases[f"delay_{how}"] = (
            {p + pay_key: fault(), **no_answer}, ("delay", p))
        cases[f"payer_lookup_{how}"] = (
            {p + pay_key: fault(), **no_answer}, ("gate", p + "get_payment"))
    return cases


BUY_CASES = {
    "claim": ({}, ("claim",)),
    **_cancel_cases("", "pay_invoice"),
    "pulse_before": ({}, ("relay", "gate")),
    "pulse_after": ({}, ("relay", "gate_after")),
    "balance": ({}, ("gate", "wallet_balance_sats")),
    "final_message": ({}, ("message", "wallet_balance_sats")),
    "not_charged_message": (
        {"pay_invoice": Fault(before=PaymentRejected("no"))},
        ("message", "pay_invoice")),
    "unknown_message": ({"pay_invoice": _moved(),
                         "is_invoice_paid": _lost()},
                        ("message", "get_payment")),
}
GIFT_CASES = {
    "claim": ({}, ("claim",)),
    **_cancel_cases("", "pay_invoice"),
    "final_message": ({}, ("message", "pay_invoice")),
    "unknown_message": ({"pay_invoice": _moved(),
                         "is_invoice_paid": _lost()},
                        ("message", "get_payment")),
}
REFUND_CASES = {
    **_cancel_cases("refund:", "pay_invoice"),
    "refunded_message": ({}, ("message", "refund:pay_invoice")),
    "owed_message": ({"refund:pay_invoice": _moved(),
                      "refund:is_invoice_paid": _lost()},
                     ("message", "refund:get_payment")),
}


async def _cancel_at(env, fake_ln, monkeypatch, start, where):
    """Run `start()`, pause it at `where` and cancel the request there."""
    kind = where[0]
    never = asyncio.Event()
    lock = env.state._lock

    def lock_has_waiter():
        return any(not w.done() for w in (lock._waiters or ()))

    async def cancel(task):
        assert not task.done()
        task.cancel()
        await asyncio.wait_for(
            asyncio.gather(task, return_exceptions=True), 10)
        assert task.cancelled()

    if kind == "claim":
        async with lock:
            task = asyncio.create_task(start())
            await env.wait_until(lock_has_waiter)
            await cancel(task)
        return
    if kind == "message":
        name, gate = where[1], asyncio.Event()
        fault = fake_ln.faults.get(name) or Fault()
        fault.gate, previous = gate, fault.gate
        fake_ln.faults[name] = fault
        try:
            task = asyncio.create_task(start())
            await env.wait_until(lambda: name in fake_ln.calls)
            async with lock:
                gate.set()
                await env.wait_until(lock_has_waiter)
                await cancel(task)
        finally:
            fault.gate = previous
        return

    if kind == "delay":
        monkeypatch.setattr(payments, "CHECK_DELAY_SECONDS", 1000)
        name = where[1] + "is_invoice_paid"
        task = asyncio.create_task(start())
        await env.wait_until(lambda: name in fake_ln.calls)
        await asyncio.sleep(0.05)
    elif kind == "relay":
        env.relay.fault = Fault(**{where[1]: never})
        task = asyncio.create_task(start())
        await env.wait_until(lambda: env.relay.entered == 1)
    else:
        name = where[1]
        old = fake_ln.faults.get(name)
        fake_ln.faults[name] = Fault(
            before=old.before if old else None,
            after=old.after if old else None, **{kind: never})
        # A paused call never reaches its own error, which is fine here.
        task = asyncio.create_task(start())
        await env.wait_until(lambda: name in fake_ln.calls)
    await cancel(task)


def _count_returned_pulses(env):
    returned = []
    pulse = env.relay.pulse

    async def counted(seconds):
        await pulse(seconds)
        returned.append(True)

    env.relay.pulse = counted
    return returned


def _assert_money_accounted_for(env, returned):
    if env.wallet("Ann").balance_sats >= START_SATS:
        return
    if returned or env.gifts():
        return
    [charged] = [r for r in env.rows() if r["payment_hash"]
                 and r["meta"].get("event") != "refund_owed"]
    assert charged["id"] in [e.id for e in _listed(env)], env.events()


@pytest.mark.parametrize("name", list(BUY_CASES))
def test_cancel_anywhere_in_buy(run, fake_ln, monkeypatch, name):
    faults, where = BUY_CASES[name]

    async def scenario(env):
        await _setup(env)
        returned = _count_returned_pulses(env)
        fake_ln.faults = {k: Fault(before=v.before, after=v.after)
                          for k, v in faults.items()}
        await _cancel_at(env, fake_ln, monkeypatch, env.buy, where)
        _assert_money_accounted_for(env, returned)
        assert fake_ln.calls.count("pay_invoice") <= 1
        if name.startswith("pulse"):
            assert env.events() == [("adjustment", "delivery_unconfirmed")]
        if name in ("balance", "final_message"):
            [row] = env.rows()
            assert row["kind"] == "purchase"
            assert set(row["meta"]) == {"drink_name", "payment_hash"}
            assert _listed(env) == []

    run(scenario)


@pytest.mark.parametrize("name", list(GIFT_CASES))
def test_cancel_anywhere_in_gift(run, fake_ln, monkeypatch, name):
    faults, where = GIFT_CASES[name]

    async def scenario(env):
        await _setup(env)
        fake_ln.faults = {k: Fault(before=v.before, after=v.after)
                          for k, v in faults.items()}
        await _cancel_at(env, fake_ln, monkeypatch,
                         lambda: env.gift("Bob"), where)
        _assert_money_accounted_for(env, [])
        assert fake_ln.calls.count("pay_invoice") <= 1
        assert env.relay.entered == 0

    run(scenario)


@pytest.mark.parametrize("name", list(REFUND_CASES))
def test_cancel_anywhere_in_refund(run, fake_ln, monkeypatch, name):
    faults, where = REFUND_CASES[name]

    async def scenario(env):
        await _setup(env)
        env.relay.fault = Fault(before=RuntimeError("relay"))
        fake_ln.faults = {k: Fault(before=v.before, after=v.after)
                          for k, v in faults.items()}
        await _cancel_at(env, fake_ln, monkeypatch, env.buy, where)
        purchase_row, refund = env.rows()
        assert purchase_row["kind"] == "purchase"
        if name == "refunded_message":
            assert refund["meta"]["event"] == "relay_failed_refund"
            assert env.wallet("Ann").balance_sats == START_SATS
            return
        assert refund["meta"]["event"] == "refund_owed"
        assert refund["id"] in [e.id for e in _listed(env)]
        if not name.startswith("create_invoice"):
            assert refund["meta"]["refund_payment_hash"]
            assert (refund["meta"]["refund_payment_hash"]
                    == refund["payment_hash"])
        if name != "owed_message":
            assert "refund_outcome" not in refund["meta"]

    run(scenario)


# ---- gift failure matrix (spec AC 17) --------------------------------------

def test_gift_failure_matrix(run, fake_ln, monkeypatch):
    def boom():
        return RuntimeError("boom")

    pay = {
        "ok": {}, "no_invoice": {"create_invoice": Fault(before=boom())},
        "rejected": {"pay_invoice": Fault(before=PaymentRejected("no"))},
        "lost_before": {"pay_invoice": Fault(before=boom())},
        "lost_after": {"pay_invoice": Fault(after=boom())},
    }
    check = {"answers": {}, "fails": {"is_invoice_paid": Fault(before=boom())}}

    async def scenario(env):
        await env.member("Ann")
        await env.member("Bob")
        real = env.state.db.complete_gift

        def broken(*args, **kwargs):
            raise OSError("disk")

        bad = []
        for combo in itertools.product(pay, check, ("ok", "fails")):
            p, c, recording = combo
            env.wallet("Ann").balance_sats = START_SATS
            fake_ln.faults = {}
            await env.tap("Ann")
            fake_ln.faults = {**pay[p], **check[c]}
            monkeypatch.setattr(env.state.db, "complete_gift",
                                real if recording == "ok" else broken)
            last = max((x["id"] for x in env.rows()), default=0)
            gifts = len(env.gifts())
            r = await env.gift("Bob")
            recorded = len(env.gifts()) - gifts
            listed = [e for e in _listed(env) if e.id > last]
            lower = env.wallet("Ann").balance_sats < START_SATS
            if r.status_code not in (200, 500, 502, 504):
                bad.append((combo, "status", r.status_code))
            if fake_ln.calls.count("pay_invoice") > 1:
                bad.append((combo, "paid twice"))
            if lower and not (recorded == 1 or listed):
                bad.append((combo, "money lost", env.events(last)))
            if "not charged" in r.text and lower:
                bad.append((combo, "said not charged"))
            if (await env.gift("Bob")).status_code != 409:
                bad.append((combo, "repeat not 409"))
        assert bad == []
        assert env.relay.entered == 0

    run(scenario)
