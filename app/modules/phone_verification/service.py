"""Phone verification: request a code, verify it, and prove the result to the flows that need it.

Flow: request_code (rate limited, sent through the configured channel) -> verify_code (returns a
short-lived `phone_verified` token) -> the registration / Google signup / phone change sends that
token back and `require_verified_phone` checks it and consumes the challenge in the caller's
transaction. There is no way around it: no token, no new phone number.
"""

import hmac
import logging
import math
import secrets
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, security
from app.core.config import settings
from app.integrations.otp import REJECTED, UNAVAILABLE, OtpMessage, get_otp_sender
from app.modules.phone_verification import repository as repo
from app.modules.phone_verification.enums import OtpPurpose
from app.modules.phone_verification.models import PhoneOtpChallenge
from app.modules.phone_verification.schemas import OtpChallengeOut, OtpStatusOut, OtpVerifiedOut
from app.modules.users import repository as users_repo
from app.modules.users.models import User
from app.shared.exceptions import (
    AppError,
    Conflict,
    ErrorCode,
    TooManyRequests,
    ValidationFailed,
)
from app.shared.exceptions.codes import MESSAGES
from app.shared.utils.phone import normalize_phone

logger = logging.getLogger(__name__)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
KEEP_CHALLENGES = timedelta(days=2)  # history kept for the rate limits and for support, then deleted


def generate_code() -> str:
    return "".join(secrets.choice("0123456789") for _ in range(settings.OTP_CODE_LENGTH))


def hash_code(public_id: str, phone: str, code: str) -> str:
    """HMAC-SHA256 keyed by the server secret and bound to the challenge and the phone.

    A short numeric code can be reversed from a plain hash in milliseconds; with the secret a
    leaked table is useless. The real brake on guessing is the attempt limit.
    """
    key = sha256(b"lamsa-otp-v1:" + settings.JWT_SECRET.encode("utf-8")).digest()
    return hmac.new(key, f"{public_id}:{phone}:{code}".encode(), sha256).hexdigest()


def otp_text(code: str) -> str:
    minutes = max(1, math.ceil(settings.OTP_TTL_SECONDS / 60))
    return (
        f"رمز التحقق الخاص بك في لمسة: {code}\n"
        f"صالح لمدة {minutes} دقائق. لا تشاركه مع أي شخص."
    )


def _retry_after(times: list[datetime], limit: int, window: timedelta, now: datetime) -> int | None:
    """Seconds until one more send fits in the window, or None when it already fits."""
    if len(times) < limit:
        return None
    return math.ceil((times[len(times) - limit] + window - now).total_seconds())


