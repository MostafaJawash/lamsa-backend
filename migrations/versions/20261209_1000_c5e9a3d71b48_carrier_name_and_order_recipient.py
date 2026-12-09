"""carrier name on delivery methods; recipient and carrier snapshot on orders

Old orders keep NULL in all three order columns: NULL recipient means "the account owner".

Revision ID: c5e9a3d71b48
Revises: b8d4f2a61c35
Create Date: 2026-12-09 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "c5e9a3d71b48"
down_revision: Union[str, Sequence[str], None] = "b8d4f2a61c35"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("delivery_methods", sa.Column("carrier_name", sa.String(length=100), nullable=True))
    op.add_column("orders", sa.Column("delivery_carrier_name", sa.String(length=100), nullable=True))
    op.add_column("orders", sa.Column("recipient_name", sa.String(length=100), nullable=True))
    op.add_column("orders", sa.Column("recipient_phone", sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column("orders", "recipient_phone")
    op.drop_column("orders", "recipient_name")
    op.drop_column("orders", "delivery_carrier_name")
    op.drop_column("delivery_methods", "carrier_name")
