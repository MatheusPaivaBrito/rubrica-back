import logging
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any
from uuid import UUID

import stripe
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from core_api.infrastructure.database.connection import SessionLocal
from core_api.infrastructure.settings import settings
from core_api.modules.billing.billing_entity import (
    BillingAccountEntity,
    BillingEventEntity,
    BillingPaymentEntity,
)
from core_api.modules.billing.billing_schema import (
    BillingAccountRead,
    MemberDocumentAllowanceRead,
    BillingBranchPriceConfirmation,
    BillingPlanPriceRead,
    BillingCheckoutRead,
    BillingPortalRead,
    BillingPaymentRead,
    BillingSeatQuoteRead,
    BillingSeatChangeRead,
    BillingWebhookRead,
)
from core_api.modules.billing.notification_client import (
    BillingEmailDeliveryError,
    request_billing_email,
)
from core_api.modules.billing.plan_catalog import (
    BUSINESS_REPRESENTATION,
    CUSTOM_STAMP_BRANDING,
    CUSTOM_STAMP_PLACEMENT,
    EMAIL_INVITATIONS,
    SERPROID,
    TEAM_MANAGEMENT,
    TRUSTED_TIMESTAMP,
    account_plan,
    document_limit,
    normalize_product_code,
    normalized_seats,
)
from core_api.modules.billing.providers import billing_provider
from core_api.modules.billing.providers.stripe_provider import StripeBillingProvider
from core_api.modules.billing.providers.protocol import (
    BillingProvider,
    BillingProviderError,
    CheckoutConflictError,
    InvalidWebhookSignatureError,
    ProviderBusinessIdentity,
)
from core_api.modules.signature_request.workflow_service import WorkflowError
from core_api.modules.tenant.business_upgrade_review import (
    activate_paid_business_workspace,
    prepare_business_checkout,
    require_branch_plan,
)
from core_api.modules.document.document_entity import DocumentEntity
from core_api.modules.tenant.tenant_entity import TenantEntity, TenantMemberEntity
from core_api.modules.tenant.tenant_service import billing_currency_for_country, tenant_service
from core_api.observability_metrics import PAYMENT_TECHNICAL_FAILURES
from shared_kernel.time.datetime_service import DateTimeService


logger = logging.getLogger(__name__)
_catalog_workers = ThreadPoolExecutor(max_workers=6, thread_name_prefix="stripe-catalog")


