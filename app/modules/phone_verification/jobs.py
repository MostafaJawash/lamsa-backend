"""Worker jobs: watch the sending channel and tidy the challenge table."""

import logging

from app.integrations.otp import get_otp_sender
from app.integrations.telegram.client import Topic, get_notifier
from app.modules.notifications.runtime import notification_session
from app.modules.phone_verification import service

logger = logging.getLogger(__name__)

DOWN_AFTER_CHECKS = 2  # one failed check can be a blip; two in a row is an outage


class ChannelWatch:
    """Telegram alert when the channel goes down, one message when it is back. Without it a lost
    WhatsApp session would stay unnoticed until the next person tried to register."""

    def __init__(self) -> None:
        self.failures = 0
        self.alerted = False

    async def check(self) -> None:
        health = await get_otp_sender().health()
        if health.ok:
            if self.alerted:
                logger.info("OTP channel is back (state %s)", health.state)
                get_notifier().send(Topic.ALERTS, "✅ قناة رمز التحقق عادت للعمل.")
            self.failures = 0
            self.alerted = False
            return
        self.failures += 1
        if self.failures >= DOWN_AFTER_CHECKS and not self.alerted:
            self.alerted = True
            logger.error(
                "OTP channel is down (state %s): new accounts and phone changes are blocked",
                health.state,
                extra={"alert": True, "alert_key": "otp-channel-health"},
            )


_watch = ChannelWatch()


def get_watch() -> ChannelWatch:
    return _watch


async def check_channel() -> None:
    await _watch.check()


async def cleanup() -> int:
    async with notification_session() as session:
        return await service.cleanup(session)
