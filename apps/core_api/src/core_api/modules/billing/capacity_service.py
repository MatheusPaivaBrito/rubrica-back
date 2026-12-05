"""Quote subscription capacity in Stripe before applying a paid change."""

import base64
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from uuid import UUID, uuid4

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
REDUCTION_SOURCE = "rubrica_capacity_reduction"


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


def _capacity_read(account, subscription, grouped, schedule=None):
    interval = (grouped["plan"]["price"].get("recurring") or {}).get("interval")
    if interval not in {"month", "year"}:
        raise WorkflowError("Unsupported billing interval", 409)
    pending = _pending(account, subscription)
    invoice = _invoice(subscription)
    lines = [
        BillingCapacityLine(kind=kind, quantity=item["quantity"], unit_amount_minor=item["price"]["unit_amount"])
        for kind, item in grouped.items()
    ]
    can_change = (
        interval == "month" and account.status == "active" and subscription.get("status") == "active"
        and not pending and not subscription.get("cancel_at_period_end") and not subscription.get("cancel_at")
        and subscription.get("collection_method") == "charge_automatically"
    )
    future = _future_reduction(schedule)
    quantities = dict(_phase_quantities(future["items"])) if future else {}
    professional_price = BillingService._configured_prices("PROFESSIONAL", "MONTHLY").get(subscription["currency"].upper())
    scheduled_plan = (
        PROFESSIONAL if professional_price in quantities and grouped["plan"]["price"]["id"] not in quantities else None
    )

    def reduction(kind):
        item = grouped.get(kind)
        return item["quantity"] - quantities.get(item["price"]["id"], 0) if item and future else 0

    return BillingCapacityRead(
        currency=subscription["currency"].upper(),
        billing_interval=interval,
        lines=lines,
        recurring_subtotal_minor=sum(line.quantity * line.unit_amount_minor for line in lines),
        pending_payment=pending,
        invoice_url=invoice.get("hosted_invoice_url") if (
            pending and invoice.get("status") == "open" and _is_capacity_invoice(subscription, invoice)
        ) else None,
        can_purchase=can_change and (not subscription.get("schedule") or (schedule is not None and future is None)),
        can_reduce=can_change and (not subscription.get("schedule") or schedule is not None)
        and (scheduled_plan is not None or any(kind in grouped for kind in ("seat", "document"))),
        scheduled_plan=scheduled_plan,
        scheduled_reduction_at=BillingService._timestamp(future["start_date"]) if future else None,
        scheduled_seat_reduction=reduction("seat"),
        scheduled_document_reduction=reduction("document"),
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


def _has_failed_attempt(db, tenant_id: UUID, subscription, invoice) -> bool:
    return bool(
        _is_capacity_invoice(subscription, invoice) and invoice.get("status") == "open"
        and db.scalar(select(BillingPaymentEntity.id).filter_by(
            provider="stripe", provider_payment_id=invoice["id"], tenant_id=tenant_id,
            provider_subscription_id=subscription.id, status="failed", deleted_at=None,
        ))
    )


def current_capacity(tenant_id: UUID, subject: str) -> BillingCapacityRead:
    with SessionLocal() as database:
        _, account, _, sub = _stripe_connection(database, tenant_id, subject)
        capacity = _capacity_read(account, sub, _items(sub), _reduction_schedule(sub))
        if capacity.pending_payment:
            capacity.payment_failed = _has_failed_attempt(database, tenant_id, sub, _invoice(sub))
        return capacity


def quote_capacity(tenant_id: UUID, subject: str, request: BillingCapacityQuoteCreate) -> BillingCapacityQuoteRead:
    if not (request.seats or request.documents or request.upgrade_to_team or request.target_plan or request.reduce):
        raise WorkflowError("Select at least one change to quote", 422)
    with SessionLocal() as database:
        tenant, account, provider, sub = _stripe_connection(database, tenant_id, subject)
        group = _items(sub)
        if request.reduce:
            return _quote_reduction(tenant_id, subject, request, account, sub, group)
        schedule = _reduction_schedule(sub)
        current = _capacity_read(account, sub, group, schedule)
        if not current.can_purchase or BillingService._product_code(sub) != account.current_product_code:
            raise WorkflowError("Monthly capacity changes are unavailable for this subscription", 409)
        if request.upgrade_to_team and (account.current_product_code != PROFESSIONAL or tenant.parent_workspace_id):
            raise WorkflowError("The current workspace cannot switch to Team here", 409)

        target_plan = request.target_plan or (TEAM if request.upgrade_to_team else account.current_product_code)
        plan_change = target_plan != account.current_product_code
        if request.target_plan and (request.upgrade_to_team or request.seats or request.documents or not plan_change or tenant.parent_workspace_id):
            raise WorkflowError("Select a different monthly plan for this workspace", 409)
        downgrade = plan_change and target_plan == PROFESSIONAL
        scheduled_downgrade = downgrade and settings.ENVIRONMENT == "production"
        changes = []
        lines = {line.kind: line for line in current.lines}
        next_quantities = {}
        try:
            if plan_change:
                new_price = BillingService._price_for_currency(current.currency, target_plan, "month")
                new_amount = _read_catalog_price(provider, new_price, current.currency)
                changes.append({"id": group["plan"]["id"], "price": new_price, "quantity": 1})
                lines["plan"] = BillingCapacityLine(kind="plan", quantity=1, unit_amount_minor=new_amount)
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
            proration = 0 if downgrade else _preview_proration(sub.id, changes, timestamp)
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
        effective_at = None
        quote = {
            "subscription": sub.id, "invoice": _invoice(sub).get("id"), "date": timestamp,
            "items": changes, "before": before, "after": after, "plan": target_plan,
            "seats": contracted, "documents": next_quantities["document"], "proration": proration,
            "no_proration": downgrade,
        }
        if scheduled_downgrade:
            _, effective_at = BillingService._subscription_period(sub)
            if effective_at is None or effective_at <= now:
                raise WorkflowError("The subscription renewal date is unavailable", 409)
            quote.update({
                "reduce": True, "effective": int(effective_at.timestamp()), "nonce": uuid4().hex,
                "scheduled": before, "schedule_id": schedule.id if schedule else None,
                "plan_prices": [group["plan"]["price"]["id"], new_price],
            })
        token = _sign_quote(tenant_id, subject, quote)
        return BillingCapacityQuoteRead(
            **current.model_dump(exclude={"lines", "recurring_subtotal_minor"}),
            lines=list(lines.values()), recurring_subtotal_minor=recurring, token=token,
            estimated_proration_minor=proration, contracted_seats=contracted, documents_limit=limit,
            team_alternative_subtotal_minor=alternative, effective_at=effective_at,
        )


def _target_quantities(group, changes):
    target = {item["id"]: (item["price"]["id"], item["quantity"]) for item in group.values()}
    for change in changes:
        key = change.get("id") or change["price"]
        current = target.get(key)
        target[key] = (change.get("price") or current[0], change["quantity"])
    return sorted(target.values())


def _phase_quantities(items):
    return sorted((BillingService._stripe_id(item["price"]), item["quantity"]) for item in items)


def _reduction_schedule(sub):
    schedule_id = BillingService._stripe_id(sub.get("schedule"))
    if not schedule_id:
        return None
    try:
        schedule = stripe.SubscriptionSchedule.retrieve(schedule_id)
    except stripe.StripeError as exc:
        raise WorkflowError("The scheduled capacity change is temporarily unavailable", 502) from exc
    phases = schedule.get("phases") or []
    current = schedule.get("current_phase") or {}
    if (
        (schedule.get("metadata") or {}).get("source") == REDUCTION_SOURCE
        and BillingService._stripe_id(schedule.get("subscription")) == sub.id
        and schedule.get("status") == "active" and len(phases) == 2
        and current.get("start_date") in {phase["start_date"] for phase in phases}
    ):
        return schedule
    return None


def _future_reduction(schedule):
    if schedule and schedule["current_phase"]["start_date"] == schedule["phases"][0]["start_date"]:
        return schedule["phases"][1]
    return None


def _quote_reduction(tenant_id, subject, request, account, sub, group):
    schedule = _reduction_schedule(sub)
    current = _capacity_read(account, sub, group, schedule)
    if (
        not current.can_reduce or request.upgrade_to_team or request.target_plan
        or (current.scheduled_plan and (request.seats or request.documents))
        or BillingService._product_code(sub) != account.current_product_code
    ):
        raise WorkflowError("This subscription cannot schedule a capacity reduction", 409)
    _, end = BillingService._subscription_period(sub)
    now = DateTimeService.utc_now()
    if end is None or end <= now:
        raise WorkflowError("The subscription renewal date is unavailable", 409)

    remaining = {line.kind: line.quantity for line in current.lines}
    for kind, quantity in (("seat", request.seats), ("document", request.documents)):
        if quantity > remaining.get(kind, 0):
            raise WorkflowError("You can only remove purchased add-ons", 422)
        remaining[kind] = remaining.get(kind, 0) - quantity

    before = StripeBillingProvider._priced_quantities(group.values())
    after = sorted((item["price"]["id"], remaining[kind]) for kind, item in group.items() if remaining[kind])
    future = _future_reduction(schedule)
    scheduled = _phase_quantities(future["items"]) if future else before
    if after == scheduled:
        raise WorkflowError("Select a different quantity to schedule", 422)

    lines = [line.model_copy(update={"quantity": remaining[line.kind]}) for line in current.lines if remaining[line.kind]]
    token = _sign_quote(tenant_id, subject, {
        "reduce": True, "subscription": sub.id, "invoice": _invoice(sub).get("id"),
        "date": int(now.timestamp()), "effective": int(end.timestamp()), "nonce": uuid4().hex,
        "before": before, "after": after, "scheduled": scheduled, "schedule_id": schedule.id if schedule else None,
    })
    return BillingCapacityQuoteRead(
        **current.model_dump(exclude={"lines", "recurring_subtotal_minor"}),
        lines=lines, recurring_subtotal_minor=sum(line.quantity * line.unit_amount_minor for line in lines),
        token=token, estimated_proration_minor=0, effective_at=end,
        contracted_seats=BillingService.PLAN_MEMBER_LIMITS[account.current_product_code] + remaining["seat"],
        documents_limit=document_limit(CATALOG[account.current_product_code], remaining["document"] + account.legacy_seat_documents),
    )


def _phase_discounts(discounts):
    result = []
    for discount in discounts or []:
        for key in ("discount", "promotion_code", "coupon"):
            if discount.get(key):
                result.append({key: BillingService._stripe_id(discount[key])})
                break
    return result or ""


def _schedule_phase(phase, quantities, *, next_phase=False, plan_prices=None):
    # Preserve the billing configuration of subscriptions managed by the app.
    # Stripe returns expanded discount and tax objects where writes take IDs.
    if any(phase.get(key) for key in ("add_invoice_items", "transfer_data", "trial_end", "billing_thresholds")):
        raise WorkflowError("Review the Stripe schedule configuration before changing capacity", 409)
    result = {
        key: phase[key] for key in (
            "collection_method", "currency", "description", "application_fee_percent", "metadata",
        ) if phase.get(key) is not None
    }
    for key in ("default_payment_method", "on_behalf_of"):
        if phase.get(key):
            result[key] = BillingService._stripe_id(phase[key])
    automatic_tax = phase.get("automatic_tax")
    if automatic_tax:
        result["automatic_tax"] = {key: automatic_tax[key] for key in ("enabled", "liability") if automatic_tax.get(key) is not None}
    result["default_tax_rates"] = [BillingService._stripe_id(rate) for rate in phase.get("default_tax_rates") or []]
    result["discounts"] = _phase_discounts(phase.get("discounts"))
    if invoice_settings := phase.get("invoice_settings"):
        result["invoice_settings"] = {key: value for key, value in invoice_settings.items() if value is not None}
    result["proration_behavior"] = "none"
    result["items"] = []
    for item in phase["items"]:
        price = BillingService._stripe_id(item["price"])
        if plan_prices and price == plan_prices[0]:
            price = plan_prices[1]
        quantity = quantities.get(price)
        if not quantity:
            continue
        if item.get("billing_thresholds"):
            raise WorkflowError("Review the Stripe schedule configuration before changing capacity", 409)
        result["items"].append({
            "price": price, "quantity": quantity, "metadata": item.get("metadata") or {},
            "tax_rates": [BillingService._stripe_id(rate) for rate in item.get("tax_rates") or []],
            "discounts": _phase_discounts(item.get("discounts")),
        })
    if next_phase:
        result.update(start_date=phase["end_date"], duration={"interval": "month", "interval_count": 1})
    else:
        result.update(start_date=phase["start_date"], end_date=phase["end_date"])
        if phase.get("billing_cycle_anchor"):
            result["billing_cycle_anchor"] = phase["billing_cycle_anchor"]
    return result


def _confirm_reduction(account, sub, quote, token):
    subscription_id = sub.id
    grouped = _items(sub)
    before = [tuple(item) for item in quote["before"]]
    after = [tuple(item) for item in quote["after"]]
    expected = [tuple(item) for item in quote["scheduled"]]
    schedule = _reduction_schedule(sub)
    future = _future_reduction(schedule)
    scheduled = _phase_quantities(future["items"]) if future else before
    _, end = BillingService._subscription_period(sub)
    now = DateTimeService.utc_now()
    if end is None or end <= now or int(end.timestamp()) != quote["effective"]:
        raise WorkflowError("The billing cycle changed. Request a new quote", 409)
    if before != StripeBillingProvider._priced_quantities(grouped.values()) or _invoice(sub).get("id") != quote["invoice"]:
        raise WorkflowError("The subscription changed. Request a new quote", 409)
    if after == scheduled and (schedule or not sub.get("schedule")):
        return BillingCapacityChangeRead(status="applied" if after == before else "scheduled")
    gates = _capacity_read(account, {**sub, "schedule": schedule}, grouped, schedule)
    can_confirm = gates.can_purchase if quote.get("plan_prices") else gates.can_reduce
    if (
        scheduled != expected or (schedule.id if schedule else None) != quote["schedule_id"]
        or now - datetime.fromtimestamp(quote["date"], tz=UTC) > QUOTE_LIFETIME
        # An initial Stripe schedule can already be attached on a retry of the
        # same create request. Its ID is checked against the idempotent response.
        or not can_confirm
    ):
        raise WorkflowError("The quote expired or the subscription changed. Request a new quote", 409)

    key = "rubrica-capacity-reduction-" + sha256(token.encode()).hexdigest()
    new_schedule_id = None
    try:
        if after == before:
            stripe.SubscriptionSchedule.release(schedule.id, idempotency_key=key)
            return BillingCapacityChangeRead(status="applied")
        if schedule and not future:
            stripe.SubscriptionSchedule.release(schedule.id, idempotency_key=f"{key}-release")
            sub = {**sub, "schedule": None}
            schedule = None
        if schedule is None:
            schedule = stripe.SubscriptionSchedule.create(
                from_subscription=subscription_id, idempotency_key=f"{key}-create",
            )
            attached = BillingService._stripe_id(sub.get("schedule"))
            if (
                (attached and attached != schedule.id) or schedule.get("status") != "active"
                or BillingService._stripe_id(schedule.get("subscription")) != subscription_id
                or len(schedule.get("phases") or []) != 1
            ):
                raise WorkflowError("Another Stripe schedule is already attached", 409)
            new_schedule_id = schedule.id
        phase = schedule["phases"][0]
        if phase["end_date"] != quote["effective"] or _phase_quantities(phase["items"]) != before:
            raise WorkflowError("The Stripe schedule changed. Request a new quote", 409)
        stripe.SubscriptionSchedule.modify(
            schedule.id, end_behavior="release", proration_behavior="none",
            metadata={"source": REDUCTION_SOURCE}, idempotency_key=key,
            phases=[
                _schedule_phase(phase, dict(before)),
                _schedule_phase(phase, dict(after), next_phase=True, plan_prices=quote.get("plan_prices")),
            ],
        )
    except (WorkflowError, stripe.InvalidRequestError) as exc:
        if new_schedule_id:
            try:
                stripe.SubscriptionSchedule.release(new_schedule_id, idempotency_key=f"{key}-rollback")
            except stripe.StripeError as release_error:
                raise WorkflowError("Review the incomplete capacity schedule in Stripe", 502) from release_error
        if isinstance(exc, WorkflowError):
            raise
        raise WorkflowError("The capacity reduction could not be scheduled", 502) from exc
    except stripe.StripeError as exc:
        raise WorkflowError("The capacity reduction could not be scheduled", 502) from exc
    return BillingCapacityChangeRead(status="scheduled")


def _is_capacity_invoice(subscription, invoice) -> bool:
    customer = BillingService._stripe_id(subscription.get("customer"))
    return bool(
        invoice.get("id") and invoice.get("billing_reason") == "subscription_update"
        and BillingService._invoice_subscription_id(invoice) == subscription.get("id")
        and customer and BillingService._stripe_id(invoice.get("customer")) == customer
        and invoice.get("currency") == subscription.get("currency")
    )


def _matches_capacity_invoice(subscription, previous_invoice, target, current_items):
    invoice = _invoice(subscription)
    if not _is_capacity_invoice(subscription, invoice) or invoice["id"] == previous_invoice:
        return False
    pending = subscription.get("pending_update") or {}
    if invoice.get("status") == "paid":
        return not pending and current_items == target
    if invoice.get("status") != "open":
        return False
    changes = pending.get("subscription_items") or []
    if StripeBillingProvider._priced_quantities(changes) == target:
        return True
    # Stripe can return only the changed items, identified by subscription item ID.
    original = {item["id"]: item for item in _items(subscription).values()}
    projected = dict(current_items)
    seen = set()
    for change in changes:
        item_id = change.get("id")
        source = original.get(item_id)
        old_price = source["price"]["id"] if source else None
        price = BillingService._stripe_id(change.get("price")) or old_price
        quantity = change.get("quantity", source["quantity"] if source else 1)
        if not price or price in seen or type(quantity) is not int or quantity <= 0:
            return False
        if price in projected and price != old_price:
            return False
        seen.add(price)
        if old_price is not None:
            projected.pop(old_price, None)
        projected[price] = quantity
    return bool(changes) and sorted(projected.items()) == target


def confirm_capacity(tenant_id: UUID, subject: str, token: str) -> BillingCapacityChangeRead:
    quote = _read_quote(tenant_id, subject, token)
    with SessionLocal.begin() as database:
        _, account, _, sub = _stripe_connection(database, tenant_id, subject, lock=True)
        if quote["subscription"] != sub.id or account.status == "cancelled":
            raise WorkflowError("The subscription changed. Request a new quote", 409)
        if quote.get("reduce"):
            return _confirm_reduction(account, sub, quote, token)
        invoice = _invoice(sub)
        before = [tuple(item) for item in quote["before"]]
        after = [tuple(item) for item in quote["after"]]
        grouped = _items(sub)
        subscription_items = StripeBillingProvider._priced_quantities(grouped.values())
        payment_failed = False
        matched = _matches_capacity_invoice(sub, quote["invoice"], after, subscription_items)
        zero_proration = (
            quote["proration"] == 0 and invoice.get("id") == quote["invoice"]
            and subscription_items == after and not sub.get("pending_update")
        )
        if not matched and not zero_proration:
            elapsed = DateTimeService.utc_now() - datetime.fromtimestamp(quote["date"], tz=UTC)
            schedule = _reduction_schedule(sub)
            if (
                elapsed > QUOTE_LIFETIME or invoice.get("id") != quote["invoice"]
                or subscription_items != before or not _capacity_read(account, sub, grouped, schedule).can_purchase
            ):
                raise WorkflowError("The quote expired or the subscription changed. Request a new quote", 409)
            try:
                proration = 0 if quote.get("no_proration") else _preview_proration(sub.id, quote["items"], quote["date"])
                if proration != quote["proration"]:
                    raise WorkflowError("The prorated amount changed. Request a new quote", 409)
                key = "rubrica-capacity-" + sha256(token.encode()).hexdigest()
                if schedule:
                    stripe.SubscriptionSchedule.release(schedule.id, idempotency_key=f"{key}-release")
                updated = stripe.Subscription.modify(
                    sub.id, items=quote["items"],
                    **({"proration_behavior": "none"} if quote.get("no_proration") else {
                        "proration_date": quote["date"], "proration_behavior": "always_invoice",
                        "payment_behavior": "pending_if_incomplete",
                    }),
                    expand=["latest_invoice"], idempotency_key=key,
                )
            except stripe.CardError as exc:
                payment_failed = True
                try:
                    updated = stripe.Subscription.retrieve(sub.id, expand=["latest_invoice"])
                except stripe.StripeError as read_error:
                    raise WorkflowError("The subscription change could not be confirmed", 502) from read_error
                if not _matches_capacity_invoice(
                    updated, quote["invoice"], after, StripeBillingProvider._priced_quantities(_items(updated).values()),
                ):
                    raise WorkflowError("Update your card before trying this purchase again", 402,
                                        code="capacity_card_declined") from exc
            except stripe.StripeError as exc:
                raise WorkflowError("The subscription change could not be confirmed", 502) from exc
            if updated.get("id") != sub.id:
                raise WorkflowError("Stripe did not confirm the quoted subscription change", 502)
            invoice = _invoice(updated)
            updated_items = StripeBillingProvider._priced_quantities(_items(updated).values())
            zero_proration = (
                quote["proration"] == 0 and invoice.get("id") == quote["invoice"] and not updated.get("pending_update")
                and updated_items == after
            )
            if not zero_proration and not _matches_capacity_invoice(updated, quote["invoice"], after, updated_items):
                raise WorkflowError("Stripe did not confirm the quoted subscription change", 502)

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
            payment_failed=not applied and (payment_failed or _has_failed_attempt(database, tenant_id, sub, invoice)),
            invoice_url=invoice.get("hosted_invoice_url") if invoice_id else None,
        )



