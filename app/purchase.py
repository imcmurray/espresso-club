"""State machine for one purchase or gift.

Pure: no I/O and no app imports. The routes do the work and report what
happened as events; this module decides what state that leaves the money in
and what the ledger should say about it.
"""

from __future__ import annotations

from enum import Enum


class State(Enum):
    CLAIMED = "claimed"
    PAID = "paid"
    UNPAID = "unpaid"
    UNKNOWN = "unknown"
    SERVED = "served"
    REFUNDED = "refunded"
    REFUND_OWED = "refund_owed"


class Event(Enum):
    PAYMENT_CONFIRMED = "payment_confirmed"
    PAYMENT_REJECTED = "payment_rejected"
    PAYMENT_UNRESOLVED = "payment_unresolved"
    DELIVERED = "delivered"
    DELIVERY_FAILED = "delivery_failed"
    REFUND_CONFIRMED = "refund_confirmed"
    REFUND_FAILED = "refund_failed"


_TRANSITIONS: dict[tuple[State, Event], State] = {
    (State.CLAIMED, Event.PAYMENT_CONFIRMED): State.PAID,
    (State.CLAIMED, Event.PAYMENT_REJECTED): State.UNPAID,
    (State.CLAIMED, Event.PAYMENT_UNRESOLVED): State.UNKNOWN,
    (State.PAID, Event.DELIVERED): State.SERVED,
    # The debt exists from the moment delivery fails.
    (State.PAID, Event.DELIVERY_FAILED): State.REFUND_OWED,
    (State.REFUND_OWED, Event.REFUND_CONFIRMED): State.REFUNDED,
    (State.REFUND_OWED, Event.REFUND_FAILED): State.REFUND_OWED,
}

_LEDGER_EVENTS: dict[State, str] = {
    State.CLAIMED: "payment_unknown",
    State.PAID: "delivery_unconfirmed",
    State.UNKNOWN: "payment_unknown",
    State.UNPAID: "payment_not_charged",
    State.REFUND_OWED: "refund_owed",
    State.REFUNDED: "relay_failed_refund",
}


def can_afford(balance_sats: int, cost_sats: int) -> bool:
    return cost_sats >= 1 and balance_sats >= cost_sats


def resolve_checks(checks: tuple[bool | None, ...], *,
                   failed_for_good: bool = False) -> Event:
    """Turn status readings, in time order, into a payment event.

    True is paid, False is unpaid, None is no answer. "Unpaid" may still
    change, so only `failed_for_good` shows that nothing was charged.
    """
    if any(c is True for c in checks):
        return Event.PAYMENT_CONFIRMED
    if failed_for_good:
        return Event.PAYMENT_REJECTED
    return Event.PAYMENT_UNRESOLVED


def step(state: State, event: Event) -> State:
    return _TRANSITIONS.get((state, event), state)


def ledger_event(state: State) -> str | None:
    return _LEDGER_EVENTS.get(state)


def needs_operator(state: State) -> bool:
    return state in (State.PAID, State.UNKNOWN, State.REFUND_OWED)
