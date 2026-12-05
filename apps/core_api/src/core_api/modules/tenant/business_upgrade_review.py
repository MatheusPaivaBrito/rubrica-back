from datetime import datetime
from hashlib import sha256
from secrets import token_urlsafe
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import Boolean, DateTime, ForeignKey, String, Uuid, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column

from core_api.infrastructure.database.connection import BaseEntity, SessionLocal
from core_api.modules.billing.billing_entity import BillingAccountEntity
from core_api.modules.billing.plan_catalog import PROFESSIONAL, TEAM
from core_api.modules.signature_request.workflow_service import WorkflowError
from core_api.modules.tenant.tenant_entity import TenantEntity, TenantMemberEntity
from core_api.modules.tenant.tenant_identity import InvalidBusinessIdentifierError, protect_cnpj, protect_company_identifier
from core_api.modules.tenant.tenant_schema import TenantBusinessConversion
from core_api.modules.tenant.tenant_service import billing_currency_for_country, tenant_service
from shared_kernel.identity_documents import COMPANY_DOCUMENT_TYPES
from shared_kernel.time.datetime_service import DateTimeService


class BusinessUpgradeReviewEntity(BaseEntity):
    __tablename__ = "business_upgrade_reviews"

    tenant_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("tenants.id"))
    is_branch: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    business_tenant_id: Mapped[UUID | None] = mapped_column(Uuid, ForeignKey("tenants.id"), unique=True)
    requested_by: Mapped[str] = mapped_column(String(255))
    legal_name: Mapped[str] = mapped_column(String(240))
    cnpj_encrypted: Mapped[str | None] = mapped_column(String(512))
    cnpj_lookup: Mapped[str] = mapped_column(String(64))
    cnpj_masked: Mapped[str] = mapped_column(String(40))
    registration_country: Mapped[str] = mapped_column(String(2), server_default="BR", nullable=False)
    registration_type: Mapped[str] = mapped_column(String(32), server_default="BR_CNPJ", nullable=False)
    use_parent_registration: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), nullable=False)
    status: Mapped[str] = mapped_column(String(16))
    reviewed_by: Mapped[str | None] = mapped_column(String(255))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BusinessUpgradeReviewRead(BaseModel):
    id: UUID
    legal_name: str
    cnpj_masked: str
    registration_country: str = "BR"
    registration_type: str = "BR_CNPJ"
    use_parent_registration: bool = False
    status: Literal["pending", "approved", "rejected"]
    business_tenant_id: UUID | None = None
    workspace_active: bool = False
    workspace_closed: bool = False
    member_count: int = 0


def request_review(
    tenant_id: UUID, payload: TenantBusinessConversion, subject: str, *, branch: bool = False
) -> BusinessUpgradeReviewRead:
    with SessionLocal.begin() as db:
        tenant_service.require_role(db, tenant_id, subject, {"admin"}, allow_over_limit=True)
        tenant = db.scalar(select(TenantEntity).where(
            TenantEntity.id == tenant_id, TenantEntity.deleted_at.is_(None)
        ).with_for_update())
        if branch:
            require_branch_plan(db, tenant)
        elif tenant is None or tenant.kind != "personal":
            raise WorkflowError("Request a new business workspace from your personal workspace", 409)
        name = payload.legal_name.strip()
        if len(name) < 2:
            raise WorkflowError("Enter the legal name of the business", 422)
        if payload.cnpj and (payload.registration_value or payload.use_parent_registration or payload.registration_country not in (None, "BR")):
            raise WorkflowError("Provide a single business identifier", 422)
        country = payload.registration_country or ("BR" if payload.cnpj else tenant.registration_country or tenant.country_code)
        inherited = payload.use_parent_registration
        if branch and country != tenant.registration_country:
            raise WorkflowError("Use the headquarters country for this branch", 422)
        if inherited:
            if not branch or payload.registration_value or not tenant.registration_value_encrypted or not tenant.registration_lookup_hmac:
                raise WorkflowError("An approved headquarters identifier is required", 422)
            country = tenant.registration_country
            if country == "BR":
                raise WorkflowError("Enter the Brazilian branch CNPJ", 422)
            encrypted, masked = None, tenant.registration_masked
            # This key deduplicates requests for the same unit name, not company identities.
            lookup = sha256(f"parent-registration:{tenant.id}:{name.casefold()}".encode()).hexdigest()
        else:
            value = payload.registration_value or payload.cnpj
            if country not in COMPANY_DOCUMENT_TYPES or not value:
                raise WorkflowError("Enter the business identifier for the selected country", 422)
            try:
                encrypted, lookup, masked = protect_cnpj(value) if country == "BR" else protect_company_identifier(country, value)
            except InvalidBusinessIdentifierError as exc:
                raise WorkflowError(str(exc), 422) from exc
        if not inherited and db.scalar(select(TenantEntity.id).where(
            TenantEntity.registration_lookup_hmac == lookup, TenantEntity.deleted_at.is_(None)
        ).limit(1)) is not None:
            raise WorkflowError("Request access from the administrator of the existing business workspace", 409)
        query = select(BusinessUpgradeReviewEntity).where(
            BusinessUpgradeReviewEntity.tenant_id == tenant_id,
            BusinessUpgradeReviewEntity.is_branch.is_(branch),
        )
        if branch:
            query = query.where(BusinessUpgradeReviewEntity.cnpj_lookup == lookup)
        review = db.scalar(query.with_for_update())
        if review is not None and review.status != "rejected":
            if review.cnpj_lookup != lookup or review.legal_name != name:
                raise WorkflowError("A different business review is already open", 409)
            return BusinessUpgradeReviewRead.model_validate(review, from_attributes=True)
        if review is None:
            review = BusinessUpgradeReviewEntity(tenant_id=tenant_id, is_branch=branch)
            db.add(review)
        review.requested_by = subject.strip().lower()
        review.legal_name = name
        review.cnpj_encrypted = encrypted
        review.cnpj_lookup = lookup
        review.cnpj_masked = masked
        review.registration_country = country
        review.registration_type = COMPANY_DOCUMENT_TYPES[country]
        review.use_parent_registration = inherited
        review.status = "pending"
        review.reviewed_by = None
        review.reviewed_at = None
        db.flush()
        tenant_service._audit(db, tenant_id, subject, "tenant.business_upgrade_requested", {
            "review_id": str(review.id),
        })
        return BusinessUpgradeReviewRead.model_validate(review, from_attributes=True)


