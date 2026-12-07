"""Phone verification (OTP): request, verify, limits, and the three flows that require it."""

import logging
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import security
from app.core.config import settings
from app.integrations.google.auth import GoogleIdentity
from app.integrations.otp import REJECTED, UNAVAILABLE, SendResult
from app.modules.phone_verification import service as otp_service
from app.modules.phone_verification.enums import OtpPurpose
from app.modules.phone_verification.models import PhoneOtpChallenge
from app.modules.users.models import User
from app.shared.exceptions import ValidationFailed
from conftest import (
    PASSWORD,
    ClientFactory,
    FakeClock,
    FakeOtpSender,
    bearer,
    error_code,
    phone,
    register,
    verification_token,
)

pytestmark = pytest.mark.anyio

REQUEST = "/api/v1/auth/phone-otp/request"
VERIFY = "/api/v1/auth/phone-otp/verify"
STATUS = "/api/v1/auth/phone-otp/status"
CHANGE_REQUEST = "/api/v1/users/me/phone/otp/request"


async def ask(client: AsyncClient, n: int, **extra: Any) -> Response:
    return await client.post(REQUEST, json={"phone": phone(n), **extra})


async def check(client: AsyncClient, challenge_id: str, code: str) -> Response:
    return await client.post(VERIFY, json={"challenge_id": challenge_id, "code": code})


async def challenge_row(session: AsyncSession, public_id: str) -> PhoneOtpChallenge:
    row = await session.scalar(
        select(PhoneOtpChallenge).where(PhoneOtpChallenge.public_id == public_id).execution_options(populate_existing=True)
    )
    assert row is not None
    return row


def wrong(code: str) -> str:
    return "000000" if code != "000000" else "111111"


# ------------------------------------------------------------------------------------ request


async def test_request_sends_the_code_and_stores_only_its_hash(
    client: AsyncClient, otp: FakeOtpSender, db_session: AsyncSession
) -> None:
    response = await ask(client, 1)
    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == {"challenge_id", "expires_in", "resend_after"}
    assert body["expires_in"] == settings.OTP_TTL_SECONDS and body["resend_after"] == settings.OTP_RESEND_COOLDOWN_SECONDS

    assert len(otp.sent) == 1
    message = otp.sent[0]
    assert message.phone == phone(1)
    assert len(message.code) == settings.OTP_CODE_LENGTH and message.code.isdigit()
    assert message.code in message.text and "5" in message.text  # the code and its lifetime in minutes
    assert message.code not in response.text  # never returned to the caller

    row = await challenge_row(db_session, body["challenge_id"])
    assert row.code_hash != message.code and len(row.code_hash) == 64
    assert row.code_hash == otp_service.hash_code(row.public_id, phone(1), message.code)
    assert row.purpose == OtpPurpose.register and row.attempts == 0 and row.channel == "fake"


async def test_request_normalizes_the_phone(client: AsyncClient, otp: FakeOtpSender) -> None:
    response = await client.post(REQUEST, json={"phone": "0933 123 402"})
    assert response.status_code == 202
    assert otp.sent[0].phone == phone(2)


async def test_request_rejects_an_invalid_phone(client: AsyncClient, otp: FakeOtpSender) -> None:
    response = await client.post(REQUEST, json={"phone": "123"})
    assert response.status_code == 422 and error_code(response) == "INVALID_PHONE"
    assert otp.sent == []


async def test_request_for_a_taken_phone_sends_nothing(client: AsyncClient, otp: FakeOtpSender) -> None:
    await register(client, 3)
    sent_before = len(otp.sent)
    response = await ask(client, 3)
    assert response.status_code == 409 and error_code(response) == "PHONE_TAKEN"
    assert len(otp.sent) == sent_before


async def test_each_code_is_different_and_the_hash_depends_on_challenge_and_phone() -> None:
    codes = {otp_service.generate_code() for _ in range(30)}
    assert len(codes) > 20
    assert otp_service.hash_code("a" * 32, phone(1), "123456") != otp_service.hash_code("b" * 32, phone(1), "123456")
    assert otp_service.hash_code("a" * 32, phone(1), "123456") != otp_service.hash_code("a" * 32, phone(2), "123456")


# ------------------------------------------------------------------------------------- verify


async def test_verify_returns_a_token_for_that_phone_and_purpose(client: AsyncClient, otp: FakeOtpSender) -> None:
    challenge = (await ask(client, 4)).json()["challenge_id"]
    response = await check(client, challenge, otp.sent[-1].code)
    assert response.status_code == 200, response.text
    assert response.json()["expires_in"] == settings.OTP_VERIFIED_TOKEN_MINUTES * 60
    claims = security.decode_phone_verified_token(response.json()["verification_token"])
    assert (claims.phone, claims.purpose, claims.challenge_id, claims.user_id) == (
        phone(4), "register", challenge, None,
    )


