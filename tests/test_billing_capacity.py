import os
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import stripe
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from core_api.infrastructure.database.connection import engine as core_engine
from core_api.modules.billing import billing_service as billing, capacity_service as capacity
from core_api.modules.billing.billing_entity import BillingAccountEntity, BillingPaymentEntity
from core_api.modules.billing.billing_schema import BillingBranchPriceConfirmation, BillingCapacityQuoteCreate
from core_api.modules.billing.plan_catalog import PROFESSIONAL
from core_api.modules.signature_request.workflow_service import WorkflowError
from core_api.modules.tenant.tenant_entity import TenantEntity, TenantMemberEntity, TenantSeatRosterEntity
from core_api.modules.tenant.tenant_identity import protect_cnpj
from shared_kernel.time.datetime_service import DateTimeService

ADMIN = "admin@example.test"
BRANCH_ADMIN = "branch-admin@example.test"
MEMBER = "member@example.test"


def stripe_object(value):
    return stripe.StripeObject.construct_from(value, "fixture")


def subscription_item(price_id, quantity, unit_amount):
    return {
        "id": f"si_{price_id}", "quantity": quantity,
        "price": {"id": price_id, "currency": "brl", "unit_amount": unit_amount, "recurring": {"interval": "month"}},
    }


def purchase_invoice(**overrides):
    return {
        "id": "in_addons", "customer": "cus_branch_a", "currency": "brl",
        "parent": {"subscription_details": {"subscription": "sub_branch_a"}},
        "billing_reason": "subscription_update", "status": "paid", **overrides,
    }


def business_workspace(slug, cnpj, parent=None):
    encrypted, lookup, masked = protect_cnpj(cnpj)
    return TenantEntity(
        name=slug, slug=slug, kind="business", status="active", country_code="BR", currency="BRL",
        parent_workspace_id=parent, legal_name=slug, registration_country="BR", registration_type="BR_CNPJ",
        registration_value_encrypted=encrypted, registration_lookup_hmac=lookup, registration_masked=masked,
    )


