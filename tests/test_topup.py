"""Top-ups (AC 19-23), drink price validation (AC 25) and /admin (AC 26)."""

from __future__ import annotations

import asyncio
import re

import pytest

from lnbits_client import PaymentStatus

from .conftest import Fault
from .flow_helpers import START_SATS, run_app

WELCOME = "Welcome to the Espresso Club"


@pytest.fixture
def run(monkeypatch, tmp_path, fake_ln):
    return lambda scenario, **kw: run_app(
        monkeypatch, tmp_path, fake_ln, scenario, **kw)


async def _paid_topup(env, name="Ann", amount=5):
    """Create a top-up invoice through the route and settle it."""
    before = set(env.ln.invoices)
    r = await env.client.post(f"/topup/{env.users[name].id}/{amount}")
    assert r.status_code == 200, r.text
    [payment_hash] = set(env.ln.invoices) - before
    env.ln.mark_paid(payment_hash)
    return payment_hash


def _check(env, payment_hash, name="Ann", query=""):
    return env.client.get(
        f"/topup/{env.users[name].id}/check/{payment_hash}{query}")


def _topups(env):
    return [r for r in env.rows() if r["kind"] == "topup"]


@pytest.mark.parametrize("overlapping", [False, True])
def test_five_polls_record_once(run, fake_ln, overlapping):
    async def scenario(env):
        await env.member("Ann", sats=0)
        h = await _paid_topup(env)
        if overlapping:
            gate = asyncio.Event()
            fake_ln.faults["get_payment"] = Fault(gate=gate)
            tasks = [asyncio.create_task(_check(env, h)) for _ in range(5)]
            await env.wait_until(
                lambda: fake_ln.calls.count("get_payment") == 5)
            gate.set()
            responses = await asyncio.wait_for(asyncio.gather(*tasks), 10)
        else:
            responses = [await _check(env, h) for _ in range(5)]
        assert [r.status_code for r in responses] == [200] * 5
        [row] = _topups(env)
        assert row["payment_hash"] == h

    run(scenario)


def test_amount_comes_from_lnbits_not_the_url(run):
    async def scenario(env):
        await env.member("Ann", sats=0)
        h = await _paid_topup(env, amount=5)
        r = await _check(env, h, query="?amount_usd=999")
        assert r.status_code == 200
        [row] = _topups(env)
        assert row["amount_sats"] == 10_000
        assert row["amount_usd"] == pytest.approx(5.0)
        assert row["balance_after_sats"] == 10_000

    run(scenario)


def test_poll_url_has_no_amount(run, fake_ln):
    async def scenario(env):
        await env.member("Ann", sats=0)
        r = await env.client.post(f"/topup/{env.users['Ann'].id}/5")
        assert "/check/" in r.text
        assert "amount_usd=" not in r.text

    run(scenario)


def test_unpaid_is_empty_and_not_recorded(run):
    async def scenario(env):
        await env.member("Ann", sats=0)
        r = await _check(env, "never-paid")
        assert r.status_code == 200 and r.text == ""
        assert r.headers["HX-Reswap"] == "none"
        assert env.rows() == []

    run(scenario)


@pytest.mark.parametrize("amount,status", [(None, 502), (0, 404), (-800, 404)])
def test_unusable_amount_is_not_recorded(run, fake_ln, monkeypatch,
                                         amount, status):
    async def fake_get(*, invoice_key, payment_hash):
        return PaymentStatus(True, amount, payment_hash)

    async def scenario(env):
        await env.member("Ann", sats=0)
        monkeypatch.setattr(fake_ln, "get_payment", fake_get)
        assert (await _check(env, "h")).status_code == status
        assert env.rows() == []

    run(scenario)


