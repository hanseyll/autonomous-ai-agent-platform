from datetime import UTC, date, datetime

import pytest

from app.domain import rules
from app.domain.enums import OrderStatus, TicketCategory
from app.domain.models import Order

TODAY = date(2026, 12, 1)


def order(oid: str, status: OrderStatus, promised: date) -> Order:
    return Order(
        id=oid,
        customer_id="1234",
        status=status,
        total_amount=10.0,
        currency="USD",
        created_at=datetime(2026, 10, 1, tzinfo=UTC),
        promised_delivery_date=promised,
    )


@pytest.mark.parametrize(
    ("promised", "status", "expected"),
    [
        (date(2026, 11, 25), OrderStatus.PENDING, True),  # 6 days
        (date(2026, 11, 26), OrderStatus.PENDING, False),  # exactly 5: not "more than"
        (date(2026, 11, 30), OrderStatus.PENDING, False),
        (date(2026, 12, 9), OrderStatus.PENDING, False),  # not due
        (date(2026, 11, 1), OrderStatus.SHIPPED, True),  # open and late
        (date(2026, 11, 1), OrderStatus.DELIVERED, False),
        (date(2026, 11, 1), OrderStatus.CANCELLED, False),
    ],
)
def test_is_delayed(promised: date, status: OrderStatus, expected: bool) -> None:
    assert rules.is_delayed(order("ORD-0001", status, promised), TODAY, 5) is expected


def test_identify_sorts_by_delay_then_id_and_filters_status() -> None:
    orders = [
        order("ORD-0003", OrderStatus.PENDING, date(2026, 11, 20)),
        order("ORD-0001", OrderStatus.PENDING, date(2026, 11, 10)),
        order("ORD-0002", OrderStatus.PENDING, date(2026, 11, 20)),
        order("ORD-0004", OrderStatus.SHIPPED, date(2026, 11, 1)),
    ]
    out = rules.identify_delayed_orders(
        orders, today=TODAY, threshold_days=5, status=OrderStatus.PENDING
    )
    assert [d.order_id for d in out] == ["ORD-0001", "ORD-0002", "ORD-0003"]
    assert [d.days_delayed for d in out] == [21, 11, 11]


def test_negative_threshold_rejected() -> None:
    with pytest.raises(ValueError, match="threshold"):
        rules.is_delayed(order("ORD-0001", OrderStatus.PENDING, TODAY), TODAY, -1)


def test_dedup_key_is_stable_and_category_specific() -> None:
    a = rules.ticket_dedup_key("1234", "ORD-1001", TicketCategory.DELAYED_ORDER)
    assert a == rules.ticket_dedup_key("1234", "ORD-1001", TicketCategory.DELAYED_ORDER)
    assert a != rules.ticket_dedup_key("1234", "ORD-1001", TicketCategory.GENERAL)
    assert a != rules.ticket_dedup_key("1234", "ORD-1002", TicketCategory.DELAYED_ORDER)


def test_fingerprint_ignores_key_order_but_not_values() -> None:
    f1 = rules.action_fingerprint("t", {"a": 1, "b": 2})
    assert f1 == rules.action_fingerprint("t", {"b": 2, "a": 1})
    assert f1 != rules.action_fingerprint("t", {"a": 1, "b": 3})
    assert rules.tool_idempotency_key("e1", "t", {"a": 1}) != rules.tool_idempotency_key(
        "e2", "t", {"a": 1}
    )
