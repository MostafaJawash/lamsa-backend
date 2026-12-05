"""best seller pins: admin-curated products shown first in the best-sellers list

Revision ID: a3c7e1b94d20
Revises: 6f6b2d3c4a51
Create Date: 2026-12-05 10:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a3c7e1b94d20"
down_revision: Union[str, Sequence[str], None] = "6f6b2d3c4a51"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "best_seller_pins",
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP"), nullable=False),
        sa.CheckConstraint("`rank` > 0", name=op.f("ck_best_seller_pins_rank_positive")),
        sa.ForeignKeyConstraint(
            ["product_id"], ["products.id"], name=op.f("fk_best_seller_pins_product_id_products"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("product_id", name=op.f("pk_best_seller_pins")),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
        mysql_engine="InnoDB",
    )
    op.create_index(op.f("ix_best_seller_pins_rank"), "best_seller_pins", ["rank"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_best_seller_pins_rank"), table_name="best_seller_pins")
    op.drop_table("best_seller_pins")
