"""Payload whitelists (no money, no personal data) and the hub's publish/fallback behaviour."""

import json
from datetime import datetime

import pytest

from app.modules.realtime import payloads
from app.modules.realtime.backend import MemoryRealtimeBackend
from app.modules.realtime.handlers import on_order_cancelled, on_order_placed, on_order_status_changed
from app.modules.realtime.hub import RealtimeHub, set_hub
from app.modules.realtime.manager import Connection
from app.shared.events import OrderCancelled, OrderPlaced, OrderStatusChanged

pytestmark = pytest.mark.anyio

WHEN = datetime(2026, 12, 4, 10, 15, 30)
PLACED = OrderPlaced(order_id=5, user_id=1, total="1500.00 SYP، 3.00 USD", items_count=3,
                     delivery_method_name="توصيل دمشق", is_pickup=False, customer_name="سارة", occurred_at=WHEN)
CHANGED = OrderStatusChanged(order_id=5, user_id=1, from_status="pending", to_status="preparing",
                             changed_by_user_id=9, is_pickup=False, occurred_at=WHEN)
CANCELLED = OrderCancelled(order_id=5, user_id=1, by="customer", stock_restored=True, reason="private reason",
                           from_status="pending", changed_by_user_id=1, is_pickup=False, occurred_at=WHEN)

FORBIDDEN = ("SYP", "USD", "total", "amount", "price", "fee", "currency", "phone", "address", "reason", "note")


def test_created_payloads_are_whitelisted_and_the_owner_one_is_a_subset() -> None:
    admin, owner = payloads.created_payloads(PLACED)
    assert admin["type"] == owner["type"] == "order.created"
    assert set(admin["data"]) == payloads.ADMIN_CREATED_FIELDS
    assert set(owner["data"]) == payloads.OWNER_CREATED_FIELDS
    assert set(owner["data"]) <= set(admin["data"])
    assert admin["data"]["created_at"] == "2026-12-04T10:15:30Z"
    assert admin["data"]["customer_name"] == "سارة" and "customer_name" not in owner["data"]


@pytest.mark.parametrize("event", [CHANGED, CANCELLED])
def test_status_payloads_are_whitelisted_and_the_owner_one_is_a_subset(event) -> None:  # type: ignore[no-untyped-def]
    build = payloads.status_changed_payloads if isinstance(event, OrderStatusChanged) else payloads.cancelled_payloads
    admin, owner = build(event)
    assert admin["type"] == owner["type"] == "order.status_changed"
    assert set(admin["data"]) == payloads.ADMIN_STATUS_FIELDS
    assert set(owner["data"]) == payloads.OWNER_STATUS_FIELDS
    assert set(owner["data"]) <= set(admin["data"])
    assert "changed_by_user_id" not in owner["data"]


@pytest.mark.parametrize("builder,event", [
    (payloads.created_payloads, PLACED), (payloads.status_changed_payloads, CHANGED),
    (payloads.cancelled_payloads, CANCELLED),
])
def test_no_money_and_no_personal_data_in_any_payload(builder, event) -> None:  # type: ignore[no-untyped-def]
    for variant in builder(event):
        text = json.dumps(variant["data"], ensure_ascii=False)
        for word in FORBIDDEN:
            assert word.lower() not in text.lower(), (word, text)
        assert "1500" not in text and "3.00" not in text


def test_cancellation_is_a_status_change_with_the_actor() -> None:
    admin, owner = payloads.cancelled_payloads(CANCELLED)
    assert owner["data"]["to_status"] == "cancelled" and owner["data"]["from_status"] == "pending"
    assert owner["data"]["cancelled_by"] == "customer" and owner["data"]["status_label"] == "ملغى"
    assert payloads.status_changed_payloads(CHANGED)[1]["data"]["cancelled_by"] is None


def test_pickup_delivered_uses_the_pickup_label() -> None:
    event = OrderStatusChanged(order_id=1, user_id=1, from_status="ready_for_pickup", to_status="delivered",
                               changed_by_user_id=2, is_pickup=True, occurred_at=WHEN)
    assert payloads.status_changed_payloads(event)[1]["data"]["status_label"] == "تم الاستلام"