def retry_capacity_payment(tenant_id: UUID, subject: str) -> BillingCapacityChangeRead:
    with SessionLocal.begin() as db:
        _, account, _, subscription = _stripe_connection(db, tenant_id, subject, lock=True)
        invoice = _invoice(subscription)
        customer_id = account.provider_customer_id
        recorded_invoice_id = account.pending_provider_invoice_id
        invoice_id = invoice.get("id")
        if (
            account.status == "cancelled" or not customer_id
            or (recorded_invoice_id != invoice_id and (recorded_invoice_id or not subscription.get("pending_update")))
            or not _is_capacity_invoice(subscription, invoice)
            or BillingService._stripe_id(subscription.get("customer")) != customer_id
        ):
            raise WorkflowError("No pending add-on invoice for this workspace", 409)
        if invoice.get("status") == "open":
            try:
                customer = stripe.Customer.retrieve(customer_id)
                method = BillingService._stripe_id((customer.get("invoice_settings") or {}).get("default_payment_method"))
                if not method:
                    raise WorkflowError("Update your card before trying this purchase again", 402,
                                        code="capacity_card_declined")
                invoice = stripe.Invoice.pay(
                    invoice_id, payment_method=method,
                    idempotency_key=f"rubrica-capacity-payment-{invoice_id}-{method}",
                )
            except stripe.CardError:
                return BillingCapacityChangeRead(
                    status="pending_payment", payment_failed=True, invoice_url=invoice.get("hosted_invoice_url"),
                )
            except stripe.StripeError as exc:
                raise WorkflowError("The add-on payment could not be retried", 502) from exc
        if invoice.get("id") != invoice_id or not _is_capacity_invoice(subscription, invoice):
            raise WorkflowError("Stripe did not confirm the add-on invoice", 502)
        if invoice.get("status") == "paid":
            BillingService._apply_event(db, "invoice.payment_succeeded", invoice, tenant_id)
            if not recorded_invoice_id:
                # Older builds could leave a Stripe pending update before the local transaction saved it.
                try:
                    refreshed = stripe.Subscription.retrieve(subscription.id)
                except stripe.StripeError as exc:
                    raise WorkflowError("The paid add-on invoice could not be synchronized", 502) from exc
                if (
                    refreshed.get("id") == subscription.id
                    and BillingService._stripe_id(refreshed.get("customer")) == customer_id
                    and not refreshed.get("pending_update")
                ):
                    BillingService._apply_event(db, "customer.subscription.updated", refreshed, tenant_id)
            return BillingCapacityChangeRead(status="applied", invoice_url=invoice.get("hosted_invoice_url"))
        if invoice.get("status") == "open":
            return BillingCapacityChangeRead(status="pending_payment", invoice_url=invoice.get("hosted_invoice_url"))
        raise WorkflowError("No pending add-on invoice for this workspace", 409)
