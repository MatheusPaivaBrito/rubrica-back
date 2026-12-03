"""Quote subscription capacity in Stripe before applying a paid change."""

import base64
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from uuid import UUID

import stripe
from sqlalchemy import select

from core_api.infrastructure.database.connection import SessionLocal
from core_api.infrastructure.settings import settings
from core_api.modules.billing.billing_entity import BillingPaymentEntity
from core_api.modules.billing.billing_schema import (
    BillingCapacityChangeRead,
    BillingCapacityLine,
    BillingCapacityQuoteCreate,
    BillingCapacityQuoteRead,
    BillingCapacityRead,
)
from core_api.modules.billing.billing_service import BillingService, billing_service
from core_api.modules.billing.plan_catalog import CATALOG, PROFESSIONAL, TEAM, document_limit
from core_api.modules.billing.providers.protocol import BillingProviderError
from core_api.modules.billing.providers.stripe_provider import StripeBillingProvider
from core_api.modules.signature_request.workflow_service import WorkflowError
from core_api.modules.tenant.tenant_entity import TenantEntity
from core_api.modules.tenant.tenant_service import tenant_service
from shared_kernel.time.datetime_service import DateTimeService

QUOTE_LIFETIME = timedelta(minutes=5)


def _token_signature(tenant_id: UUID, subject: str, payload: str) -> str:
    signed = json.dumps(["billing-capacity", str(tenant_id), subject, payload], separators=(",", ":"))
    return digest(settings.EVIDENCE_SECRET.encode(), signed.encode(), "sha256").hex()


def _sign_quote(tenant_id: UUID, subject: str, payload: dict) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()
    return f"{encoded}.{_token_signature(tenant_id, subject, encoded)}"


def _read_quote(tenant_id: UUID, subject: str, token: str) -> dict:
    payload, _, signature = token.partition(".")
    if not signature or not compare_digest(_token_signature(tenant_id, subject, payload).encode(), signature.encode()):
        raise WorkflowError("Invalid capacity quote", 422)
    return json.loads(base64.urlsafe_b64decode(payload))


def _stripe_connection(database, tenant_id, subject, *, lock=False):
    tenant_service.require_role(database, tenant_id, subject, {"admin"}, allow_over_limit=True)
    tenant = database.get(TenantEntity, tenant_id)
    account = BillingService._account_entity(database, tenant_id, lock=lock, allow_closed=False)
    if (
        not tenant or tenant.kind != "business" or tenant.status != "active"
        or account.current_product_code not in {PROFESSIONAL, TEAM}
        or account.provider != "stripe" or not account.provider_subscription_id
    ):
        raise WorkflowError("Capacity is available on a paid business subscription", 409)
    try:
        provider = StripeBillingProvider()
        subscription = stripe.Subscription.retrieve(account.provider_subscription_id, expand=["latest_invoice"])
    except (stripe.StripeError, BillingProviderError) as exc:
        raise WorkflowError("The subscription is temporarily unavailable", 502) from exc
    return tenant, account, provider, subscription


def _items(subscription):
    collection = subscription.get("items") or {}
    if collection.get("has_more"):
        raise WorkflowError("Review the subscription items before changing capacity", 409)
    grouped = {}
    seat_ids = BillingService._configured_seat_price_ids()
    document_ids = set(BillingService._configured_prices("DOCUMENT_PACK", "MONTHLY").values()) - {None}
    for item in collection.get("data") or []:
        price = item.get("price") or {}
        price_id = price.get("id")
        kind = "seat" if price_id in seat_ids else "document" if price_id in document_ids else "plan"
        if (
            kind in grouped or not price_id or not item.get("id")
            or type(price.get("unit_amount")) is not int or type(item.get("quantity")) is not int
            or item["quantity"] <= 0 or price.get("currency") != subscription.get("currency")
        ):
            raise WorkflowError("Review the subscription items before changing capacity", 409)
        grouped[kind] = item
    if "plan" not in grouped or grouped["plan"]["quantity"] != 1:
        raise WorkflowError("No eligible base plan was found on this subscription", 409)
    return grouped


