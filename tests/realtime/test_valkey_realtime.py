"""The realtime backend against a REAL Valkey (docker compose up -d valkey); skipped when it is
not reachable. Two hubs stand in for two API workers sharing one Valkey."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator

import pytest

from app.core.config import settings
from app.modules.realtime import payloads
from app.modules.realtime.backend import ValkeyRealtimeBackend
from app.modules.realtime.hub import RealtimeHub
from app.modules.realtime.manager import Connection
from app.shared.events import OrderPlaced

pytestmark = pytest.mark.anyio


@pytest.fixture
async def workers() -> AsyncIterator[tuple[RealtimeHub, RealtimeHub]]:
    probe = ValkeyRealtimeBackend(settings.CACHE_URL, 300)
    try:
        await probe.commands.ping()
    except Exception:
        await probe.close()
        pytest.skip(f"Valkey not reachable at {settings.CACHE_URL}")
    await probe.close()
    prefix = f"lamsa-it:{uuid.uuid4().hex[:8]}:"  # own keys and own channel per test
    a = RealtimeHub(ValkeyRealtimeBackend(settings.CACHE_URL, 500), prefix)
    b = RealtimeHub(ValkeyRealtimeBackend(settings.CACHE_URL, 500), prefix)
    a.start()
    b.start()
    await asyncio.sleep(0.3)  # let both subscriptions establish
    try:
        yield a, b
    finally:
        await a.stop()
        await b.stop()


async def test_a_ticket_issued_on_one_worker_is_redeemable_once_on_another(workers: tuple[RealtimeHub, RealtimeHub]) -> None:
    a, b = workers
    ticket = await a.issue_ticket(7, "admin")
    results = await asyncio.gather(*[(a if i % 2 else b).redeem_ticket(ticket) for i in range(20)])
    winners = [r for r in results if r is not None]
    assert len(winners) == 1 and (winners[0].user_id, winners[0].role) == (7, "admin")


async def test_an_event_published_on_one_worker_reaches_sockets_on_the_other(workers: tuple[RealtimeHub, RealtimeHub]) -> None:
    a, b = workers
    admin_on_b, owner_on_a, stranger_on_b = Connection(9, True), Connection(1, False), Connection(2, False)
    b.manager.add(admin_on_b)
    a.manager.add(owner_on_a)
    b.manager.add(stranger_on_b)
    event = OrderPlaced(order_id=3, user_id=1, total="x", items_count=1, customer_name="n", is_pickup=False)
    admin_env, owner_env = payloads.created_payloads(event)
    await a.publish(payloads.bus_message(admin_env, 1, owner_env))
    got_admin = json.loads(await asyncio.wait_for(admin_on_b.outbox.get(), 2))
    got_owner = json.loads(await asyncio.wait_for(owner_on_a.outbox.get(), 2))
    assert got_admin["data"]["order_id"] == 3 and "customer_name" in got_admin["data"]
    assert got_owner["data"]["order_id"] == 3 and "customer_name" not in got_owner["data"]
    await asyncio.sleep(0.2)
    assert stranger_on_b.outbox.empty()
    assert admin_on_b.outbox.empty() and owner_on_a.outbox.empty()  # exactly once each


async def test_the_rate_counter_expires(workers: tuple[RealtimeHub, RealtimeHub]) -> None:
    a, _ = workers
    key = f"{a.prefix}rt:rate:test"
    assert await a.backend.incr(key, 1) == 1 and await a.backend.incr(key, 1) == 2
    await asyncio.sleep(1.2)
    assert await a.backend.incr(key, 1) == 1
