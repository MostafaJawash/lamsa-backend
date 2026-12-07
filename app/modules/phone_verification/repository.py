from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.phone_verification.enums import OtpPurpose
from app.modules.phone_verification.models import PhoneOtpChallenge


async def send_times(
    session: AsyncSession, *, since: datetime, phone: str | None = None, ip: str | None = None
) -> list[datetime]:
    """Creation times of the challenges since `since` (for one phone, one IP, or all), oldest first."""
    stmt = select(PhoneOtpChallenge.created_at).where(PhoneOtpChallenge.created_at >= since)
    if phone is not None:
        stmt = stmt.where(PhoneOtpChallenge.phone == phone)
    if ip is not None:
        stmt = stmt.where(PhoneOtpChallenge.ip_address == ip)
    return list((await session.scalars(stmt.order_by(PhoneOtpChallenge.created_at))).all())


async def failed_verifications(session: AsyncSession, *, since: datetime, phone: str) -> int:
    """Wrong guesses over every code requested for the phone since `since`."""
    total = await session.scalar(
        select(func.coalesce(func.sum(PhoneOtpChallenge.attempts), 0)).where(
            PhoneOtpChallenge.phone == phone, PhoneOtpChallenge.created_at >= since
        )
    )
    return int(total or 0)


async def invalidate_pending(session: AsyncSession, phone: str, purpose: OtpPurpose, now: datetime) -> None:
    """A new code replaces every older unused one for the same phone and purpose."""
    await session.execute(
        update(PhoneOtpChallenge)
        .where(
            PhoneOtpChallenge.phone == phone,
            PhoneOtpChallenge.purpose == purpose,
            PhoneOtpChallenge.consumed_at.is_(None),
            PhoneOtpChallenge.invalidated_at.is_(None),
        )
        .values(invalidated_at=now)
    )


async def get_for_update(session: AsyncSession, public_id: str) -> PhoneOtpChallenge | None:
    """Lock the row: concurrent guesses must not share one attempt counter value."""
    return await session.scalar(
        select(PhoneOtpChallenge)
        .where(PhoneOtpChallenge.public_id == public_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def delete_before(session: AsyncSession, before: datetime) -> int:
    result = await session.execute(delete(PhoneOtpChallenge).where(PhoneOtpChallenge.created_at < before))
    return int(result.rowcount or 0)
