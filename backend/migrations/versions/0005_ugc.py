"""ugc_products + ugc_scripts (create flow: product -> script)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-18
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "ugc_products",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("note", sa.String(200), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("facts", JSON, nullable=False),
        sa.Column("data", JSON, nullable=False),
        sa.Column("photo_asset_ids", JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_ugc_products_user_created", "ugc_products", ["user_id", "created_at"])
    op.create_table(
        "ugc_scripts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("product_id", sa.Uuid(), sa.ForeignKey("ugc_products.id", ondelete="CASCADE"), nullable=False),
        sa.Column("angle", sa.String(32), nullable=False),
        sa.Column("length_s", sa.Integer(), nullable=False),
        sa.Column("tone", sa.String(16), nullable=False),
        sa.Column("sentences", JSON, nullable=False),
        sa.Column("blocked", JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_ugc_scripts_user_product", "ugc_scripts", ["user_id", "product_id"])


def downgrade() -> None:
    op.drop_index("ix_ugc_scripts_user_product", table_name="ugc_scripts")
    op.drop_table("ugc_scripts")
    op.drop_index("ix_ugc_products_user_created", table_name="ugc_products")
    op.drop_table("ugc_products")