def read_review(tenant_id: UUID, subject: str) -> BusinessUpgradeReviewRead | None:
    with SessionLocal() as db:
        tenant_service.require_role(db, tenant_id, subject, {"admin"}, allow_over_limit=True)
        review = db.scalar(select(BusinessUpgradeReviewEntity).where(
            BusinessUpgradeReviewEntity.tenant_id == tenant_id,
            BusinessUpgradeReviewEntity.requested_by == subject.strip().lower(),
            BusinessUpgradeReviewEntity.is_branch.is_(False),
        ))
        return BusinessUpgradeReviewRead.model_validate(review, from_attributes=True) if review else None


def record_decision(review_id: UUID, decision: Literal["approved", "rejected"], operator: str) -> None:
    try:
        with SessionLocal.begin() as db:
            review = db.scalar(select(BusinessUpgradeReviewEntity).where(
                BusinessUpgradeReviewEntity.id == review_id
            ).with_for_update())
            if review is None or review.status != "pending":
                raise WorkflowError("Pending business review was not found", 404)
            if decision == "approved" and not review.use_parent_registration and db.scalar(select(TenantEntity.id).where(
                TenantEntity.registration_lookup_hmac == review.cnpj_lookup,
                TenantEntity.deleted_at.is_(None),
            ).limit(1)) is not None:
                raise WorkflowError("The identifier already belongs to a business workspace", 409)
            review.status = decision
            review.reviewed_by = operator
            review.reviewed_at = DateTimeService.utc_now()
            tenant_service._audit(db, review.tenant_id, operator, "tenant.business_upgrade_reviewed", {
                "review_id": str(review.id), "decision": decision,
            })
    except IntegrityError as exc:
        raise WorkflowError("The identifier already has an approved business review", 409) from exc


def require_branch_plan(db, tenant: TenantEntity | None) -> str:
    if tenant is None or tenant.kind != "business" or tenant.parent_workspace_id is not None or tenant.status != "active" or tenant.workspace_closed_at is not None:
        raise WorkflowError("Branches require an active root business workspace", 409)
    account = db.scalar(select(BillingAccountEntity).where(
        BillingAccountEntity.tenant_id == tenant.id,
        BillingAccountEntity.deleted_at.is_(None),
    ).with_for_update())
    if account is None or account.status != "active" or account.current_product_code not in {PROFESSIONAL, TEAM}:
        raise WorkflowError("Branches require an active Professional or Team subscription", 409)
    return account.current_product_code


def list_branch_reviews(tenant_id: UUID, subject: str) -> list[BusinessUpgradeReviewRead]:
    with SessionLocal() as db:
        tenant_service.require_role(db, tenant_id, subject, {"admin"}, allow_over_limit=True)
        member_count = select(func.count(TenantMemberEntity.id)).where(
            TenantMemberEntity.tenant_id == TenantEntity.id,
            TenantMemberEntity.status.notin_(("offboarded", "pending")),
            TenantMemberEntity.deleted_at.is_(None),
        ).correlate(TenantEntity).scalar_subquery()
        reviews = db.execute(select(BusinessUpgradeReviewEntity, TenantEntity.status, TenantEntity.workspace_closed_at, member_count).outerjoin(
            TenantEntity, TenantEntity.id == BusinessUpgradeReviewEntity.business_tenant_id,
        ).where(
            BusinessUpgradeReviewEntity.tenant_id == tenant_id,
            BusinessUpgradeReviewEntity.is_branch.is_(True),
        ).order_by(BusinessUpgradeReviewEntity.created_at))
        return [
            BusinessUpgradeReviewRead.model_validate(review, from_attributes=True).model_copy(
                update={
                    "workspace_active": workspace_status == "active" and closed_at is None,
                    "workspace_closed": closed_at is not None,
                    "member_count": count,
                }
            )
            for review, workspace_status, closed_at, count in reviews
        ]


