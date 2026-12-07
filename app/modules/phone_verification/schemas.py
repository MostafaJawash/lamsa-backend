from pydantic import BaseModel, Field, StringConstraints
from typing import Annotated

from app.modules.users.schemas import PhoneInput

OtpCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16)]


class OtpRequest(BaseModel):
    phone: PhoneInput
    # Google signup only: the signup_token from /auth/google. Without it the request is a normal
    # (password) registration.
    signup_token: str | None = Field(default=None, min_length=1, max_length=4096)


class PhoneChangeOtpRequest(BaseModel):
    phone: PhoneInput


class OtpChallengeOut(BaseModel):
    challenge_id: str
    expires_in: int = Field(description="Seconds until the code expires")
    resend_after: int = Field(description="Seconds before another code can be requested for this phone")


class OtpVerifyRequest(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=64)
    code: OtpCode


class OtpVerifiedOut(BaseModel):
    verification_token: str = Field(description="Send it as phone_verification_token to register / google complete / phone change")
    expires_in: int


class OtpStatusOut(BaseModel):
    available: bool = Field(description="false: the channel is down, do not show the phone screen's send button")
    message: str | None = None
