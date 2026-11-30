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
