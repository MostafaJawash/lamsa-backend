"""OTP channels: the WhatsApp sidecar client, backend selection, settings checks, the health watch."""

import json
import logging
from typing import Any

import httpx
import pytest

from app.core.config import Settings
from app.integrations.otp import base as otp_base
from app.integrations.otp import (
    OK,
    REJECTED,
    UNAVAILABLE,
    ChannelHealth,
    LogOtpSender,
    OtpMessage,
    get_otp_sender,
)
from app.integrations.otp.whatsapp import WhatsAppSidecarSender
from app.integrations.telegram import client as telegram_client
from app.modules.phone_verification.jobs import ChannelWatch
from conftest import FakeOtpSender, phone

pytestmark = pytest.mark.anyio

TOKEN = "t" * 24
MESSAGE = OtpMessage(phone=phone(1), code="123456", text="رمزك 123456")


def sender_with(handler: Any) -> WhatsAppSidecarSender:
    return WhatsAppSidecarSender(
        "http://sidecar.test/", TOKEN, timeout=1, transport=httpx.MockTransport(handler)
    )


# ------------------------------------------------------------------------------- sidecar send


async def test_send_posts_phone_and_text_with_the_bearer_secret() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    result = await sender_with(handler).send(MESSAGE)
    assert result.code == OK and result.ok
    request = seen[0]
    assert request.method == "POST" and str(request.url) == "http://sidecar.test/send"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert json.loads(request.content) == {"phone": phone(1), "message": "رمزك 123456"}


async def test_not_on_whatsapp_is_rejected() -> None:
    result = await sender_with(lambda r: httpx.Response(422, json={"code": "NOT_ON_WHATSAPP"})).send(MESSAGE)
    assert result.code == REJECTED


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, json={"code": "DISCONNECTED"}),
        httpx.Response(503, json={"code": "BUSY"}),
        httpx.Response(401, json={"code": "UNAUTHORIZED"}),
        httpx.Response(422, json={"code": "BAD_REQUEST"}),  # only NOT_ON_WHATSAPP means "rejected"
        httpx.Response(500, text="boom"),
    ],
)
async def test_every_other_answer_means_the_channel_is_unavailable(response: httpx.Response) -> None:
    result = await sender_with(lambda r: response).send(MESSAGE)
    assert result.code == UNAVAILABLE