class BillingService:
    PLAN_FILE_LIMITS = {
        "rubrica_base": 20,
        "rubrica_intermediate": 80,
        "rubrica_team": 220,
    }
    BUSINESS_PRODUCT_CODES = frozenset({"rubrica_intermediate", "rubrica_team"})
    PLAN_MEMBER_LIMITS = {"rubrica_intermediate": 3, "rubrica_team": 10}
    BRL_RECURRING_PRICES = {
        "month": {
            "professional": 6990,
            "team": 14990,
            "seat": 1143,
        },
        "year": {
            "professional": 69990,
            "team": 149990,
            "seat": 11429,
        },
    }

    def __init__(self, provider: BillingProvider | None = None) -> None:
        self._provider = provider

    def _get_provider(self) -> BillingProvider:
        try:
            return self._provider or billing_provider()
        except BillingProviderError as exc:
            raise WorkflowError(str(exc), 503) from exc

    def account(self, tenant_id: UUID, subject: str) -> BillingAccountRead:
        return self._account(tenant_id, subject, {"admin"})

    def plan_prices(self, tenant_id: UUID, subject: str, *, business_country: str | None = None) -> list[BillingPlanPriceRead]:
        with SessionLocal() as database:
            tenant_service.require_role(database, tenant_id, subject, {"admin"}, allow_over_limit=True)
            tenant = database.get(TenantEntity, tenant_id)
            is_personal = getattr(tenant, "kind", None) == "personal"
            country = ((getattr(tenant, "registration_country", None) if not is_personal else None)
                       or (tenant.country_code if tenant else "") or "").strip()
            account = (
                database.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id, deleted_at=None))
                if getattr(tenant, "kind", None) == "business" and tenant.parent_workspace_id is None else None
            )
            branch_plan = (
                account.current_product_code if account and account.status == "active"
                and account.current_product_code in self.BUSINESS_PRODUCT_CODES else None
            )
        if not country or settings.BILLING_PROVIDER != "stripe" or not settings.STRIPE_SECRET_KEY:
            return []

        currency = billing_currency_for_country(country)
        company_currency = billing_currency_for_country(business_country) if business_country and is_personal else currency
        provider = StripeBillingProvider()
        requests = []
        for product_code in self.PLAN_FILE_LIMITS:
            plan_currency = company_currency if product_code in self.BUSINESS_PRODUCT_CODES else currency
            for interval in ("month", "year"):
                try:
                    price_id = self._price_for_currency(plan_currency, product_code, interval)
                except WorkflowError:
                    continue
                request = _catalog_workers.submit(provider.catalog_price, price_id)
                requests.append((product_code, interval, plan_currency, request))
        if branch_plan:
            try:
                price_id = self._price_for_branch(currency, branch_plan)
            except WorkflowError:
                pass
            else:
                requests.append(("rubrica_branch", "month", currency, _catalog_workers.submit(provider.catalog_price, price_id)))

        prices = []
        for product_code, interval, currency, request in requests:
            try:
                price = request.result()
            except stripe.StripeError:
                continue
            recurring = price.get("recurring")
            if not isinstance(recurring, Mapping):
                continue
            amount = price.get("unit_amount")
            interval_count = recurring.get("interval_count")
            if (
                price.get("active") is True and price.get("currency") == currency.lower()
                and type(amount) is int and amount >= 0
                and recurring.get("interval") == interval
                and type(interval_count) is int and interval_count == 1
            ):
                prices.append(BillingPlanPriceRead(
                    product_code=product_code, billing_interval=interval,
                    currency=currency, unit_amount=amount,
                ))
        return prices

    def initialize(self, tenant_id: UUID, subject: str) -> BillingAccountRead:
        return self._account(tenant_id, subject, {"admin"})

    def synchronize_account(
        self,
        tenant_id: UUID,
        subject: str,
    ) -> BillingAccountRead:
        provider = self._get_provider()
        notification: tuple[str, object, str | None, str | None] | None = None
        with SessionLocal.begin() as database:
            tenant_service.require_role(database, tenant_id, subject, {"admin"}, allow_over_limit=True)
            account = self._account_entity(database, tenant_id, lock=True)
            if not account.provider_subscription_id:
                raise WorkflowError("Stripe subscription is not configured", 409)
            previous_status = account.status
            previous_product = self._normalize_product_code(
                account.current_product_code
            )
            try:
                resource = provider.retrieve_subscription(
                    account.provider_subscription_id
                )
                business_identity = (
                    provider.retrieve_customer_business_identity(
                        account.provider_customer_id
                    )
                    if account.provider_customer_id
                    and self._product_code(resource) in self.BUSINESS_PRODUCT_CODES
                    else None
                )
            except BillingProviderError as exc:
                raise WorkflowError(str(exc), 502) from exc
            self._apply_event(
                database,
                "customer.subscription.updated",
                resource,
                tenant_id,
                business_identity=business_identity,
            )
            current_product = self._normalize_product_code(
                account.current_product_code
            )
            if current_product != previous_product:
                notification = (
                    f"sync:{account.provider_subscription_id}:{current_product}",
                    resource,
                    previous_status,
                    previous_product,
                )
        if notification is not None:
            event_id, resource, previous_status, previous_product = notification
            try:
                with SessionLocal() as database:
                    self._notify_billing_event(
                        database,
                        event_id,
                        "customer.subscription.updated",
                        tenant_id,
                        resource,
                        previous_status,
                        previous_product,
                    )
            except BillingEmailDeliveryError:
                logger.exception(
                    "Billing plan was synchronized, but its notification could not be delivered",
                    extra={"tenant_id": str(tenant_id), "event_id": event_id},
                )
        return self._account(tenant_id, subject, {"admin"})

    def payments(self, tenant_id: UUID, subject: str) -> list[BillingPaymentRead]:
        with SessionLocal() as database:
            tenant_service.require_role(database, tenant_id, subject, {"admin", "auditor"}, allow_over_limit=True)
            return [
                BillingPaymentRead.model_validate(payment)
                for payment in database.scalars(
                    select(BillingPaymentEntity)
                    .where(
                        BillingPaymentEntity.tenant_id == tenant_id,
                        BillingPaymentEntity.deleted_at.is_(None),
                    )
                    .order_by(BillingPaymentEntity.created_at.desc())
                ).all()
            ]

    def quote_seats(
        self,
        tenant_id: UUID,
        subject: str,
        target_seats: int,
        billing_interval: str,
    ) -> BillingSeatQuoteRead:
        if target_seats < 3:
            raise WorkflowError(
                "Team subscriptions require at least three contracted seats", 422
            )
        if billing_interval not in self.BRL_RECURRING_PRICES:
            raise WorkflowError("Unsupported billing interval", 422)
        with SessionLocal() as database:
            tenant_service.require_role(
                database, tenant_id, subject, {"admin"}, allow_over_limit=True
            )
            tenant = database.get(TenantEntity, tenant_id)
            if tenant is None or tenant.deleted_at is not None:
                raise WorkflowError("Tenant not found", 404)
            if tenant.currency != "BRL":
                raise WorkflowError(
                    "Seat pricing is currently available in BRL only", 409
                )
            account = self._account_entity(database, tenant_id)
            if account.complimentary_lifetime:
                raise WorkflowError(
                    "Lifetime accounts have a fixed ten-seat entitlement", 409
                )
            current_seats = self.contracted_seat_count(account)
            product_code, recurring, documents = self._seat_quote_values(
                target_seats, billing_interval, self._plan(account).code
            )
            effective = "immediate" if target_seats > current_seats else "next_renewal"
            return BillingSeatQuoteRead(
                target_product_code=product_code,
                target_seats=target_seats,
                documents_limit=self._active_plan_file_limit(account) or documents,
                recurring_amount_minor=recurring,
                currency="BRL",
                billing_interval=billing_interval,
                effective=effective,
                effective_at=(
                    None
                    if effective == "immediate"
                    else account.current_period_ends_at
                ),
            )

    def change_seats(
        self,
        tenant_id: UUID,
        subject: str,
        target_seats: int,
        billing_interval: str,
    ) -> BillingSeatChangeRead:
        provider = self._get_provider()
        if target_seats < 3:
            raise WorkflowError(
                "Team subscriptions require at least three contracted seats", 422
            )
        if billing_interval not in self.BRL_RECURRING_PRICES:
            raise WorkflowError("Unsupported billing interval", 422)
        with SessionLocal.begin() as database:
            tenant_service.require_role(
                database, tenant_id, subject, {"admin"}, allow_over_limit=True
            )
            tenant = database.get(TenantEntity, tenant_id)
            if tenant is None or tenant.deleted_at is not None:
                raise WorkflowError("Tenant not found", 404)
            if tenant.currency != "BRL":
                raise WorkflowError(
                    "Seat pricing is currently available in BRL only", 409
                )
            account = self._account_entity(database, tenant_id, lock=True)
            if account.complimentary_lifetime:
                raise WorkflowError(
                    "Lifetime accounts have exactly ten seats and cannot expand",
                    409,
                )
            if not account.provider_subscription_id or account.status != "active":
                raise WorkflowError(
                    "An active Stripe subscription is required", 409
                )
            if account.pending_contracted_seats is not None:
                raise WorkflowError(
                    "Another seat change is awaiting payment confirmation", 409
                )
            current_seats = self.contracted_seat_count(account)
            if target_seats == current_seats:
                raise WorkflowError("The requested seat quantity is already active", 409)
            if target_seats < current_seats:
                raise WorkflowError(
                    "Seat reductions must be scheduled for the next renewal", 409
                )
            product_code, _amount, _documents = self._seat_quote_values(
                target_seats, billing_interval, self._plan(account).code
            )
            base_price_id = (
                self._price_for_branch(tenant.currency, product_code) if tenant.parent_workspace_id is not None
                else self._price_for_currency(tenant.currency, product_code, billing_interval)
            )
            seat_price_id = self._seat_price_for_currency(
                tenant.currency, billing_interval
            )
            base_seats = self.PLAN_MEMBER_LIMITS[product_code]
            try:
                change = provider.update_subscription_seats(
                    subscription_id=account.provider_subscription_id,
                    product_code=product_code,
                    billing_interval=billing_interval,
                    base_price_id=base_price_id,
                    seat_price_id=seat_price_id,
                    seat_price_ids=self._configured_seat_price_ids(),
                    additional_seats=target_seats - base_seats,
                )
            except CheckoutConflictError as exc:
                raise WorkflowError(str(exc), 409) from exc
            except BillingProviderError as exc:
                raise WorkflowError(str(exc), 502) from exc
            account.pending_product_code = product_code
            account.pending_contracted_seats = target_seats
            account.pending_change_kind = "upgrade"
            account.pending_change_effective_at = None
            account.pending_provider_invoice_id = change.invoice_id
            payment_id = database.scalar(select(BillingPaymentEntity.id).filter_by(
                provider="stripe", provider_payment_id=change.invoice_id, tenant_id=tenant_id,
                provider_subscription_id=account.provider_subscription_id, status="paid", deleted_at=None,
            ))
            if payment_id is not None:
                # The webhook can reach Core after a lost response and before the user retries.
                self._commit_pending_change(account)
            return BillingSeatChangeRead(
                status="applied" if payment_id is not None else "pending_payment",
                target_product_code=product_code,
                target_seats=target_seats,
                effective_at=None,
            )

    @classmethod
    def _seat_quote_values(
        cls, target_seats: int, billing_interval: str, product_code: str,
    ) -> tuple[str, int, int]:
        base_seats = cls.PLAN_MEMBER_LIMITS.get(product_code)
        if base_seats is None:
            raise WorkflowError("Only Professional and Team subscriptions support extra seats", 409)
        if target_seats < base_seats:
            raise WorkflowError("Seat total cannot be lower than the included seats", 422)
        prices = cls.BRL_RECURRING_PRICES[billing_interval]
        base_price = prices["professional" if product_code == "rubrica_intermediate" else "team"]
        return (
            product_code,
            base_price + (target_seats - base_seats) * prices["seat"],
            cls.PLAN_FILE_LIMITS[product_code],
        )

    def consume_signature(self, database, tenant_id: UUID) -> None:
        account = self._account_entity(
            database, tenant_id, lock=True, allow_closed=False,
        )
        if self._has_unlimited_signatures(account) or self._paid_access_enabled(account):
            return
        if account.signatures_used >= account.free_signatures_limit:
            raise WorkflowError(
                "Free signature allowance exhausted. An active subscription is required",
                402,
            )
        account.signatures_used += 1

    @staticmethod
    def _member_documents_used(database, account, subject: str) -> int:
        start = account.usage_period_starts_at or DateTimeService.utc_now().replace(
            day=1, hour=0, minute=0, second=0, microsecond=0,
        )
        # Soft-deleted uploads still consume the cycle's allowance.
        return database.scalar(select(func.count(DocumentEntity.id)).where(
            DocumentEntity.tenant_id == account.tenant_id,
            func.lower(DocumentEntity.created_by) == subject.strip().lower(),
            DocumentEntity.created_at >= start,
        )) or 0

    def member_document_allowance(self, tenant_id: UUID, subject: str) -> MemberDocumentAllowanceRead:
        with SessionLocal.begin() as database:
            member = tenant_service.require_role(database, tenant_id, subject, allow_over_limit=True)
            account = self._account_entity(database, tenant_id, allow_closed=False)
            personal_limit = member.document_limit if member.tenant_id == tenant_id else None
            show_total = member.role == "admin" or member.show_workspace_quota
            workspace_limit = None if account.complimentary_lifetime else self._active_plan_file_limit(account)
            return MemberDocumentAllowanceRead(
                used=self._member_documents_used(database, account, subject),
                limit=personal_limit,
                workspace_used=account.files_uploaded_in_period if show_total and workspace_limit is not None else None,
                workspace_limit=workspace_limit if show_total else None,
                workspace_exhausted=workspace_limit is not None and account.files_uploaded_in_period >= workspace_limit,
            )

    def consume_document(self, database, tenant_id: UUID, subject: str | None = None) -> None:
        account = self._account_entity(
            database, tenant_id, lock=True, allow_closed=False,
        )
        if subject is not None:
            member = tenant_service.require_role(database, tenant_id, subject, {"admin", "member"})
            database.refresh(member)
            if (
                member.tenant_id == tenant_id and member.document_limit is not None
                and self._member_documents_used(database, account, subject) >= member.document_limit
            ):
                raise WorkflowError("Your document allowance for this workspace has been reached", 402, code="member_document_limit")
        if getattr(account, "complimentary_lifetime", False):
            return
        limit = self._active_plan_file_limit(account)
        if limit is None:
            return
        if account.files_uploaded_in_period >= limit:
            raise WorkflowError(
                "Monthly file allowance exhausted. Wait for the next billing period or change plan",
                402,
            )
        account.files_uploaded_in_period += 1

    def create_checkout(
        self, tenant_id: UUID, subject: str, product_code: str, billing_interval: str = "month",
        *, branch_review_id: UUID | None = None, branch_price: BillingBranchPriceConfirmation | None = None,
    ) -> BillingCheckoutRead:
        try:
            if branch_review_id is not None:
                return self._create_checkout(
                    tenant_id, subject, product_code, billing_interval,
                    branch_review_id=branch_review_id, branch_price=branch_price,
                )
            return self._create_checkout(tenant_id, subject, product_code, billing_interval)
        except WorkflowError as exc:
            if exc.status_code >= 500:
                PAYMENT_TECHNICAL_FAILURES.inc()
            raise
        except Exception:
            PAYMENT_TECHNICAL_FAILURES.inc()
            raise

    def _create_checkout(
        self, tenant_id: UUID, subject: str, product_code: str, billing_interval: str,
        *, branch_review_id: UUID | None = None, branch_price: BillingBranchPriceConfirmation | None = None,
    ) -> BillingCheckoutRead:
        source_tenant_id = tenant_id
        product_code = self._normalize_product_code(product_code)
        if branch_review_id is not None:
            if billing_interval != "month":
                raise WorkflowError("Additional branches are billed monthly", 422)
            destination_id = prepare_business_checkout(tenant_id, subject, branch_review_id=branch_review_id)
        else:
            destination_id = (
                prepare_business_checkout(tenant_id, subject)
                if product_code in self.BUSINESS_PRODUCT_CODES else tenant_id
            )
        provider = self._get_provider()
        with SessionLocal.begin() as database:
            if branch_review_id is not None:
                tenant_service.require_role(database, source_tenant_id, subject, {"admin"}, allow_over_limit=True)
                source = database.get(TenantEntity, source_tenant_id, with_for_update=True)
                product_code = require_branch_plan(database, source)
            if destination_id == tenant_id:
                tenant_service.require_role(database, tenant_id, subject, {"admin"}, allow_over_limit=True)
            tenant_id = destination_id
            tenant = database.get(TenantEntity, tenant_id, with_for_update=True)
            if tenant is None or tenant.deleted_at is not None:
                raise WorkflowError("Tenant not found", 404)
            registration_country = tenant.registration_country if tenant.kind == "business" else None
            country = (registration_country or tenant.country_code or "").strip()
            if not country:
                raise WorkflowError("Set the workspace country before opening checkout", 409)
            account = self._account_entity(database, tenant_id, lock=True)
            if account.complimentary_lifetime:
                raise WorkflowError(
                    "This account already has complimentary lifetime access",
                    409,
                )
            if self._subscription_requires_portal(account):
                raise WorkflowError(
                    "Use the billing portal to change the existing subscription",
                    409,
                )
            activating_test_subscription = self._can_activate_test_subscription(tenant, account)
            if (
                account.status == "active" and not activating_test_subscription
                and product_code == self._normalize_product_code(account.current_product_code)
            ):
                raise WorkflowError(
                    "The selected plan is already active",
                    409,
                )
            currency = billing_currency_for_country(country)
            if tenant.parent_workspace_id is not None:
                if branch_review_id is None:
                    raise WorkflowError("Manage branch subscriptions from the parent workspace", 409)
                price_id = self._price_for_branch(currency, product_code)
                if branch_price is not None:
                    self._verify_branch_checkout_price(price_id, currency, branch_price)
            else:
                price_id = self._price_for_currency(currency, product_code, billing_interval)
            if tenant.status == "pending_billing":
                account.current_product_code = product_code
            try:
                if not account.provider_customer_id:
                    customer = provider.create_customer(
                        email=subject,
                        name=tenant.name,
                        metadata={"tenant_id": str(tenant.id)},
                    )
                    if not activating_test_subscription:
                        account.provider = settings.BILLING_PROVIDER
                    account.provider_customer_id = customer.id
                checkout = provider.create_checkout_session(
                    customer_id=account.provider_customer_id,
                    price_id=price_id,
                    product_code=product_code,
                    tenant_id=str(tenant.id),
                    success_url=f"{settings.PUBLIC_WEB_URL.rstrip('/')}/plan?tenant={tenant_id}&checkout=success",
                    cancel_url=f"{settings.PUBLIC_WEB_URL.rstrip('/')}/plan?tenant={source_tenant_id}&checkout=cancelled",
                )
            except CheckoutConflictError as exc:
                raise WorkflowError(str(exc), 409) from exc
            except BillingProviderError as exc:
                raise WorkflowError(str(exc), 502) from exc
            return BillingCheckoutRead(checkout_url=checkout.url)

    @staticmethod
    def _verify_branch_checkout_price(price_id: str, currency: str, expected: BillingBranchPriceConfirmation) -> None:
        if expected.currency != currency:
            raise WorkflowError("The monthly branch price changed. Review the updated price", 409)
        try:
            price = StripeBillingProvider().catalog_price(price_id)
        except (stripe.StripeError, BillingProviderError) as exc:
            raise WorkflowError("The monthly branch price is temporarily unavailable", 502) from exc
        recurring = price.get("recurring") or {}
        if (
            price.get("active") is not True or price.get("currency") != currency.lower()
            or type(price.get("unit_amount")) is not int or price["unit_amount"] != expected.unit_amount
            or recurring.get("interval") != "month"
            or recurring.get("interval_count") != 1
        ):
            raise WorkflowError("The monthly branch price changed. Review the updated price", 409)

    def open_subscription_management(self, tenant_id: UUID, subject: str, *, update_card: bool = False) -> BillingPortalRead:
        provider = self._get_provider()
        with SessionLocal() as database:
            tenant_service.require_role(database, tenant_id, subject, {"admin"}, allow_over_limit=True)
            account = self._account_entity(database, tenant_id)
            if account.complimentary_lifetime or not account.provider_customer_id or not account.provider_subscription_id:
                raise WorkflowError("This workspace has no Stripe subscription to manage", 409)
            try:
                portal = provider.create_portal_session(
                    customer_id=account.provider_customer_id,
                    return_url=f"{settings.PUBLIC_WEB_URL.rstrip('/')}/plan?tenant={tenant_id}&billing=updated",
                    **({"update_card": True} if update_card else {}),
                )
            except BillingProviderError as exc:
                raise WorkflowError(str(exc), 502) from exc
            return BillingPortalRead(portal_url=portal.url)

    def create_portal(self, tenant_id: UUID, subject: str, product_code: str, billing_interval: str) -> BillingPortalRead:
        provider = self._get_provider()
        with SessionLocal.begin() as database:
            tenant_service.require_role(database, tenant_id, subject, {"admin"}, allow_over_limit=True)
            account = self._account_entity(database, tenant_id)
            if account.complimentary_lifetime:
                raise WorkflowError(
                    "Lifetime accounts have no subscription or billing portal",
                    409,
                )
            if not account.provider_customer_id or not account.provider_subscription_id or account.status != "active":
                raise WorkflowError("An active Stripe subscription is required to change plans", 409)
            try:
                tenant = database.get(TenantEntity, tenant_id)
                if tenant is None or tenant.deleted_at is not None:
                    raise WorkflowError("Tenant not found", 404)
                if tenant.kind == "personal" and self._normalize_product_code(product_code) in self.BUSINESS_PRODUCT_CODES:
                    raise WorkflowError("Request a business workspace before upgrading", 409)
                if tenant.kind == "business" and self._normalize_product_code(product_code) not in self.BUSINESS_PRODUCT_CODES:
                    raise WorkflowError("Essential requires a personal workspace", 409)
                if tenant.parent_workspace_id is not None:
                    raise WorkflowError("Branch subscriptions use the branch plan", 409)
                price_id = self._price_for_currency(tenant.currency, product_code, billing_interval)
                return_url = f"{settings.PUBLIC_WEB_URL.rstrip('/')}/plan?tenant={tenant_id}"
                portal = provider.create_portal_session(
                    customer_id=account.provider_customer_id,
                    return_url=return_url,
                    subscription_id=account.provider_subscription_id,
                    completion_url=(
                        f"{return_url}&billing=updated&from_plan="
                        f"{self._normalize_product_code(account.current_product_code)}"
                    ),
                    price_id=price_id,
                )
            except CheckoutConflictError as exc:
                raise WorkflowError(str(exc), 409) from exc
            except BillingProviderError as exc:
                raise WorkflowError(str(exc), 502) from exc
            return BillingPortalRead(portal_url=portal.url)

    def receive_webhook(self, payload: bytes, signature: str) -> BillingWebhookRead:
        provider = self._get_provider()
        try:
            event = provider.construct_webhook_event(
                payload=payload,
                signature=signature,
            )
        except InvalidWebhookSignatureError as exc:
            raise WorkflowError("Invalid Stripe webhook signature", 400) from exc
        except BillingProviderError as exc:
            raise WorkflowError(str(exc), 503) from exc

        data = event.get("data") if isinstance(event, Mapping) else None
        if (
            not isinstance(data, Mapping)
            or not isinstance(data.get("object"), Mapping)
            or not isinstance(event.get("id"), str)
            or not event["id"]
            or not isinstance(event.get("type"), str)
            or not event["type"]
        ):
            raise WorkflowError("Invalid Stripe webhook event", 400)

        try:
            return self._process_webhook(provider, event, payload)
        except Exception:
            PAYMENT_TECHNICAL_FAILURES.inc()
            raise

    def _process_webhook(
        self, provider: BillingProvider, event: Mapping[str, Any], payload: bytes
    ) -> BillingWebhookRead:
        event_id = str(event["id"])
        event_key = (
            BillingEventEntity.provider == "stripe",
            BillingEventEntity.provider_event_id == event_id,
        )
        with SessionLocal() as database:
            existing_status = database.scalar(
                select(BillingEventEntity.status).where(*event_key)
            )
        if existing_status in {"processed", "ignored_stale"}:
            return BillingWebhookRead(duplicate=True)

        event_type = str(event["type"])
        resource = event["data"]["object"]
        resource_id = str(resource.get("id", "unknown"))
        event_created_at = self._event_created_at(event)
        customer_id = self._stripe_id(resource.get("customer"))
        subscription_id = self._webhook_subscription_id(event_type, resource)
        candidate_tenants = {self._tenant_id(resource)}
        if customer_id or subscription_id:
            with SessionLocal() as database:
                if customer_id:
                    candidate_tenants.add(database.scalar(select(BillingAccountEntity.tenant_id).where(
                        BillingAccountEntity.provider_customer_id == customer_id,
                    )))
                if subscription_id:
                    candidate_tenants.add(database.scalar(select(BillingAccountEntity.tenant_id).where(
                        BillingAccountEntity.provider_subscription_id == subscription_id,
                    )))
        candidate_tenants.discard(None)
        scope_conflict = len(candidate_tenants) > 1
        tenant_id = None if scope_conflict else next(iter(candidate_tenants), None)
        business_identity = None
        if (
            tenant_id is not None
            and customer_id
            and event_type
            in {
                "checkout.session.completed",
                "customer.subscription.created",
                "customer.subscription.updated",
            }
            and self._product_code(resource) in self.BUSINESS_PRODUCT_CODES
        ):
            try:
                business_identity = provider.retrieve_customer_business_identity(customer_id)
            except BillingProviderError as exc:
                raise WorkflowError(str(exc), 503) from exc
        sanitized = {
            "type": event_type,
            "resource_id": resource_id,
            "tenant_id": str(tenant_id) if tenant_id else None,
            "customer_id": customer_id,
            "subscription_id": subscription_id,
            "scope_conflict": scope_conflict,
            "status": resource.get("status"),
            "cancel_at_period_end": resource.get("cancel_at_period_end"),
            "cancel_at": resource.get("cancel_at"),
            "price_id": self._subscription_price_id(resource),
            "event_created_at": event_created_at.isoformat(),
        }
        if existing_status is None:
            try:
                with SessionLocal.begin() as database:
                    database.add(BillingEventEntity(
                        tenant_id=tenant_id,
                        provider="stripe",
                        provider_event_id=event_id,
                        event_type=event_type,
                        resource_id=resource_id,
                        payload_hash=sha256(payload).hexdigest(),
                        payload_sanitized=sanitized,
                        status="received",
                    ))
            except IntegrityError:
                # A concurrent delivery may have inserted the event without
                # finishing it. Continue to the row lock if the event exists.
                with SessionLocal() as database:
                    if database.scalar(select(BillingEventEntity.id).where(*event_key)) is None:
                        raise

        try:
            with SessionLocal.begin() as database:
                billing_event = database.scalar(
                    select(BillingEventEntity)
                    .where(*event_key)
                    .with_for_update()
                )
                if billing_event is None:
                    raise WorkflowError("Persisted billing event was not found", 500)
                if billing_event.status in {"processed", "ignored_stale"}:
                    return BillingWebhookRead(duplicate=True)
                if scope_conflict:
                    billing_event.status = "ignored_stale"
                    billing_event.processed_at = DateTimeService.utc_now()
                    billing_event.error_code = "workspace_scope_conflict"
                    return BillingWebhookRead()
                previous_account = (
                    self._account_entity(database, tenant_id, lock=True)
                    if tenant_id is not None
                    else None
                )
                previous_status = previous_account.status if previous_account else None
                previous_product = (
                    self._normalize_product_code(
                        previous_account.current_product_code
                    )
                    if previous_account
                    else None
                )
                applied = self._apply_event(
                    database,
                    event_type,
                    resource,
                    tenant_id,
                    event_created_at,
                    event_id,
                    business_identity,
                )
                billing_event.status = "processed" if applied else "ignored_stale"
                billing_event.processed_at = DateTimeService.utc_now()
                billing_event.error_code = None
        except Exception as exc:
            with SessionLocal.begin() as database:
                failed_event = database.scalar(
                    select(BillingEventEntity)
                    .where(*event_key)
                    .with_for_update()
                )
                if failed_event is not None and failed_event.status not in {"processed", "ignored_stale"}:
                    failed_event.status = "failed"
                    failed_event.error_code = type(exc).__name__[:120]
            raise
        if applied:
            try:
                with SessionLocal() as database:
                    self._notify_billing_event(
                        database, event_id, event_type, tenant_id, resource,
                        previous_status, previous_product,
                    )
            except (BillingEmailDeliveryError, SQLAlchemyError) as exc:
                logger.warning(
                    "Billing webhook notification could not be delivered",
                    extra={"tenant_id": str(tenant_id), "event_id": event_id,
                           "error_type": type(exc).__name__},
                )
        return BillingWebhookRead()

    @staticmethod
    def _notify_billing_event(
        database,
        event_id: str,
        event_type: str,
        tenant_id: UUID | None,
        resource,
        previous_status: str | None,
        previous_product: str | None,
    ) -> None:
        if tenant_id is None:
            return
        tenant = database.get(TenantEntity, tenant_id)
        if tenant is None:
            return
        provider_status = str(resource.get("status", ""))
        current_product = BillingService._product_code(resource)
        message = BillingService._billing_message(
            tenant.default_locale,
            event_type,
            provider_status,
            previous_status,
            previous_product,
            current_product,
        )
        if message is None:
            return
        recipients = database.scalars(
            select(TenantMemberEntity.auth_user_id).where(
                TenantMemberEntity.tenant_id == tenant_id,
                TenantMemberEntity.role == "admin",
                TenantMemberEntity.status == "active",
                TenantMemberEntity.deleted_at.is_(None),
            )
        ).all()
        subject, body, eyebrow = message
        for recipient in recipients:
            recipient_key = sha256(recipient.encode()).hexdigest()[:16]
            request_billing_email(
                recipient=recipient,
                subject=subject,
                body=body.format(tenant=tenant.name),
                idempotency_key=f"stripe:{event_id}:{recipient_key}",
                eyebrow=eyebrow,
            )

    @staticmethod
    def _billing_message(
        locale: str,
        event_type: str,
        provider_status: str = "",
        previous_status: str | None = None,
        previous_product: str | None = None,
        current_product: str | None = None,
    ) -> tuple[str, str, str] | None:
        key = {
            "checkout.session.completed": "checkout",
            "invoice.payment_succeeded": "paid",
            "invoice.payment_failed": "failed",
        }.get(event_type)
        if event_type.startswith("customer.subscription."):
            mapped_status = BillingService._subscription_status(provider_status)
            product_changed = bool(
                event_type == "customer.subscription.updated"
                and previous_product
                and current_product
                and previous_product != current_product
            )
            if product_changed:
                key = "plan_changed"
            elif event_type != "customer.subscription.created" and mapped_status == previous_status:
                return None
            else:
                key = {
                    "active": "active",
                    "past_due": "failed",
                    "unpaid": "failed",
                    "cancelled": "cancelled",
                    "paused": "paused",
                }.get(mapped_status)
        if key is None:
            return None
        messages = {
            "en": {
                "checkout": ("Rubrica payment received", "We received the checkout for {tenant}. The monthly file allowance will be enabled after Stripe confirms the subscription."),
                "active": ("Rubrica subscription active", "The subscription for {tenant} is active. Its monthly file allowance is available."),
                "cancelled": ("Rubrica subscription cancelled", "The subscription for {tenant} was cancelled."),
                "paid": ("Rubrica payment confirmed", "Stripe confirmed the payment for {tenant}."),
                "failed": ("Rubrica payment failed", "Stripe could not confirm the payment for {tenant}. Please review your payment method in the billing portal."),
                "paused": ("Rubrica subscription paused", "The subscription for {tenant} was paused. Review its status in the billing portal."),
                "plan_changed": ("Rubrica plan updated", "The plan for {tenant} was updated from {previous_plan} to {current_plan}. The new allowance is {limit} PDFs per billing period, and current usage was preserved."),
            },
            "pt-BR": {
                "checkout": ("Pagamento recebido pelo Rubrica", "Recebemos o checkout de {tenant}. A franquia mensal de arquivos será liberada após a confirmação do Stripe."),
                "active": ("Assinatura Rubrica ativa", "A assinatura de {tenant} está ativa. A franquia mensal de arquivos está disponível."),
                "cancelled": ("Assinatura Rubrica cancelada", "A assinatura de {tenant} foi cancelada."),
                "paid": ("Pagamento Rubrica confirmado", "O Stripe confirmou o pagamento de {tenant}."),
                "failed": ("Falha no pagamento Rubrica", "O Stripe não confirmou o pagamento de {tenant}. Revise a forma de pagamento no portal de cobrança."),
                "paused": ("Assinatura Rubrica pausada", "A assinatura de {tenant} foi pausada. Revise a situação no portal de cobrança."),
                "plan_changed": ("Plano Rubrica atualizado", "O plano de {tenant} foi atualizado de {previous_plan} para {current_plan}. A nova franquia é de {limit} PDFs por período, e o uso atual foi preservado."),
            },
            "ja-JP": {
                "checkout": ("Rubrica お支払い受付", "{tenant} のチェックアウトを受け付けました。Stripe の確認後、月間ファイル枠が有効になります。"),
                "active": ("Rubrica サブスクリプション有効", "{tenant} のサブスクリプションが有効になり、月間ファイル枠を利用できます。"),
                "cancelled": ("Rubrica サブスクリプション解約", "{tenant} のサブスクリプションは解約されました。"),
                "paid": ("Rubrica お支払い確認", "Stripe が {tenant} のお支払いを確認しました。"),
                "failed": ("Rubrica お支払い失敗", "{tenant} のお支払いを確認できませんでした。請求ポータルでお支払い方法をご確認ください。"),
                "paused": ("Rubrica サブスクリプション一時停止", "{tenant} のサブスクリプションは一時停止されています。請求ポータルで状態をご確認ください。"),
                "plan_changed": ("Rubrica プラン更新", "{tenant} のプランが {previous_plan} から {current_plan} に更新されました。新しい上限は請求期間ごとに PDF {limit} 件で、現在の利用数は引き継がれます。"),
            },
            "es": {
                "checkout": ("Pago recibido por Rubrica", "Recibimos el pago de {tenant}. La cuota mensual de archivos se habilitará cuando Stripe confirme la suscripción."),
                "active": ("Suscripción Rubrica activa", "La suscripción de {tenant} está activa y su cuota mensual de archivos está disponible."),
                "cancelled": ("Suscripción Rubrica cancelada", "La suscripción de {tenant} fue cancelada."),
                "paid": ("Pago Rubrica confirmado", "Stripe confirmó el pago de {tenant}."),
                "failed": ("Error en el pago de Rubrica", "Stripe no pudo confirmar el pago de {tenant}. Revisa el método de pago en el portal de facturación."),
                "paused": ("Suscripción Rubrica pausada", "La suscripción de {tenant} fue pausada. Revisa su estado en el portal de facturación."),
                "plan_changed": ("Plan Rubrica actualizado", "El plan de {tenant} se actualizó de {previous_plan} a {current_plan}. El nuevo límite es de {limit} PDF por período y se conservó el uso actual."),
            },
        }
        subject, body = messages.get(locale, messages["en"])[key]
        if key != "plan_changed":
            return subject, body, "RUBRICA NOTIFICATION"
        plan_names = {
            "en": {"rubrica_base": "Essential", "rubrica_intermediate": "Professional", "rubrica_team": "Team"},
            "pt-BR": {"rubrica_base": "Essencial", "rubrica_intermediate": "Profissional", "rubrica_team": "Equipe"},
            "es": {"rubrica_base": "Esencial", "rubrica_intermediate": "Profesional", "rubrica_team": "Equipo"},
            "ja-JP": {"rubrica_base": "エッセンシャル", "rubrica_intermediate": "プロフェッショナル", "rubrica_team": "チーム"},
        }
        names = plan_names.get(locale, plan_names["en"])
        normalized_previous = BillingService._normalize_product_code(previous_product)
        normalized_current = BillingService._normalize_product_code(current_product)
        return (
            subject,
            body.format(
                previous_plan=names.get(normalized_previous, normalized_previous),
                current_plan=names.get(normalized_current, normalized_current),
                limit=BillingService.PLAN_FILE_LIMITS.get(normalized_current, 0),
                tenant="{tenant}",
            ),
            {
                "pt-BR": "ATUALIZAÇÃO DE PLANO",
                "es": "ACTUALIZACIÓN DEL PLAN",
                "ja-JP": "プラン更新",
            }.get(locale, "PLAN UPDATE"),
        )

    @staticmethod
    def _apply_event(
        database, event_type: str, resource, tenant_id: UUID | None,
        event_created_at: datetime | None = None,
        provider_event_id: str = "",
        business_identity: ProviderBusinessIdentity | None = None,
    ) -> bool:
        if tenant_id is None:
            return True
        subscription_event = event_type.startswith("customer.subscription.")
        checkout_event = event_type == "checkout.session.completed"
        invoice_event = event_type in {"invoice.payment_succeeded", "invoice.payment_failed", "invoice.voided"}
        if not (subscription_event or checkout_event or invoice_event):
            return True
        account = BillingService._account_entity(database, tenant_id, lock=True)
        current_subscription = account.provider_subscription_id
        billing_customer = getattr(account, "provider_customer_id", None)
        customer = BillingService._stripe_id(resource.get("customer"))
        if billing_customer and customer and customer != billing_customer:
            return False
        if (
            event_type == "customer.subscription.deleted"
            and current_subscription
            and resource.get("id") != current_subscription
        ):
            return False
        if account.status == "cancelled" and current_subscription:
            # A canceled Stripe subscription is terminal, including when two events share a timestamp.
            if subscription_event and resource.get("id") == current_subscription:
                return False
            if checkout_event and BillingService._stripe_id(resource.get("subscription")) == current_subscription:
                return False
        last_subscription_event = getattr(account, "last_provider_event_created_at", None)
        if event_created_at and last_subscription_event:
            if checkout_event and event_created_at <= last_subscription_event:
                return False
            if subscription_event and event_created_at < last_subscription_event:
                return False
        if invoice_event:
            subscription_id = BillingService._invoice_subscription_id(resource)
            if not subscription_id or (current_subscription and subscription_id != current_subscription):
                return False
            invoice_id = resource.get("id")
            pending_invoice = bool(invoice_id and invoice_id == account.pending_provider_invoice_id)
            if event_type == "invoice.voided":
                if pending_invoice:
                    BillingService._clear_pending_change(account)
                return pending_invoice
            if not BillingService._record_payment(database, tenant_id, event_type, resource, provider_event_id):
                return False
            if account.status == "cancelled":
                # Keep the invoice in the ledger without reopening access or notifying about a plan change.
                return False
            if pending_invoice or resource.get("billing_reason") == "subscription_update":
                # Proration payment and renewal are independent. A paid upgrade can
                # change contracted capacity while the renewal remains overdue.
                if pending_invoice and event_type == "invoice.payment_succeeded":
                    BillingService._commit_pending_change(account)
                return pending_invoice
            period_start, period_end = BillingService._invoice_service_period(resource)
            renewal = resource.get("billing_reason") == "subscription_cycle"
            if renewal and period_end is not None and account.current_period_ends_at is not None:
                known_end = account.current_period_ends_at
                if known_end.tzinfo is None:
                    known_end = known_end.replace(tzinfo=UTC)
                if period_end < known_end:
                    return False
        account.provider = "stripe"
        if customer:
            account.provider_customer_id = customer
        if checkout_event:
            account.provider_subscription_id = BillingService._stripe_id(resource.get("subscription"))
            account.current_product_code = BillingService._product_code(resource)
            BillingService._sync_contracted_seats(account, resource)
            if account.status != "active":
                account.status = "pending"
            BillingService._apply_business_identity(
                database, tenant_id, account.current_product_code, business_identity
            )
            return True
        if invoice_event:
            if event_type == "invoice.payment_succeeded":
                account.status = "active"
                account.grace_period_ends_at = None
                if (
                    billing_customer
                    and billing_customer == customer
                    and resource.get("billing_reason") == "subscription_create"
                    and resource.get("status") == "paid"
                ):
                    activate_paid_business_workspace(database, tenant_id)
                BillingService._sync_usage_period(
                    account,
                    period_start,
                    period_end,
                    reset_usage=renewal,
                )
            else:
                if renewal and period_end is not None:
                    account.current_period_ends_at = period_end
                if account.status != "past_due" or account.grace_period_ends_at is None:
                    account.status = "past_due"
                    account.grace_period_ends_at = DateTimeService.utc_now() + timedelta(
                        days=settings.BILLING_GRACE_PERIOD_DAYS
                    )
            return True
        if subscription_event:
            account.provider_subscription_id = str(resource.get("id"))
            account.current_product_code = BillingService._product_code(resource)
            BillingService._sync_contracted_seats(account, resource)
            account.status = BillingService._subscription_status(
                str(resource.get("status", ""))
            )
            if account.status == "past_due" and account.grace_period_ends_at is None:
                account.grace_period_ends_at = DateTimeService.utc_now() + timedelta(
                    days=settings.BILLING_GRACE_PERIOD_DAYS
                )
            elif account.status in {"active", "cancelled", "unpaid", "paused"}:
                account.grace_period_ends_at = None
            if event_created_at:
                account.last_provider_event_created_at = event_created_at
            period_start, period_end = BillingService._subscription_period(resource)
            account.cancel_at_period_end = bool(
                resource.get("cancel_at_period_end", False)
            )
            account.cancels_at = (
                BillingService._timestamp(resource.get("cancel_at")) or period_end
                if account.cancel_at_period_end
                else None
            )
            if account.status == "active":
                BillingService._sync_usage_period(
                    account,
                    period_start,
                    period_end,
                    reset_usage=False,
                )
            elif period_end is not None:
                account.current_period_ends_at = period_end
            BillingService._apply_business_identity(
                database, tenant_id, account.current_product_code, business_identity
            )
            tenant_service.apply_due_seat_roster(database, tenant_id)
            tenant_service.reconcile_single_member_plan(database, tenant_id)
        return True

    @staticmethod
    def _commit_pending_change(account: BillingAccountEntity) -> None:
        if account.pending_product_code is not None:
            account.current_product_code = account.pending_product_code
        if account.pending_contracted_seats is not None:
            account.contracted_seats = account.pending_contracted_seats
        if getattr(account, "pending_extra_documents", None) is not None:
            account.extra_documents = account.pending_extra_documents
        BillingService._clear_pending_change(account)

    @staticmethod
    def _clear_pending_change(account: BillingAccountEntity) -> None:
        account.pending_product_code = None
        account.pending_contracted_seats = None
        account.pending_extra_documents = None
        account.pending_change_kind = None
        account.pending_change_effective_at = None
        account.pending_provider_invoice_id = None

    @staticmethod
    def _apply_business_identity(
        database,
        tenant_id: UUID,
        product_code: str | None,
        identity: ProviderBusinessIdentity | None,
    ) -> None:
        if (
            identity is None
            or BillingService._normalize_product_code(product_code)
            not in BillingService.BUSINESS_PRODUCT_CODES
        ):
            return
        cnpj = next(
            (tax_id for tax_id in identity.tax_ids if tax_id.type == "br_cnpj"),
            None,
        ) if identity is not None else None
        tenant_service.apply_billing_business_identity(
            database,
            tenant_id,
            legal_name=identity.name if identity is not None else None,
            cnpj=cnpj.value if cnpj is not None else None,
            provider_reference=cnpj.id if cnpj is not None else None,
        )

    @staticmethod
    def _record_payment(
        database,
        tenant_id: UUID,
        event_type: str,
        resource,
        provider_event_id: str,
    ) -> bool:
        provider_payment_id = str(resource.get("id", ""))
        if not provider_payment_id:
            raise WorkflowError("Stripe invoice does not include an id", 422)
        payment = database.scalar(
            select(BillingPaymentEntity).where(
                BillingPaymentEntity.provider == "stripe",
                BillingPaymentEntity.provider_payment_id == provider_payment_id,
            )
        )
        # Separate Stripe events can refer to the same invoice.
        # An already-paid invoice must not change access or generate another notification.
        if payment is not None and payment.status == "paid":
            return False
        if payment is None:
            payment = BillingPaymentEntity(
                tenant_id=tenant_id,
                provider="stripe",
                provider_payment_id=provider_payment_id,
                provider_event_id=provider_event_id or event_type,
                status="pending",
                currency="USD",
                amount_due_minor=0,
                amount_paid_minor=0,
            )
            database.add(payment)
        status_transitions = resource.get("status_transitions") or {}
        payment.provider_subscription_id = BillingService._invoice_subscription_id(resource)
        payment.provider_event_id = provider_event_id or event_type
        payment.status = (
            "paid" if event_type == "invoice.payment_succeeded" else "failed"
        )
        payment.currency = str(resource.get("currency", "USD")).upper()
        payment.amount_due_minor = BillingService._invoice_minor_units(resource.get("amount_due"))
        payment.amount_paid_minor = BillingService._invoice_minor_units(resource.get("amount_paid"))
        period_start, period_end = BillingService._invoice_service_period(resource)
        payment.period_starts_at = period_start
        payment.period_ends_at = period_end
        payment.paid_at = BillingService._timestamp(status_transitions.get("paid_at"))
        return True

    @staticmethod
    def _invoice_minor_units(value) -> int:
        if value is None:
            return 0
        if type(value) is not int:
            raise WorkflowError("Invalid Stripe invoice amount", 422)
        return value

    @staticmethod
    def _invoice_subscription_id(resource) -> str | None:
        details = (resource.get("parent") or {}).get("subscription_details") or {}
        subscription = resource.get("subscription") or details.get("subscription")
        return BillingService._stripe_id(subscription)

    @staticmethod
    def _stripe_id(reference) -> str | None:
        if isinstance(reference, Mapping):
            reference = reference.get("id")
        return str(reference) if reference else None

    @staticmethod
    def _webhook_subscription_id(event_type: str, resource) -> str | None:
        if event_type.startswith("invoice."):
            return BillingService._invoice_subscription_id(resource)
        if event_type.startswith("customer.subscription."):
            return BillingService._stripe_id(resource.get("id"))
        if event_type.startswith("checkout.session."):
            return BillingService._stripe_id(resource.get("subscription"))
        return None

    @staticmethod
    def _timestamp(value) -> datetime | None:
        return datetime.fromtimestamp(int(value), tz=UTC) if value else None

    @staticmethod
    def _invoice_service_period(resource) -> tuple[datetime | None, datetime | None]:
        lines = (resource.get("lines") or {}).get("data") or []
        untyped_period = None
        for line in lines:
            period = line.get("period") or {}
            if not period.get("start") or not period.get("end"):
                continue
            parent = line.get("parent") or {}
            line_type = parent.get("type") or line.get("type")
            details = parent.get("subscription_item_details") or {}
            if line.get("proration") or details.get("proration"):
                continue
            if line_type in {"subscription", "subscription_item_details"}:
                return BillingService._timestamp(period["start"]), BillingService._timestamp(period["end"])
            if line_type is None and untyped_period is None:
                untyped_period = period
        if untyped_period is not None:
            return BillingService._timestamp(untyped_period["start"]), BillingService._timestamp(untyped_period["end"])
        return (
            BillingService._timestamp(resource.get("period_start")),
            BillingService._timestamp(resource.get("period_end")),
        )

    @staticmethod
    def _event_created_at(event) -> datetime:
        raw = event.get("created")
        if raw is None:
            return DateTimeService.utc_now()
        return datetime.fromtimestamp(int(raw), tz=UTC)

    @staticmethod
    def _has_unlimited_signatures(account: BillingAccountEntity) -> bool:
        return bool(getattr(account, "complimentary_lifetime", False))

    @staticmethod
    def _paid_access_enabled(account: BillingAccountEntity) -> bool:
        if account.status == "active":
            return True
        grace = getattr(account, "grace_period_ends_at", None)
        if account.status != "past_due" or grace is None:
            return False
        if grace.tzinfo is None:
            grace = grace.replace(tzinfo=UTC)
        return grace > DateTimeService.utc_now()

    @staticmethod
    def _active_plan_file_limit(account: BillingAccountEntity) -> int | None:
        extras = (getattr(account, "extra_documents", 0) or 0) + (getattr(account, "legacy_seat_documents", 0) or 0)
        return document_limit(BillingService._plan(account), extras)

    @staticmethod
    def _subscription_requires_portal(account: BillingAccountEntity) -> bool:
        return bool(
            account.provider_subscription_id
            and account.status in {"active", "pending", "past_due", "unpaid", "paused"}
        )

    @staticmethod
    def _can_activate_test_subscription(tenant: TenantEntity | None, account: BillingAccountEntity) -> bool:
        return bool(
            settings.ENVIRONMENT == "staging" and settings.BILLING_PROVIDER == "stripe"
            and tenant and tenant.kind == "business" and tenant.status == "active"
            and tenant.parent_workspace_id is None and tenant.workspace_closed_at is None
            and account.provider == "fake" and account.status == "active"
            and not account.complimentary_lifetime
            and (not account.provider_customer_id or account.provider_customer_id.startswith("cus_"))
            and not account.provider_subscription_id
            and account.current_product_code in BillingService.BUSINESS_PRODUCT_CODES
        )

    @staticmethod
    def _normalize_product_code(product_code: object) -> str:
        return normalize_product_code(product_code)

    @staticmethod
    def _plan(account: BillingAccountEntity):
        return account_plan(
            product_code=account.current_product_code,
            paid=BillingService._paid_access_enabled(account),
            lifetime=bool(getattr(account, "complimentary_lifetime", False)),
        )

    @staticmethod
    def contracted_seat_count(account: BillingAccountEntity) -> int:
        plan = BillingService._plan(account)
        return normalized_seats(plan, getattr(account, "contracted_seats", None))

    @staticmethod
    def entitlement_enabled(database, tenant_id: UUID, entitlement: str) -> bool:
        account = database.scalar(
            select(BillingAccountEntity).where(
                BillingAccountEntity.tenant_id == tenant_id,
                BillingAccountEntity.deleted_at.is_(None),
            )
        )
        return bool(account and entitlement in BillingService._plan(account).entitlements)

    @staticmethod
    def signature_mode_enabled(database, tenant_id: UUID, mode: str) -> bool:
        entitlement = {
            "evidence": "evidence_signature",
            "serpro_timestamp": TRUSTED_TIMESTAMP,
            "serproid": SERPROID,
        }.get(mode)
        return bool(
            entitlement
            and BillingService.entitlement_enabled(database, tenant_id, entitlement)
        )

    @staticmethod
    def _product_code(resource) -> str:
        configured_prices = {
            price_id: product_code
            for product_code, price_ids in {
                "rubrica_base": (
                    settings.STRIPE_PRICE_ESSENTIAL_MONTHLY_BRL,
                    settings.STRIPE_PRICE_ESSENTIAL_MONTHLY_USD,
                    settings.STRIPE_PRICE_ESSENTIAL_MONTHLY_EUR,
                    settings.STRIPE_PRICE_ESSENTIAL_MONTHLY_JPY,
                    settings.STRIPE_PRICE_ESSENTIAL_ANNUAL_BRL,
                    settings.STRIPE_PRICE_ESSENTIAL_ANNUAL_USD,
                    settings.STRIPE_PRICE_ESSENTIAL_ANNUAL_EUR,
                    settings.STRIPE_PRICE_ESSENTIAL_ANNUAL_JPY,
                ),
                "rubrica_intermediate": (
                    *BillingService._configured_prices("PROFESSIONAL_BRANCH", "MONTHLY").values(),
                    settings.STRIPE_PRICE_PROFESSIONAL_MONTHLY_BRL,
                    settings.STRIPE_PRICE_PROFESSIONAL_MONTHLY_USD,
                    settings.STRIPE_PRICE_PROFESSIONAL_MONTHLY_EUR,
                    settings.STRIPE_PRICE_PROFESSIONAL_MONTHLY_JPY,
                    settings.STRIPE_PRICE_PROFESSIONAL_ANNUAL_BRL,
                    settings.STRIPE_PRICE_PROFESSIONAL_ANNUAL_USD,
                    settings.STRIPE_PRICE_PROFESSIONAL_ANNUAL_EUR,
                    settings.STRIPE_PRICE_PROFESSIONAL_ANNUAL_JPY,
                ),
                "rubrica_team": (
                    *BillingService._configured_prices("TEAM_BRANCH", "MONTHLY").values(),
                    settings.STRIPE_PRICE_TEAM_MONTHLY_BRL,
                    settings.STRIPE_PRICE_TEAM_MONTHLY_USD,
                    settings.STRIPE_PRICE_TEAM_MONTHLY_EUR,
                    settings.STRIPE_PRICE_TEAM_MONTHLY_JPY,
                    settings.STRIPE_PRICE_TEAM_ANNUAL_BRL,
                    settings.STRIPE_PRICE_TEAM_ANNUAL_USD,
                    settings.STRIPE_PRICE_TEAM_ANNUAL_EUR,
                    settings.STRIPE_PRICE_TEAM_ANNUAL_JPY,
                ),
            }.items()
            for price_id in price_ids
            if price_id
        }
        for item in (resource.get("items") or {}).get("data") or []:
            price = item.get("price") or item.get("plan") or {}
            price_id = str(price.get("id") or "")
            if price_id in configured_prices:
                return configured_prices[price_id]
        price_id = BillingService._subscription_price_id(resource)
        if price_id in configured_prices:
            return configured_prices[price_id]
        metadata_code = (resource.get("metadata") or {}).get("product_code")
        normalized = BillingService._normalize_product_code(metadata_code)
        return (
            normalized
            if normalized in BillingService.PLAN_FILE_LIMITS
            else "rubrica_base"
        )

    @staticmethod
    def _subscription_price_id(resource) -> str | None:
        for item in (resource.get("items") or {}).get("data") or []:
            price = item.get("price") or item.get("plan") or {}
            price_id = str(price.get("id") or "")
            if price_id:
                return price_id
        return None

    @staticmethod
    def _sync_contracted_seats(account: BillingAccountEntity, resource) -> None:
        plan_code = BillingService._normalize_product_code(
            account.current_product_code
        )
        base_seats = BillingService.PLAN_MEMBER_LIMITS.get(plan_code, 1)
        seat_prices = BillingService._configured_seat_price_ids()
        document_prices = set(BillingService._configured_prices("DOCUMENT_PACK", "MONTHLY").values()) - {None}
        seats = 0
        documents = 0
        for item in (resource.get("items") or {}).get("data") or []:
            price = item.get("price") or item.get("plan") or {}
            quantity = max(int(item.get("quantity") or 0), 0)
            if price.get("id") in seat_prices:
                seats += quantity
            if price.get("id") in document_prices:
                documents += quantity
        account.contracted_seats = base_seats + seats
        if "items" in resource:
            account.extra_documents = documents if plan_code in BillingService.BUSINESS_PRODUCT_CODES else 0

    @staticmethod
    def _subscription_period(resource) -> tuple[datetime | None, datetime | None]:
        start = resource.get("current_period_start")
        end = resource.get("current_period_end")
        if not start or not end:
            items = (resource.get("items") or {}).get("data") or []
            if items:
                start = start or items[0].get("current_period_start")
                end = end or items[0].get("current_period_end")
        return BillingService._timestamp(start), BillingService._timestamp(end)

    @staticmethod
    def _sync_usage_period(
        account: BillingAccountEntity,
        period_start: datetime | None,
        period_end: datetime | None,
        *,
        reset_usage: bool,
    ) -> None:
        if period_end is not None:
            account.current_period_ends_at = period_end
        if period_start is None:
            return
        current_start = getattr(account, "usage_period_starts_at", None)
        if current_start is not None and current_start.tzinfo is None:
            current_start = current_start.replace(tzinfo=UTC)
        if (
            reset_usage
            and current_start is not None
            and period_start > current_start
        ):
            account.files_uploaded_in_period = 0
        if current_start is None or (
            reset_usage and period_start > current_start
        ):
            account.usage_period_starts_at = period_start

    @staticmethod
    def _subscription_status(provider_status: str) -> str:
        if provider_status in {"active", "trialing"}:
            return "active"
        if provider_status in {"past_due", "incomplete"}:
            return "past_due"
        if provider_status == "unpaid":
            return "unpaid"
        if provider_status in {"canceled", "incomplete_expired"}:
            return "cancelled"
        if provider_status == "paused":
            return "paused"
        return "not_configured"

    @staticmethod
    def _tenant_id(resource) -> UUID | None:
        raw = (resource.get("metadata") or {}).get("tenant_id") or resource.get(
            "client_reference_id"
        )
        try:
            return UUID(str(raw)) if raw else None
        except ValueError:
            return None

    @staticmethod
    def _price_for_currency(currency: str, product_code: str = "rubrica_base", billing_interval: str = "month") -> str:
        prices = {
            "rubrica_base": {
                "month": BillingService._configured_prices("ESSENTIAL", "MONTHLY"),
                "year": BillingService._configured_prices("ESSENTIAL", "ANNUAL"),
            },
            "rubrica_intermediate": {
                "month": BillingService._configured_prices("PROFESSIONAL", "MONTHLY"),
                "year": BillingService._configured_prices("PROFESSIONAL", "ANNUAL"),
            },
            "rubrica_team": {
                "month": BillingService._configured_prices("TEAM", "MONTHLY"),
                "year": BillingService._configured_prices("TEAM", "ANNUAL"),
            },
        }
        configured = prices.get(product_code, {}).get(billing_interval, {})
        price_id = configured.get(currency.upper())
        if not price_id:
            raise WorkflowError(
                f"Stripe price is not configured for {product_code} in {currency}",
                503,
            )
        return price_id

    @classmethod
    def _price_for_branch(cls, currency: str, product_code: str) -> str:
        branch = {"rubrica_intermediate": "PROFESSIONAL_BRANCH", "rubrica_team": "TEAM_BRANCH"}.get(product_code)
        if branch is None:
            raise WorkflowError("An active business plan is required for branch billing", 409)
        price_id = cls._configured_prices(branch, "MONTHLY").get(currency.upper())
        if not price_id:
            raise WorkflowError(f"Stripe branch price is not configured in {currency}", 503)
        return price_id

    @staticmethod
    def _configured_prices(plan: str, interval: str) -> dict[str, str | None]:
        return {
            currency: getattr(settings, f"STRIPE_PRICE_{plan}_{interval}_{currency}")
            for currency in ("BRL", "USD", "EUR", "JPY")
        }

    @staticmethod
    def _seat_price_for_currency(currency: str, billing_interval: str) -> str:
        interval = "MONTHLY" if billing_interval == "month" else "ANNUAL"
        price_id = getattr(
            settings,
            f"STRIPE_PRICE_SEAT_{interval}_{currency.upper()}",
            None,
        )
        if not price_id:
            raise WorkflowError(
                f"Stripe seat price is not configured in {currency}", 503
            )
        return price_id

    @staticmethod
    def _configured_seat_price_ids() -> frozenset[str]:
        return frozenset(
            value
            for interval in ("MONTHLY", "ANNUAL")
            for currency in ("BRL", "USD", "EUR", "JPY")
            if (value := getattr(settings, f"STRIPE_PRICE_SEAT_{interval}_{currency}"))
        )

    @staticmethod
    def business_features_enabled(database, tenant_id: UUID) -> bool:
        return BillingService.entitlement_enabled(
            database, tenant_id, BUSINESS_REPRESENTATION
        )

    @staticmethod
    def custom_stamp_placement_enabled(database, tenant_id: UUID) -> bool:
        return BillingService.entitlement_enabled(
            database, tenant_id, CUSTOM_STAMP_PLACEMENT
        )

    @staticmethod
    def custom_stamp_branding_enabled(database, tenant_id: UUID) -> bool:
        tenant = database.get(TenantEntity, tenant_id)
        return bool(
            tenant
            and tenant.kind == "business"
            and tenant.registration_type
            and tenant.registration_masked
            and BillingService.entitlement_enabled(
                database, tenant_id, CUSTOM_STAMP_BRANDING
            )
        )

    @staticmethod
    def email_invitations_enabled(database, tenant_id: UUID) -> bool:
        return BillingService.entitlement_enabled(
            database, tenant_id, EMAIL_INVITATIONS
        )

    @staticmethod
    def _account_entity(
        database,
        tenant_id: UUID,
        *,
        lock: bool = False,
        allow_closed: bool = True,
    ) -> BillingAccountEntity:
        statement = select(BillingAccountEntity).where(
            BillingAccountEntity.tenant_id == tenant_id
        )
        if lock:
            statement = statement.with_for_update()
        account = database.scalar(statement)
        if account is None:
            database.execute(
                insert(BillingAccountEntity)
                .values(tenant_id=tenant_id, status="not_configured")
                .on_conflict_do_nothing(index_elements=[BillingAccountEntity.tenant_id])
            )
            account = database.scalars(statement).one()
        if not allow_closed:
            closed_at = database.scalar(
                select(TenantEntity.workspace_closed_at).where(TenantEntity.id == tenant_id)
            )
            if closed_at is not None:
                raise WorkflowError("Workspace is closed", 410)
        if account.deleted_at is not None:
            account.deleted_at = None
        return account

    @staticmethod
    def _account(tenant_id: UUID, subject: str, roles: set[str]) -> BillingAccountRead:
        with SessionLocal.begin() as database:
            tenant_service.require_role(database, tenant_id, subject, roles, allow_over_limit=True)
            account = BillingService._account_entity(database, tenant_id)
            tenant = database.get(TenantEntity, tenant_id) if account.provider == "fake" else None
            unlimited = BillingService._has_unlimited_signatures(account)
            paid_access = BillingService._paid_access_enabled(account)
            plan = BillingService._plan(account)
            seats = BillingService.contracted_seat_count(account)
            files_limit = BillingService._active_plan_file_limit(account)
            unlimited_files = bool(account.complimentary_lifetime)
            return BillingAccountRead(
                id=account.id,
                tenant_id=account.tenant_id,
                status=account.status,
                provider=account.provider,
                provider_customer_id=account.provider_customer_id,
                provider_subscription_id=account.provider_subscription_id,
                current_product_code=account.current_product_code,
                plan_code=plan.code,
                contracted_seats=seats,
                pending_product_code=account.pending_product_code,
                pending_contracted_seats=account.pending_contracted_seats,
                pending_change_kind=account.pending_change_kind,
                pending_change_effective_at=account.pending_change_effective_at,
                entitlements=sorted(plan.entitlements),
                current_period_ends_at=account.current_period_ends_at,
                cancel_at_period_end=account.cancel_at_period_end,
                cancels_at=account.cancels_at,
                grace_period_ends_at=account.grace_period_ends_at,
                free_signatures_limit=account.free_signatures_limit,
                signatures_used=account.signatures_used,
                signatures_remaining=(
                    None
                    if unlimited or paid_access
                    else max(account.free_signatures_limit - account.signatures_used, 0)
                ),
                unlimited_signatures=unlimited,
                files_uploaded_in_period=account.files_uploaded_in_period,
                files_limit=files_limit,
                files_remaining=(
                    None
                    if unlimited_files or files_limit is None
                    else max(files_limit - account.files_uploaded_in_period, 0)
                ),
                unlimited_files=unlimited_files,
                email_invitations_enabled=(
                    account.complimentary_lifetime
                    or (
                        BillingService._normalize_product_code(
                            account.current_product_code
                        )
                        in BillingService.BUSINESS_PRODUCT_CODES
                        and BillingService._paid_access_enabled(account)
                    )
                ),
                custom_stamp_placement=BillingService.custom_stamp_placement_enabled(
                    database, tenant_id
                ),
                custom_stamp_branding=BillingService.custom_stamp_branding_enabled(
                    database, tenant_id
                ),
                trusted_timestamp=TRUSTED_TIMESTAMP in plan.entitlements,
                serproid_signature=SERPROID in plan.entitlements,
                team_management=TEAM_MANAGEMENT in plan.entitlements,
                usage_period_starts_at=account.usage_period_starts_at,
                complimentary_lifetime=account.complimentary_lifetime,
                can_activate_test_subscription=BillingService._can_activate_test_subscription(tenant, account),
                created_at=account.created_at,
            )


billing_service = BillingService()