def test_records_under_lnbits_hash(run, fake_ln, monkeypatch):
    async def fake_get(*, invoice_key, payment_hash):
        return PaymentStatus(True, 2000, "canonical")

    async def scenario(env):
        await env.member("Ann", sats=2000)
        monkeypatch.setattr(fake_ln, "get_payment", fake_get)
        assert (await _check(env, "CANONICAL")).status_code == 200
        assert (await _check(env, "canonical")).status_code == 200
        assert [r["payment_hash"] for r in _topups(env)] == ["canonical"]

    run(scenario)


def test_another_members_topup_is_404(run, fake_ln, monkeypatch):
    async def fake_get(*, invoice_key, payment_hash):
        return PaymentStatus(True, 2000, payment_hash)

    async def scenario(env):
        await env.member("Ann", sats=0)
        await env.member("Bob", sats=0)
        monkeypatch.setattr(fake_ln, "get_payment", fake_get)
        assert (await _check(env, "h", "Ann")).status_code == 200
        assert (await _check(env, "h", "Bob")).status_code == 404
        assert [r["user_id"] for r in _topups(env)] == [env.users["Ann"].id]

    run(scenario)


def test_balance_read_failure_still_records(run, fake_ln):
    async def scenario(env):
        await env.member("Ann", sats=0)
        h = await _paid_topup(env)
        fake_ln.faults["wallet_balance_sats"] = Fault(before=TimeoutError())
        r = await _check(env, h)
        assert r.status_code == 200
        assert "balance is unavailable right now" in r.text
        [row] = _topups(env)
        assert row["balance_after_sats"] is None

    run(scenario)


def test_welcome_only_for_first_topup(run):
    async def scenario(env):
        await env.member("Ann", sats=0)
        first = await _paid_topup(env)
        assert WELCOME in (await _check(env, first)).text
        assert WELCOME in (await _check(env, first)).text
        second = await _paid_topup(env)
        assert WELCOME not in (await _check(env, second)).text
        assert WELCOME not in (await _check(env, second)).text
        assert WELCOME in (await _check(env, first)).text

    run(scenario)


def test_purchase_gift_and_refund_hashes_are_not_topups(run, fake_ln):
    async def scenario(env):
        await env.member("Ann")
        await env.member("Bob")
        await env.tap("Ann")
        assert (await env.buy()).status_code == 200
        await env.tap("Ann")
        assert (await env.gift("Bob")).status_code == 200
        await env.tap("Ann")
        env.relay.fault = Fault(before=RuntimeError("relay"))
        assert (await env.buy()).status_code == 503

        hashes = list(fake_ln.payments)
        assert len(hashes) == 4   # purchase, gift, purchase, refund
        for h in hashes:
            for name in ("Ann", "Bob"):
                r = await _check(env, h, name)
                assert r.status_code == 404 or (
                    r.status_code == 200 and r.text == ""), (h, name, r.text)
        assert _topups(env) == []

    run(scenario)


# ---- amount limits ---------------------------------------------------------

@pytest.mark.parametrize("amount", [
    "nan", "inf", "-inf", "0", "-5", "0.99", "200.01"])
def test_amount_out_of_range(run, fake_ln, amount):
    async def scenario(env):
        await env.member("Ann", sats=0)
        r = await env.client.post(f"/topup/{env.users['Ann'].id}/{amount}")
        assert r.status_code == 400, r.text
        assert "create_invoice" not in fake_ln.calls

    run(scenario)


@pytest.mark.parametrize("amount,status", [
    ("1", 200), ("200", 200), ("abc", 422)])
def test_amount_bounds_and_text(run, amount, status):
    async def scenario(env):
        await env.member("Ann", sats=0)
        r = await env.client.post(f"/topup/{env.users['Ann'].id}/{amount}")
        assert r.status_code == status

    run(scenario)


def test_configured_limits_apply(run):
    async def scenario(env):
        await env.member("Ann", sats=0)
        base = f"/topup/{env.users['Ann'].id}"
        for amount, status in (("4.99", 400), ("5", 200), ("10", 200),
                               ("10.01", 400), ("1", 400)):
            r = await env.client.post(f"{base}/{amount}")
            assert r.status_code == status, amount
        page = await env.client.get(base)
        shown = [float(a) for a in re.findall(
            rf'hx-post="{base}/([^"]+)"', page.text)]
        assert all(5 <= a <= 10 for a in shown), shown

    run(scenario, env={"TOPUP_MIN_USD": "5", "TOPUP_MAX_USD": "10"})


