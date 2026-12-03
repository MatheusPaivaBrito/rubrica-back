from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from core_api.infrastructure.database.connection import BaseEntity


class BillingAccountEntity(BaseEntity):
    __tablename__ = "billing_accounts"

    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, unique=True, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="not_configured", index=True)
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    provider_customer_id: Mapped[str | None] = mapped_column(String(160), nullable=True, unique=True)
    provider_subscription_id: Mapped[str | None] = mapped_column(
        String(160), nullable=True, unique=True
    )
    current_product_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    contracted_seats: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default="1",
    )
    extra_documents: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    legacy_seat_documents: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    pending_extra_documents: Mapped[int | None] = mapped_column(Integer)
    pending_product_code: Mapped[str | None] = mapped_column(String(80))
    pending_contracted_seats: Mapped[int | None] = mapped_column(Integer)
    pending_change_kind: Mapped[str | None] = mapped_column(String(24))
    pending_change_effective_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    pending_provider_invoice_id: Mapped[str | None] = mapped_column(String(160))
    current_period_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    cancels_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    grace_period_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_provider_event_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    free_signatures_limit: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5,
        server_default="5",
    )
    signatures_used: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    files_uploaded_in_period: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    usage_period_starts_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    complimentary_lifetime: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="false",
    )
    complimentary_granted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    complimentary_granted_by: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )
    complimentary_grant_reason: Mapped[str | None] = mapped_column(
        String(500),
        nullable=True,
    )


class BillingEventEntity(BaseEntity):
    __tablename__ = "billing_events"
    __table_args__ = (UniqueConstraint("provider", "provider_event_id", name="uq_billing_event_provider_id"),)

    tenant_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_event_id: Mapped[str] = mapped_column(String(240), nullable=False)
    event_type: Mapped[str] = mapped_column(String(80), nullable=False, index=True)
    resource_id: Mapped[str] = mapped_column(String(160), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_sanitized: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False, default=dict)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="received")
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(120), nullable=True)


class BillingPaymentEntity(BaseEntity):
    __tablename__ = "billing_payments"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_payment_id",
            name="uq_billing_payment_provider_id",
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    provider_payment_id: Mapped[str] = mapped_column(String(160), nullable=False)
    provider_subscription_id: Mapped[str | None] = mapped_column(String(160))
    provider_event_id: Mapped[str] = mapped_column(String(240), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    amount_due_minor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    amount_paid_minor: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    period_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    period_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