def test_every_message_has_a_unique_id_and_a_timestamp() -> None:
    a, _ = payloads.created_payloads(PLACED)
    b, _ = payloads.created_payloads(PLACED)
    assert a["id"] != b["id"] and a["ts"].endswith("Z") and set(a) == {"type", "id", "ts", "data"}


# ----------------------------------------------------------------------------------- hub


async def test_publish_reaches_connections_through_the_bus() -> None:
    hub = RealtimeHub(MemoryRealtimeBackend(), "t:")
    admin, owner, stranger = Connection(9, True), Connection(1, False), Connection(2, False)
    for c in (admin, owner, stranger):
        hub.manager.add(c)
    admin_env, owner_env = payloads.status_changed_payloads(CHANGED)
    await hub.publish(payloads.bus_message(admin_env, 1, owner_env))
    assert json.loads(admin.outbox.get_nowait())["data"]["changed_by_user_id"] == 9
    assert "changed_by_user_id" not in json.loads(owner.outbox.get_nowait())["data"]
    assert stranger.outbox.empty()


async def test_two_workers_sharing_a_channel_both_deliver() -> None:
    """Two hubs = two API workers; the message published by one reaches the other's sockets."""
    worker_a, worker_b = RealtimeHub(MemoryRealtimeBackend(), "t:"), RealtimeHub(MemoryRealtimeBackend(), "t:")
    shared = [worker_a, worker_b]

    async def fan_out(text: str) -> None:
        for worker in shared:
            await worker.on_bus_message(text)

    worker_a.backend._on_message = fan_out  # type: ignore[attr-defined]
    on_b = Connection(9, True)
    worker_b.manager.add(on_b)
    admin_env, owner_env = payloads.created_payloads(PLACED)
    await worker_a.publish(payloads.bus_message(admin_env, 1, owner_env))
    assert json.loads(on_b.outbox.get_nowait())["type"] == "order.created"


async def test_a_dead_bus_falls_back_to_this_worker_and_never_raises() -> None:
    hub = RealtimeHub(MemoryRealtimeBackend(), "t:")
    hub.backend.fail = True  # type: ignore[attr-defined]
    admin = Connection(9, True)
    hub.manager.add(admin)
    admin_env, owner_env = payloads.created_payloads(PLACED)
    for _ in range(5):  # also opens the circuit after repeated failures
        await hub.publish(payloads.bus_message(admin_env, 1, owner_env))
    assert admin.outbox.qsize() == 5 and hub.circuit_open


async def test_garbage_on_the_bus_is_ignored() -> None:
    hub = RealtimeHub(MemoryRealtimeBackend(), "t:")
    c = Connection(1, True)
    hub.manager.add(c)
    for junk in ("not json", "[]", "null", '{"admin": null, "owner": null}', '{"owner_id": "1", "owner": {"a": 1}}'):
        await hub.on_bus_message(junk)
    assert c.outbox.empty()


async def test_resync_is_sent_to_every_local_connection() -> None:
    hub = RealtimeHub(MemoryRealtimeBackend(), "t:")
    a, b = Connection(1, False), Connection(2, True)
    hub.manager.add(a)
    hub.manager.add(b)
    await hub.on_resync()
    assert json.loads(a.outbox.get_nowait())["type"] == "resync" and json.loads(b.outbox.get_nowait())["type"] == "resync"


async def test_handlers_publish_through_the_current_hub() -> None:
    hub = RealtimeHub(MemoryRealtimeBackend(), "t:")
    set_hub(hub)
    admin = Connection(9, True)
    hub.manager.add(admin)
    try:
        await on_order_placed(PLACED)
        await on_order_status_changed(CHANGED)
        await on_order_cancelled(CANCELLED)
    finally:
        set_hub(None)
    assert [json.loads(admin.outbox.get_nowait())["type"] for _ in range(3)] == [
        "order.created", "order.status_changed", "order.status_changed"]
