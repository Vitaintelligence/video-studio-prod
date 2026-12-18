"""Billing tables: purchases (App Store subscriptions), the append-only credit ledger and its cached balance,
processed App Store Server Notifications, and device-session revocations (DELETE /v1/me).

The ledger is append-only: rows are never updated or deleted, except that DELETE /v1/me rewrites ``user_id`` (and the
one idempotency key that embeds it) to an anonymous id so accounting rows survive without identifying the user.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from server.db.base import Base
from server.db.models.generation import utcnow


class CreditLedger(Base):
    __tablename__ = "credit_ledger"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(16), nullable=False)  # grant_period|reserve|refund|settle|admin
    ref: Mapped[str | None] = mapped_column(String(128), nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)  # internal only; never returned to clients
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (Index("ix_credit_ledger_user_created", "user_id", "created_at"),)


class UserCreditBalance(Base):
    """Cached SUM(credit_ledger.delta) per user, updated in the same transaction as every ledger row."""

    __tablename__ = "user_credit_balance"

    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    balance: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)


class Purchase(Base):
    """One row per App Store subscription (``original_transaction_id``), holding its latest known transaction."""

    __tablename__ = "purchases"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    original_transaction_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    transaction_id: Mapped[str] = mapped_column(String(64), nullable=False)
    product_id: Mapped[str] = mapped_column(String(128), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    purchase_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # exact Apple value (grant key)
    revocation_date: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revocation_reason: Mapped[int | None] = mapped_column(Integer, nullable=True)
    will_renew: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    in_billing_retry: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    grace_period_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_notification_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow, onupdate=utcnow)

    __table_args__ = (Index("ix_purchases_user", "user_id"),)


class AppleNotification(Base):
    """Processed App Store Server Notifications V2, keyed by notificationUUID (idempotency)."""

    __tablename__ = "apple_notifications"

    notification_uuid: Mapped[str] = mapped_column(String(64), primary_key=True)
    notification_type: Mapped[str] = mapped_column(String(64), nullable=False)
    subtype: Mapped[str | None] = mapped_column(String(64), nullable=True)
    environment: Mapped[str | None] = mapped_column(String(16), nullable=True)
    original_transaction_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)  # handled|ignored|unmatched|unknown_product
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)


class SessionRevocation(Base):
    """Device-session tokens for ``user_id`` issued at or before ``revoked_before`` (epoch seconds) are rejected."""

    __tablename__ = "session_revocations"

    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    revoked_before: Mapped[int] = mapped_column(BigInteger, nullable=False)
