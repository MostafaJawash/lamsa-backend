from typing import Annotated

from fastapi import APIRouter, Depends, Request, status

from app.modules.phone_verification.schemas import (
    OtpChallengeOut,
    OtpRequest,
    OtpStatusOut,
    OtpVerifiedOut,
    OtpVerifyRequest,
    PhoneChangeOtpRequest,
)
from app.modules.phone_verification.service import PhoneVerificationService
from app.shared.dependencies.auth import CurrentUser, DbSession
from app.shared.dependencies.request import get_client_ip

router = APIRouter(prefix="/auth/phone-otp", tags=["auth"])
change_router = APIRouter(prefix="/users/me/phone/otp", tags=["users"])


def get_service(request: Request, session: DbSession) -> PhoneVerificationService:
    return PhoneVerificationService(session, get_client_ip(request))


Service = Annotated[PhoneVerificationService, Depends(get_service)]


@router.post("/request", response_model=OtpChallengeOut, status_code=status.HTTP_202_ACCEPTED)
async def request_code(data: OtpRequest, service: Service) -> OtpChallengeOut:
    """Send a verification code to the phone (WhatsApp). For a new account; for a Google signup
    also send the signup_token. Errors: 409 PHONE_TAKEN, 422 PHONE_NOT_ON_WHATSAPP,
    429 OTP_RESEND_TOO_SOON / TOO_MANY_ATTEMPTS (Retry-After), 503 OTP_UNAVAILABLE."""
    return await service.request_register(data.phone, data.signup_token)


@router.post("/verify", response_model=OtpVerifiedOut)
async def verify_code(data: OtpVerifyRequest, service: Service) -> OtpVerifiedOut:
    """Check the code. Returns verification_token (valid for a few minutes, usable once), which
    /auth/register, /auth/google/complete or /users/me/phone require as phone_verification_token.
    Errors: 422 OTP_INVALID (details.attempts_left) / OTP_EXPIRED, 429 OTP_TOO_MANY_ATTEMPTS."""
    return await service.verify_code(data.challenge_id, data.code)


@router.get("/status", response_model=OtpStatusOut)
async def channel_status(service: Service) -> OtpStatusOut:
    """available=false: the sending channel is down. Show a "registration is paused" message
    instead of the phone screen (existing users can still log in)."""
    return await service.status()


@change_router.post("/request", response_model=OtpChallengeOut, status_code=status.HTTP_202_ACCEPTED)
async def request_change_code(
    data: PhoneChangeOtpRequest, user: CurrentUser, service: Service
) -> OtpChallengeOut:
    """Send a code to the NEW phone for a phone change. Verify it with /auth/phone-otp/verify."""
    return await service.request_change(user, data.phone)
