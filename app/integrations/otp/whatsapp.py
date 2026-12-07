"""WhatsApp channel: calls the Node sidecar (sidecar/whatsapp) over HTTP on the same machine.

Sidecar contract (all requests carry `Authorization: Bearer <OTP_WHATSAPP_TOKEN>`):
  POST /send   {"phone": "+963...", "message": "..."}
       200 sent | 422 {"code": "NOT_ON_WHATSAPP"} | 503 {"code": "DISCONNECTED" | "BUSY"} | other: failure
  GET  /health {"state": "connected" | "connecting" | "qr_pending" | "logged_out" | ...}

Never logs the phone, the message or the token (httpx URLs and headers do not contain them, and
exceptions are reported by class name only).
"""

import logging
import time

import httpx

from app.integrations.otp.base import OK, REJECTED, UNAVAILABLE, ChannelHealth, OtpMessage, SendResult

logger = logging.getLogger("app.otp.whatsapp")

HEALTH_TIMEOUT_S = 2.0
HEALTH_CACHE_S = 5.0  # /auth/phone-otp/status is hit by every app start: do not call the sidecar each time


class WhatsAppSidecarSender:
    name = "whatsapp"

    def __init__(
        self, url: str, token: str, timeout: float, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._url = url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = timeout
        self._transport = transport  # tests inject httpx.MockTransport
        self._client: httpx.AsyncClient | None = None
        self._health: tuple[float, ChannelHealth] | None = None

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout, transport=self._transport)
        return self._client

    async def send(self, message: OtpMessage) -> SendResult:
        try:
            response = await self._http().post(
                f"{self._url}/send",
                json={"phone": message.phone, "message": message.text},
                headers=self._headers,
            )
        except httpx.HTTPError as exc:
            return SendResult(UNAVAILABLE, f"sidecar unreachable ({type(exc).__name__})")
        if response.status_code == 200:
            return SendResult(OK)
        if response.status_code == 422 and _code(response) == "NOT_ON_WHATSAPP":
            return SendResult(REJECTED, "not on WhatsApp")
        self._health = None  # something is wrong: the next status check must look again
        return SendResult(UNAVAILABLE, f"sidecar answered {response.status_code} {_code(response)}".strip())

    async def health(self) -> ChannelHealth:
        now = time.monotonic()
        if self._health is not None and now - self._health[0] < HEALTH_CACHE_S:
            return self._health[1]
        result = await self._fetch_health()
        self._health = (now, result)
        return result

    async def _fetch_health(self) -> ChannelHealth:
        try:
            response = await self._http().get(
                f"{self._url}/health", headers=self._headers, timeout=HEALTH_TIMEOUT_S
            )
        except httpx.HTTPError as exc:
            return ChannelHealth(False, f"unreachable ({type(exc).__name__})")
        if response.status_code != 200:
            return ChannelHealth(False, f"sidecar answered {response.status_code}")
        try:
            state = str(response.json().get("state", "unknown"))
        except Exception:  # noqa: BLE001
            return ChannelHealth(False, "unreadable health answer")
        return ChannelHealth(state == "connected", state)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


def _code(response: httpx.Response) -> str:
    try:
        return str(response.json().get("code", ""))[:40]
    except Exception:  # noqa: BLE001
        return ""