def _invoice(subscription):
    latest = subscription.get("latest_invoice")
    return latest if isinstance(latest, Mapping) else {}


def _pending(account, subscription):
    return bool(account.pending_provider_invoice_id or subscription.get("pending_update"))


def _capacity_read(account, subscription, grouped):
    interval = (grouped["plan"]["price"].get("recurring") or {}).get("interval")
    if interval not in {"month", "year"}:
        raise WorkflowError("Unsupported billing interval", 409)
    pending = _pending(account, subscription)
    invoice = _invoice(subscription)
    lines = [
        BillingCapacityLine(kind=kind, quantity=item["quantity"], unit_amount_minor=item["price"]["unit_amount"])
        for kind, item in grouped.items()
    ]
    return BillingCapacityRead(
        currency=subscription["currency"].upper(),
        billing_interval=interval,
        lines=lines,
        recurring_subtotal_minor=sum(line.quantity * line.unit_amount_minor for line in lines),
        pending_payment=pending,
        invoice_url=invoice.get("hosted_invoice_url") if pending and invoice.get("status") == "open" else None,
        can_purchase=(
            interval == "month" and account.status == "active" and subscription.get("status") == "active"
            and not pending and not subscription.get("cancel_at_period_end") and not subscription.get("cancel_at")
            and not subscription.get("schedule") and subscription.get("collection_method") == "charge_automatically"
        ),
    )


def _read_catalog_price(provider, price_id, currency):
    price = provider.catalog_price(price_id)
    recurring = price.get("recurring") or {}
    if (
        price.get("active") is not True or price.get("currency") != currency.lower()
        or recurring.get("interval") != "month" or recurring.get("interval_count") != 1
        or type(price.get("unit_amount")) is not int
    ):
        raise WorkflowError("The monthly price is not available for this subscription", 409)
    return price["unit_amount"]


def _preview_proration(subscription_id, items, timestamp):
    preview = stripe.Invoice.create_preview(
        subscription=subscription_id,
        subscription_details={
            "items": items,
            "proration_date": timestamp,
            "proration_behavior": "always_invoice",
        },
    )
    if (preview.get("lines") or {}).get("has_more"):
        raise WorkflowError("The full proration could not be estimated", 409)
    amount = 0
    for line in (preview.get("lines") or {}).get("data") or []:
        parent = line.get("parent") or {}
        details = parent.get("subscription_item_details") or parent.get("invoice_item_details") or {}
        if not (details.get("proration") or line.get("proration")):
            continue
        tax = line.get("taxes") or line.get("tax_amounts") or []
        amount += line["amount"] + sum(
            entry.get("amount", 0) for entry in tax
            if (entry.get("tax_behavior") or ("inclusive" if entry.get("inclusive") else "exclusive")) == "exclusive"
        )
    return max(amount, 0)


def current_capacity(tenant_id: UUID, subject: str) -> BillingCapacityRead:
    with SessionLocal() as database:
        _, account, _, sub = _stripe_connection(database, tenant_id, subject)
        return _capacity_read(account, sub, _items(sub))


