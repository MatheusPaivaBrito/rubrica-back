from typing import Literal
from fastapi import APIRouter, Depends, Header, Request, status
from starlette.concurrency import run_in_threadpool
from uuid import UUID

from core_api.infrastructure.auth_context import AuthContext, require_permission
from core_api.modules.billing.billing_schema import (
    BillingAccountRead,
    MemberDocumentAllowanceRead,
    BillingBranchCheckoutCreate,
    BillingCapacityChangeRead,
    BillingCapacityConfirm,
    BillingCapacityQuoteCreate,
    BillingCapacityQuoteRead,
    BillingCapacityRead,
    BillingPlanPriceRead,
    BillingCheckoutRead,
    BillingCheckoutCreate,
    BillingPortalRead,
    BillingPlanChangeCreate,
    BillingSeatQuoteCreate,
    BillingSeatQuoteRead,
    BillingSeatChangeCreate,
    BillingSeatChangeRead,
    BillingPaymentRead,
    BillingWebhookRead,
)
from core_api.modules.billing.billing_service import billing_service
from core_api.modules.billing.capacity_service import confirm_capacity, current_capacity, quote_capacity, retry_capacity_payment


router = APIRouter(prefix="/billing", tags=["billing"])


@router.get("/tenants/{tenant_id}/capacity", response_model=BillingCapacityRead)
def read_capacity(
    tenant_id: UUID, context: AuthContext = Depends(require_permission("documents:read")),
) -> BillingCapacityRead:
    return current_capacity(tenant_id, context.subject)


@router.post("/tenants/{tenant_id}/capacity/quote", response_model=BillingCapacityQuoteRead)
def preview_capacity(
    tenant_id: UUID, payload: BillingCapacityQuoteCreate,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingCapacityQuoteRead:
    return quote_capacity(tenant_id, context.subject, payload)


@router.post("/tenants/{tenant_id}/capacity/confirm", response_model=BillingCapacityChangeRead)
def purchase_capacity(
    tenant_id: UUID, payload: BillingCapacityConfirm,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingCapacityChangeRead:
    return confirm_capacity(tenant_id, context.subject, payload.token)


@router.post("/tenants/{tenant_id}/capacity/retry-payment", response_model=BillingCapacityChangeRead)
def retry_addon_payment(
    tenant_id: UUID, context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingCapacityChangeRead:
    return retry_capacity_payment(tenant_id, context.subject)


@router.get("/tenants/{tenant_id}/payments", response_model=list[BillingPaymentRead])
async def list_payments(
    tenant_id: UUID,
    context: AuthContext = Depends(require_permission("documents:read")),
) -> list[BillingPaymentRead]:
    return billing_service.payments(tenant_id, context.subject)


@router.get("/tenants/{tenant_id}/plan-prices", response_model=list[BillingPlanPriceRead])
def list_plan_prices(
    tenant_id: UUID,
    business_country: Literal["BR", "US", "PT", "ES", "JP"] | None = None,
    context: AuthContext = Depends(require_permission("documents:read")),
) -> list[BillingPlanPriceRead]:
    return billing_service.plan_prices(tenant_id, context.subject, business_country=business_country)


@router.get("/tenants/{tenant_id}/document-allowance", response_model=MemberDocumentAllowanceRead)
def read_document_allowance(
    tenant_id: UUID, context: AuthContext = Depends(require_permission("documents:read")),
) -> MemberDocumentAllowanceRead:
    return billing_service.member_document_allowance(tenant_id, context.subject)


@router.get("/tenants/{tenant_id}/account", response_model=BillingAccountRead)
async def get_account(tenant_id: UUID, context: AuthContext = Depends(require_permission("documents:read"))) -> BillingAccountRead:
    return billing_service.account(tenant_id, context.subject)


@router.post("/tenants/{tenant_id}/account", response_model=BillingAccountRead, status_code=status.HTTP_201_CREATED)
async def initialize_account(tenant_id: UUID, context: AuthContext = Depends(require_permission("documents:write"))) -> BillingAccountRead:
    return billing_service.initialize(tenant_id, context.subject)


@router.post("/tenants/{tenant_id}/account/sync", response_model=BillingAccountRead)
def synchronize_account(
    tenant_id: UUID,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingAccountRead:
    return billing_service.synchronize_account(tenant_id, context.subject)


@router.post("/tenants/{tenant_id}/checkout", response_model=BillingCheckoutRead)
def create_checkout(
    tenant_id: UUID,
    payload: BillingCheckoutCreate,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingCheckoutRead:
    return billing_service.create_checkout(tenant_id, context.subject, payload.product_code, payload.billing_interval)


@router.post("/tenants/{tenant_id}/branches/{review_id}/checkout", response_model=BillingCheckoutRead)
def create_branch_checkout(
    tenant_id: UUID,
    review_id: UUID,
    payload: BillingBranchCheckoutCreate | None = None,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingCheckoutRead:
    return billing_service.create_checkout(
        tenant_id, context.subject, "rubrica_team", "month", branch_review_id=review_id,
        branch_price=payload.confirmed_price if payload else None,
    )


@router.post("/tenants/{tenant_id}/subscription-management", response_model=BillingPortalRead)
def open_subscription_management(
    tenant_id: UUID,
    update_card: bool = False,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingPortalRead:
    return billing_service.open_subscription_management(tenant_id, context.subject, update_card=update_card)


@router.post("/tenants/{tenant_id}/portal", response_model=BillingPortalRead)
def create_portal(
    tenant_id: UUID,
    payload: BillingPlanChangeCreate,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingPortalRead:
    return billing_service.create_portal(tenant_id, context.subject, payload.product_code, payload.billing_interval)


@router.post(
    "/tenants/{tenant_id}/seat-quote", response_model=BillingSeatQuoteRead
)
async def quote_seats(
    tenant_id: UUID,
    payload: BillingSeatQuoteCreate,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingSeatQuoteRead:
    return billing_service.quote_seats(
        tenant_id,
        context.subject,
        payload.target_seats,
        payload.billing_interval,
    )


@router.post(
    "/tenants/{tenant_id}/seat-change", response_model=BillingSeatChangeRead
)
def change_seats(
    tenant_id: UUID,
    payload: BillingSeatChangeCreate,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> BillingSeatChangeRead:
    return billing_service.change_seats(
        tenant_id,
        context.subject,
        payload.target_seats,
        payload.billing_interval,
    )


@router.post("/webhooks/stripe", response_model=BillingWebhookRead)
async def stripe_webhook(
    request: Request,
    stripe_signature: str = Header(alias="Stripe-Signature"),
) -> BillingWebhookRead:
    payload = await request.body()
    return await run_in_threadpool(billing_service.receive_webhook, payload, stripe_signature)
