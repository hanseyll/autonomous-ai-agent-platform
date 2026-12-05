"""Handlers of the six built-in tools.

Every handler receives already-validated input (a Pydantic model), re-checks business
invariants that do not depend on the model's honesty, and returns a typed output.
"""

from __future__ import annotations

import hashlib

from app.domain import rules
from app.domain.enums import TicketCategory
from app.domain.errors import Conflict, NotFound, ValidationFailed
from app.domain.models import Order
from app.tools.registry import ToolContext
from app.tools.schemas import (
    CreateSupportTicketInput,
    CreateSupportTicketOutput,
    DelayedOrderView,
    GetCustomerOrdersInput,
    GetCustomerOrdersOutput,
    GetOrderDetailsInput,
    GetOrderDetailsOutput,
    GetTicketStatusInput,
    GetTicketStatusOutput,
    IdentifyDelayedOrdersInput,
    IdentifyDelayedOrdersOutput,
    OrderView,
    SendNotificationInput,
    SendNotificationOutput,
)


def _view(order: Order) -> OrderView:
    return OrderView(
        order_id=order.id,
        status=order.status,
        total_amount=order.total_amount,
        currency=order.currency,
        promised_delivery_date=order.promised_delivery_date,
        delivered_at=order.delivered_at,
        notes=order.notes,
    )


async def _require_customer(ctx: ToolContext, customer_id: str) -> None:
    if await ctx.orders.get_customer(customer_id) is None:
        raise NotFound(f"customer '{customer_id}' does not exist")


async def get_customer_orders(
    args: GetCustomerOrdersInput, ctx: ToolContext
) -> GetCustomerOrdersOutput:
    await _require_customer(ctx, args.customer_id)
    orders = await ctx.orders.list_orders(args.customer_id, args.status)
    return GetCustomerOrdersOutput(
        customer_id=args.customer_id,
        status_filter=args.status,
        count=len(orders),
        orders=[_view(o) for o in orders],
    )


async def get_order_details(args: GetOrderDetailsInput, ctx: ToolContext) -> GetOrderDetailsOutput:
    order = await ctx.orders.get_order(args.order_id)
    if order is None:
        raise NotFound(f"order '{args.order_id}' does not exist")
    return GetOrderDetailsOutput(
        **_view(order).model_dump(), customer_id=order.customer_id, created_at=order.created_at
    )


async def identify_delayed_orders(
    args: IdentifyDelayedOrdersInput, ctx: ToolContext
) -> IdentifyDelayedOrdersOutput:
    """Deterministic: reads orders from the system of record, never from the model."""
    await _require_customer(ctx, args.customer_id)
    orders = await ctx.orders.list_orders(args.customer_id)
    today = ctx.clock.now().date()
    candidates = [o for o in orders if args.status is None or o.status == args.status]
    delayed = rules.identify_delayed_orders(
        candidates, today=today, threshold_days=args.threshold_days
    )
    return IdentifyDelayedOrdersOutput(
        customer_id=args.customer_id,
        threshold_days=args.threshold_days,
        status_filter=args.status,
        as_of=today,
        evaluated_count=len(candidates),
        delayed_count=len(delayed),
        delayed_orders=[
            DelayedOrderView(
                order_id=d.order_id,
                status=d.status,
                promised_delivery_date=d.promised_delivery_date,
                days_delayed=d.days_delayed,
            )
            for d in delayed
        ],
    )


