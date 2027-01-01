"""Top-ups (AC 19-23), drink price validation (AC 25) and /admin (AC 26)."""

from __future__ import annotations

import asyncio
import re

import pytest

import payments
from lnbits_client import PaymentRejected, PaymentStatus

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


# ---- chosen amount on the page (?amount=) ----------------------------------

def _buttons(page, user_id):
    """(posted amount, label) for each top-up button, in page order."""
    return [(float(a), label.strip()) for a, label in re.findall(
        rf'<button\s+hx-post="/topup/{user_id}/([^"]+)"[^>]*>(.*?)</button>',
        page, re.S)]


def _page_buttons(run, query, **kw):
    found = []

    async def scenario(env):
        await env.member("Ann", sats=0)
        uid = env.users["Ann"].id
        r = await env.client.get(f"/topup/{uid}{query}")
        assert r.status_code == 200, r.text
        found.extend(_buttons(r.text, uid))

    run(scenario, **kw)
    return found


def test_chosen_amount_comes_first(run):
    buttons = _page_buttons(run, "?amount=25")
    assert [a for a, _ in buttons] == [25, 5, 10, 20, 50]
    assert [t for _, t in buttons] == ["$25", "$5", "$10", "$20", "$50"]


@pytest.mark.parametrize("query", ["?amount=20", "?amount=20.00"])
def test_chosen_preset_moves_to_front(run, query):
    buttons = _page_buttons(run, query)
    assert [a for a, _ in buttons] == [20, 5, 10, 50]


@pytest.mark.parametrize("query,amount,label", [
    ("?amount=12.50", 12.5, "$12.50"),
    ("?amount=12.349", 12.35, "$12.35"),
    ("?amount=199.99", 199.99, "$199.99"),
    ("?amount=1", 1.0, "$1"),
    ("?amount=200", 200.0, "$200"),
])
def test_chosen_amount_label_matches_post(run, query, amount, label):
    buttons = _page_buttons(run, query)
    assert buttons[0] == (amount, label)
    assert [a for a, _ in buttons[1:]] == [5, 10, 20, 50]


@pytest.mark.parametrize("query", ["", "?amount="] + [
    f"?amount={a}" for a in (
        "abc", "%2425", "nan", "inf", "-inf", "0", "-5", "0.99", "200.01",
        # Outside the limit before rounding, inside it after.
        "0.999", "200.001")])
def test_unusable_chosen_amount_shows_presets(run, query):
    buttons = _page_buttons(run, query)
    assert buttons == [(5, "$5"), (10, "$10"), (20, "$20"), (50, "$50")]


@pytest.mark.parametrize("amount,expected", [
    ("7", [7, 5, 10]), ("20", [5, 10])])
def test_chosen_amount_respects_configured_limits(run, amount, expected):
    buttons = _page_buttons(
        run, f"?amount={amount}",
        env={"TOPUP_MIN_USD": "5", "TOPUP_MAX_USD": "10"})
    assert [a for a, _ in buttons] == expected


def test_page_with_amount_creates_no_invoice(run, fake_ln):
    async def scenario(env):
        await env.member("Ann", sats=0)
        fake_ln.calls.clear()
        before = set(fake_ln.invoices)
        r = await env.client.get(f"/topup/{env.users['Ann'].id}?amount=25")
        assert r.status_code == 200
        assert "create_invoice" not in fake_ln.calls
        assert set(fake_ln.invoices) == before
        assert env.rows() == []

    run(scenario)


@pytest.mark.parametrize("query", ["", "?amount=25", "?amount=abc"])
def test_page_for_unknown_user_is_404(run, query):
    async def scenario(env):
        r = await env.client.get(f"/topup/9999{query}")
        assert r.status_code == 404

    run(scenario)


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
        assert "Paid, not confirmed served" not in r.text

    run(scenario)


# ---- unconfirmed deliveries and re-checks (spec AC 2, 13-16) ---------------

PAID_HEADING = "Paid, not confirmed served"
SAYS_PAID = "LNbits now says: paid"
SAYS_UNPAID = "LNbits now says: unpaid so far"
SAYS_NOTHING = "LNbits gave no answer"
ANSWERS = (SAYS_PAID, SAYS_UNPAID, SAYS_NOTHING)


def _cards(page):
    """The payment-issue cards, as (heading, text) in page order."""
    found = []
    for section in page.split("<h2>")[1:]:
        heading = section.split("</h2>")[0]
        for card in section.split('payment-issue">')[1:]:
            found.append((heading, card.split("\n    </div>")[0]))
    return found


