"""Domain events -> realtime messages (after the commit, like every handler).

These three events are every way an order's status can change: placing (OrderPlaced), the admin
moving it forward (OrderStatusChanged) and cancelling by the customer or an admin (OrderCancelled).
A failing handler is logged by the dispatcher and never breaks the request.
"""

from app.core.config import settings
from app.modules.realtime import payloads
from app.modules.realtime.hub import get_hub
from app.shared.events import (
    DomainEvent,
    OrderCancelled,
    OrderPlaced,
    OrderStatusChanged,
    subscribe,
    unsubscribe,
)


async def on_order_placed(event: DomainEvent) -> None:
    assert isinstance(event, OrderPlaced)
    if not settings.REALTIME_ENABLED:
        return
    admin, owner = payloads.created_payloads(event)
    await get_hub().publish(payloads.bus_message(admin, event.user_id, owner))


async def on_order_status_changed(event: DomainEvent) -> None:
    assert isinstance(event, OrderStatusChanged)
    if not settings.REALTIME_ENABLED:
        return
    admin, owner = payloads.status_changed_payloads(event)
    await get_hub().publish(payloads.bus_message(admin, event.user_id, owner))


async def on_order_cancelled(event: DomainEvent) -> None:
    assert isinstance(event, OrderCancelled)
    if not settings.REALTIME_ENABLED:
        return
    admin, owner = payloads.cancelled_payloads(event)
    await get_hub().publish(payloads.bus_message(admin, event.user_id, owner))


HANDLERS = (
    (OrderPlaced, on_order_placed),
    (OrderStatusChanged, on_order_status_changed),
    (OrderCancelled, on_order_cancelled),
)


def register() -> None:
    """Subscribe every handler (idempotent)."""
    for event_type, handler in HANDLERS:
        unsubscribe(handler)
        subscribe(event_type, handler)