def quote_capacity(tenant_id: UUID, subject: str, request: BillingCapacityQuoteCreate) -> BillingCapacityQuoteRead:
    if not (request.seats or request.documents or request.upgrade_to_team):
        raise WorkflowError("Select at least one change to quote", 422)
    with SessionLocal() as database:
        tenant, account, provider, sub = _stripe_connection(database, tenant_id, subject)
        group = _items(sub)
        current = _capacity_read(account, sub, group)
        if not current.can_purchase or BillingService._product_code(sub) != account.current_product_code:
            raise WorkflowError("Monthly capacity changes are unavailable for this subscription", 409)
        if request.upgrade_to_team and (account.current_product_code != PROFESSIONAL or tenant.parent_workspace_id):
            raise WorkflowError("The current workspace cannot switch to Team here", 409)

        target_plan = TEAM if request.upgrade_to_team else account.current_product_code
        changes = []
        lines = {line.kind: line for line in current.lines}
        next_quantities = {}
        try:
            if request.upgrade_to_team:
                team_id = BillingService._price_for_currency(current.currency, TEAM, "month")
                team_amount = _read_catalog_price(provider, team_id, current.currency)
                changes.append({"id": group["plan"]["id"], "price": team_id, "quantity": 1})
                lines["plan"] = BillingCapacityLine(kind="plan", quantity=1, unit_amount_minor=team_amount)
            for kind, increase, price_group in (
                ("seat", request.seats, "SEAT"), ("document", request.documents, "DOCUMENT_PACK"),
            ):
                item = group.get(kind)
                quantity = (item["quantity"] if item else 0) + increase
                next_quantities[kind] = quantity
                if not increase:
                    continue
                if quantity > (999 if kind == "seat" else 100_000):
                    raise WorkflowError("Requested quantity exceeds the supported limit", 422)
                if item:
                    change = {"id": item["id"], "quantity": quantity}
                    unit_amount = item["price"]["unit_amount"]
                else:
                    price_id = BillingService._configured_prices(price_group, "MONTHLY").get(current.currency)
                    if not price_id:
                        raise WorkflowError("No monthly add-on price is configured for this currency", 503)
                    unit_amount = _read_catalog_price(provider, price_id, current.currency)
                    change = {"price": price_id, "quantity": quantity}
                changes.append(change)
                lines[kind] = BillingCapacityLine(kind=kind, quantity=quantity, unit_amount_minor=unit_amount)

            now = DateTimeService.utc_now()
            timestamp = int(now.timestamp())
            proration = _preview_proration(sub.id, changes, timestamp)
            recurring = sum(line.quantity * line.unit_amount_minor for line in lines.values())
            alternative = None
            if (
                request.seats and not request.upgrade_to_team and not tenant.parent_workspace_id
                and target_plan == PROFESSIONAL and 3 + next_quantities["seat"] >= 10
            ):
                team_id = BillingService._configured_prices("TEAM", "MONTHLY")[current.currency]
                if team_id:
                    retained_seats = group.get("seat", {}).get("quantity", 0)
                    if 10 + retained_seats >= 3 + next_quantities["seat"]:
                        alternative = _read_catalog_price(provider, team_id, current.currency)
                        alternative += retained_seats * lines["seat"].unit_amount_minor
                        if "document" in lines:
                            alternative += lines["document"].quantity * lines["document"].unit_amount_minor
                        if alternative >= recurring:
                            alternative = None
        except stripe.StripeError as exc:
            raise WorkflowError("Stripe was unable to preview the change", 502) from exc

        contracted = BillingService.PLAN_MEMBER_LIMITS[target_plan] + next_quantities["seat"]
        limit = document_limit(CATALOG[target_plan], next_quantities["document"] + account.legacy_seat_documents)
        before = StripeBillingProvider._priced_quantities(group.values())
        after = _target_quantities(group, changes)
        token = _sign_quote(tenant_id, subject, {
            "subscription": sub.id, "invoice": _invoice(sub).get("id"), "date": timestamp,
            "items": changes, "before": before, "after": after, "plan": target_plan,
            "seats": contracted, "documents": next_quantities["document"], "proration": proration,
        })
        return BillingCapacityQuoteRead(
            **current.model_dump(exclude={"lines", "recurring_subtotal_minor"}),
            lines=list(lines.values()), recurring_subtotal_minor=recurring, token=token,
            estimated_proration_minor=proration, contracted_seats=contracted, documents_limit=limit,
            team_alternative_subtotal_minor=alternative,
        )