def _card(page, row_id):
    [(heading, text)] = [c for c in _cards(page)
                         if re.search(rf"row #{row_id}\b", c[1])]
    return heading, text


def _answers(card):
    return [a for a in ANSWERS if a in card]


def _snapshot(env):
    with env.state.db.connect() as conn:
        dump = list(conn.iterdump())
    return dump, {k: w.balance_sats for k, w in env.ln.wallets.items()}


async def _load_admin(env):
    """GET /admin, checking that it writes nothing and moves no money."""
    before = _snapshot(env)
    env.ln.calls.clear()
    r = await env.client.get("/admin")
    assert r.status_code == 200, r.text
    assert _snapshot(env) == before
    assert not any(c.endswith(("pay_invoice", "create_invoice"))
                   for c in env.ln.calls)
    return r.text


def _spy_checks(monkeypatch, ln, broken=()):
    seen = []
    real = ln.is_invoice_paid

    async def is_invoice_paid(*, invoice_key, payment_hash):
        seen.append((invoice_key, payment_hash))
        if payment_hash in broken:
            raise RuntimeError("down")
        return await real(invoice_key=invoice_key, payment_hash=payment_hash)

    monkeypatch.setattr(ln, "is_invoice_paid", is_invoice_paid)
    return seen


async def _unclear(env, action="buy", name="Ann"):
    env.ln.faults = {"pay_invoice": Fault(before=TimeoutError())}
    await env.tap(name)
    r = await (env.buy() if action == "buy" else env.gift("Bob"))
    assert r.status_code == 504, r.text
    env.ln.faults = {}
    return env.rows()[-1]


def test_cancelled_pulse_shows_on_admin(run, fake_ln):
    async def scenario(env):
        await env.member("Ann")
        for when in ("gate", "gate_after"):
            env.relay.fault = Fault(**{when: asyncio.Event()})
            await env.tap("Ann")
            entered = env.relay.entered
            task = asyncio.create_task(env.buy())
            await env.wait_until(lambda: env.relay.entered == entered + 1)
            task.cancel()
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), 10)
            assert task.cancelled()

        rows = env.rows()
        assert len(rows) == 2
        page = await _load_admin(env)
        for row in rows:
            heading, card = _card(page, row["id"])
            assert heading == PAID_HEADING
            for text in ("Ann", "Espresso", "0.40", "800 sats", "just now",
                         row["payment_hash"]):
                assert text in card
            assert _answers(card) == []
        # Known to be paid, so LNbits is not asked about them.
        assert "is_invoice_paid" not in fake_ln.calls
        assert "Payments to check" not in page

    run(scenario)


@pytest.mark.parametrize("action", ["buy", "gift"])
def test_late_payment_shows_on_admin(run, fake_ln, monkeypatch, action):
    async def scenario(env):
        await env.member("Ann")
        await env.member("Bob")
        row = await _unclear(env, action)
        seen = _spy_checks(monkeypatch, fake_ln)
        key = ("adm-treasury" if action == "buy"
               else env.wallet("Bob").invoice_key)

        heading, card = _card(await _load_admin(env), row["id"])
        assert heading == "Payments to check"
        assert _answers(card) == [SAYS_UNPAID]
        assert seen == [(key, row["payment_hash"])]

        fake_ln.mark_paid(row["payment_hash"])
        heading, card = _card(await _load_admin(env), row["id"])
        assert heading == "Payments to check"
        assert _answers(card) == [SAYS_PAID]
        assert env.gifts() == []

    run(scenario)


def test_unclear_refund_is_rechecked_and_unpaid_is_not(run, fake_ln,
                                                       monkeypatch):
    async def scenario(env):
        await env.member("Ann")
        env.relay.fault = Fault(before=RuntimeError("relay"))
        for fault in (Fault(before=TimeoutError()),
                      Fault(before=PaymentRejected("no"))):
            fake_ln.faults = {"refund:pay_invoice": fault}
            await env.tap("Ann")
            assert (await env.buy()).status_code == 503
        fake_ln.faults = {}
        unclear, unpaid = [r for r in env.rows()
                           if r["meta"].get("event") == "refund_owed"]
        assert unclear["meta"]["refund_outcome"] == "unknown"
        assert unpaid["meta"]["refund_outcome"] == "unpaid"
        seen = _spy_checks(monkeypatch, fake_ln)

        page = await _load_admin(env)
        assert _answers(_card(page, unclear["id"])[1]) == [SAYS_UNPAID]
        assert _answers(_card(page, unpaid["id"])[1]) == []
        assert seen == [(env.wallet("Ann").invoice_key,
                         unclear["meta"]["refund_payment_hash"])]

        fake_ln.mark_paid(unclear["meta"]["refund_payment_hash"])
        page = await _load_admin(env)
        assert _answers(_card(page, unclear["id"])[1]) == [SAYS_PAID]

    run(scenario)


