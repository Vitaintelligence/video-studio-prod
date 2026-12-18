"""billing: purchases, credit ledger + cached balance, apple notifications, session revocations

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-18
"""
import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "credit_ledger",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(16), nullable=False),
        sa.Column("ref", sa.String(128), nullable=True),
        sa.Column("idempotency_key", sa.String(255), nullable=False, unique=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_credit_ledger_user_created", "credit_ledger", ["user_id", "created_at"])
    op.create_table(
        "user_credit_balance",
        sa.Column("user_id", sa.String(128), primary_key=True),
        sa.Column("balance", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "purchases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("original_transaction_id", sa.String(64), nullable=False, unique=True),
        sa.Column("transaction_id", sa.String(64), nullable=False),
        sa.Column("product_id", sa.String(128), nullable=False),
        sa.Column("plan_id", sa.String(64), nullable=True),
        sa.Column("tier", sa.String(16), nullable=True),
        sa.Column("environment", sa.String(16), nullable=False),
        sa.Column("purchase_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_ms", sa.BigInteger(), nullable=True),
        sa.Column("revocation_date", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revocation_reason", sa.Integer(), nullable=True),
        sa.Column("will_renew", sa.Boolean(), nullable=False),
        sa.Column("in_billing_retry", sa.Boolean(), nullable=False),
        sa.Column("grace_period_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_notification_type", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_purchases_user", "purchases", ["user_id"])
    op.create_table(
        "apple_notifications",
        sa.Column("notification_uuid", sa.String(64), primary_key=True),
        sa.Column("notification_type", sa.String(64), nullable=False),
        sa.Column("subtype", sa.String(64), nullable=True),
        sa.Column("environment", sa.String(16), nullable=True),
        sa.Column("original_transaction_id", sa.String(64), nullable=True),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "session_revocations",
        sa.Column("user_id", sa.String(128), primary_key=True),
        sa.Column("revoked_before", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("session_revocations")
    op.drop_table("apple_notifications")
    op.drop_index("ix_purchases_user", table_name="purchases")
    op.drop_table("purchases")
    op.drop_table("user_credit_balance")
    op.drop_index("ix_credit_ledger_user_created", table_name="credit_ledger")
    op.drop_table("credit_ledger")