class PhoneVerificationService:
    def __init__(self, session: AsyncSession, ip_address: str) -> None:
        self.session = session
        self.ip = ip_address

    # ------------------------------------------------------------------------------ request

    async def request_register(self, raw_phone: str, signup_token: str | None) -> OtpChallengeOut:
        """Password registration, or (with a signup_token) the phone step of a Google signup."""
        phone = normalize_phone(raw_phone)
        if signup_token is not None:
            security.decode_signup_token(signup_token)  # only a real Google signup may ask for a code
            purpose = OtpPurpose.google_signup
        else:
            purpose = OtpPurpose.register
        if await users_repo.phone_taken(self.session, phone):
            raise Conflict(ErrorCode.PHONE_TAKEN)
        return await self._issue(phone, purpose, None)

    async def request_change(self, user: User, raw_phone: str) -> OtpChallengeOut:
        phone = normalize_phone(raw_phone)
        if phone == user.phone:
            raise ValidationFailed(ErrorCode.SAME_PHONE)
        if await users_repo.phone_taken(self.session, phone, exclude_user_id=user.id):
            raise Conflict(ErrorCode.PHONE_TAKEN)
        return await self._issue(phone, OtpPurpose.change_phone, user.id)

    async def _issue(self, phone: str, purpose: OtpPurpose, user_id: int | None) -> OtpChallengeOut:
        now = clock.utcnow()
        await self._enforce_send_limits(phone, now)

        public_id = uuid4().hex
        code = generate_code()
        await repo.invalidate_pending(self.session, phone, purpose, now)
        challenge = PhoneOtpChallenge(
            public_id=public_id,
            phone=phone,
            purpose=purpose,
            user_id=user_id,
            code_hash=hash_code(public_id, phone, code),
            channel=get_otp_sender().name,
            ip_address=self.ip,
            expires_at=now + timedelta(seconds=settings.OTP_TTL_SECONDS),
            created_at=now,
        )
        self.session.add(challenge)
        # Commit before sending: the row is the rate-limit record, and no DB connection is held
        # while the channel is slow.
        await self.session.commit()

        result = await get_otp_sender().send(OtpMessage(phone=phone, code=code, text=otp_text(code)))
        if result.code == UNAVAILABLE:
            # The user did nothing wrong: forget the attempt so it costs no cooldown or quota.
            await self.session.delete(challenge)
            await self.session.commit()
            logger.error(
                "OTP channel %s could not send a code: %s", get_otp_sender().name, result.detail,
                extra={"alert": True, "alert_key": "otp-channel-down"},
            )
            raise AppError(ErrorCode.OTP_UNAVAILABLE, status_code=503)
        if result.code == REJECTED:
            challenge.invalidated_at = now
            await self.session.commit()  # kept: it still counts toward the limits
            raise ValidationFailed(ErrorCode.PHONE_NOT_ON_WHATSAPP)
        return OtpChallengeOut(
            challenge_id=public_id,
            expires_in=settings.OTP_TTL_SECONDS,
            resend_after=settings.OTP_RESEND_COOLDOWN_SECONDS,
        )

    async def _enforce_send_limits(self, phone: str, now: datetime) -> None:
        day_times = await repo.send_times(self.session, since=now - DAY, phone=phone)
        hour_times = [t for t in day_times if t >= now - HOUR]
        if day_times and settings.OTP_RESEND_COOLDOWN_SECONDS:
            wait = math.ceil((day_times[-1] + timedelta(seconds=settings.OTP_RESEND_COOLDOWN_SECONDS) - now).total_seconds())
            if wait > 0:
                raise TooManyRequests(ErrorCode.OTP_RESEND_TOO_SOON, retry_after=wait)
        waits = [
            _retry_after(hour_times, settings.OTP_MAX_SENDS_PER_PHONE_PER_HOUR, HOUR, now),
            _retry_after(day_times, settings.OTP_MAX_SENDS_PER_PHONE_PER_DAY, DAY, now),
        ]
        ip_times = await repo.send_times(self.session, since=now - HOUR, ip=self.ip)
        waits.append(_retry_after(ip_times, settings.OTP_MAX_SENDS_PER_IP_PER_HOUR, HOUR, now))
        wait = max((w for w in waits if w is not None), default=None)
        if wait is not None:
            raise TooManyRequests(ErrorCode.TOO_MANY_ATTEMPTS, retry_after=wait)

        all_times = await repo.send_times(self.session, since=now - HOUR)
        wait = _retry_after(all_times, settings.OTP_GLOBAL_MAX_SENDS_PER_HOUR, HOUR, now)
        if wait is not None:
            logger.error(
                "OTP global send cap reached (%d per hour): possible abuse, new codes are refused",
                settings.OTP_GLOBAL_MAX_SENDS_PER_HOUR,
                extra={"alert": True, "alert_key": "otp-global-cap"},
            )
            raise TooManyRequests(ErrorCode.TOO_MANY_ATTEMPTS, retry_after=wait)

    # ------------------------------------------------------------------------------ verify

    async def verify_code(self, challenge_id: str, code: str) -> OtpVerifiedOut:
        now = clock.utcnow()
        challenge = await repo.get_for_update(self.session, challenge_id)
        if (
            challenge is None
            or challenge.invalidated_at is not None
            or challenge.consumed_at is not None
            or challenge.verified_at is not None
        ):
            await self.session.rollback()
            raise ValidationFailed(ErrorCode.OTP_INVALID)
        if now >= challenge.expires_at:
            await self.session.rollback()
            raise ValidationFailed(ErrorCode.OTP_EXPIRED)

        phone_failures = await repo.failed_verifications(self.session, since=now - HOUR, phone=challenge.phone)
        if challenge.attempts >= settings.OTP_MAX_ATTEMPTS or (
            phone_failures >= settings.OTP_MAX_FAILED_VERIFICATIONS_PER_PHONE_PER_HOUR
        ):
            await self.session.rollback()
            raise TooManyRequests(
                ErrorCode.OTP_TOO_MANY_ATTEMPTS, retry_after=max(1, settings.OTP_RESEND_COOLDOWN_SECONDS)
            )

        expected = hash_code(challenge.public_id, challenge.phone, code.strip())
        if not hmac.compare_digest(expected, challenge.code_hash):
            challenge.attempts += 1
            left = max(0, settings.OTP_MAX_ATTEMPTS - challenge.attempts)
            if left == 0:
                challenge.invalidated_at = now
            await self.session.commit()
            raise ValidationFailed(ErrorCode.OTP_INVALID, details={"attempts_left": left})

        challenge.verified_at = now
        phone, purpose, user_id = challenge.phone, challenge.purpose, challenge.user_id
        await self.session.commit()
        return OtpVerifiedOut(
            verification_token=security.create_phone_verified_token(phone, purpose.value, challenge_id, user_id),
            expires_in=settings.OTP_VERIFIED_TOKEN_MINUTES * 60,
        )

    # ------------------------------------------------------------------------------ status

    async def status(self) -> OtpStatusOut:
        health = await get_otp_sender().health()
        if health.ok:
            return OtpStatusOut(available=True)
        return OtpStatusOut(available=False, message=MESSAGES[ErrorCode.OTP_UNAVAILABLE])


# ----------------------------------------------------------------------------------- consume


async def require_verified_phone(
    session: AsyncSession,
    token: str | None,
    phone: str,
    allowed: OtpPurpose,
    user_id: int | None = None,
) -> None:
    """Check the token for exactly this phone, purpose (and user) and consume its challenge.

    Does not commit: the caller's own commit makes the consumption and the new phone atomic, and
    any failure after this point rolls the consumption back. Raises PHONE_NOT_VERIFIED.
    """
    if not token:
        raise ValidationFailed(ErrorCode.PHONE_NOT_VERIFIED)
    try:
        claims = security.decode_phone_verified_token(token)
    except AppError as exc:
        raise ValidationFailed(ErrorCode.PHONE_NOT_VERIFIED) from exc
    if claims.phone != phone or claims.purpose != allowed.value or claims.user_id != user_id:
        raise ValidationFailed(ErrorCode.PHONE_NOT_VERIFIED)
    challenge = await repo.get_for_update(session, claims.challenge_id)
    if (
        challenge is None
        or challenge.phone != phone
        or challenge.purpose != allowed
        or challenge.verified_at is None
        or challenge.consumed_at is not None
        or challenge.invalidated_at is not None
    ):
        raise ValidationFailed(ErrorCode.PHONE_NOT_VERIFIED)
    challenge.consumed_at = clock.utcnow()
    await session.flush()


async def cleanup(session: AsyncSession) -> int:
    deleted = await repo.delete_before(session, clock.utcnow() - KEEP_CHALLENGES)
    await session.commit()
    return deleted