@pytest.mark.parametrize("how", ["error", "hang"])
def test_one_failed_recheck_only_affects_its_row(run, fake_ln, monkeypatch,
                                                 how):
    async def scenario(env):
        await env.member("Ann")
        bad = await _unclear(env)
        good = await _unclear(env)
        real = fake_ln.is_invoice_paid

        async def is_invoice_paid(*, invoice_key, payment_hash):
            if payment_hash == bad["payment_hash"]:
                if how == "hang":
                    await asyncio.sleep(60)
                raise RuntimeError("down")
            return await real(invoice_key=invoice_key,
                              payment_hash=payment_hash)

        monkeypatch.setattr(fake_ln, "is_invoice_paid", is_invoice_paid)
        if how == "hang":
            monkeypatch.setattr(payments, "CHECK_TIMEOUT_SECONDS", 0.5)
        page = await _load_admin(env)
        assert _answers(_card(page, bad["id"])[1]) == [SAYS_NOTHING]
        assert _answers(_card(page, good["id"])[1]) == [SAYS_UNPAID]

    run(scenario)


def test_rechecks_run_concurrently(run, fake_ln):
    async def scenario(env):
        await env.member("Ann")
        await _unclear(env)
        await _unclear(env)
        gate = asyncio.Event()
        fake_ln.faults = {"is_invoice_paid": Fault(gate=gate)}
        fake_ln.calls.clear()
        task = asyncio.create_task(env.client.get("/admin"))
        await env.wait_until(
            lambda: fake_ln.calls.count("is_invoice_paid") == 2)
        gate.set()
        page = (await asyncio.wait_for(task, 10)).text
        assert page.count(SAYS_UNPAID) == 2

    run(scenario)


def test_rows_that_cannot_be_looked_up_do_not_break_admin(run, fake_ln,
                                                          monkeypatch):
    async def scenario(env):
        ann = await env.member("Ann")
        keyless = env.state.db.create_user(
            name="Nokey", lnbits_wallet_id="x", lnbits_admin_key="x",
            lnbits_invoice_key="", nfc_uid="CARD-Nokey")

        def record(**meta):
            return env.state.db.record(
                user_id=ann.id, kind="adjustment", drink_id="espresso",
                amount_sats=800, amount_usd=0.4,
                meta={"event": "payment_unknown", "drink_name": "Espresso",
                      **meta})

        no_hash = record()
        unusable = [record(payment_hash=f"h{i}", recipient_user_id=value)
                    for i, value in enumerate(
                        (9999, "abc", None, True, 10 ** 30, keyless.id))]
        seen = _spy_checks(monkeypatch, fake_ln)

        page = await _load_admin(env)
        assert _answers(_card(page, no_hash)[1]) == []
        for row_id in unusable:
            assert _answers(_card(page, row_id)[1]) == [SAYS_NOTHING]
        assert seen == []

        # Same for a purchase when the operator wallet key is empty.
        purchase_row = record(payment_hash="h-purchase")
        monkeypatch.setattr(fake_ln, "admin_key", "")
        page = await _load_admin(env)
        assert _answers(_card(page, purchase_row)[1]) == [SAYS_NOTHING]
        assert seen == []

    run(scenario)


def test_documented_sql_clears_unconfirmed_deliveries(run):
    async def scenario(env):
        await env.member("Ann")
        for _ in range(2):
            env.relay.fault = Fault(gate=asyncio.Event())
            await env.tap("Ann")
            entered = env.relay.entered
            task = asyncio.create_task(env.buy())
            await env.wait_until(lambda: env.relay.entered == entered + 1)
            task.cancel()
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True), 10)
        served, repaid = [r["id"] for r in env.rows()]
        with env.state.db.connect() as conn:
            conn.execute(
                "UPDATE ledger SET kind = 'purchase', meta = "
                "json_remove(meta, '$.event') WHERE id = ?", (served,))
            conn.execute(
                "UPDATE ledger SET meta = json_set(meta, '$.event', "
                "'refund_settled') WHERE id = ?", (repaid,))
        assert env.state.db.unresolved_payments() == []
        assert PAID_HEADING not in (await env.client.get("/admin")).text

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
