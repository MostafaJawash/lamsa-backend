"""ConnectionManager: who receives what (no sockets, no database)."""

import json

import pytest

from app.modules.realtime.manager import (
    CLOSE_REPLACED,
    CLOSE_TRY_AGAIN,
    CloseRequest,
    Connection,
    ConnectionManager,
)

pytestmark = pytest.mark.anyio


def drain(connection: Connection) -> list[str | CloseRequest]:
    items = []
    while not connection.outbox.empty():
        items.append(connection.outbox.get_nowait())
    return items


def test_owner_variant_goes_only_to_the_owner() -> None:
    manager = ConnectionManager()
    owner, other = Connection(1, False), Connection(2, False)
    manager.add(owner)
    manager.add(other)
    assert manager.deliver(None, 1, "owner-text") == 1
    assert drain(owner) == ["owner-text"] and drain(other) == []


def test_admin_variant_goes_to_every_admin_and_no_customer() -> None:
    manager = ConnectionManager()
    admin1, admin2, customer = Connection(10, True), Connection(11, True), Connection(1, False)
    for c in (admin1, admin2, customer):
        manager.add(c)
    manager.deliver("admin-text", 1, "owner-text")
    assert drain(admin1) == ["admin-text"] and drain(admin2) == ["admin-text"]
    assert drain(customer) == ["owner-text"]


def test_an_admin_who_owns_the_order_gets_the_admin_variant_once() -> None:
    manager = ConnectionManager()
    both = Connection(5, True)
    manager.add(both)
    manager.deliver("admin-text", 5, "owner-text")
    assert drain(both) == ["admin-text"]


def test_all_connections_of_the_owner_receive_it() -> None:
    manager = ConnectionManager()
    phone, browser = Connection(1, False), Connection(1, False)
    manager.add(phone)
    manager.add(browser)
    manager.deliver(None, 1, "x")
    assert drain(phone) == ["x"] and drain(browser) == ["x"]


def test_no_owner_text_means_nothing_for_customers() -> None:
    manager = ConnectionManager()
    customer = Connection(1, False)
    manager.add(customer)
    assert manager.deliver("admin-only", None, None) == 0
    assert drain(customer) == []


def test_remove_forgets_the_connection() -> None:
    manager = ConnectionManager()
    admin, customer = Connection(10, True), Connection(1, False)
    manager.add(admin)
    manager.add(customer)
    manager.remove(admin)
    manager.remove(customer)
    manager.remove(customer)  # twice is fine
    assert manager.count == 0
    assert manager.deliver("a", 1, "o") == 0


def test_the_oldest_connection_is_closed_beyond_the_per_user_limit() -> None:
    manager = ConnectionManager(max_per_user=2)
    first, second, third = (Connection(1, False) for _ in range(3))
    manager.add(first)
    manager.add(second)
    evicted = manager.add(third)
    assert evicted == [first]
    assert drain(first) == [CloseRequest(CLOSE_REPLACED, "too many connections")]
    assert manager.count == 2
    manager.deliver(None, 1, "x")
    assert drain(first) == [] and drain(second) == ["x"] and drain(third) == ["x"]


def test_an_evicted_admin_no_longer_receives_admin_events() -> None:
    manager = ConnectionManager(max_per_user=1)
    old, new = Connection(7, True), Connection(7, True)
    manager.add(old)
    manager.add(new)
    manager.deliver("a", None, None)
    assert drain(old) == [CloseRequest(CLOSE_REPLACED, "too many connections")]
    assert drain(new) == ["a"]


def test_a_slow_client_is_closed_instead_of_growing_memory() -> None:
    manager = ConnectionManager()
    slow = Connection(1, False, queue_size=3)
    manager.add(slow)
    for i in range(3):
        assert slow.send(str(i))
    assert slow.send("overflow") is False
    assert drain(slow) == [CloseRequest(CLOSE_TRY_AGAIN, "slow consumer")]
    assert slow.send("later") is False  # closing: nothing more is queued


def test_broadcast_reaches_everybody() -> None:
    manager = ConnectionManager()
    a, b = Connection(1, False), Connection(2, True)
    manager.add(a)
    manager.add(b)
    assert manager.broadcast(json.dumps({"type": "resync"})) == 2
