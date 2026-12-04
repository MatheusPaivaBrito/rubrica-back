"""Attach paid staging fixtures to monthly subscriptions in Stripe test mode."""

import os
from collections.abc import Mapping
from uuid import UUID

import stripe
from sqlalchemy import select

from core_api.infrastructure.database.connection import SessionLocal
from core_api.infrastructure.settings import settings
from core_api.modules.billing.billing_entity import BillingAccountEntity
from core_api.modules.billing.billing_service import BillingService
from core_api.modules.billing.plan_catalog import ESSENTIAL, PROFESSIONAL, TEAM
from core_api.modules.tenant.tenant_entity import TenantEntity

SEED_SOURCE = "rubrica_staging_seed"


def seed_stripe_subscriptions(workspaces: tuple[UUID, ...]) -> None:
    if settings.ENVIRONMENT != "staging" or os.getenv("ALLOW_STAGING_TEST_SEED") != "1":
        raise RuntimeError("Stripe fixture subscriptions are exclusive to the staging seed.")
    if settings.BILLING_PROVIDER != "stripe":
        return
    client = _stripe_test_client()
    for tenant_id in dict.fromkeys(workspaces):
        with SessionLocal.begin() as db:
            tenant = db.get(TenantEntity, tenant_id)
            account = db.scalar(select(BillingAccountEntity).where(
                BillingAccountEntity.tenant_id == tenant_id,
                BillingAccountEntity.deleted_at.is_(None),
            ).with_for_update())
            if not _eligible(tenant, account):
                continue
            try:
                _link_subscription(db, client, tenant, account)
            except stripe.StripeError as exc:
                raise RuntimeError(
                    f"Stripe test subscription could not be seeded for {tenant.slug} ({exc.code or type(exc).__name__})."
                ) from None
            print(f"[ok] Monthly Stripe test subscription linked to {tenant.slug}.")


def _stripe_test_client():
    key = settings.STRIPE_SECRET_KEY or ""
    if not key.startswith(("sk_test_", "rk_test_")):
        raise RuntimeError("The staging seed requires a Stripe test key.")

    return stripe.StripeClient(key, max_network_retries=2).v1

def _eligible(tenant, account) -> bool:
    return bool(
        tenant and tenant.deleted_at is None and tenant.status == "active" and tenant.workspace_closed_at is None
        and account and account.status == "active" and account.provider == "fake"
        and not account.complimentary_lifetime and not account.provider_customer_id
        and not account.provider_subscription_id and not account.pending_change_kind and not account.pending_provider_invoice_id
        and account.current_product_code in {ESSENTIAL, PROFESSIONAL, TEAM}
    )


def _link_subscription(db, client, tenant, account) -> None:
    currency = tenant.currency
    plan = account.current_product_code
    price_id = (
        BillingService._price_for_branch(currency, plan) if tenant.parent_workspace_id is not None
        else BillingService._price_for_currency(currency, plan, "month")
    )
    price = client.prices.retrieve(price_id)
    recurring = price.get("recurring") or {}
    if (
        price.get("livemode") is not False or not price.get("active")
        or price.get("currency") != currency.lower()
        or recurring.get("interval") != "month" or recurring.get("interval_count") != 1
        or type(price.get("unit_amount")) is not int or price["unit_amount"] <= 0
    ):
        raise RuntimeError(f"Configure an active monthly Stripe test price for {tenant.slug}.")

    workspace = str(tenant.id)
    metadata = {"tenant_id": workspace, "source": SEED_SOURCE, "product_code": plan}
    email = f"staging-workspace-{tenant.id.hex}@rubrica.invalid"
    customers = client.customers.list({"email": email, "limit": 2}).data
    if len(customers) > 1:
        raise RuntimeError(f"Multiple Stripe test customers match the seed for {tenant.slug}.")
    customer = customers[0] if customers else client.customers.create(
        {"email": email, "name": tenant.name, "source": "tok_visa", "metadata": metadata},
        options={"idempotency_key": f"rubrica-staging-seed-customer-{workspace}"},
    )
    customer_metadata = customer.get("metadata") or {}
    if (
        customer.get("livemode") is not False or customer_metadata.get("source") != SEED_SOURCE
        or customer_metadata.get("tenant_id") != workspace
    ):
        raise RuntimeError(f"Stripe test customer does not belong to the seed for {tenant.slug}.")

    subscriptions = client.subscriptions.list({
        "customer": customer.id, "status": "all", "limit": 2, "expand": ["data.latest_invoice"],
    }).data
    if len(subscriptions) > 1:
        raise RuntimeError(f"Multiple Stripe test subscriptions match the seed for {tenant.slug}.")
    subscription = subscriptions[0] if subscriptions else client.subscriptions.create(
        {
            "customer": customer.id, "items": [{"price": price_id, "quantity": 1}],
            "payment_behavior": "error_if_incomplete", "metadata": metadata, "expand": ["latest_invoice"],
        },
        options={"idempotency_key": f"rubrica-staging-seed-subscription-{workspace}"},
    )
    invoice = subscription.get("latest_invoice") or {}
    items = (subscription.get("items") or {}).get("data") or []
    subscription_metadata = subscription.get("metadata") or {}
    if (
        subscription.get("livemode") is not False or subscription.get("customer") != customer.id
        or subscription_metadata.get("source") != SEED_SOURCE or subscription_metadata.get("tenant_id") != workspace
        or subscription.get("status") != "active" or not isinstance(invoice, Mapping) or invoice.get("livemode") is not False
        or invoice.get("status") != "paid" or BillingService._invoice_subscription_id(invoice) != subscription.id
        or BillingService._stripe_id(invoice.get("customer")) != customer.id or invoice.get("currency") != currency.lower()
        or type(invoice.get("amount_paid")) is not int or invoice["amount_paid"] <= 0
        or len(items) != 1 or items[0].get("quantity") != 1 or (items[0].get("price") or {}).get("id") != price_id
    ):
        raise RuntimeError(f"No matching paid Stripe test subscription was found for {tenant.slug}.")
    BillingService._apply_event(db, "customer.subscription.created", subscription, tenant.id)
    BillingService._apply_event(db, "invoice.payment_succeeded", invoice, tenant.id)
