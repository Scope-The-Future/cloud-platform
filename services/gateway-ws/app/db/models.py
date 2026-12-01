"""SQLAlchemy models for gateway-ws."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import INET, TIMESTAMP, UUID as PostgreSQLUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """SQLAlchemy declarative base."""


class Point(Base):
    """Provisioning state for one restaurant point."""

    __tablename__ = "points"
    __table_args__ = (
        CheckConstraint(
            "status IN ('registered','code_issued','provisioned','active')",
            name="points_status_check",
        ),
        UniqueConstraint("name", "address", name="points_name_address_uq"),
    )

    point_id: Mapped[UUID] = mapped_column(PostgreSQLUUID(as_uuid=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    address: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    code_hash: Mapped[str | None] = mapped_column(Text)
    code_expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    code_used_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    code_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    activation_token_hash: Mapped[str | None] = mapped_column(Text)
    activation_expires_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    activated_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    wg_public_key: Mapped[str | None] = mapped_column(Text)
    vpn_ip: Mapped[str | None] = mapped_column(INET, unique=True)
    created_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
