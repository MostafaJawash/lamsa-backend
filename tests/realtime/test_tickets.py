"""Tickets: single use, expiry, binding, rate limit, no plaintext at rest."""

import asyncio
import hashlib

import pytest

from app.core.config import settings
from app.modules.realtime.backend import MemoryRealtimeBackend
from app.modules.realtime.hub import RealtimeHub
from app.shared.exceptions import ServiceBusy, TooManyRequests


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def hub(clock: Clock) -> RealtimeHub:
    return RealtimeHub(MemoryRealtimeBackend(now=clock), "t:")


pytestmark = pytest.mark.anyio


async def test_a_ticket_is_bound_to_the_user_and_role_it_was_issued_for(hub: RealtimeHub) -> None:
    admin = await hub.issue_ticket(7, "admin")
    customer = await hub.issue_ticket(8, "customer")
    a, c = await hub.redeem_ticket(admin), await hub.redeem_ticket(customer)
    assert (a.user_id, a.role, a.is_admin) == (7, "admin", True)  # type: ignore[union-attr]
    assert (c.user_id, c.role, c.is_admin) == (8, "customer", False)  # type: ignore[union-attr]


async def test_a_ticket_works_once(hub: RealtimeHub) -> None:
    ticket = await hub.issue_ticket(1, "customer")
    assert await hub.redeem_ticket(ticket) is not None
    assert await hub.redeem_ticket(ticket) is None


async def test_a_ticket_expires(hub: RealtimeHub, clock: Clock) -> None:
    ticket = await hub.issue_ticket(1, "customer")
    clock.t += settings.REALTIME_TICKET_TTL_SECONDS - 1
    still = await hub.issue_ticket(1, "customer")
    assert await hub.redeem_ticket(still) is not None
    clock.t += 2
    assert await hub.redeem_ticket(ticket) is None


@pytest.mark.parametrize("bad", ["", "nope", "x" * 500, "../etc", " "])
async def test_unknown_or_malformed_tickets_are_refused(hub: RealtimeHub, bad: str) -> None:
    assert await hub.redeem_ticket(bad) is None


async def test_concurrent_redemption_has_exactly_one_winner(hub: RealtimeHub) -> None:
    ticket = await hub.issue_ticket(1, "customer")
    results = await asyncio.gather(*[hub.redeem_ticket(ticket) for _ in range(20)])
    assert sum(r is not None for r in results) == 1


async def test_tickets_are_random_and_stored_only_as_a_hash(hub: RealtimeHub) -> None:
    tickets = {await hub.issue_ticket(1, "customer") for _ in range(10)}
    assert len(tickets) == 10 and all(len(t) >= 40 for t in tickets)
    backend: MemoryRealtimeBackend = hub.backend  # type: ignore[assignment]
    ticket = next(iter(tickets))
    assert all(ticket not in key for key in backend.values)
    assert f"t:rt:ticket:{hashlib.sha256(ticket.encode()).hexdigest()}" in backend.values


async def test_issuing_is_rate_limited_per_user(hub: RealtimeHub, clock: Clock) -> None:
    for _ in range(settings.REALTIME_TICKETS_PER_MINUTE):
        await hub.issue_ticket(1, "customer")
    with pytest.raises(TooManyRequests):
        await hub.issue_ticket(1, "customer")
    await hub.issue_ticket(2, "customer")  # another user is not affected
    clock.t += 61
    await hub.issue_ticket(1, "customer")


async def test_a_dead_store_is_a_503_not_a_crash(hub: RealtimeHub) -> None:
    hub.backend.fail = True  # type: ignore[attr-defined]
    with pytest.raises(ServiceBusy):
        await hub.issue_ticket(1, "customer")
    with pytest.raises(ConnectionError):
        await hub.redeem_ticket("anything")
