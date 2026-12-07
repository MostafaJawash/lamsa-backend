from __future__ import annotations

from datetime import datetime

from sqlalchemy import CHAR, BigInteger, DateTime, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, table_args
from app.db.mixins import CreatedAtMixin, IdMixin
from app.db.types import str_enum
from app.modules.phone_verification.enums import OtpPurpose


class PhoneOtpChallenge(IdMixin, CreatedAtMixin, Base):
    """One code sent to one phone. The send history doubles as the rate-limit counter
    (like login_attempts), so limits work without the cache server.

    Only an HMAC of the code is stored (see service.hash_code). A challenge is usable while it is
    not expired, not invalidated (a newer code was requested, too many wrong guesses, or the
    number has no WhatsApp) and not consumed. Verifying sets verified_at; the registration or
    phone change that uses the resulting token sets consumed_at in the same transaction.
    """

    __tablename__ = "phone_otp_challenges"
    __table_args__ = table_args(
        Index("ix_phone_otp_challenges_phone_created_at", "phone", "created_at"),
        Index("ix_phone_otp_challenges_ip_address_created_at", "ip_address", "created_at"),
        Index("ix_phone_otp_challenges_created_at", "created_at"),
    )

    public_id: Mapped[str] = mapped_column(CHAR(32), unique=True)  # what the app sees (random, not the row id)
    phone: Mapped[str] = mapped_column(String(20))
    purpose: Mapped[OtpPurpose] = mapped_column(str_enum(OtpPurpose))
    user_id: Mapped[int | None] = mapped_column(BigInteger)  # phone change only; no FK: history outlives the user
    code_hash: Mapped[str] = mapped_column(CHAR(64))
    channel: Mapped[str] = mapped_column(String(20))
    ip_address: Mapped[str] = mapped_column(String(45))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))  # wrong guesses
    verified_at: Mapped[datetime | None] = mapped_column(DateTime)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime)
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime)