async def create_support_ticket(
    args: CreateSupportTicketInput, ctx: ToolContext
) -> CreateSupportTicketOutput:
    """Idempotent: one open ticket per (customer, order, category); audited either way."""
    await _require_customer(ctx, args.customer_id)
    order = await ctx.orders.get_order(args.order_id)
    if order is None:
        raise NotFound(f"order '{args.order_id}' does not exist")
    if order.customer_id != args.customer_id:
        raise ValidationFailed(
            f"order '{args.order_id}' does not belong to customer '{args.customer_id}'"
        )
    if args.category == TicketCategory.DELAYED_ORDER and not rules.is_delayed(
        order, ctx.clock.now().date(), ctx.delay_threshold_days
    ):
        # The rule, not the model, decides what counts as delayed.
        raise ValidationFailed(
            f"order '{args.order_id}' is not delayed by more than "
            f"{ctx.delay_threshold_days} days; no DELAYED_ORDER ticket allowed"
        )
    dedup_key = rules.ticket_dedup_key(args.customer_id, args.order_id, args.category)
    if not ctx.may_create:
        # Approval was skipped because a ticket was open; if it was closed since, creating a
        # new one is a real side effect again and needs a human.
        open_ticket = await ctx.tickets.find_open(dedup_key)
        if open_ticket is None:
            raise Conflict(
                f"the open ticket for order '{args.order_id}' was closed meanwhile; "
                "creating a new one needs human approval"
            )
        await ctx.audit.append(
            actor=f"agent:{ctx.principal.subject}",
            action="ticket.create.deduplicated",
            resource_type="support_ticket",
            resource_id=open_ticket.id,
            outcome="success",
            execution_id=ctx.execution_id,
            details={"order_id": args.order_id, "category": args.category.value, "created": False},
        )
        return CreateSupportTicketOutput(
            ticket_id=open_ticket.id,
            customer_id=open_ticket.customer_id,
            order_id=open_ticket.order_id,
            status=open_ticket.status,
            created=False,
        )
    ticket, created = await ctx.tickets.create_if_absent(
        customer_id=args.customer_id,
        order_id=args.order_id,
        category=args.category,
        priority=args.priority,
        subject=args.subject,
        description=args.description,
        created_by=f"agent:{ctx.principal.subject}",
        source_execution_id=ctx.execution_id,
        dedup_key=dedup_key,
    )
    await ctx.audit.append(
        actor=f"agent:{ctx.principal.subject}",
        action="ticket.create" if created else "ticket.create.deduplicated",
        resource_type="support_ticket",
        resource_id=ticket.id,
        outcome="success",
        execution_id=ctx.execution_id,
        details={"order_id": args.order_id, "category": args.category.value, "created": created},
    )
    return CreateSupportTicketOutput(
        ticket_id=ticket.id,
        customer_id=ticket.customer_id,
        order_id=ticket.order_id,
        status=ticket.status,
        created=created,
    )


async def get_ticket_status(args: GetTicketStatusInput, ctx: ToolContext) -> GetTicketStatusOutput:
    ticket = await ctx.tickets.get(args.ticket_id)
    if ticket is None:
        raise NotFound(f"ticket '{args.ticket_id}' does not exist")
    return GetTicketStatusOutput(
        ticket_id=ticket.id,
        customer_id=ticket.customer_id,
        order_id=ticket.order_id,
        category=ticket.category,
        priority=ticket.priority,
        status=ticket.status,
        created_at=ticket.created_at,
    )


async def send_notification(
    args: SendNotificationInput, ctx: ToolContext
) -> SendNotificationOutput:
    """Simulated: records an audit event, sends nothing."""
    await _require_customer(ctx, args.customer_id)
    notification_id = "NTF-" + hashlib.sha256(ctx.idempotency_key.encode()).hexdigest()[:10].upper()
    await ctx.audit.append(
        actor=f"agent:{ctx.principal.subject}",
        action="notification.send.simulated",
        resource_type="notification",
        resource_id=notification_id,
        outcome="success",
        execution_id=ctx.execution_id,
        details={
            "customer_id": args.customer_id,
            "channel": args.channel.value,
            "message_chars": len(args.message),
        },
    )
    return SendNotificationOutput(
        notification_id=notification_id,
        customer_id=args.customer_id,
        channel=args.channel,
        status="SIMULATED",
    )