@pytest.mark.parametrize("error", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
async def test_network_errors_are_unavailable_and_leak_nothing(error: Exception) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    result = await sender_with(handler).send(MESSAGE)
    assert result.code == UNAVAILABLE
    for secret in (TOKEN, phone(1), "123456"):
        assert secret not in (result.detail or "")


# ------------------------------------------------------------------------------ sidecar health


async def test_health_reads_the_state() -> None:
    sender = sender_with(lambda r: httpx.Response(200, json={"state": "connected"}))
    assert await sender.health() == ChannelHealth(True, "connected")
    lost = sender_with(lambda r: httpx.Response(200, json={"state": "logged_out"}))
    assert await lost.health() == ChannelHealth(False, "logged_out")


async def test_health_is_not_ok_when_the_sidecar_is_down_or_odd() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    assert (await sender_with(down).health()).ok is False
    assert (await sender_with(lambda r: httpx.Response(401, json={})).health()).ok is False
    assert (await sender_with(lambda r: httpx.Response(200, text="not json")).health()).ok is False


async def test_health_is_cached_briefly_and_a_failed_send_clears_the_cache() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/send":
            return httpx.Response(503, json={"code": "DISCONNECTED"})
        return httpx.Response(200, json={"state": "connected"})

    sender = sender_with(handler)
    await sender.health()
    await sender.health()
    assert calls == ["/health"]  # the second call came from the cache
    await sender.send(MESSAGE)  # fails: the next status check must look again
    await sender.health()
    assert calls == ["/health", "/send", "/health"]


# ------------------------------------------------------------------- selection and settings


def test_log_is_the_default_backend_and_whatsapp_is_selected_by_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import settings

    otp_base.set_otp_sender(None)
    otp_base._configured_sender.cache_clear()
    try:
        assert isinstance(get_otp_sender(), LogOtpSender)
        otp_base._configured_sender.cache_clear()
        monkeypatch.setattr(settings, "OTP_BACKEND", "whatsapp")
        monkeypatch.setattr(settings, "OTP_WHATSAPP_TOKEN", TOKEN)
        assert isinstance(get_otp_sender(), WhatsAppSidecarSender)
    finally:
        otp_base._configured_sender.cache_clear()


async def test_log_sender_succeeds_and_reports_healthy(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    sender = LogOtpSender()
    assert (await sender.send(MESSAGE)).ok
    assert (await sender.health()).ok
    assert "123456" in caplog.text  # development convenience; refused in production by the settings


def make_settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_settings_accept_the_valid_combinations() -> None:
    assert make_settings(OTP_BACKEND="log", APP_ENV="development").OTP_BACKEND == "log"
    ok = make_settings(OTP_BACKEND="whatsapp", OTP_WHATSAPP_TOKEN=TOKEN, APP_ENV="production")
    assert ok.OTP_WHATSAPP_URL == "http://127.0.0.1:3100"


@pytest.mark.parametrize(
    "values",
    [
        {"OTP_BACKEND": "sms"},
        {"OTP_BACKEND": "log", "APP_ENV": "production"},
        {"OTP_BACKEND": "whatsapp"},
        {"OTP_BACKEND": "whatsapp", "OTP_WHATSAPP_TOKEN": "short"},
        {"OTP_BACKEND": "whatsapp", "OTP_WHATSAPP_TOKEN": TOKEN, "OTP_WHATSAPP_URL": "127.0.0.1:3100"},
    ],
)
def test_settings_refuse_unsafe_or_incomplete_otp_configuration(values: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        make_settings(**values)


# --------------------------------------------------------------------------- health watch


class FakeNotifier:
    def __init__(self) -> None:
        self.messages: list[tuple[Any, str]] = []

    def send(self, topic: Any, text: str) -> None:
        self.messages.append((topic, text))


@pytest.fixture
def notifier() -> Any:
    fake = FakeNotifier()
    previous = telegram_client.get_notifier()
    telegram_client.set_notifier(fake)  # type: ignore[arg-type]
    yield fake
    telegram_client.set_notifier(previous)


async def test_watch_alerts_after_two_failures_once_and_announces_recovery(
    otp: FakeOtpSender, notifier: FakeNotifier, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    watch = ChannelWatch()
    otp.healthy, otp.state = False, "logged_out"

    await watch.check()
    assert not [r for r in caplog.records if getattr(r, "alert", False)]  # one failed check can be a blip
    await watch.check()
    await watch.check()
    await watch.check()
    alerts = [r for r in caplog.records if getattr(r, "alert_key", None) == "otp-channel-health"]
    assert len(alerts) == 1 and "logged_out" in alerts[0].getMessage()

    otp.healthy, otp.state = True, "connected"
    await watch.check()
    assert len(notifier.messages) == 1 and "عادت" in notifier.messages[0][1]
    await watch.check()
    assert len(notifier.messages) == 1  # said once


async def test_watch_stays_quiet_when_all_is_well(
    otp: FakeOtpSender, notifier: FakeNotifier, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    watch = ChannelWatch()
    for _ in range(5):
        await watch.check()
    assert caplog.records == [] and notifier.messages == []


async def test_a_single_blip_resets_the_failure_count(otp: FakeOtpSender, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.ERROR)
    watch = ChannelWatch()
    otp.healthy = False
    await watch.check()
    otp.healthy = True
    await watch.check()
    otp.healthy = False
    await watch.check()
    assert caplog.records == []
