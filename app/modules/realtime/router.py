"""POST /realtime/ticket and the /realtime/ws WebSocket. See docs in README ("Realtime order updates").

Auth: the socket is opened with a short-lived, single-use ticket (never the access token). A bad
ticket or Origin is answered AFTER the handshake with a close code (4401 / 4403): a browser cannot
read the HTTP status of a failed handshake, but it can read a close code, so clients can tell
"get a new ticket" apart from "network problem".
"""

import asyncio
import logging
import time
from typing import Annotated

from fastapi import APIRouter, Query, WebSocket
from pydantic import BaseModel

from app.core.config import settings
from app.modules.realtime import payloads
from app.modules.realtime.hub import RealtimeHub, get_hub
from app.modules.realtime.manager import (
    CLOSE_FORBIDDEN_ORIGIN,
    CLOSE_MESSAGE_TOO_BIG,
    CLOSE_REAUTH,
    CLOSE_TRY_AGAIN,
    CLOSE_UNAUTHORIZED,
    CloseRequest,
    Connection,
)
from app.shared.dependencies.auth import CurrentUser
from app.shared.exceptions import ErrorCode, NotFound

logger = logging.getLogger("app.realtime")

router = APIRouter(prefix="/realtime", tags=["realtime"])

WS_PATH = "/api/v1/realtime/ws"
MAX_CLIENT_MESSAGE_CHARS = 1024


class TicketOut(BaseModel):
    ticket: str
    expires_in: int
    ws_path: str
    max_connection_seconds: int


@router.post("/ticket", response_model=TicketOut)
async def create_ticket(user: CurrentUser) -> TicketOut:
    """Exchange the access token for a single-use ticket (valid 30 s) to open the WebSocket
    at `ws_path?ticket=...`. Same auth as every endpoint: Bearer access token."""
    if not settings.REALTIME_ENABLED:
        raise NotFound(ErrorCode.NOT_FOUND)
    ticket = await get_hub().issue_ticket(user.id, user.role.value)
    return TicketOut(
        ticket=ticket, expires_in=settings.REALTIME_TICKET_TTL_SECONDS, ws_path=WS_PATH,
        max_connection_seconds=settings.REALTIME_MAX_CONNECTION_SECONDS,
    )


def origin_allowed(origin: str | None) -> bool:
    """Browsers send Origin; the mobile apps do not. When present it must be a CORS origin."""
    if origin is None:
        return True
    allowed = {o.rstrip("/") for o in settings.CORS_ORIGINS}
    return "*" in allowed or origin.rstrip("/") in allowed


async def _reject(websocket: WebSocket, code: int, reason: str) -> None:
    await websocket.accept()
    await websocket.close(code=code, reason=reason)


@router.websocket("/ws")
async def realtime_socket(websocket: WebSocket, ticket: Annotated[str, Query()] = "") -> None:
    if not settings.REALTIME_ENABLED:
        await websocket.close(code=1008)
        return
    if not origin_allowed(websocket.headers.get("origin")):
        await _reject(websocket, CLOSE_FORBIDDEN_ORIGIN, "origin not allowed")
        return
    hub = get_hub()
    try:
        identity = await hub.redeem_ticket(ticket)
    except Exception:  # noqa: BLE001 - ticket store down: ask the client to retry
        logger.warning("Realtime ticket store unavailable")
        await _reject(websocket, CLOSE_TRY_AGAIN, "try again later")
        return
    if identity is None:
        await _reject(websocket, CLOSE_UNAUTHORIZED, "invalid or expired ticket")
        return

    await websocket.accept()
    connection = Connection(identity.user_id, identity.is_admin, settings.REALTIME_QUEUE_SIZE)
    hub.manager.add(connection)
    connection.send(payloads.control(
        payloads.CONNECTION_READY, role=identity.role, max_connection_seconds=settings.REALTIME_MAX_CONNECTION_SECONDS,
        ping_seconds=settings.REALTIME_PING_SECONDS,
    ))
    try:
        await _serve(websocket, hub, connection)
    finally:
        hub.manager.remove(connection)
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001 - already closed
            pass


async def _serve(websocket: WebSocket, hub: RealtimeHub, connection: Connection) -> None:
    deadline = time.monotonic() + settings.REALTIME_MAX_CONNECTION_SECONDS
    writer = asyncio.create_task(_write(websocket, connection, deadline))
    reader = asyncio.create_task(_read(websocket, connection))
    try:
        await asyncio.wait({writer, reader}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (writer, reader):
            task.cancel()
        await asyncio.gather(writer, reader, return_exceptions=True)


async def _write(websocket: WebSocket, connection: Connection, deadline: float) -> None:
    """The only task that sends: queued events, pings, the reauth close, requested closes."""
    ping = settings.REALTIME_PING_SECONDS
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await websocket.send_text(payloads.control(payloads.REAUTH, reason="max_lifetime"))
                await websocket.close(code=CLOSE_REAUTH, reason="max lifetime reached")
                return
            try:
                item = await asyncio.wait_for(connection.outbox.get(), timeout=min(ping, remaining))
            except TimeoutError:
                if time.monotonic() < deadline:
                    await websocket.send_text(payloads.control(payloads.PING))
                continue
            if isinstance(item, CloseRequest):
                await websocket.close(code=item.code, reason=item.reason)
                return
            await websocket.send_text(item)
    except Exception:  # noqa: BLE001 - the peer went away mid-send
        return


async def _read(websocket: WebSocket, connection: Connection) -> None:
    """Clients only listen. Anything they send is ignored (pongs), except oversized messages."""
    try:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                return
            text = message.get("text") or ""
            if message.get("bytes") or len(text) > MAX_CLIENT_MESSAGE_CHARS:
                connection.request_close(CLOSE_MESSAGE_TOO_BIG, "message too big")
    except Exception:  # noqa: BLE001
        return
