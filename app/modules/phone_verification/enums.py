from enum import StrEnum


class OtpPurpose(StrEnum):
    """What a verified phone may be used for. A token made for one purpose is refused by the others."""

    register = "register"
    google_signup = "google_signup"
    change_phone = "change_phone"
