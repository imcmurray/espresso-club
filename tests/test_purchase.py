"""Pure state machine (AC 17, 18)."""

from __future__ import annotations

import ast
import itertools
import sys
from pathlib import Path

import pytest

import purchase
from purchase import (Event, State, can_afford, ledger_event, needs_operator,
                      resolve_checks, step)

TABLE = {
    ("CLAIMED", "PAYMENT_CONFIRMED"): "PAID",
    ("CLAIMED", "PAYMENT_REJECTED"): "UNPAID",
    ("CLAIMED", "PAYMENT_UNRESOLVED"): "UNKNOWN",
    ("PAID", "DELIVERED"): "SERVED",
    ("PAID", "DELIVERY_FAILED"): "REFUND_OWED",
    ("REFUND_OWED", "REFUND_CONFIRMED"): "REFUNDED",
    ("REFUND_OWED", "REFUND_FAILED"): "REFUND_OWED",
}


def test_states_and_events_are_exactly_the_specified_ones():
    assert {s.name: s.value for s in State} == {
        n: n.lower() for n in ("CLAIMED", "PAID", "UNPAID", "UNKNOWN",
                               "SERVED", "REFUNDED", "REFUND_OWED")}
    assert {e.name for e in Event} == {
        "PAYMENT_CONFIRMED", "PAYMENT_REJECTED", "PAYMENT_UNRESOLVED",
        "DELIVERED", "DELIVERY_FAILED", "REFUND_CONFIRMED", "REFUND_FAILED"}


@pytest.mark.parametrize("state,event", list(itertools.product(State, Event)))
def test_step_matches_transition_table(state, event):
    expected = TABLE.get((state.name, event.name), state.name)
    assert step(state, event) is State[expected]


def _expected_event(checks, failed_for_good):
    if True in checks:
        return Event.PAYMENT_CONFIRMED
    if failed_for_good:
        return Event.PAYMENT_REJECTED
    return Event.PAYMENT_UNRESOLVED


@pytest.mark.parametrize("checks", [
    c for n in range(4) for c in itertools.product((True, False, None), repeat=n)
])
def test_resolve_checks(checks):
    assert resolve_checks(checks) is _expected_event(checks, False)
    for failed in (True, False):
        assert (resolve_checks(checks, failed_for_good=failed)
                is _expected_event(checks, failed))


@pytest.mark.parametrize("balance,cost,ok", [
    (800, 800, True), (801, 800, True), (799, 800, False),
    (800, 0, False), (800, -1, False), (0, 1, False), (1, 1, True),
])
def test_can_afford(balance, cost, ok):
    assert can_afford(balance, cost) is ok


def test_ledger_event_and_needs_operator():
    assert {s.name: ledger_event(s) for s in State} == {
        "CLAIMED": "payment_unknown", "UNKNOWN": "payment_unknown",
        "UNPAID": "payment_not_charged", "REFUND_OWED": "refund_owed",
        "REFUNDED": "relay_failed_refund", "PAID": "delivery_unconfirmed",
        "SERVED": None,
    }
    assert {s for s in State if needs_operator(s)} == {
        State.PAID, State.UNKNOWN, State.REFUND_OWED}


def test_purchase_module_is_pure():
    tree = ast.parse(Path(purchase.__file__).read_text())
    for node in ast.walk(tree):
        assert not isinstance(node, (ast.AsyncFunctionDef, ast.Await,
                                     ast.AsyncFor, ast.AsyncWith, ast.Div))
        if isinstance(node, ast.Constant):
            assert not isinstance(node.value, (float, complex))
        if isinstance(node, ast.Name):
            assert node.id != "float"
        if isinstance(node, ast.Import):
            modules = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            modules = [node.module]
        else:
            continue
        for module in modules:
            assert module.split(".")[0] in sys.stdlib_module_names | {"__future__"}
