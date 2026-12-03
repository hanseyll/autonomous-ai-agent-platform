"""Deterministic business rules. The LLM never decides these; tools call them.

Definition used throughout the project (documented in README):
  An order is *delayed by more than N days* when it is still open (not DELIVERED and
  not CANCELLED) and the number of whole calendar days between its promised delivery
  date and *today* (UTC) is strictly greater than N.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import date
from typing import Any

from app.domain.enums import OrderStatus, TicketCategory
from app.domain.models import DelayedOrder, Order

OPEN_ORDER_STATUSES = frozenset({OrderStatus.PENDING, OrderStatus.SHIPPED})


def days_delayed(order: Order, today: date) -> int:
    """Whole days past the promised delivery date (0 when not yet due)."""
    return max(0, (today - order.promised_delivery_date).days)


def is_delayed(order: Order, today: date, threshold_days: int) -> bool:
    if threshold_days < 0:
        raise ValueError("threshold_days must be >= 0")
    return order.status in OPEN_ORDER_STATUSES and days_delayed(order, today) > threshold_days


def identify_delayed_orders(
    orders: Iterable[Order],
    *,
    today: date,
    threshold_days: int,
    status: OrderStatus | None = None,
) -> list[DelayedOrder]:
    """Return delayed orders, most delayed first, ties broken by order id (stable output)."""
    delayed = [
        DelayedOrder(
            order_id=o.id,
            customer_id=o.customer_id,
            status=o.status,
            promised_delivery_date=o.promised_delivery_date,
            days_delayed=days_delayed(o, today),
        )
        for o in orders
        if (status is None or o.status == status) and is_delayed(o, today, threshold_days)
    ]
    return sorted(delayed, key=lambda d: (-d.days_delayed, d.order_id))


def ticket_dedup_key(customer_id: str, order_id: str | None, category: TicketCategory) -> str:
    """Business key: at most one *open* ticket per (customer, order, category)."""
    raw = f"{customer_id}|{order_id or '-'}|{category.value}"
    return hashlib.sha256(raw.encode()).hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def action_fingerprint(tool: str, arguments: dict[str, Any]) -> str:
    """Stable identity of 'this tool with these arguments' (loop detection, approval binding)."""
    return hashlib.sha256(f"{tool}:{canonical_json(arguments)}".encode()).hexdigest()


def tool_idempotency_key(execution_id: str, tool: str, arguments: dict[str, Any]) -> str:
    return hashlib.sha256(
        f"{execution_id}:{action_fingerprint(tool, arguments)}".encode()
    ).hexdigest()