def prepare_business_checkout(source_id: UUID, subject: str, *, branch_review_id: UUID | None = None) -> UUID:
    with SessionLocal.begin() as db:
        actor = tenant_service.require_role(db, source_id, subject, {"admin"}, allow_over_limit=True)
        source = db.get(TenantEntity, source_id, with_for_update=True)
        if source is None or source.deleted_at is not None:
            raise WorkflowError("Workspace not found", 404)
        if branch_review_id is not None:
            require_branch_plan(db, source)
        elif source.kind == "business":
            return source.id
        query = select(BusinessUpgradeReviewEntity).where(
            BusinessUpgradeReviewEntity.tenant_id == source_id,
            BusinessUpgradeReviewEntity.is_branch.is_(branch_review_id is not None),
        )
        if branch_review_id is not None:
            query = query.where(BusinessUpgradeReviewEntity.id == branch_review_id)
        review = db.scalar(query.with_for_update())
        if review is None or review.status != "approved" or (branch_review_id is None and review.requested_by != subject.strip().lower()):
            raise WorkflowError(
                "The business registration must be approved before checkout",
                409,
                code="business_review_required",
            )
        if review.business_tenant_id is not None:
            existing = db.get(TenantEntity, review.business_tenant_id)
            if existing is None or existing.deleted_at is not None:
                raise WorkflowError("The approved workspace needs operator review", 409)
            if existing.status != "pending_billing":
                raise WorkflowError("Use the business workspace to manage this subscription", 409)
            return existing.id
        country = review.registration_country or "BR"
        inherited = review.use_parent_registration
        if inherited and (branch_review_id is None or source.registration_country != country or not source.registration_lookup_hmac):
            raise WorkflowError("The headquarters identifier needs operator review", 409)
        if not inherited and db.scalar(select(TenantEntity.id).where(
            TenantEntity.registration_lookup_hmac == review.cnpj_lookup,
            TenantEntity.deleted_at.is_(None),
        ).limit(1)) is not None:
            raise WorkflowError("Request access from the administrator of the existing business workspace", 409)
        business = TenantEntity(
            name=review.legal_name[:160],
            legal_name=source.legal_name if inherited else review.legal_name,
            slug=token_urlsafe(18),
            status="pending_billing",
            kind="business",
            parent_workspace_id=source.id if branch_review_id is not None else None,
            country_code=country,
            default_locale=source.default_locale,
            timezone=source.timezone,
            currency=billing_currency_for_country(country),
            registration_country=country,
            registration_type=source.registration_type if inherited else review.registration_type,
            registration_value_encrypted=None if inherited else review.cnpj_encrypted,
            registration_lookup_hmac=None if inherited else review.cnpj_lookup,
            registration_masked=source.registration_masked if inherited else review.cnpj_masked,
            registration_verification_status="format_valid",
            registration_source="parent_workspace" if inherited else "manual_review",
        )
        db.add(business)
        db.flush()
        if branch_review_id is None:
            db.add(TenantMemberEntity(
                tenant_id=business.id,
                auth_user_id=subject.strip().lower(),
                auth_user_uuid=actor.auth_user_uuid,
                role="admin",
                status="pending",
            ))
        db.add(BillingAccountEntity(tenant_id=business.id, status="not_configured"))
        review.business_tenant_id = business.id
        tenant_service._audit(db, business.id, subject, "tenant.business_checkout_prepared", {
            "review_id": str(review.id),
        })
        return business.id


def activate_paid_business_workspace(db, tenant_id: UUID) -> None:
    business = db.get(TenantEntity, tenant_id, with_for_update=True)
    if business is None or business.status != "pending_billing" or business.deleted_at is not None:
        return
    member = db.scalar(select(TenantMemberEntity).where(
        TenantMemberEntity.tenant_id == tenant_id,
        TenantMemberEntity.role == "admin",
        TenantMemberEntity.status == "pending",
        TenantMemberEntity.deleted_at.is_(None),
    ).with_for_update())
    if member is None and business.parent_workspace_id is None:
        raise WorkflowError("Pending business administrator was not found", 500)
    business.status = "active"
    if member is not None:
        member.status = "active"
        member.joined_at = DateTimeService.utc_now()
    tenant_service._audit(db, tenant_id, "stripe", "tenant.business_workspace_activated", {})
