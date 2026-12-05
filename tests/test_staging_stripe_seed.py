from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
import stripe
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from core_api.modules.billing.billing_entity import BillingAccountEntity, BillingPaymentEntity
from core_api.modules.billing.plan_catalog import ESSENTIAL, PROFESSIONAL, TEAM
from core_api.modules.tenant.tenant_entity import TenantEntity, TenantMemberEntity, TenantSeatRosterEntity
from toolbox.seeds import staging_stripe as seed


@pytest.fixture
def stripe_fixture(monkeypatch):
    engine = create_engine("sqlite://")
    for entity in (TenantEntity, TenantMemberEntity, TenantSeatRosterEntity, BillingAccountEntity, BillingPaymentEntity):
        entity.__table__.create(engine)
    session = sessionmaker(engine)
    monkeypatch.setattr(seed, "SessionLocal", session)
    monkeypatch.setattr(seed.settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(seed.settings, "BILLING_PROVIDER", "stripe")
    monkeypatch.setattr(seed.settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    monkeypatch.setenv("ALLOW_STAGING_TEST_SEED", "1")
    for plan in ("ESSENTIAL", "PROFESSIONAL", "TEAM", "PROFESSIONAL_BRANCH", "TEAM_BRANCH", "SEAT", "DOCUMENT_PACK"):
        monkeypatch.setattr(seed.settings, f"STRIPE_PRICE_{plan}_MONTHLY_BRL", f"price_{plan.lower()}")

    class FakeStripe:
        customer = None
        subscription = None
        paid = True
        customer_creates = 0
        subscription_creates = 0
        requested_price = None

        def __init__(self):
            self.v1 = SimpleNamespace(
                customers=SimpleNamespace(list=self.list_customers, create=self.create_customer),
                subscriptions=SimpleNamespace(list=self.list_subscriptions, create=self.create_subscription),
                prices=SimpleNamespace(retrieve=self.get_price),
            )

        @staticmethod
        def get_price(price_id):
            return {
                "id": price_id, "active": True, "livemode": False, "currency": "brl",
                "unit_amount": 6990, "recurring": {"interval": "month", "interval_count": 1},
            }

        def list_customers(self, params):
            assert params["email"].endswith("@rubrica.invalid")
            return SimpleNamespace(data=[self.customer] if self.customer else [])

        def create_customer(self, params, *, options):
            assert params["source"] == "tok_visa"
            assert "staging-seed-customer" in options["idempotency_key"]
            self.customer_creates += 1
            self.customer = stripe.StripeObject.construct_from({
                "id": "cus_fixture", "livemode": False, **params,
            }, "fixture")
            return self.customer

        def list_subscriptions(self, params):
            assert params["status"] == "all"
            return SimpleNamespace(data=[self.subscription] if self.subscription else [])

        def create_subscription(self, params, *, options):
            assert params["payment_behavior"] == "error_if_incomplete"
            assert "staging-seed-subscription" in options["idempotency_key"]
            self.subscription_creates += 1
            self.requested_price = params["items"][0]["price"]
            self.subscription = stripe.StripeObject.construct_from({
                "id": "sub_fixture", "customer": params["customer"], "status": "active", "livemode": False,
                "metadata": params["metadata"], "current_period_start": 1800000000, "current_period_end": 1802678400,
                "items": {"data": [{"price": self.get_price(self.requested_price), "quantity": 1}]},
                "latest_invoice": {
                    "id": "in_fixture", "customer": params["customer"], "subscription": "sub_fixture",
                    "currency": "brl", "status": "paid" if self.paid else "open",
                    "livemode": False, "billing_reason": "subscription_create", "amount_paid": 6990,
                },
            }, "fixture")
            return self.subscription

    client = FakeStripe()
    monkeypatch.setattr(seed.stripe, "StripeClient", lambda *_args, **_kwargs: client)

    def workspace(plan, *, branch=False, provider="fake", lifetime=False, closed=False, workspace_id=None):
        with session.begin() as db:
            parent = TenantEntity(slug=uuid4().hex, name="HQ") if branch else None
            if parent:
                db.add(parent)
                db.flush()
            tenant = TenantEntity(
                id=workspace_id, slug=uuid4().hex, name="Fixture", kind="personal" if plan == ESSENTIAL else "business",
                currency="BRL", parent_workspace_id=parent.id if parent else None,
                workspace_closed_at=seed.BillingService._timestamp(1800000000) if closed else None,
            )
            db.add(tenant)
            db.flush()
            db.add(BillingAccountEntity(
                tenant_id=tenant.id, status="active", provider=provider, current_product_code=plan,
                complimentary_lifetime=lifetime,
            ))
            return tenant.id

    try:
        yield session, client, workspace
    finally:
        engine.dispose()


@pytest.mark.parametrize(("plan", "branch", "price", "seats"), [
    (ESSENTIAL, False, "price_essential", 1),
    (PROFESSIONAL, False, "price_professional", 3),
    (TEAM, False, "price_team", 10),
    (PROFESSIONAL, True, "price_professional_branch", 3),
    (TEAM, True, "price_team_branch", 10),
])
def test_seed_links_active_monthly_plan_once(stripe_fixture, plan, branch, price, seats):
    session, client, workspace = stripe_fixture
    tenant_id = workspace(plan, branch=branch)
    seed.seed_stripe_subscriptions((tenant_id, tenant_id))
    seed.seed_stripe_subscriptions((tenant_id,))
    assert (client.customer_creates, client.subscription_creates, client.requested_price) == (1, 1, price)
    with session() as db:
        account = db.scalar(select(BillingAccountEntity))
        invoice = db.scalar(select(BillingPaymentEntity))
        assert (account.provider, account.status, account.provider_subscription_id) == ("stripe", "active", "sub_fixture")
        assert account.current_period_ends_at is not None
        assert (account.current_product_code, account.contracted_seats) == (plan, seats)
        assert (invoice.status, invoice.amount_paid_minor) == ("paid", 6990)


def test_seed_recovers_existing_subscription_after_interrupted_link(stripe_fixture):
    session, client, workspace = stripe_fixture
    tenant_id = workspace(TEAM)
    client.paid = False
    with pytest.raises(RuntimeError, match="paid Stripe test invoice"):
        seed.seed_stripe_subscriptions((tenant_id,))
    with session() as db:
        account = db.scalar(select(BillingAccountEntity))
        assert account.provider == "fake" and account.provider_subscription_id is None
        assert db.scalar(select(BillingPaymentEntity)) is None
    client.subscription.latest_invoice.status = "paid"
    seed.seed_stripe_subscriptions((tenant_id,))
    assert (client.customer_creates, client.subscription_creates) == (1, 1)
    with session() as db:
        assert db.scalar(select(BillingAccountEntity)).provider == "stripe"


def test_seed_skips_unpaid_fixtures_and_existing_stripe_accounts(stripe_fixture):
    _, client, workspace = stripe_fixture
    ids = (workspace(None), workspace(TEAM, lifetime=True), workspace(TEAM, closed=True), workspace(TEAM, provider="stripe"))
    seed.seed_stripe_subscriptions(ids)
    assert (client.customer_creates, client.subscription_creates) == (0, 0)


def test_seed_rejects_live_key_and_has_no_effect_with_fake_provider(stripe_fixture, monkeypatch):
    _, client, workspace = stripe_fixture
    tenant_id = workspace(TEAM)
    monkeypatch.setattr(seed.settings, "STRIPE_SECRET_KEY", "sk_live_fixture")
    with pytest.raises(RuntimeError, match="Stripe test key"):
        seed.seed_stripe_subscriptions((tenant_id,))
    monkeypatch.setattr(seed.settings, "BILLING_PROVIDER", "fake")
    seed.seed_stripe_subscriptions((tenant_id,))
    assert (client.customer_creates, client.subscription_creates) == (0, 0)


@pytest.mark.parametrize("invoice_change", [
    pytest.param({"customer": "cus_another"}, id="another_customer"),
    pytest.param({"currency": "usd"}, id="wrong_currency"),
    pytest.param({"amount_paid": 0}, id="no_payment"),
    pytest.param({"livemode": True}, id="live_invoice"),
    pytest.param({"subscription": "sub_another"}, id="another_subscription"),
])
def test_seed_recovers_only_a_paid_invoice_for_the_same_test_customer(stripe_fixture, invoice_change):
    session, client, workspace = stripe_fixture
    tenant_id = workspace(PROFESSIONAL, branch=True)
    client.paid = False
    with pytest.raises(RuntimeError, match="paid Stripe test invoice"):
        seed.seed_stripe_subscriptions((tenant_id,))

    client.subscription.latest_invoice.status = "paid"
    for field, value in invoice_change.items():
        client.subscription.latest_invoice[field] = value
    with pytest.raises(RuntimeError, match="paid Stripe test invoice"):
        seed.seed_stripe_subscriptions((tenant_id,))

    assert (client.customer_creates, client.subscription_creates) == (1, 1)
    with session() as db:
        account = db.scalar(select(BillingAccountEntity))
        assert (account.provider, account.provider_subscription_id) == ("fake", None)
        assert db.scalar(select(BillingPaymentEntity)) is None


@pytest.mark.parametrize("catalog_change", [
    pytest.param({"active": False}, id="archived_price"),
    pytest.param({"livemode": True}, id="live_price"),
    pytest.param({"currency": "eur"}, id="wrong_currency"),
    pytest.param({"recurring": {"interval": "year", "interval_count": 1}}, id="annual_price"),
])
def test_seed_rejects_unavailable_monthly_catalog_before_creating_customer(stripe_fixture, catalog_change):
    _, client, workspace = stripe_fixture
    tenant_id = workspace(TEAM)
    client.v1.prices.retrieve = lambda price_id: client.get_price(price_id) | catalog_change

    with pytest.raises(RuntimeError, match="active monthly Stripe test price"):
        seed.seed_stripe_subscriptions((tenant_id,))

    assert (client.customer_creates, client.subscription_creates) == (0, 0)


@pytest.mark.parametrize(("reset_addons", "seat_price"), [(False, "price_seat"), (True, "price_seat"), (True, "price_archived_seat")])
def test_seed_relinks_the_same_stripe_subscription_after_local_rows_are_recreated(stripe_fixture, reset_addons, seat_price):
    session, client, workspace = stripe_fixture
    original_id = workspace(TEAM, branch=True)
    seed.seed_stripe_subscriptions((original_id,))
    client.subscription["items"]["data"].extend([
        {"id": "si_seat", "price": client.get_price(seat_price), "quantity": 5},
        {"id": "si_docs", "price": client.get_price("price_document_pack"), "quantity": 20},
    ])

    with session.begin() as db:
        for entity in (BillingPaymentEntity, BillingAccountEntity, TenantEntity):
            db.execute(delete(entity))

    rebuilt_id = workspace(TEAM, branch=True, workspace_id=original_id)
    def update_subscription(subscription_id, params, *, options):
        assert subscription_id == "sub_fixture"
        assert params == {
            "items": [{"id": "si_docs", "deleted": True}, {"id": "si_seat", "deleted": True}],
            "proration_behavior": "none", "expand": ["latest_invoice"],
        }
        assert "idempotency_key" in options
        client.subscription["items"]["data"] = client.subscription["items"]["data"][:1]
        return client.subscription

    client.v1.subscriptions.update = Mock(side_effect=update_subscription)
    seed.seed_stripe_subscriptions((rebuilt_id,), reset_addons=reset_addons)
    seed.seed_stripe_subscriptions((rebuilt_id,), reset_addons=reset_addons)
    assert client.v1.subscriptions.update.call_count == int(reset_addons)
    assert (client.customer_creates, client.subscription_creates) == (1, 1)
    with session() as db:
        account = db.scalar(select(BillingAccountEntity))
        assert (account.provider_customer_id, account.provider_subscription_id) == ("cus_fixture", "sub_fixture")
        assert (account.contracted_seats, account.extra_documents) == ((10, 0) if reset_addons else (15, 20))


def test_seed_rejects_unconfigured_items_when_recovering_a_subscription(stripe_fixture):
    session, client, workspace = stripe_fixture
    tenant_id = workspace(TEAM)
    client.paid = False
    with pytest.raises(RuntimeError, match="paid Stripe test invoice"):
        seed.seed_stripe_subscriptions((tenant_id,))
    client.subscription.latest_invoice.status = "paid"
    client.subscription["items"]["data"].append({"price": client.get_price("price_unrelated"), "quantity": 1})

    with pytest.raises(RuntimeError, match="items differ from the configured monthly catalog"):
        seed.seed_stripe_subscriptions((tenant_id,))
    assert (client.customer_creates, client.subscription_creates) == (1, 1)
    with session() as db:
        assert db.scalar(select(BillingAccountEntity)).provider == "fake"



@pytest.mark.parametrize("attached", [False, True])
def test_declining_card_is_attached_only_once_and_set_on_the_subscription(attached):
    method = stripe.StripeObject.construct_from({
        "id": "pm_fixture", "customer": "cus_fixture", "livemode": False, "card": {"last4": "0341"},
    }, "fixture")
    subscription = stripe.StripeObject.construct_from({"id": "sub_fixture"}, "fixture")
    client = Mock()
    client.payment_methods.list.return_value.auto_paging_iter.return_value = iter([method] if attached else [])
    client.payment_methods.attach.return_value = method

    seed._set_declining_card(client, "cus_fixture", subscription)

    assert client.payment_methods.attach.call_count == (0 if attached else 1)
    if not attached:
        assert client.payment_methods.attach.call_args.args == ("pm_card_chargeCustomerFail", {"customer": "cus_fixture"})
    client.subscriptions.update.assert_called_once_with("sub_fixture", {"default_payment_method": "pm_fixture"})


def test_declining_card_fixture_starts_with_a_paid_subscription(stripe_fixture, monkeypatch):
    session, client, workspace = stripe_fixture
    tenant_id = workspace(TEAM)
    with session.begin() as db:
        db.get(TenantEntity, tenant_id).slug = f"staging-cenario-{seed.DECLINED_ADDONS_SCENARIO}"
    set_card = Mock()
    monkeypatch.setattr(seed, "_set_declining_card", set_card)

    seed.seed_stripe_subscriptions((tenant_id,))
    seed.seed_stripe_subscriptions((tenant_id,))

    set_card.assert_called_once_with(client.v1, "cus_fixture", client.subscription)
    with session() as db:
        assert db.scalar(select(BillingAccountEntity)).status == "active"
        assert db.scalar(select(BillingPaymentEntity)).status == "paid"


def test_total_reset_clears_pending_fixture_invoice_and_scheduled_reduction(stripe_fixture):
    _, client, workspace = stripe_fixture
    seed.seed_stripe_subscriptions((workspace(TEAM),))
    original = client.subscription
    pending = stripe.StripeObject.construct_from({
        **original,
        "schedule": "sub_sched_fixture",
        "pending_update": {"subscription_items": [{"price": "price_seat", "quantity": 5}]},
        "latest_invoice": {
            **original.latest_invoice,
            "id": "in_unpaid_addon",
            "status": "open",
            "billing_reason": "subscription_update",
        },
    }, "fixture")
    api = Mock()
    api.subscriptions.retrieve.return_value = stripe.StripeObject.construct_from({
        **original, "schedule": "sub_sched_fixture",
    }, "fixture")
    api.subscription_schedules.retrieve.return_value = {
        "livemode": False, "status": "active", "subscription": original.id,
        "metadata": {"source": seed.REDUCTION_SOURCE},
    }
    seed._reset_subscription_addons(api, pending, "price_team", "BRL", TEAM)

    api.invoices.void_invoice.assert_called_once()
    assert api.invoices.void_invoice.call_args.args == ("in_unpaid_addon",)
    api.subscription_schedules.release.assert_called_once()
    assert api.subscription_schedules.release.call_args.args == ("sub_sched_fixture",)
    api.subscriptions.update.assert_not_called()


def test_explicit_repair_replaces_legacy_base_and_removes_retired_addon(stripe_fixture):
    _, client, workspace = stripe_fixture
    tenant_id = workspace(TEAM)
    seed.seed_stripe_subscriptions((tenant_id,))
    subscription = client.subscription
    subscription["items"]["data"] = [
        {"id": "si_base", "price": client.get_price("price_legacy"), "quantity": 1},
        {"id": "si_extra", "price": client.get_price("price_retired"), "quantity": 10},
    ]

    def update(subscription_id, params, *, options):
        assert subscription_id == "sub_fixture"
        assert params["items"] == [
            {"id": "si_extra", "deleted": True},
            {"id": "si_base", "price": "price_team", "quantity": 1},
        ]
        assert params["proration_behavior"] == "none"
        subscription["items"]["data"] = [
            {"id": "si_base", "price": client.get_price("price_team"), "quantity": 1},
        ]
        return subscription

    client.v1.subscriptions.update = Mock(side_effect=update)
    seed._reset_subscription_addons(
        client.v1, subscription, "price_legacy", "BRL", TEAM, replacement_price="price_team",
    )
    client.v1.subscriptions.update.assert_called_once()
