"""End to end: a real HTTP/WebSocket server (Uvicorn, in the test's event loop) and `websockets`
clients, against the normal REST API. An order status change made through the API must reach the
right sockets at once and never the wrong ones.

REST calls go through the usual in-process client (same app, same hub, same test transaction);
only the WebSocket side uses real sockets.
"""

import asyncio
import contextlib
import json
import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest
import uvicorn
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.core.config import settings
from app.main import app
from app.modules.products.models import Product
from app.modules.realtime import payloads
from app.modules.realtime.hub import RealtimeHub
from app.modules.users.models import User
from cart_fixtures import build_shop
from conftest import ClientFactory, bearer, make_admin, register
from order_helpers import ADMIN_ORDERS, ORDERS, order_from_cart

pytestmark = pytest.mark.anyio

TICKET = "/api/v1/realtime/ticket"
WAIT = 3.0
QUIET = 0.4


@pytest.fixture
async def ws_base(client_factory: ClientFactory) -> AsyncIterator[str]:
    """ws://127.0.0.1:<port>/api/v1/realtime/ws, a real server running the app (no lifespan)."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off", ws="websockets-sansio"))
    server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve([sock]))
    for _ in range(200):
        if server.started:
            break
        await asyncio.sleep(0.01)
    assert server.started
    try:
        yield f"ws://127.0.0.1:{port}/api/v1/realtime/ws"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)
        sock.close()


@pytest.fixture
async def shop(client: AsyncClient, admin_headers: dict[str, str], db_session: AsyncSession) -> dict[str, Any]:
    shop = await build_shop(client, admin_headers, db_session)
    await db_session.execute(update(Product).where(Product.id == shop["simple"]["id"]).values(stock=100))
    await db_session.commit()
    return shop


async def customer(client: AsyncClient, n: int) -> dict[str, Any]:
    data = await register(client, n, name=f"Customer {n}")
    return {"id": data["user"]["id"], "headers": bearer(data["access_token"])}


async def open_socket(client: AsyncClient, base: str, headers: dict[str, str], **kwargs: Any) -> ClientConnection:
    """The documented flow: ticket through REST, then the socket; returns it after connection.ready."""
    response = await client.post(TICKET, headers=headers)
    assert response.status_code == 200, response.text
    ticket = response.json()["ticket"]
    ws = await connect(f"{base}?ticket={ticket}", **kwargs)
    ready = await recv(ws)
    assert ready["type"] == "connection.ready"
    return ws


async def recv(ws: ClientConnection, timeout: float = WAIT) -> dict[str, Any]:
    message: dict[str, Any] = json.loads(await asyncio.wait_for(ws.recv(), timeout))
    return message


async def recv_event(ws: ClientConnection) -> dict[str, Any]:
    """The next business event (skips pings)."""
    while True:
        message = await recv(ws)
        if message["type"] != payloads.PING:
            return message


async def assert_silent(*sockets: ClientConnection) -> None:
    for ws in sockets:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(ws.recv(), QUIET)


async def close_code(ws: ClientConnection) -> int:
    with pytest.raises(ConnectionClosed):
        while True:
            await asyncio.wait_for(ws.recv(), WAIT)
    assert ws.close_code is not None
    return ws.close_code


async def rejected_with(base: str, query: str, **kwargs: Any) -> int:
    ws = await connect(f"{base}{query}", **kwargs)
    return await close_code(ws)


# ----------------------------------------------------------------------------- routing


async def test_status_changes_reach_the_right_parties_and_nobody_else(
    client: AsyncClient, ws_base: str, shop: dict[str, Any], admin_headers: dict[str, str], db_session: AsyncSession
) -> None:
    alice, bob = await customer(client, 1), await customer(client, 2)
    second_admin = await register(client, 3, name="Second Admin")
    await make_admin(db_session, second_admin["user"]["id"])
    admin2_headers = bearer(second_admin["access_token"])

    admin1_ws = await open_socket(client, ws_base, admin_headers)
    admin2_ws = await open_socket(client, ws_base, admin2_headers)
    alice_ws = await open_socket(client, ws_base, alice["headers"])
    alice_phone_ws = await open_socket(client, ws_base, alice["headers"])  # same customer, 2nd device
    bob_ws = await open_socket(client, ws_base, bob["headers"])
    try:
        # 1. Alice places an order: every admin sees it, Alice sees her own, Bob sees nothing.
        order = await order_from_cart(client, alice["headers"], [(shop["simple"]["id"], None, 2)])
        for ws in (admin1_ws, admin2_ws):
            event = await recv_event(ws)
            assert event["type"] == "order.created"
            assert set(event["data"]) == payloads.ADMIN_CREATED_FIELDS
            assert event["data"]["order_id"] == order["id"] and event["data"]["customer_name"] == "Customer 1"
            assert event["data"]["status"] == "pending" and event["data"]["items_count"] == 2
        for ws in (alice_ws, alice_phone_ws):
            event = await recv_event(ws)
            assert event["type"] == "order.created" and set(event["data"]) == payloads.OWNER_CREATED_FIELDS
            assert event["data"]["order_id"] == order["id"]
        await assert_silent(bob_ws)

        # 2. An admin moves it forward through the normal API: all admins and Alice, not Bob.
        response = await client.post(
            f"{ADMIN_ORDERS}/{order['id']}/status", json={"to_status": "preparing"}, headers=admin_headers
        )
        assert response.status_code == 200, response.text
        for ws in (admin1_ws, admin2_ws):
            event = await recv_event(ws)
            assert event["type"] == "order.status_changed" and set(event["data"]) == payloads.ADMIN_STATUS_FIELDS
            assert (event["data"]["order_id"], event["data"]["from_status"], event["data"]["to_status"]) == (
                order["id"], "pending", "preparing")
            assert event["data"]["cancelled_by"] is None and event["data"]["status_label"] == "قيد التجهيز"
        for ws in (alice_ws, alice_phone_ws):
            event = await recv_event(ws)
            assert set(event["data"]) == payloads.OWNER_STATUS_FIELDS
            assert event["data"]["to_status"] == "preparing" and event["data"]["order_id"] == order["id"]
        await assert_silent(bob_ws)

        # 3. Bob places an order: Alice (a different customer) must not hear about it.
        bobs = await order_from_cart(client, bob["headers"], [(shop["simple"]["id"], None, 1)])
        for ws in (admin1_ws, admin2_ws):
            assert (await recv_event(ws))["data"]["order_id"] == bobs["id"]
        assert (await recv_event(bob_ws))["data"]["order_id"] == bobs["id"]
        await assert_silent(alice_ws, alice_phone_ws)

        # 4. Bob cancels his own order: admins and Bob learn it; Alice does not.
        response = await client.post(f"{ORDERS}/{bobs['id']}/cancel", json={"reason": "changed my mind"},
                                     headers=bob["headers"])
        assert response.status_code == 200, response.text
        for ws in (admin1_ws, admin2_ws):
            event = await recv_event(ws)
            assert event["data"]["to_status"] == "cancelled" and event["data"]["cancelled_by"] == "customer"
            assert event["data"]["from_status"] == "pending" and event["data"]["changed_by_user_id"] == bob["id"]
        mine = await recv_event(bob_ws)
        assert mine["data"]["cancelled_by"] == "customer" and "reason" not in json.dumps(mine)
        await assert_silent(alice_ws, alice_phone_ws)

        # 5. An admin cancels Alice's order: admins and Alice learn it; Bob does not.
        response = await client.post(f"{ADMIN_ORDERS}/{order['id']}/cancel",
                                     json={"reason": "out of stock", "restore_stock": True}, headers=admin_headers)
        assert response.status_code == 200, response.text
        for ws in (admin1_ws, admin2_ws):
            event = await recv_event(ws)
            assert event["data"]["cancelled_by"] == "admin" and event["data"]["from_status"] == "preparing"
        for ws in (alice_ws, alice_phone_ws):
            event = await recv_event(ws)
            assert event["data"]["to_status"] == "cancelled" and event["data"]["cancelled_by"] == "admin"
            assert "out of stock" not in json.dumps(event)
        await assert_silent(bob_ws)
    finally:
        for ws in (admin1_ws, admin2_ws, alice_ws, alice_phone_ws, bob_ws):
            await ws.close()


async def test_a_rejected_request_emits_nothing(
    client: AsyncClient, ws_base: str, shop: dict[str, Any], admin_headers: dict[str, str]
) -> None:
    alice = await customer(client, 1)
    order = await order_from_cart(client, alice["headers"], [(shop["simple"]["id"], None, 1)])
    admin_ws = await open_socket(client, ws_base, admin_headers)
    alice_ws = await open_socket(client, ws_base, alice["headers"])
    try:
        bad = await client.post(f"{ADMIN_ORDERS}/{order['id']}/status", json={"to_status": "delivered"},
                                headers=admin_headers)
        assert bad.status_code == 422
        await assert_silent(admin_ws, alice_ws)
    finally:
        await admin_ws.close()
        await alice_ws.close()


async def test_an_admin_who_also_owns_the_order_gets_one_message(
    client: AsyncClient, ws_base: str, shop: dict[str, Any], admin_headers: dict[str, str]
) -> None:
    admin_ws = await open_socket(client, ws_base, admin_headers)
    try:
        await order_from_cart(client, admin_headers, [(shop["simple"]["id"], None, 1)])
        event = await recv_event(admin_ws)
        assert event["type"] == "order.created" and set(event["data"]) == payloads.ADMIN_CREATED_FIELDS
        await assert_silent(admin_ws)
    finally:
        await admin_ws.close()


async def test_a_customer_socket_never_receives_admin_fields_even_for_their_own_order(
    client: AsyncClient, ws_base: str, shop: dict[str, Any], admin_headers: dict[str, str]
) -> None:
    alice = await customer(client, 1)
    alice_ws = await open_socket(client, ws_base, alice["headers"])
    try:
        await order_from_cart(client, alice["headers"], [(shop["simple"]["id"], None, 1)])
        data = (await recv_event(alice_ws))["data"]
        assert "customer_name" not in data and "items_count" not in data and "delivery_method_name" not in data
    finally:
        await alice_ws.close()


# --------------------------------------------------------------------- auth and errors


async def test_ticket_endpoint_needs_a_valid_token(client: AsyncClient, customer_headers: dict[str, str]) -> None:
    assert (await client.post(TICKET)).status_code == 401
    assert (await client.post(TICKET, headers=bearer("garbage"))).status_code == 401
    assert (await client.post(TICKET, headers=customer_headers)).status_code == 200
    assert (await client.get(TICKET, headers=customer_headers)).status_code == 405


async def test_ticket_endpoint_response_shape(client: AsyncClient, customer_headers: dict[str, str]) -> None:
    body = (await client.post(TICKET, headers=customer_headers)).json()
    assert set(body) == {"ticket", "expires_in", "ws_path", "max_connection_seconds"}
    assert body["ws_path"] == "/api/v1/realtime/ws" and body["expires_in"] == 30 and len(body["ticket"]) >= 40
    assert body["max_connection_seconds"] == 900


async def test_a_temporary_password_account_cannot_get_a_ticket(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    data = await register(client, 5)
    user = await db_session.get(User, data["user"]["id"])
    user.must_change_password = True  # type: ignore[union-attr]
    await db_session.commit()
    response = await client.post(TICKET, headers=bearer(data["access_token"]))
    assert response.status_code == 403 and response.json()["error"]["code"] == "PASSWORD_CHANGE_REQUIRED"


async def test_a_disabled_account_cannot_get_a_ticket(client: AsyncClient, db_session: AsyncSession) -> None:
    data = await register(client, 6)
    user = await db_session.get(User, data["user"]["id"])
    user.is_active = False  # type: ignore[union-attr]
    await db_session.commit()
    assert (await client.post(TICKET, headers=bearer(data["access_token"]))).status_code == 403


async def test_bad_tickets_are_closed_with_4401(client: AsyncClient, ws_base: str, customer_headers: dict[str, str]) -> None:
    assert await rejected_with(ws_base, "") == 4401
    assert await rejected_with(ws_base, "?ticket=") == 4401
    assert await rejected_with(ws_base, "?ticket=forged-ticket-value") == 4401
    # An access token is NOT a ticket.
    access = customer_headers["Authorization"].split()[1]
    assert await rejected_with(ws_base, f"?ticket={access}") == 4401


async def test_a_ticket_cannot_be_used_twice(client: AsyncClient, ws_base: str, customer_headers: dict[str, str]) -> None:
    ticket = (await client.post(TICKET, headers=customer_headers)).json()["ticket"]
    first = await connect(f"{ws_base}?ticket={ticket}")
    assert (await recv(first))["type"] == "connection.ready"
    assert await rejected_with(ws_base, f"?ticket={ticket}") == 4401
    await first.close()


async def test_an_expired_ticket_is_closed_with_4401(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str], realtime_hub: RealtimeHub
) -> None:
    ticket = (await client.post(TICKET, headers=customer_headers)).json()["ticket"]
    for key, (value, _) in list(realtime_hub.backend.values.items()):  # type: ignore[attr-defined]
        realtime_hub.backend.values[key] = (value, 0.0)  # type: ignore[attr-defined]
    assert await rejected_with(ws_base, f"?ticket={ticket}") == 4401


async def test_a_foreign_browser_origin_is_closed_with_4403(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str]
) -> None:
    ticket = (await client.post(TICKET, headers=customer_headers)).json()["ticket"]
    assert await rejected_with(ws_base, f"?ticket={ticket}", origin="https://evil.example") == 4403
    # The refused attempt did not burn a ticket needed by the legitimate origin? It did not redeem it.
    allowed = settings.CORS_ORIGINS[0]
    ws = await connect(f"{ws_base}?ticket={ticket}", origin=allowed)
    assert (await recv(ws))["type"] == "connection.ready"
    await ws.close()


async def test_no_origin_header_is_fine_for_the_mobile_apps(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str]
) -> None:
    ws = await open_socket(client, ws_base, customer_headers)  # `websockets` sends no Origin by default
    await ws.close()


async def test_ticket_store_down_gives_503_and_1013(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str], realtime_hub: RealtimeHub
) -> None:
    ticket = (await client.post(TICKET, headers=customer_headers)).json()["ticket"]
    realtime_hub.backend.fail = True  # type: ignore[attr-defined]
    response = await client.post(TICKET, headers=customer_headers)
    assert response.status_code == 503 and response.json()["error"]["code"] == "SERVICE_BUSY"
    assert await rejected_with(ws_base, f"?ticket={ticket}") == 1013


async def test_ticket_issuing_is_rate_limited(client: AsyncClient, customer_headers: dict[str, str]) -> None:
    for _ in range(settings.REALTIME_TICKETS_PER_MINUTE):
        assert (await client.post(TICKET, headers=customer_headers)).status_code == 200
    limited = await client.post(TICKET, headers=customer_headers)
    assert limited.status_code == 429 and limited.headers["Retry-After"]


async def test_realtime_endpoints_are_plain_404_when_switched_off(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "REALTIME_ENABLED", False)
    assert (await client.post(TICKET, headers=customer_headers)).status_code == 404
    with pytest.raises((InvalidStatus, ConnectionClosed)):
        ws = await connect(f"{ws_base}?ticket=x")
        await close_code(ws)


# ------------------------------------------------------------------ connection lifecycle


async def test_max_lifetime_ends_with_reauth_and_4001(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "REALTIME_MAX_CONNECTION_SECONDS", 1)
    ws = await open_socket(client, ws_base, customer_headers)
    message = await recv(ws)
    assert message["type"] == "reauth" and message["data"] == {"reason": "max_lifetime"}
    assert await close_code(ws) == 4001


async def test_the_server_pings_idle_connections(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "REALTIME_PING_SECONDS", 1)
    ws = await open_socket(client, ws_base, customer_headers)
    assert (await recv(ws))["type"] == "ping"
    await ws.close()


async def test_a_sixth_connection_closes_the_oldest_with_4408(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str], realtime_hub: RealtimeHub
) -> None:
    sockets = [await open_socket(client, ws_base, customer_headers) for _ in range(settings.REALTIME_MAX_CONNECTIONS_PER_USER)]
    newest = await open_socket(client, ws_base, customer_headers)
    assert await close_code(sockets[0]) == 4408
    assert realtime_hub.manager.count == settings.REALTIME_MAX_CONNECTIONS_PER_USER
    for ws in (*sockets[1:], newest):
        await ws.close()


async def test_oversized_client_messages_close_the_connection_with_1009(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str]
) -> None:
    ws = await open_socket(client, ws_base, customer_headers)
    await ws.send("x" * 5000)
    assert await close_code(ws) == 1009


async def test_closed_connections_are_forgotten(
    client: AsyncClient, ws_base: str, customer_headers: dict[str, str], realtime_hub: RealtimeHub
) -> None:
    ws = await open_socket(client, ws_base, customer_headers)
    assert realtime_hub.manager.count == 1
    await ws.close()
    for _ in range(100):
        if realtime_hub.manager.count == 0:
            break
        await asyncio.sleep(0.02)
    assert realtime_hub.manager.count == 0
