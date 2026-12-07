"""phone verification: otp challenges and users.phone_verified_at

Existing users (test data only, no real users yet) count as verified: phone_verified_at is set
to their created_at. Every new account and phone change is verified from now on.

Revision ID: b8d4f2a61c35
Revises: a3c7e1b94d20
Create Date: 2026-12-07 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "b8d4f2a61c35"
down_revision: Union[str, Sequence[str], None] = "a3c7e1b94d20"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "phone_otp_challenges",
        sa.Column("public_id", sa.CHAR(length=32), nullable=False),
        sa.Column("phone", sa.String(length=20), nullable=False),
        sa.Column(
            "purpose",
            sa.Enum("register", "google_signup", "change_phone", name="otppurpose", native_enum=False, length=30),
            nullable=False,
        ),
        sa.Column("user_id", sa.BigInteger(), nullable=True),
        sa.Column("code_hash", sa.CHAR(length=64), nullable=False),
        sa.Column("channel", sa.String(length=20), nullable=False),
        sa.Column("ip_address", sa.String(length=45), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("verified_at", sa.DateTime(), nullable=True),
        sa.Column("consumed_at", sa.DateTime(), nullable=True),
        sa.Column("invalidated_at", sa.DateTime(), nullable=True),
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_phone_otp_challenges")),
        sa.UniqueConstraint("public_id", name=op.f("uq_phone_otp_challenges_public_id")),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
        mysql_engine="InnoDB",
    )
    op.create_index(
        "ix_phone_otp_challenges_phone_created_at", "phone_otp_challenges", ["phone", "created_at"], unique=False
    )
    op.create_index(
        "ix_phone_otp_challenges_ip_address_created_at",
        "phone_otp_challenges",
        ["ip_address", "created_at"],
        unique=False,
    )
    op.create_index("ix_phone_otp_challenges_created_at", "phone_otp_challenges", ["created_at"], unique=False)

    op.add_column("users", sa.Column("phone_verified_at", sa.DateTime(), nullable=True))
    op.execute(
        "UPDATE users SET phone_verified_at = created_at "
        "WHERE phone_verified_at IS NULL AND phone NOT LIKE 'deleted-%'"
    )


def downgrade() -> None:
    op.drop_column("users", "phone_verified_at")
    op.drop_index("ix_phone_otp_challenges_created_at", table_name="phone_otp_challenges")
    op.drop_index("ix_phone_otp_challenges_ip_address_created_at", table_name="phone_otp_challenges")
    op.drop_index("ix_phone_otp_challenges_phone_created_at", table_name="phone_otp_challenges")
    op.drop_table("phone_otp_challenges")
