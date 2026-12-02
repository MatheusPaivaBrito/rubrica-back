from datetime import datetime
from uuid import UUID

from sqlalchemy import Boolean, JSON, text, DateTime, ForeignKey, ForeignKeyConstraint, Integer, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from core_api.infrastructure.database.connection import BaseEntity


class SignatureRequestEntity(BaseEntity):
    __tablename__ = "signature_requests"
    __table_args__ = (
        UniqueConstraint("id", "document_id", name="uq_signature_requests_id_document"),
        ForeignKeyConstraint(
            ["parent_request_id", "document_id"], ["signature_requests.id", "signature_requests.document_id"],
            name="fk_signature_requests_parent_document",
        ),
    )

    document_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("documents.id", ondelete="RESTRICT"), index=True)
    document_version: Mapped[int]
    document_sha256: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(20), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_by: Mapped[str] = mapped_column(String(255), index=True)
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    signing_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    signing_token_nonce: Mapped[str | None] = mapped_column(String(64), unique=True)
    signature_mode: Mapped[str] = mapped_column(String(30), nullable=False, default="evidence", server_default="evidence")
    issuer_snapshot: Mapped[dict[str, object] | None] = mapped_column(JSON)
    stamp_placements: Mapped[list[dict[str, object]] | None] = mapped_column(JSON)
    stamp_customization_snapshot: Mapped[dict[str, object] | None] = mapped_column(JSON)
    parent_request_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("signature_requests.id", ondelete="RESTRICT"), unique=True, index=True)
    round_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    reopened_reason: Mapped[str | None] = mapped_column(String(500))
    reopened_by: Mapped[str | None] = mapped_column(String(255), index=True)
    reopened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    base_artifact_storage_key: Mapped[str | None] = mapped_column(String(255))
    base_artifact_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    preserved_signature_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class SignerEntity(BaseEntity):
    __tablename__ = "signers"
    __table_args__ = (
        UniqueConstraint("signature_request_id", "auth_user_id"),
        UniqueConstraint("id", "signature_request_id", name="uq_signers_id_request"),
    )

    signature_request_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("signature_requests.id", ondelete="RESTRICT"), index=True)
    auth_user_id: Mapped[str] = mapped_column(String(255), index=True)
    name: Mapped[str] = mapped_column(String(180))
    email: Mapped[str] = mapped_column(String(254), index=True)
    preferred_locale: Mapped[str] = mapped_column(
        String(10), nullable=False, default="en", server_default="en"
    )
    signing_token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    token_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    link_revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(20), index=True)
    signed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    participant_role: Mapped[str] = mapped_column(String(32), nullable=False, default="external_signer", server_default="external_signer", index=True)
    represented_tenant_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("tenants.id", ondelete="RESTRICT"), index=True)
    allow_workspace_choice: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    representation_snapshot: Mapped[dict[str, object] | None] = mapped_column(JSON)
    signature_mode: Mapped[str] = mapped_column(String(30), nullable=False, default="evidence", server_default="evidence")


class SignatureEntity(BaseEntity):
    __tablename__ = "signatures"
    __table_args__ = (
        ForeignKeyConstraint(
            ["signer_id", "signature_request_id"], ["signers.id", "signers.signature_request_id"],
            name="fk_signatures_signer_request",
        ),
        UniqueConstraint("signature_request_id", "signer_id"),
        UniqueConstraint("signature_request_id", "auth_user_id"),
    )

    signature_request_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("signature_requests.id", ondelete="RESTRICT"), index=True)
    signer_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("signers.id", ondelete="RESTRICT"), index=True)
    auth_user_id: Mapped[str] = mapped_column(String(255), index=True)
    document_sha256: Mapped[str] = mapped_column(String(64))
    signed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    evidence_json: Mapped[dict[str, object]] = mapped_column(JSON)
    evidence_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    artifact_storage_key: Mapped[str | None] = mapped_column(String(255), unique=True)
    artifact_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    trusted_timestamp_json: Mapped[dict[str, object] | None] = mapped_column(JSON)


class SignatureOperationEntity(BaseEntity):
    __tablename__ = "signature_operations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["signer_id", "signature_request_id"], ["signers.id", "signers.signature_request_id"],
            name="fk_signature_operations_signer_request",
        ),
        UniqueConstraint("signature_request_id", "signer_id"),
    )

    signature_request_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("signature_requests.id", ondelete="RESTRICT"),
        index=True,
    )
    signer_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), ForeignKey("signers.id", ondelete="RESTRICT"), index=True
    )
    auth_user_id: Mapped[str] = mapped_column(String(255), index=True)
    status: Mapped[str] = mapped_column(String(24), index=True)
    document_version: Mapped[int]
    document_sha256: Mapped[str] = mapped_column(String(64))
    expected_signature_count: Mapped[int]
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    evidence_json: Mapped[dict[str, object]] = mapped_column(JSON)
    evidence_sha256: Mapped[str] = mapped_column(String(64), index=True)
    artifact_storage_key: Mapped[str | None] = mapped_column(String(255), unique=True)
    artifact_sha256: Mapped[str | None] = mapped_column(String(64), index=True)
    trusted_timestamp_json: Mapped[dict[str, object] | None] = mapped_column(JSON)
    error_code: Mapped[str | None] = mapped_column(String(64), index=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AuditEventEntity(BaseEntity):
    __tablename__ = "audit_events"

    signature_request_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("signature_requests.id", ondelete="RESTRICT"), index=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    actor_type: Mapped[str] = mapped_column(String(30))
    actor_id: Mapped[str] = mapped_column(String(255), index=True)
    action: Mapped[str] = mapped_column(String(100), index=True)
    entity_type: Mapped[str] = mapped_column(String(60), index=True)
    entity_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), index=True)
    correlation_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), index=True)
    metadata_sanitized: Mapped[dict[str, object]] = mapped_column(JSON)