@pytest.fixture
def capacity_database():
    with ExitStack() as cleanup:
        if os.getenv("RUBRICA_DATABASE_TESTS") == "1":
            connection = cleanup.enter_context(core_engine.connect())
            cleanup.callback(connection.begin().rollback)
            yield sessionmaker(connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
        else:
            engine = create_engine("sqlite://")
            cleanup.callback(engine.dispose)
            for model in (TenantEntity, TenantMemberEntity, TenantSeatRosterEntity, BillingAccountEntity, BillingPaymentEntity):
                model.__table__.create(engine)
            yield sessionmaker(engine)


@pytest.fixture
def branch_billing(monkeypatch, capacity_database):
    factory = capacity_database
    monkeypatch.setattr(capacity, "SessionLocal", factory)
    monkeypatch.setattr(billing, "SessionLocal", factory)
    monkeypatch.setattr(capacity.settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    for name, price in (
        ("PROFESSIONAL_BRANCH", "price_branch"), ("SEAT", "price_seat"), ("DOCUMENT_PACK", "price_document"),
    ):
        monkeypatch.setattr(capacity.settings, f"STRIPE_PRICE_{name}_MONTHLY_BRL", price)

    with factory.begin() as db:
        headquarters = business_workspace("hq", "97000041000110")
        db.add(headquarters)
        db.flush()
        branches = {
            name: business_workspace(name, cnpj, headquarters.id)
            for name, cnpj in (("branch_a", "97000042000164"), ("branch_b", "97000043000109"))
        }
        db.add_all(branches.values())
        db.flush()
        ids = {name: tenant.id for name, tenant in branches.items()}
        ids["hq"] = headquarters.id
        db.add_all([
            TenantMemberEntity(tenant_id=ids["hq"], auth_user_id=ADMIN, role="admin", status="active"),
            TenantMemberEntity(tenant_id=ids["branch_a"], auth_user_id=MEMBER, role="member", status="active"),
            TenantMemberEntity(tenant_id=ids["branch_b"], auth_user_id=BRANCH_ADMIN, role="admin", status="active"),
        ])
        for name, tenant_id in ids.items():
            db.add(BillingAccountEntity(
                tenant_id=tenant_id, provider="stripe", status="active", current_product_code=PROFESSIONAL,
                contracted_seats=5, extra_documents=20, legacy_seat_documents=7,
                provider_customer_id=f"cus_{name}", provider_subscription_id=f"sub_{name}",
            ))

    now = datetime(2027, 1, 3, 12, tzinfo=UTC)
    clock = Mock(return_value=now)
    monkeypatch.setattr(DateTimeService, "utc_now", clock)
    end = int((now + timedelta(days=2)).timestamp())
    items = [
        subscription_item("price_branch", 1, 4990),
        subscription_item("price_seat", 2, 1490),
        subscription_item("price_document", 20, 30),
    ]
    sub = {
        "id": "sub_branch_a", "customer": "cus_branch_a", "currency": "brl", "status": "active",
        "collection_method": "charge_automatically", "current_period_end": end,
        "latest_invoice": {"id": "in_current", "status": "paid"},
        "items": {"data": items},
    }
    future = {
        "id": "sub_sched_branch_a", "subscription": sub["id"], "status": "active",
        "metadata": {},
        "current_phase": {"start_date": end - 31 * 86400, "end_date": end},
        "phases": [{
            "start_date": end - 31 * 86400, "end_date": end,
            "items": [{"price": item["price"]["id"], "quantity": item["quantity"]} for item in items],
        }],
    }

    def create_schedule(*, from_subscription, idempotency_key):
        assert from_subscription == sub["id"]
        sub["schedule"] = future["id"]
        return stripe_object(future)

    def modify_schedule(schedule_id, **params):
        assert schedule_id == future["id"]
        future["phases"] = params["phases"]
        future["metadata"] = params["metadata"]
        return stripe_object(future)

    def release_schedule(schedule_id, **params):
        assert schedule_id == future["id"]
        sub.pop("schedule")
        return stripe_object(future)

    stripe_api = SimpleNamespace(
        read=Mock(side_effect=lambda *args, **params: stripe_object(sub)),
        invoice=Mock(return_value={"lines": {"data": [{"amount": 300, "proration": True}]}}),
        purchase=Mock(),
        schedule=Mock(side_effect=lambda schedule_id: stripe_object(future)),
        create=Mock(side_effect=create_schedule),
        modify=Mock(side_effect=modify_schedule),
        release=Mock(side_effect=release_schedule),
    )

    def unexpected_purchase(*args, **kwargs):
        pytest.fail("This scenario must leave the Stripe subscription unchanged")

    stripe_api.purchase.side_effect = unexpected_purchase
    monkeypatch.setattr(stripe.Subscription, "retrieve", stripe_api.read)
    monkeypatch.setattr(stripe.Invoice, "create_preview", stripe_api.invoice)
    monkeypatch.setattr(stripe.Subscription, "modify", stripe_api.purchase)
    monkeypatch.setattr(stripe.SubscriptionSchedule, "retrieve", stripe_api.schedule)
    monkeypatch.setattr(stripe.SubscriptionSchedule, "create", stripe_api.create)
    monkeypatch.setattr(stripe.SubscriptionSchedule, "modify", stripe_api.modify)
    monkeypatch.setattr(stripe.SubscriptionSchedule, "release", stripe_api.release)
    return SimpleNamespace(db=factory, ids=ids, clock=clock, sub=sub, schedule=future, api=stripe_api)


def quote_reduction(case, *, seats=0, documents=0):
    return capacity.quote_capacity(case.ids["branch_a"], ADMIN, BillingCapacityQuoteCreate(
        reduce=True, seats=seats, documents=documents,
    ))


def quote_purchase(case):
    return capacity.quote_capacity(case.ids["branch_a"], ADMIN, BillingCapacityQuoteCreate(seats=1))


def confirm(case, quote):
    return capacity.confirm_capacity(case.ids["branch_a"], ADMIN, quote.token)


def assert_addons(case, seat_count, document_count):
    with case.db() as db:
        accounts = {account.tenant_id: account for account in db.scalars(select(BillingAccountEntity))}
        branch = accounts[case.ids["branch_a"]]
        assert (branch.contracted_seats, branch.extra_documents) == (seat_count, document_count)
        for workspace in ("hq", "branch_b"):
            sibling = accounts[case.ids[workspace]]
            assert (sibling.contracted_seats, sibling.extra_documents, sibling.pending_provider_invoice_id) == (5, 20, None)


def set_purchase_result(case, *, invoice, items, pending=None):
    case.api.purchase.side_effect = None
    case.api.purchase.return_value = stripe_object({
        **case.sub, "latest_invoice": invoice, "items": {"data": items}, "pending_update": pending,
    })


@pytest.mark.parametrize("change", [
    "expired_quote", "renewal_advanced", "new_invoice", "changed_quantity", "scheduled_cancellation", "payment_pending",
])
def test_reduction_rejects_stale_or_ineligible_confirmation(branch_billing, change):
    case = branch_billing
    quote = quote_reduction(case, seats=1)
    if change == "expired_quote":
        case.clock.return_value += timedelta(minutes=6)
    elif change == "renewal_advanced":
        case.sub["current_period_end"] += 31 * 86400
    elif change == "new_invoice":
        case.sub["latest_invoice"] = {"id": "in_renewed", "status": "paid"}
    elif change == "changed_quantity":
        case.sub["items"]["data"][1]["quantity"] = 3
    elif change == "scheduled_cancellation":
        case.sub["cancel_at_period_end"] = True
    else:
        case.sub["pending_update"] = {"expires_at": case.sub["current_period_end"]}

    with pytest.raises(WorkflowError) as blocked:
        confirm(case, quote)

    assert blocked.value.status_code == 409
    case.api.create.assert_not_called()
    case.api.modify.assert_not_called()
    assert_addons(case, 5, 20)


def test_edit_requires_a_fresh_quote_and_preserves_current_branch_capacity(branch_billing):
    case = branch_billing
    first = quote_reduction(case, seats=1)
    competing = quote_reduction(case, documents=5)
    assert confirm(case, first).status == "scheduled"
    with pytest.raises(WorkflowError, match="Request a new quote"):
        confirm(case, competing)
    updated = quote_reduction(case, seats=1, documents=5)
    assert confirm(case, updated).status == "scheduled"
    summary = capacity.current_capacity(case.ids["branch_a"], ADMIN)
    assert (summary.scheduled_seat_reduction, summary.scheduled_document_reduction) == (1, 5)
    assert (case.api.create.call_count, case.api.modify.call_count) == (1, 2)
    case.api.invoice.assert_not_called()
    assert_addons(case, 5, 20)


def test_removing_all_addons_preserves_legacy_quota_and_other_workspaces(branch_billing):
    case = branch_billing
    quote = quote_reduction(case, seats=2, documents=20)
    assert (quote.contracted_seats, quote.documents_limit, quote.recurring_subtotal_minor) == (3, 87, 4990)
    assert confirm(case, quote).status == "scheduled"
    assert_addons(case, 5, 20)
    assert case.schedule["phases"][1]["items"][0]["price"] == "price_branch"
    assert len(case.schedule["phases"][1]["items"]) == 1

    case.clock.return_value += timedelta(days=2)
    snapshot = {**case.sub, "items": {"data": case.sub["items"]["data"][:1]}}
    with case.db.begin() as db:
        assert billing.BillingService._apply_event(db, "customer.subscription.updated", snapshot, case.ids["branch_a"])
    assert_addons(case, 3, 0)


@pytest.mark.parametrize("subject", [MEMBER, BRANCH_ADMIN])
def test_member_and_sibling_admin_cannot_quote_branch_addons(branch_billing, subject):
    case = branch_billing
    with pytest.raises(WorkflowError) as blocked:
        capacity.quote_capacity(case.ids["branch_a"], subject, BillingCapacityQuoteCreate(reduce=True, seats=1))

    assert blocked.value.status_code == 403
    case.api.read.assert_not_called()


def test_reduction_quote_cannot_be_confirmed_in_sibling_workspace(branch_billing):
    case = branch_billing
    quote = quote_reduction(case, seats=1)
    case.api.read.reset_mock()
    with pytest.raises(WorkflowError, match="Invalid capacity quote"):
        capacity.confirm_capacity(case.ids["branch_b"], ADMIN, quote.token)
    case.api.read.assert_not_called()
    case.api.create.assert_not_called()


def test_reduction_releases_only_its_draft_after_definitive_stripe_rejection(branch_billing):
    case = branch_billing
    quote = quote_reduction(case, seats=1)
    apply = case.api.modify.side_effect
    case.api.modify.side_effect = stripe.InvalidRequestError("Bad phase", "phases")
    with pytest.raises(WorkflowError) as failed:
        confirm(case, quote)
    assert failed.value.status_code == 502
    assert "schedule" not in case.sub
    case.api.release.assert_called_once()
    assert case.api.release.call_args.kwargs["idempotency_key"].endswith("-rollback")
    assert_addons(case, 5, 20)

    case.api.modify.side_effect = apply
    assert confirm(case, quote_reduction(case, seats=1)).status == "scheduled"


@pytest.mark.parametrize("already_applied", [False, True], ids=["request_not_applied", "response_lost_after_apply"])
def test_reduction_retries_same_request_after_stripe_timeout(branch_billing, already_applied):
    case = branch_billing
    quote = quote_reduction(case, seats=1)
    apply = case.api.modify.side_effect

    def time_out(schedule_id, **params):
        if already_applied:
            apply(schedule_id, **params)
        raise stripe.APIConnectionError("Connection interrupted")

    case.api.modify.side_effect = time_out
    with pytest.raises(WorkflowError) as failed:
        confirm(case, quote)
    assert failed.value.status_code == 502
    case.api.release.assert_not_called()
    case.api.modify.side_effect = apply

    assert confirm(case, quote).status == "scheduled"
    assert case.api.modify.call_count == (1 if already_applied else 2)
    assert len({call.kwargs["idempotency_key"] for call in case.api.create.call_args_list}) == 1
    assert len({call.kwargs["idempotency_key"] for call in case.api.modify.call_args_list}) == 1
    assert_addons(case, 5, 20)


@pytest.mark.parametrize(("invoice_update", "seat_count"), [
    pytest.param({"billing_reason": "subscription_cycle"}, 3, id="renewal_invoice"),
    pytest.param({"parent": {"subscription_details": {"subscription": "sub_branch_b"}}}, 3, id="sibling_subscription"),
    pytest.param({"customer": "cus_branch_b"}, 3, id="sibling_customer"),
    pytest.param({"currency": "jpy"}, 3, id="wrong_currency"),
    pytest.param({}, 2, id="paid_but_addons_have_not_changed"),
])
def test_purchase_requires_matching_proration_and_quantities(branch_billing, invoice_update, seat_count):
    case = branch_billing
    quote = quote_purchase(case)
    plan, _, documents = case.sub["items"]["data"]
    set_purchase_result(
        case, invoice=purchase_invoice(**invoice_update),
        items=[plan, subscription_item("price_seat", seat_count, 1490), documents],
    )
    with pytest.raises(WorkflowError) as failed:
        confirm(case, quote)

    assert failed.value.status_code == 502
    assert_addons(case, 5, 20)


@pytest.mark.parametrize("expanded_price", [False, True], ids=["price_id", "expanded_price"])
def test_pending_purchase_accepts_both_stripe_price_reference_formats(branch_billing, expanded_price):
    case = branch_billing
    quote = quote_purchase(case)
    plan, _, documents = case.sub["items"]["data"]
    target = [plan, subscription_item("price_seat", 3, 1490), documents]
    pending_items = target if expanded_price else [
        {**item, "price": item["price"]["id"]} for item in target
    ]
    pending = {"subscription_items": pending_items}
    open_invoice = purchase_invoice(status="open", hosted_invoice_url="https://invoice.stripe.com/fixture")
    set_purchase_result(case, invoice=open_invoice, items=case.sub["items"]["data"], pending=pending)
    result = confirm(case, quote)
    assert result.status == "pending_payment" and result.invoice_url == open_invoice["hosted_invoice_url"]
    case.sub.update(latest_invoice=open_invoice, pending_update=pending)
    assert confirm(case, quote).status == "pending_payment"
    case.api.purchase.assert_called_once()
    assert_addons(case, 5, 20)

    with case.db.begin() as db:
        invoice = purchase_invoice(amount_paid=300)
        assert billing.BillingService._apply_event(db, "invoice.payment_succeeded", invoice, case.ids["branch_a"])
        assert not billing.BillingService._apply_event(db, "invoice.payment_succeeded", invoice, case.ids["branch_a"])
    assert_addons(case, 6, 20)


def test_decline_with_partial_pending_items_can_be_paid_with_a_replacement_card(branch_billing, monkeypatch):
    case = branch_billing
    quote = quote_purchase(case)
    seat = case.sub["items"]["data"][1]
    pending = {"subscription_items": [{"id": seat["id"], "quantity": 3}]}
    invoice = purchase_invoice(status="open", hosted_invoice_url="https://invoice.stripe.com/fixture")

    def decline(*args, **kwargs):
        case.sub.update(latest_invoice=invoice, pending_update=pending)
        raise stripe.CardError("Card declined", None, "card_declined")

    case.api.purchase.side_effect = decline
    result = confirm(case, quote)
    assert (result.status, result.invoice_url, result.payment_failed) == ("pending_payment", invoice["hosted_invoice_url"], True)
    assert_addons(case, 5, 20)
    assert not capacity.current_capacity(case.ids["branch_a"], ADMIN).payment_failed
    with case.db.begin() as db:
        billing.BillingService._apply_event(db, "invoice.payment_failed", invoice, case.ids["branch_a"])
    assert capacity.current_capacity(case.ids["branch_a"], ADMIN).payment_failed

    customer = Mock(return_value={"invoice_settings": {"default_payment_method": "pm_replacement"}})
    def pay_original(*args, **kwargs):
        paid = purchase_invoice(amount_paid=300, hosted_invoice_url=invoice["hosted_invoice_url"])
        seat["quantity"] = 3
        case.sub.update(latest_invoice=paid, pending_update=None)
        return paid

    pay = Mock(side_effect=pay_original)
    monkeypatch.setattr(stripe.Customer, "retrieve", customer)
    monkeypatch.setattr(stripe.Invoice, "pay", pay)
    result = capacity.retry_capacity_payment(case.ids["branch_a"], ADMIN)
    assert result.status == "applied" and not result.payment_failed
    assert not capacity.current_capacity(case.ids["branch_a"], ADMIN).payment_failed
    pay.assert_called_once_with(
        invoice["id"], payment_method="pm_replacement",
        idempotency_key=f"rubrica-capacity-payment-{invoice['id']}-pm_replacement",
    )
    assert_addons(case, 6, 20)
    case.api.purchase.assert_called_once()
    with pytest.raises(WorkflowError) as repeat:
        capacity.retry_capacity_payment(case.ids["branch_a"], ADMIN)
    assert repeat.value.status_code == 409
    pay.assert_called_once()


def test_retry_reconciles_a_stripe_update_left_pending_by_an_older_build(branch_billing, monkeypatch):
    case = branch_billing
    seat = case.sub["items"]["data"][1]
    case.sub.update(
        latest_invoice=purchase_invoice(status="open"),
        pending_update={"subscription_items": [{"id": seat["id"], "quantity": 3}]},
    )
    monkeypatch.setattr(stripe.Customer, "retrieve", Mock(return_value={
        "invoice_settings": {"default_payment_method": "pm_replacement"},
    }))

    def pay_original(*args, **kwargs):
        paid = purchase_invoice(amount_paid=300)
        seat["quantity"] = 3
        case.sub.update(latest_invoice=paid, pending_update=None)
        return paid

    pay = Mock(side_effect=pay_original)
    monkeypatch.setattr(stripe.Invoice, "pay", pay)
    assert capacity.retry_capacity_payment(case.ids["branch_a"], ADMIN).status == "applied"
    assert_addons(case, 6, 20)
    pay.assert_called_once()
    case.api.purchase.assert_not_called()


def test_retry_does_not_pay_an_unrelated_invoice(branch_billing, monkeypatch):
    case = branch_billing
    case.sub.update(
        latest_invoice=purchase_invoice(status="open", billing_reason="subscription_cycle"),
        pending_update={"subscription_items": [{"id": "si_seat", "quantity": 3}]},
    )
    pay = Mock()
    monkeypatch.setattr(stripe.Invoice, "pay", pay)
    with pytest.raises(WorkflowError) as denied:
        capacity.retry_capacity_payment(case.ids["branch_a"], ADMIN)
    assert denied.value.status_code == 409
    pay.assert_not_called()


def test_card_decline_without_a_new_invoice_offers_card_recovery(branch_billing):
    case = branch_billing
    quote = quote_purchase(case)
    case.api.purchase.side_effect = stripe.CardError("Card declined", None, "card_declined")
    with pytest.raises(WorkflowError) as declined:
        confirm(case, quote)
    assert (declined.value.status_code, declined.value.code) == (402, "capacity_card_declined")
    assert_addons(case, 5, 20)


def test_purchase_recovers_a_paid_proration_without_resending_after_timeout(branch_billing):
    case = branch_billing
    quote = quote_purchase(case)

    def apply_and_lose_response(*args, **kwargs):
        case.sub["items"]["data"][1]["quantity"] = 3
        case.sub["latest_invoice"] = purchase_invoice(hosted_invoice_url="https://invoice.stripe.com/fixture")
        raise stripe.APIConnectionError("Response lost")

    case.api.purchase.side_effect = apply_and_lose_response
    with pytest.raises(WorkflowError) as failed:
        confirm(case, quote)
    assert failed.value.status_code == 502
    assert_addons(case, 5, 20)
    result = confirm(case, quote)
    assert result.status == "applied"
    assert result.invoice_url == "https://invoice.stripe.com/fixture"
    case.api.purchase.assert_called_once()
    assert case.api.purchase.call_args.args == ("sub_branch_a",)
    assert_addons(case, 6, 20)


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_team_to_professional_keeps_extras_on_the_same_subscription(branch_billing, monkeypatch, environment):
    case = branch_billing
    tenant_id = case.ids["branch_a"]
    monkeypatch.setattr(capacity.settings, "ENVIRONMENT", environment)
    monkeypatch.setattr(capacity.settings, "STRIPE_PRICE_TEAM_MONTHLY_BRL", "price_team")
    monkeypatch.setattr(capacity.settings, "STRIPE_PRICE_PROFESSIONAL_MONTHLY_BRL", "price_professional")
    monkeypatch.setattr(capacity.StripeBillingProvider, "catalog_price", lambda *_args: {
        "active": True, "currency": "brl", "unit_amount": 6990,
        "recurring": {"interval": "month", "interval_count": 1},
    })
    with case.db.begin() as db:
        db.get(TenantEntity, tenant_id).parent_workspace_id = None
        db.add(TenantMemberEntity(tenant_id=tenant_id, auth_user_id=ADMIN, role="admin", status="active"))
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        account.current_product_code = "rubrica_team"
        account.contracted_seats = 12
    plan = subscription_item("price_team", 1, 14990)
    case.sub["items"]["data"][0] = plan
    case.schedule["phases"][0]["items"][0] = {"price": "price_team", "quantity": 1}

    quote = capacity.quote_capacity(tenant_id, ADMIN, BillingCapacityQuoteCreate(target_plan=PROFESSIONAL))
    assert (quote.recurring_subtotal_minor, quote.contracted_seats, quote.documents_limit) == (10570, 5, 107)
    assert [(line.kind, line.quantity) for line in quote.lines] == [("plan", 1), ("seat", 2), ("document", 20)]
    assert quote.estimated_proration_minor == 0

    if environment == "staging":
        _, seat, documents = case.sub["items"]["data"]
        set_purchase_result(
            case, invoice=case.sub["latest_invoice"],
            items=[subscription_item("price_professional", 1, 6990), seat, documents],
        )
        assert confirm(case, quote).status == "applied"
        assert case.api.purchase.call_args.kwargs["proration_behavior"] == "none"
        assert case.api.purchase.call_args.kwargs["items"] == [{"id": plan["id"], "price": "price_professional", "quantity": 1}]
        assert_addons(case, 5, 20)
    else:
        assert quote.effective_at is not None
        assert confirm(case, quote).status == "scheduled"
        case.api.purchase.assert_not_called()
        assert_addons(case, 12, 20)
        assert {item["price"]: item["quantity"] for item in case.schedule["phases"][1]["items"]} == {
            "price_professional": 1, "price_seat": 2, "price_document": 20,
        }
        assert capacity.current_capacity(tenant_id, ADMIN).scheduled_plan == PROFESSIONAL
        assert confirm(case, quote_reduction(case, seats=0)).status == "applied"
        assert capacity.current_capacity(tenant_id, ADMIN).scheduled_plan is None


def test_zero_proration_does_not_open_the_previous_invoice(branch_billing):
    case = branch_billing
    case.api.invoice.return_value = {"lines": {"data": []}}
    previous_invoice = {**case.sub["latest_invoice"], "hosted_invoice_url": "https://invoice.stripe.com/previous"}
    quote = quote_purchase(case)
    plan, _, documents = case.sub["items"]["data"]
    set_purchase_result(
        case, invoice=previous_invoice,
        items=[plan, subscription_item("price_seat", 3, 1490), documents],
    )

    result = confirm(case, quote)
    assert (result.status, result.invoice_url) == ("applied", None)
    assert_addons(case, 6, 20)


@pytest.mark.parametrize(("currency", "amount"), [("BRL", 4990), ("USD", 990), ("EUR", 890), ("JPY", 1490)])
def test_branch_checkout_confirms_exact_catalog_minor_units(monkeypatch, currency, amount):
    catalog = Mock(return_value={
        "active": True, "currency": currency.lower(), "unit_amount": amount,
        "recurring": {"interval": "month", "interval_count": 1},
    })
    monkeypatch.setattr(billing, "StripeBillingProvider", lambda: SimpleNamespace(catalog_price=catalog))
    confirmation = BillingBranchPriceConfirmation(currency=currency, unit_amount=amount)

    billing.BillingService._verify_branch_checkout_price("price_branch", currency, confirmation)

    catalog.assert_called_once_with("price_branch")


@pytest.mark.parametrize("override", [
    pytest.param({"active": False}, id="archived_price"),
    pytest.param({"currency": "usd"}, id="wrong_currency"),
    pytest.param({"unit_amount": 4990.0}, id="non_integer_catalog_amount"),
    pytest.param({"recurring": {"interval": "year", "interval_count": 1}}, id="annual_price"),
    pytest.param({"recurring": {"interval": "month", "interval_count": 2}}, id="every_two_months"),
])
def test_branch_checkout_rejects_catalog_values_different_from_monthly_offer(monkeypatch, override):
    catalog = {
        "active": True, "currency": "brl", "unit_amount": 4990,
        "recurring": {"interval": "month", "interval_count": 1},
    } | override
    monkeypatch.setattr(billing, "StripeBillingProvider", lambda: SimpleNamespace(catalog_price=lambda _: catalog))
    confirmation = BillingBranchPriceConfirmation(currency="BRL", unit_amount=4990)
    with pytest.raises(WorkflowError) as blocked:
        billing.BillingService._verify_branch_checkout_price("price_branch", "BRL", confirmation)
    assert blocked.value.status_code == 409