async def test_wrong_code_counts_down_and_the_challenge_dies(
    client: AsyncClient, otp: FakeOtpSender, db_session: AsyncSession
) -> None:
    challenge = (await ask(client, 5)).json()["challenge_id"]
    code = otp.sent[-1].code
    for left in range(settings.OTP_MAX_ATTEMPTS - 1, -1, -1):
        response = await check(client, challenge, wrong(code))
        assert response.status_code == 422 and error_code(response) == "OTP_INVALID"
        assert response.json()["error"]["details"] == {"attempts_left": left}
    assert (await challenge_row(db_session, challenge)).attempts == settings.OTP_MAX_ATTEMPTS

    # Even the right code is useless now: the guesses are used up.
    final = await check(client, challenge, code)
    assert final.status_code == 422 and error_code(final) == "OTP_INVALID"


async def test_unknown_challenge_and_a_code_used_twice_are_invalid(client: AsyncClient, otp: FakeOtpSender) -> None:
    assert error_code(await check(client, "f" * 32, "123456")) == "OTP_INVALID"
    challenge = (await ask(client, 6)).json()["challenge_id"]
    code = otp.sent[-1].code
    assert (await check(client, challenge, code)).status_code == 200
    assert error_code(await check(client, challenge, code)) == "OTP_INVALID"


async def test_code_expires(client: AsyncClient, otp: FakeOtpSender, frozen_clock: FakeClock) -> None:
    challenge = (await ask(client, 7)).json()["challenge_id"]
    frozen_clock.advance(seconds=settings.OTP_TTL_SECONDS - 1)
    assert (await check(client, challenge, wrong(otp.sent[-1].code))).status_code == 422  # still alive: only wrong
    frozen_clock.advance(seconds=2)
    response = await check(client, challenge, otp.sent[-1].code)
    assert response.status_code == 422 and error_code(response) == "OTP_EXPIRED"


async def test_whitespace_around_the_code_is_ignored(client: AsyncClient, otp: FakeOtpSender) -> None:
    challenge = (await ask(client, 8)).json()["challenge_id"]
    assert (await check(client, challenge, f"  {otp.sent[-1].code} ")).status_code == 200


# --------------------------------------------------------------------------------- resending


async def test_resend_cooldown_then_new_code_replaces_the_old(
    client: AsyncClient, otp: FakeOtpSender, frozen_clock: FakeClock
) -> None:
    first = (await ask(client, 9)).json()["challenge_id"]
    first_code = otp.sent[-1].code

    too_soon = await ask(client, 9)
    assert too_soon.status_code == 429 and error_code(too_soon) == "OTP_RESEND_TOO_SOON"
    assert too_soon.headers["retry-after"] == str(settings.OTP_RESEND_COOLDOWN_SECONDS)
    assert too_soon.json()["error"]["details"] == {"retry_after": settings.OTP_RESEND_COOLDOWN_SECONDS}
    assert len(otp.sent) == 1

    frozen_clock.advance(seconds=settings.OTP_RESEND_COOLDOWN_SECONDS + 1)
    second = (await ask(client, 9)).json()["challenge_id"]
    assert second != first and len(otp.sent) == 2
    # The older code no longer works, the newer one does.
    assert error_code(await check(client, first, first_code)) == "OTP_INVALID"
    assert (await check(client, second, otp.sent[-1].code)).status_code == 200