# ---- drink prices (AC 25) --------------------------------------------------

BAD_PRICES = ["nan", "inf", "-1", "0", "0.000001"]


def _drinks(env):
    return env.state.db.list_drinks(active_only=False)


@pytest.mark.parametrize("price", BAD_PRICES + ["-inf", "1e308"])
def test_bad_price_is_not_saved(run, price):
    async def scenario(env):
        before = _drinks(env)
        form = {"name": "Odd", "price_usd": price, "sort_order": "1"}
        for url in ("/admin/drinks", "/admin/drinks/espresso"):
            r = await env.client.post(url, data=form)
            assert r.status_code == 400, (url, r.text)
            assert isinstance(r.json()["detail"], str) and r.json()["detail"]
        assert _drinks(env) == before

    run(scenario)


# NaN is left out: SQLite stores it as NULL, which the column refuses.
@pytest.mark.parametrize("price", [float("inf"), -1.0, 0.0, 0.000001])
def test_stored_bad_price_cannot_be_bought_or_gifted(run, fake_ln, price):
    async def scenario(env):
        await env.member("Ann")
        await env.member("Bob")
        await env.tap("Ann")
        with env.state.db.connect() as conn:
            conn.execute("UPDATE drinks SET price_usd = ? WHERE id='espresso'",
                         (price,))
        session = env.state.session_or_none()
        screen = env.screen()
        for r in (await env.buy(), await env.gift("Bob")):
            assert r.status_code == 400, r.text
        assert env.state.session_or_none() is session
        assert env.screen() == screen
        assert fake_ln.calls == [] and env.rows() == []
        assert env.wallet("Ann").balance_sats == START_SATS

    run(scenario)


# ---- /admin (AC 26) --------------------------------------------------------

def test_admin_has_no_headings_without_problems(run):
    async def scenario(env):
        r = await env.client.get("/admin")
        assert r.status_code == 200
        assert "Refunds owed" not in r.text
        assert "Payments to check" not in r.text

    run(scenario)


def test_admin_lists_owed_refunds_and_unconfirmed_payments(run, fake_ln):
    async def scenario(env):
        await env.member("Ann")
        await env.member("Zed")
        await env.tap("Ann")
        env.relay.fault = Fault(before=RuntimeError("relay"))
        fake_ln.faults["refund:pay_invoice"] = Fault(before=TimeoutError())
        assert (await env.buy()).status_code == 503

        r = await env.client.get("/admin")
        assert "Refunds owed" in r.text and "Payments to check" not in r.text
        refund = env.rows()[1]
        owed = r.text.split("Refunds owed")[1].split("<h2>")[0]
        for text in ("Ann", "Espresso", "0.40", refund["payment_hash"]):
            assert text in owed

        env.relay.fault = None
        fake_ln.faults = {
            "pay_invoice": Fault(before=TimeoutError()),
            "is_invoice_paid": Fault(before=TimeoutError())}
        await env.tap("Zed")
        assert (await env.buy("latte")).status_code == 504
        unknown = env.rows()[-1]

        page = (await env.client.get("/admin")).text
        check = page.split("Payments to check")[1].split("<h2>")[0]
        for text in ("Zed", "Latte", "1.10", unknown["payment_hash"]):
            assert text in check
        assert unknown["payment_hash"] not in page.split(
            "Refunds owed")[1].split("<h2>")[0]

        # The documented settle step takes a row off the list.
        with env.state.db.connect() as conn:
            conn.execute(
                "UPDATE ledger SET meta = json_set(meta, '$.event', "
                "'payment_checked') WHERE id = ?", (unknown["id"],))
        assert "Payments to check" not in (await env.client.get("/admin")).text

    run(scenario)
