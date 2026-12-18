from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from server.db.base import Base
from server.db.models.generation import JSONType, utcnow


class UgcProduct(Base):
    """A product the user is making an ad for. Belongs to the user; removed by DELETE /v1/me.
    Photos are Asset rows (purpose=product_photo) so they share upload storage and account deletion."""

    __tablename__ = "ugc_products"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    facts: Mapped[list[str]] = mapped_column(JSONType, nullable=False, default=list)
    data: Mapped[dict[str, Any]] = mapped_column(JSONType, nullable=False, default=dict)  # brand, price, currency, ...
    photo_asset_ids: Mapped[list[str]] = mapped_column(JSONType, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (Index("ix_ugc_products_user_created", "user_id", "created_at"),)


class UgcScript(Base):
    __tablename__ = "ugc_scripts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    product_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("ugc_products.id", ondelete="CASCADE"), nullable=False)
    angle: Mapped[str] = mapped_column(String(32), nullable=False)
    length_s: Mapped[int] = mapped_column(Integer, nullable=False)
    tone: Mapped[str] = mapped_column(String(16), nullable=False)
    sentences: Mapped[list[str]] = mapped_column(JSONType, nullable=False, default=list)
    blocked: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    __table_args__ = (Index("ix_ugc_scripts_user_product", "user_id", "product_id"),)