def _target_quantities(group, changes):
    target = {item["id"]: (item["price"]["id"], item["quantity"]) for item in group.values()}
    for change in changes:
        key = change.get("id") or change["price"]
        current = target.get(key)
        target[key] = (change.get("price") or current[0], change["quantity"])
    return sorted(target.values())


def confirm_capacity(tenant_id: UUID, subject: str, token: str) -> BillingCapacityChangeRead:
    quote = _read_quote(tenant_id, subject, token)
    with SessionLocal.begin() as database:
        _, account, _, sub = _stripe_connection(database, tenant_id, subject, lock=True)
        if quote["subscription"] != sub.id or account.status == "cancelled":
            raise WorkflowError("The subscription changed. Request a new quote", 409)
        invoice = _invoice(sub)
        before = [tuple(item) for item in quote["before"]]
        after = [tuple(item) for item in quote["after"]]
        grouped = _items(sub)
        subscription_items = StripeBillingProvider._priced_quantities(grouped.values())
        pending = sub.get("pending_update") or {}
        pending_items = StripeBillingProvider._priced_quantities(pending.get("subscription_items") or [])
        matched = (
            invoice.get("id") and invoice.get("id") != quote["invoice"]
            and invoice.get("billing_reason") == "subscription_update"
            and ((invoice.get("status") == "paid" and subscription_items == after)
                 or (pending_items == after and invoice.get("status") == "open"))
        )
        zero_proration = (
            quote["proration"] == 0 and invoice.get("id") == quote["invoice"]
            and subscription_items == after and not pending
        )
        if not matched and not zero_proration:
            elapsed = DateTimeService.utc_now() - datetime.fromtimestamp(quote["date"], tz=UTC)
            if (
                elapsed > QUOTE_LIFETIME or invoice.get("id") != quote["invoice"]
                or subscription_items != before or not _capacity_read(account, sub, grouped).can_purchase
            ):
                raise WorkflowError("The quote expired or the subscription changed. Request a new quote", 409)
            try:
                proration = _preview_proration(sub.id, quote["items"], quote["date"])
                if proration != quote["proration"]:
                    raise WorkflowError("The prorated amount changed. Request a new quote", 409)
                updated = stripe.Subscription.modify(
                    sub.id, items=quote["items"], proration_date=quote["date"],
                    payment_behavior="pending_if_incomplete", proration_behavior="always_invoice",
                    expand=["latest_invoice"], idempotency_key="rubrica-capacity-" + sha256(token.encode()).hexdigest(),
                )
            except stripe.StripeError as exc:
                raise WorkflowError("The subscription change could not be confirmed", 502) from exc
            invoice = _invoice(updated)
            zero_proration = (
                quote["proration"] == 0 and invoice.get("id") == quote["invoice"] and not updated.get("pending_update")
                and StripeBillingProvider._priced_quantities(_items(updated).values()) == after
            )
            if not zero_proration and (not invoice.get("id") or invoice.get("id") == quote["invoice"]):
                raise WorkflowError("Stripe did not return a new invoice", 502)

        invoice_id = None if zero_proration else invoice["id"]
        if account.pending_provider_invoice_id not in (None, invoice_id):
            raise WorkflowError("Another change is awaiting confirmation", 409)
        account.pending_product_code = quote["plan"]
        account.pending_contracted_seats = quote["seats"]
        account.pending_extra_documents = quote["documents"]
        account.pending_change_kind = "upgrade"
        account.pending_provider_invoice_id = invoice_id
        recorded = invoice_id and database.scalar(select(BillingPaymentEntity.id).filter_by(
            provider="stripe", provider_payment_id=invoice_id, tenant_id=tenant_id,
            provider_subscription_id=sub.id, status="paid", deleted_at=None,
        ))
        applied = zero_proration or invoice.get("status") == "paid" or recorded is not None
        if applied:
            billing_service._commit_pending_change(account)
        return BillingCapacityChangeRead(
            status="applied" if applied else "pending_payment",
            invoice_url=invoice.get("hosted_invoice_url") if not applied else None,
        )
