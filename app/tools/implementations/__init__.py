"""Built-in tool catalogue."""

from __future__ import annotations

from app.core.security import Permission
from app.domain.enums import RiskLevel
from app.tools.implementations import handlers as h
from app.tools.registry import ToolRegistry, ToolSpec
from app.tools.schemas import (
    CreateSupportTicketInput,
    CreateSupportTicketOutput,
    GetCustomerOrdersInput,
    GetCustomerOrdersOutput,
    GetOrderDetailsInput,
    GetOrderDetailsOutput,
    GetTicketStatusInput,
    GetTicketStatusOutput,
    IdentifyDelayedOrdersInput,
    IdentifyDelayedOrdersOutput,
    SendNotificationInput,
    SendNotificationOutput,
)


def build_registry(
    *, ticket_risk: RiskLevel = RiskLevel.MEDIUM, disabled: set[str] | None = None
) -> ToolRegistry:
    reg = ToolRegistry(disabled=disabled)
    reg.register(
        ToolSpec(
            name="get_customer_orders",
            description="List a customer's orders, optionally filtered by status. Read-only.",
            input_model=GetCustomerOrdersInput,
            output_model=GetCustomerOrdersOutput,
            handler=h.get_customer_orders,
            permissions=frozenset({Permission.ORDERS_READ.value}),
            risk_level=RiskLevel.LOW,
        )
    )
    reg.register(
        ToolSpec(
            name="get_order_details",
            description="Get one order by id. Read-only.",
            input_model=GetOrderDetailsInput,
            output_model=GetOrderDetailsOutput,
            handler=h.get_order_details,
            permissions=frozenset({Permission.ORDERS_READ.value}),
            risk_level=RiskLevel.LOW,
        )
    )
    reg.register(
        ToolSpec(
            name="identify_delayed_orders",
            description=(
                "Deterministically find a customer's open orders whose promised delivery date "
                "is more than threshold_days in the past. Use this instead of judging delays "
                "yourself. Read-only."
            ),
            input_model=IdentifyDelayedOrdersInput,
            output_model=IdentifyDelayedOrdersOutput,
            handler=h.identify_delayed_orders,
            permissions=frozenset({Permission.ORDERS_READ.value}),
            risk_level=RiskLevel.LOW,
        )
    )
    reg.register(
        ToolSpec(
            name="create_support_ticket",
            description=(
                "Open a support ticket for one order. Idempotent: if an open ticket already "
                "exists for the same order and category, that ticket is returned instead. "
                "Needs human approval."
            ),
            input_model=CreateSupportTicketInput,
            output_model=CreateSupportTicketOutput,
            handler=h.create_support_ticket,
            permissions=frozenset({Permission.TICKETS_WRITE.value}),
            risk_level=ticket_risk,
            timeout_s=10.0,
            idempotent=True,
            side_effects=True,
        )
    )
    reg.register(
        ToolSpec(
            name="get_ticket_status",
            description="Get a support ticket's status by id. Read-only.",
            input_model=GetTicketStatusInput,
            output_model=GetTicketStatusOutput,
            handler=h.get_ticket_status,
            permissions=frozenset({Permission.TICKETS_READ.value}),
            risk_level=RiskLevel.LOW,
        )
    )
    reg.register(
        ToolSpec(
            name="send_notification",
            description=(
                "Send a message to a customer (simulated in this platform). High risk: needs "
                "human approval and the notifications:send permission. Not retried."
            ),
            input_model=SendNotificationInput,
            output_model=SendNotificationOutput,
            handler=h.send_notification,
            permissions=frozenset({Permission.NOTIFICATIONS_SEND.value}),
            risk_level=RiskLevel.HIGH,
            timeout_s=10.0,
            idempotent=False,
            side_effects=True,
        )
    )
    return reg
