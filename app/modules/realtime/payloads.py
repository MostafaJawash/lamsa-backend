"""What goes over the wire. Every payload is built from an explicit whitelist of fields.

A realtime event is a SIGNAL plus the minimum state to update a screen. There are no amounts or
currencies (SYP, USD) in any payload, no phone numbers, addresses, notes or cancel reasons:
clients read those from the REST endpoints, which authorise every request. The owner variant of
an event is always a subset of the admin variant, so an admin who owns an order can be served
the admin one.

Envelope: {"type", "id", "ts", "data"}.
"""

import json
import uuid
from datetime import UTC, datetime
from typing import Any

from app.core import clock
from app.modules.orders import workflow
from app.modules.orders.enums import OrderStatus
from app.shared.events import OrderCancelled, OrderPlaced, OrderStatusChanged

ORDER_CREATED = "order.created"
ORDER_STATUS_CHANGED = "order.status_changed"
CONNECTION_READY = "connection.ready"
PING = "ping"
REAUTH = "reauth"
RESYNC = "resync"

ADMIN_CREATED_FIELDS = frozenset({
    "order_id", "status", "status_label", "created_at", "customer_name", "items_count", "delivery_method_name",
    "is_pickup",
})
OWNER_CREATED_FIELDS = frozenset({"order_id", "status", "status_label", "created_at"})
ADMIN_STATUS_FIELDS = frozenset({
    "order_id", "from_status", "to_status", "status_label", "changed_at", "changed_by_user_id", "is_pickup",
    "cancelled_by",
})
OWNER_STATUS_FIELDS = frozenset({"order_id", "from_status", "to_status", "status_label", "changed_at", "cancelled_by"})


def iso(moment: datetime | None) -> str:
    """UTC ISO-8601 with a trailing Z (database datetimes are naive UTC)."""
    moment = moment if moment is not None else clock.utcnow()
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return moment.isoformat(timespec="seconds") + "Z"


def envelope(event_type: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": event_type, "id": uuid.uuid4().hex,
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"), "data": data,
    }


def control(event_type: str, **data: Any) -> str:
    return json.dumps(envelope(event_type, data), ensure_ascii=False, separators=(",", ":"))


def _pick(values: dict[str, Any], allowed: frozenset[str]) -> dict[str, Any]:
    return {key: values[key] for key in values if key in allowed}


def _status_label(status: str, is_pickup: bool) -> str:
    return workflow.label(OrderStatus(status), is_pickup)


def created_payloads(event: OrderPlaced) -> tuple[dict[str, Any], dict[str, Any]]:
    """(admin envelope, owner envelope) for a new order."""
    values = {
        "order_id": event.order_id, "status": OrderStatus.pending.value,
        "status_label": _status_label(OrderStatus.pending.value, event.is_pickup),
        "created_at": iso(event.occurred_at), "customer_name": event.customer_name,
        "items_count": event.items_count, "delivery_method_name": event.delivery_method_name,
        "is_pickup": event.is_pickup,
    }
    return (
        envelope(ORDER_CREATED, _pick(values, ADMIN_CREATED_FIELDS)),
        envelope(ORDER_CREATED, _pick(values, OWNER_CREATED_FIELDS)),
    )


def _status_envelopes(values: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        envelope(ORDER_STATUS_CHANGED, _pick(values, ADMIN_STATUS_FIELDS)),
        envelope(ORDER_STATUS_CHANGED, _pick(values, OWNER_STATUS_FIELDS)),
    )


def status_changed_payloads(event: OrderStatusChanged) -> tuple[dict[str, Any], dict[str, Any]]:
    return _status_envelopes({
        "order_id": event.order_id, "from_status": event.from_status, "to_status": event.to_status,
        "status_label": _status_label(event.to_status, event.is_pickup), "changed_at": iso(event.occurred_at),
        "changed_by_user_id": event.changed_by_user_id, "is_pickup": event.is_pickup, "cancelled_by": None,
    })


def cancelled_payloads(event: OrderCancelled) -> tuple[dict[str, Any], dict[str, Any]]:
    """A cancellation is a status change to "cancelled" (the cancel reason is NOT sent)."""
    return _status_envelopes({
        "order_id": event.order_id, "from_status": event.from_status, "to_status": OrderStatus.cancelled.value,
        "status_label": _status_label(OrderStatus.cancelled.value, event.is_pickup),
        "changed_at": iso(event.occurred_at), "changed_by_user_id": event.changed_by_user_id,
        "is_pickup": event.is_pickup, "cancelled_by": event.by,
    })


def bus_message(admin: dict[str, Any], owner_id: int, owner: dict[str, Any]) -> str:
    return json.dumps({"admin": admin, "owner_id": owner_id, "owner": owner}, ensure_ascii=False, separators=(",", ":"))
