import pytest

from core_api.modules.tenant.tenant_service import billing_currency_for_country


@pytest.mark.parametrize(
    ("country_code", "currency"),
    [
        ("BR", "BRL"),
        ("JP", "JPY"),
        ("PT", "EUR"),
        ("ES", "EUR"),
        ("DE", "EUR"),
        ("US", "USD"),
        ("CA", "USD"),
        (None, "USD"),
    ],
)
def test_billing_currency_follows_explicit_country(
    country_code: str | None, currency: str
) -> None:
    assert billing_currency_for_country(country_code) == currency


def test_plan_prices_use_checkout_currency_and_skip_incompatible_prices(monkeypatch):
    from contextlib import nullcontext
    from threading import Barrier
    from types import SimpleNamespace
    from uuid import uuid4

    from core_api.modules.billing import billing_service as module

    database = SimpleNamespace(get=lambda *_: SimpleNamespace(country_code="JP"))
    monkeypatch.setattr(module, "SessionLocal", lambda: nullcontext(database))
    grants = []
    monkeypatch.setattr(module.tenant_service, "require_role", lambda *args, **_: grants.append(args))
    monkeypatch.setattr(module.settings, "BILLING_PROVIDER", "stripe")
    monkeypatch.setattr(module.settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    monkeypatch.setattr(module.settings, "STRIPE_PRICE_ESSENTIAL_MONTHLY_JPY", "price_month")
    monkeypatch.setattr(module.settings, "STRIPE_PRICE_ESSENTIAL_ANNUAL_JPY", "price_wrong_currency")
    for plan in ("PROFESSIONAL", "TEAM"):
        for period in ("MONTHLY", "ANNUAL"):
            monkeypatch.setattr(module.settings, f"STRIPE_PRICE_{plan}_{period}_JPY", None)
    concurrent_requests = Barrier(2, timeout=5)

    def catalog_price(_, price_id):
        concurrent_requests.wait()
        return {
            "active": True,
            "currency": "jpy" if price_id == "price_month" else "brl",
            "unit_amount": 790,
            "recurring": {"interval": "month" if price_id == "price_month" else "year", "interval_count": 1},
        }

    monkeypatch.setattr(module.StripeBillingProvider, "catalog_price", catalog_price)
    tenant_id = uuid4()
    prices = module.BillingService().plan_prices(tenant_id, "admin@example.local")

    assert grants == [(database, tenant_id, "admin@example.local", {"admin"})]
    assert [price.model_dump() for price in prices] == [{
        "product_code": "rubrica_base", "billing_interval": "month", "currency": "JPY", "unit_amount": 790,
    }]


@pytest.fixture
def stripe_price_catalog(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from unittest.mock import Mock
    from uuid import uuid4

    from core_api.modules.billing import billing_service as module

    tenant = SimpleNamespace(country_code="JP")
    database = SimpleNamespace(get=lambda *_: tenant)
    monkeypatch.setattr(module, "SessionLocal", lambda: nullcontext(database))
    require_role = Mock()
    monkeypatch.setattr(module.tenant_service, "require_role", require_role)
    monkeypatch.setattr(module.settings, "BILLING_PROVIDER", "stripe")
    monkeypatch.setattr(module.settings, "STRIPE_SECRET_KEY", "sk_test_catalog_fixture")
    entries = {}
    for index, (key, product) in enumerate(
        (("ESSENTIAL", "rubrica_base"), ("PROFESSIONAL", "rubrica_intermediate"), ("TEAM", "rubrica_team")), start=1,
    ):
        for period, interval, multiplier in (("MONTHLY", "month", 1), ("ANNUAL", "year", 10)):
            for offset, currency in enumerate(("BRL", "USD", "EUR", "JPY"), start=1):
                price_id = f"price_{key}_{period}_{currency}"
                monkeypatch.setattr(module.settings, f"STRIPE_PRICE_{key}_{period}_{currency}", price_id)
                entries[price_id] = {
                    "active": True, "currency": currency.lower(), "unit_amount": (index * 500 + offset) * multiplier,
                    "recurring": {"interval": interval, "interval_count": 1}, "product": product,
                }

    def retrieve(price_id):
        entry = entries[price_id]
        if isinstance(entry, Exception):
            raise entry
        return entry

    catalog_price = Mock(side_effect=retrieve)
    monkeypatch.setattr(module.StripeBillingProvider, "catalog_price", catalog_price)
    return SimpleNamespace(
        module=module, tenant=tenant, tenant_id=uuid4(), entries=entries, require_role=require_role,
        retrieve=catalog_price, service=module.BillingService(), actor="admin@example.test",
    )


@pytest.mark.parametrize(("country", "currency", "offset"), [
    ("BR", "BRL", 1), ("US", "USD", 2), ("PT", "EUR", 3), ("JP", "JPY", 4),
])
def test_stripe_catalog_exposes_the_six_prices_used_by_checkout(stripe_price_catalog, country, currency, offset):
    case = stripe_price_catalog
    case.tenant.country_code = country
    prices = case.service.plan_prices(case.tenant_id, case.actor)

    assert [(price.product_code, price.billing_interval, price.currency, price.unit_amount) for price in prices] == [
        (product, interval, currency, (index * 500 + offset) * multiplier)
        for index, product in enumerate(("rubrica_base", "rubrica_intermediate", "rubrica_team"), start=1)
        for interval, multiplier in (("month", 1), ("year", 10))
    ]
    assert {call.args[0] for call in case.retrieve.call_args_list} == {
        case.service._price_for_currency(currency, price.product_code, price.billing_interval)
        for price in prices
    }
    assert case.retrieve.call_count == 6


@pytest.mark.parametrize("override", [
    pytest.param({"active": False}, id="inactive"),
    pytest.param({"active": "false"}, id="malformed-active"),
    pytest.param({"unit_amount": None}, id="variable-amount"),
    pytest.param({"unit_amount": -1}, id="negative-amount"),
    pytest.param({"unit_amount": 1.5}, id="fractional-minor-units"),
    pytest.param({"unit_amount": True}, id="boolean-amount"),
    pytest.param({"recurring": None}, id="one-time-price"),
    pytest.param({"recurring": "month"}, id="malformed-recurring"),
    pytest.param({"recurring": {"interval": "year", "interval_count": 1}}, id="different-period"),
    pytest.param({"recurring": {"interval": "month", "interval_count": 2}}, id="multi-month-period"),
    pytest.param({"recurring": {"interval": "month", "interval_count": True}}, id="boolean-interval-count"),
])
def test_stripe_catalog_skips_only_the_invalid_price(stripe_price_catalog, override):
    case = stripe_price_catalog
    case.entries["price_ESSENTIAL_MONTHLY_JPY"].update(override)
    prices = case.service.plan_prices(case.tenant_id, case.actor)

    assert [(price.product_code, price.billing_interval) for price in prices] == [
        ("rubrica_base", "year"), ("rubrica_intermediate", "month"), ("rubrica_intermediate", "year"),
        ("rubrica_team", "month"), ("rubrica_team", "year"),
    ]
    assert all(price.currency == "JPY" for price in prices)


def test_stripe_catalog_does_not_hide_other_prices_when_a_lookup_times_out(stripe_price_catalog):
    import stripe

    case = stripe_price_catalog
    case.entries["price_TEAM_ANNUAL_JPY"] = stripe.APIConnectionError("synthetic timeout")
    prices = case.service.plan_prices(case.tenant_id, case.actor)

    assert len(prices) == 5
    assert prices[-1].product_code == "rubrica_team"
    assert prices[-1].billing_interval == "month"
    assert case.retrieve.call_count == 6


def test_catalog_price_does_not_fall_back_to_another_currency_when_missing(stripe_price_catalog, monkeypatch):
    case = stripe_price_catalog
    monkeypatch.setattr(case.module.settings, "STRIPE_PRICE_ESSENTIAL_MONTHLY_JPY", None)
    prices = case.service.plan_prices(case.tenant_id, case.actor)

    assert len(prices) == 5
    assert case.retrieve.call_count == 5
    assert all(call.args[0].endswith("_JPY") for call in case.retrieve.call_args_list)


@pytest.mark.parametrize("condition", ["no country", "no stripe key", "fake provider"])
def test_catalog_does_not_contact_stripe_when_context_is_incomplete(stripe_price_catalog, monkeypatch, condition):
    case = stripe_price_catalog
    if condition == "no country":
        case.tenant.country_code = " "
    elif condition == "no stripe key":
        monkeypatch.setattr(case.module.settings, "STRIPE_SECRET_KEY", None)
    else:
        monkeypatch.setattr(case.module.settings, "BILLING_PROVIDER", "fake")

    assert case.service.plan_prices(case.tenant_id, case.actor) == []
    case.retrieve.assert_not_called()
    case.require_role.assert_called_once()


def test_catalog_accepts_an_active_zero_amount_price_from_the_stripe_sdk(stripe_price_catalog):
    import stripe

    case = stripe_price_catalog
    price_id = "price_ESSENTIAL_MONTHLY_JPY"
    case.entries[price_id] = stripe.Price.construct_from(
        {"id": price_id, **case.entries[price_id], "unit_amount": 0}, "sk_test_catalog_fixture",
    )
    prices = case.service.plan_prices(case.tenant_id, case.actor)

    assert len(prices) == 6
    assert prices[0].unit_amount == 0


def test_catalog_rejects_unauthorized_workspace_before_requesting_prices(stripe_price_catalog):
    from core_api.modules.signature_request.workflow_service import WorkflowError

    case = stripe_price_catalog
    case.require_role.side_effect = WorkflowError("Workspace access denied", 403)
    with pytest.raises(WorkflowError) as rejected:
        case.service.plan_prices(case.tenant_id, case.actor)

    assert rejected.value.status_code == 403
    case.retrieve.assert_not_called()