async def test_phone_hour_and_day_limits(
    client: AsyncClient, otp: FakeOtpSender, frozen_clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "OTP_RESEND_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(settings, "OTP_MAX_SENDS_PER_PHONE_PER_HOUR", 3)
    monkeypatch.setattr(settings, "OTP_MAX_SENDS_PER_PHONE_PER_DAY", 5)
    for _ in range(3):
        assert (await ask(client, 10)).status_code == 202
        frozen_clock.advance(seconds=10)
    blocked = await ask(client, 10)
    assert blocked.status_code == 429 and error_code(blocked) == "TOO_MANY_ATTEMPTS"
    assert 3500 < int(blocked.headers["retry-after"]) <= 3600  # until the first send leaves the hour
    assert len(otp.sent) == 3

    for _ in range(2):  # an hour later: two more fit, then the day limit stops it
        frozen_clock.advance(hours=1)
        assert (await ask(client, 10)).status_code == 202
    frozen_clock.advance(hours=1)
    day = await ask(client, 10)
    assert day.status_code == 429 and error_code(day) == "TOO_MANY_ATTEMPTS"
    assert int(day.headers["retry-after"]) > 3600
    frozen_clock.advance(days=1)
    assert (await ask(client, 10)).status_code == 202


async def test_ip_limit_is_per_ip(client_factory: ClientFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "OTP_MAX_SENDS_PER_IP_PER_HOUR", 2)
    one = await client_factory("10.0.0.1")
    other = await client_factory("10.0.0.2")
    assert (await ask(one, 11)).status_code == 202
    assert (await ask(one, 12)).status_code == 202
    blocked = await ask(one, 13)
    assert blocked.status_code == 429 and error_code(blocked) == "TOO_MANY_ATTEMPTS"
    assert (await ask(other, 13)).status_code == 202


async def test_global_cap_protects_the_sending_number(
    client_factory: ClientFactory, otp: FakeOtpSender, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(settings, "OTP_GLOBAL_MAX_SENDS_PER_HOUR", 2)
    caplog.set_level(logging.ERROR)
    for i, ip in enumerate(("10.0.1.1", "10.0.1.2")):
        assert (await ask(await client_factory(ip), 14 + i)).status_code == 202
    response = await ask(await client_factory("10.0.1.3"), 20)
    assert response.status_code == 429 and error_code(response) == "TOO_MANY_ATTEMPTS"
    assert len(otp.sent) == 2
    alerts = [r for r in caplog.records if getattr(r, "alert_key", None) == "otp-global-cap"]
    assert len(alerts) == 1 and alerts[0].alert is True  # reaches the Telegram alerts topic


async def test_wrong_guesses_are_counted_across_codes_of_one_phone(
    client: AsyncClient, otp: FakeOtpSender, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "OTP_RESEND_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(settings, "OTP_MAX_FAILED_VERIFICATIONS_PER_PHONE_PER_HOUR", 3)
    first = (await ask(client, 21)).json()["challenge_id"]
    for _ in range(2):
        await check(client, first, wrong(otp.sent[-1].code))
    second = (await ask(client, 21)).json()["challenge_id"]  # asking again does not reset the budget
    await check(client, second, wrong(otp.sent[-1].code))
    blocked = await check(client, second, otp.sent[-1].code)  # even the right code, now
    assert blocked.status_code == 429 and error_code(blocked) == "OTP_TOO_MANY_ATTEMPTS"
    assert "retry-after" in blocked.headers


# ------------------------------------------------------------------------------ channel down


async def test_channel_down_gives_503_costs_nothing_and_raises_an_alert(
    client: AsyncClient, otp: FakeOtpSender, db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.ERROR)
    otp.results = [SendResult(UNAVAILABLE, "sidecar answered 503 DISCONNECTED")]
    response = await ask(client, 22)
    assert response.status_code == 503 and error_code(response) == "OTP_UNAVAILABLE"
    assert await db_session.scalar(select(func.count()).select_from(PhoneOtpChallenge)) == 0

    alerts = [r for r in caplog.records if getattr(r, "alert_key", None) == "otp-channel-down"]
    assert len(alerts) == 1 and alerts[0].alert is True
    assert phone(22) not in alerts[0].getMessage()  # alerts never carry phone numbers

    assert (await ask(client, 22)).status_code == 202  # no cooldown for something that was not the user's fault


async def test_phone_without_whatsapp_is_a_clear_error_and_still_counts(
    client: AsyncClient, otp: FakeOtpSender
) -> None:
    otp.results = [SendResult(REJECTED, "not on WhatsApp")]
    response = await ask(client, 23)
    assert response.status_code == 422 and error_code(response) == "PHONE_NOT_ON_WHATSAPP"
    again = await ask(client, 23)  # abuse guard: probing numbers is rate limited like sending
    assert again.status_code == 429 and error_code(again) == "OTP_RESEND_TOO_SOON"


async def test_status_follows_the_channel_health(client: AsyncClient, otp: FakeOtpSender) -> None:
    assert (await client.get(STATUS)).json() == {"available": True, "message": None}
    otp.healthy, otp.state = False, "logged_out"
    body = (await client.get(STATUS)).json()
    assert body["available"] is False and "متوقفة" in body["message"]


# ------------------------------------------------------------------------- password register


async def test_register_requires_a_valid_token_for_exactly_that_phone(
    client: AsyncClient, otp: FakeOtpSender, db_session: AsyncSession
) -> None:
    def body(n: int, token: str | None) -> dict[str, Any]:
        data: dict[str, Any] = {"name": "A", "phone": phone(n), "password": PASSWORD}
        if token is not None:
            data["phone_verification_token"] = token
        return data

    missing = await client.post("/api/v1/auth/register", json=body(30, None))
    assert missing.status_code == 422 and error_code(missing) == "PHONE_NOT_VERIFIED"
    garbage = await client.post("/api/v1/auth/register", json=body(30, "not-a-jwt"))
    assert error_code(garbage) == "PHONE_NOT_VERIFIED"

    other_phone = await verification_token(client, phone(31))
    assert error_code(await client.post("/api/v1/auth/register", json=body(30, other_phone))) == "PHONE_NOT_VERIFIED"

    token = await verification_token(client, phone(30))
    assert (await client.post("/api/v1/auth/register", json=body(30, token))).status_code == 201
    user = await db_session.scalar(select(User).where(User.phone == phone(30)))
    assert user is not None and user.phone_verified_at is not None
    assert await db_session.scalar(select(func.count()).select_from(User).where(User.phone == phone(31))) == 0


async def test_other_purposes_and_expired_tokens_do_not_work_for_register(
    client: AsyncClient, otp: FakeOtpSender, google: dict
) -> None:
    google["g"] = GoogleIdentity(sub="g-otp", email=None, name="G")
    signup = (await client.post("/api/v1/auth/google", json={"id_token": "g"})).json()["signup_token"]
    google_token = await verification_token(client, phone(32), signup_token=signup)  # purpose google_signup
    response = await client.post(
        "/api/v1/auth/register",
        json={"name": "A", "phone": phone(32), "password": PASSWORD, "phone_verification_token": google_token},
    )
    assert error_code(response) == "PHONE_NOT_VERIFIED"

    expired = security.create_phone_verified_token(
        phone(33), "register", "c" * 32, lifetime=timedelta(seconds=-5)
    )
    response = await client.post(
        "/api/v1/auth/register",
        json={"name": "A", "phone": phone(33), "password": PASSWORD, "phone_verification_token": expired},
    )
    assert error_code(response) == "PHONE_NOT_VERIFIED"


async def test_token_signed_for_a_challenge_that_was_never_verified_is_refused(
    client: AsyncClient, otp: FakeOtpSender
) -> None:
    challenge = (await ask(client, 34)).json()["challenge_id"]  # requested, never verified
    forged = security.create_phone_verified_token(phone(34), "register", challenge)
    response = await client.post(
        "/api/v1/auth/register",
        json={"name": "A", "phone": phone(34), "password": PASSWORD, "phone_verification_token": forged},
    )
    assert error_code(response) == "PHONE_NOT_VERIFIED"


async def test_a_token_works_once(client: AsyncClient, db_session: AsyncSession) -> None:
    token = await verification_token(client, phone(35))
    await otp_service.require_verified_phone(db_session, token, phone(35), OtpPurpose.register)
    await db_session.commit()
    with pytest.raises(ValidationFailed) as error:
        await otp_service.require_verified_phone(db_session, token, phone(35), OtpPurpose.register)
    assert error.value.code == "PHONE_NOT_VERIFIED"


async def test_a_failed_registration_does_not_burn_the_token(client: AsyncClient) -> None:
    token = await verification_token(client, phone(36))
    weak = await client.post(
        "/api/v1/auth/register",
        json={"name": "A", "phone": phone(36), "password": "short", "phone_verification_token": token},
    )
    assert error_code(weak) == "WEAK_PASSWORD"
    ok = await client.post(
        "/api/v1/auth/register",
        json={"name": "A", "phone": phone(36), "password": PASSWORD, "phone_verification_token": token},
    )
    assert ok.status_code == 201


# -------------------------------------------------------------------------------- google


async def test_google_code_request_needs_a_real_signup_token(
    client: AsyncClient, otp: FakeOtpSender, google: dict
) -> None:
    bad = await ask(client, 37, signup_token="nope")
    assert bad.status_code == 401 and error_code(bad) == "TOKEN_INVALID"
    assert otp.sent == []

    google["g"] = GoogleIdentity(sub="g-37", email=None, name="G")
    signup = (await client.post("/api/v1/auth/google", json={"id_token": "g"})).json()["signup_token"]
    assert (await ask(client, 37, signup_token=signup)).status_code == 202


async def test_google_complete_requires_the_phone_token(
    client: AsyncClient, google: dict, db_session: AsyncSession, frozen_clock: FakeClock
) -> None:
    google["g"] = GoogleIdentity(sub="g-38", email=None, name="G")
    signup = (await client.post("/api/v1/auth/google", json={"id_token": "g"})).json()["signup_token"]
    body = {"signup_token": signup, "name": "G", "phone": phone(38)}
    missing = await client.post("/api/v1/auth/google/complete", json=body)
    assert missing.status_code == 422 and error_code(missing) == "PHONE_NOT_VERIFIED"

    register_token = await verification_token(client, phone(38))  # a password-signup token is not enough
    wrong_purpose = await client.post(
        "/api/v1/auth/google/complete", json={**body, "phone_verification_token": register_token}
    )
    assert error_code(wrong_purpose) == "PHONE_NOT_VERIFIED"

    frozen_clock.advance(minutes=2)  # past the resend cooldown
    token = await verification_token(client, phone(38), signup_token=signup)
    done = await client.post("/api/v1/auth/google/complete", json={**body, "phone_verification_token": token})
    assert done.status_code == 201, done.text
    user = await db_session.scalar(select(User).where(User.phone == phone(38)))
    assert user is not None and user.phone_verified_at is not None


# ------------------------------------------------------------------------------ phone change


async def test_phone_change_needs_the_phone_token(
    client: AsyncClient, otp: FakeOtpSender, db_session: AsyncSession, frozen_clock: FakeClock
) -> None:
    data = await register(client, 40)
    headers = bearer(data["access_token"])
    change = {"phone": phone(41), "current_password": PASSWORD}

    missing = await client.post("/api/v1/users/me/phone", json=change, headers=headers)
    assert missing.status_code == 422 and error_code(missing) == "PHONE_NOT_VERIFIED"

    # A "register" token for the new number does not authorise a phone change.
    register_token = await verification_token(client, phone(41))
    wrong = await client.post(
        "/api/v1/users/me/phone", json={**change, "phone_verification_token": register_token}, headers=headers
    )
    assert error_code(wrong) == "PHONE_NOT_VERIFIED"

    frozen_clock.advance(minutes=2)  # past the resend cooldown
    token = await verification_token(client, phone(41), change_for=headers)
    ok = await client.post(
        "/api/v1/users/me/phone", json={**change, "phone_verification_token": token}, headers=headers
    )
    assert ok.status_code == 200 and ok.json()["phone"] == phone(41)
    user = await db_session.scalar(select(User).where(User.id == data["user"]["id"]).execution_options(populate_existing=True))
    assert user is not None and user.phone_verified_at is not None


async def test_phone_change_token_belongs_to_one_user(client: AsyncClient, otp: FakeOtpSender) -> None:
    a = bearer((await register(client, 42))["access_token"])
    b = bearer((await register(client, 43))["access_token"])
    token = await verification_token(client, phone(44), change_for=a)
    stolen = await client.post(
        "/api/v1/users/me/phone",
        json={"phone": phone(44), "current_password": PASSWORD, "phone_verification_token": token},
        headers=b,
    )
    assert stolen.status_code == 422 and error_code(stolen) == "PHONE_NOT_VERIFIED"


async def test_phone_change_code_request_rules(client: AsyncClient, otp: FakeOtpSender) -> None:
    unauthenticated = await client.post(CHANGE_REQUEST, json={"phone": phone(45)})
    assert unauthenticated.status_code == 401

    data = await register(client, 46)
    headers = bearer(data["access_token"])
    same = await client.post(CHANGE_REQUEST, json={"phone": phone(46)}, headers=headers)
    assert same.status_code == 422 and error_code(same) == "SAME_PHONE"

    await register(client, 47)
    taken = await client.post(CHANGE_REQUEST, json={"phone": phone(47)}, headers=headers)
    assert taken.status_code == 409 and error_code(taken) == "PHONE_TAKEN"

    ok = await client.post(CHANGE_REQUEST, json={"phone": phone(48)}, headers=headers)
    assert ok.status_code == 202 and otp.sent[-1].phone == phone(48)


# ----------------------------------------------------------------------------------- cleanup


async def test_old_challenges_are_deleted(client: AsyncClient, db_session: AsyncSession, frozen_clock: FakeClock) -> None:
    await ask(client, 50)
    frozen_clock.advance(hours=47)
    await ask(client, 51)
    assert await otp_service.cleanup(db_session) == 0
    frozen_clock.advance(hours=2)  # the first one is now 49 hours old
    assert await otp_service.cleanup(db_session) == 1
    phones = list(await db_session.scalars(select(PhoneOtpChallenge.phone)))
    assert phones == [phone(51)]
