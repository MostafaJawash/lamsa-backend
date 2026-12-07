"""OTP delivery channels behind one interface (the same idea as PUSH_BACKEND in the push package).

The OTP logic (code lifetime, attempts, resend and rate limits) lives in
app/modules/phone_verification and knows nothing about the channel. A channel only delivers one
message to one phone and reports one of three outcomes:

- OK           the channel accepted the message
- REJECTED     the phone cannot receive it (for WhatsApp: the number has no account)
- UNAVAILABLE  the channel itself is down (session lost, number banned, timeout, bad secret)

To add SMS: write a class with `send` and `health`, give it a value of OTP_BACKEND in
`_configured_sender` below. Nothing else changes.
"""

import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Protocol

logger = logging.getLogger(__name__)

OK = "OK"
REJECTED = "REJECTED"
UNAVAILABLE = "UNAVAILABLE"


@dataclass(frozen=True)
class OtpMessage:
    phone: str  # E.164, e.g. +963933123456
    code: str  # for providers that fill the code into their own template
    text: str  # the ready-to-send text (Arabic), for channels that send free text


@dataclass(frozen=True)
class SendResult:
    code: str  # OK, REJECTED or UNAVAILABLE
    detail: str | None = None  # short and generic: never the phone, the code or a secret

    @property
    def ok(self) -> bool:
        return self.code == OK


@dataclass(frozen=True)
class ChannelHealth:
    ok: bool
    state: str  # e.g. "connected", "logged_out", "unreachable"


class OtpSender(Protocol):
    name: str

    async def send(self, message: OtpMessage) -> SendResult: ...

    async def health(self) -> ChannelHealth: ...

    async def close(self) -> None: ...


class LogOtpSender:
    """Development: writes the code to the log instead of sending it. Refused in production."""

    name = "log"

    async def send(self, message: OtpMessage) -> SendResult:
        logger.info("OTP (log backend) for %s: %s", message.phone, message.code)
        return SendResult(OK)

    async def health(self) -> ChannelHealth:
        return ChannelHealth(True, "log")

    async def close(self) -> None:
        return None


_override: OtpSender | None = None


def set_otp_sender(sender: OtpSender | None) -> None:
    """Tests: install a capturing fake (None restores the configured backend)."""
    global _override
    _override = sender


@lru_cache
def _configured_sender() -> OtpSender:
    from app.core.config import settings

    if settings.OTP_BACKEND == "whatsapp":
        from app.integrations.otp.whatsapp import WhatsAppSidecarSender

        return WhatsAppSidecarSender(
            url=settings.OTP_WHATSAPP_URL,
            token=str(settings.OTP_WHATSAPP_TOKEN),
            timeout=settings.OTP_WHATSAPP_TIMEOUT_SECONDS,
        )
    return LogOtpSender()


def get_otp_sender() -> OtpSender:
    return _override or _configured_sender()


async def close_otp_sender() -> None:
    """At shutdown: close the configured sender's HTTP client, if it was ever created."""
    if _configured_sender.cache_info().currsize:
        await _configured_sender().close()
