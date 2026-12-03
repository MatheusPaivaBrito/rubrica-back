from datetime import UTC, datetime, timedelta

import pytest
from types import SimpleNamespace
from uuid import uuid4

from core_api.modules.billing.billing_service import BillingService
from core_api.modules.billing.providers.stripe_provider import StripeBillingProvider
from core_api.modules.billing.providers.protocol import ProviderBusinessIdentity, ProviderTaxId
from core_api.infrastructure.settings import settings
from core_api.modules.signature_request.workflow_service import WorkflowError


@pytest.mark.parametrize(
    ("provider_status", "expected"),
    [
        ("trialing", "active"),
        ("active", "active"),
        ("past_due", "past_due"),
        ("unpaid", "unpaid"),
        ("canceled", "cancelled"),
        ("paused", "paused"),
        ("unknown", "not_configured"),
    ],
)
def test_stripe_subscription_status_is_mapped(
    provider_status: str,
    expected: str,
) -> None:
    assert BillingService._subscription_status(provider_status) == expected


def test_checkout_rejects_a_currency_without_a_configured_price(monkeypatch) -> None:
    monkeypatch.setattr(
        settings,
        "STRIPE_PRICE_ESSENTIAL_MONTHLY_JPY",
        None,
    )
    with pytest.raises(WorkflowError, match="JPY"):
        BillingService._price_for_currency("JPY")


@pytest.mark.parametrize("currency", ["BRL", "USD", "EUR", "JPY"])
@pytest.mark.parametrize(("interval", "segment"), [("month", "MONTHLY"), ("year", "ANNUAL")])
@pytest.mark.parametrize(
    ("product_code", "plan"),
    [("rubrica_base", "ESSENTIAL"), ("rubrica_intermediate", "PROFESSIONAL"), ("rubrica_team", "TEAM")],
)
def test_checkout_selects_price_for_exact_plan_currency_and_interval(
    monkeypatch, product_code, plan, interval, segment, currency
):
    expected = f"price_{plan.lower()}_{interval}_{currency.lower()}"
    monkeypatch.setattr(settings, f"STRIPE_PRICE_{plan}_{segment}_{currency}", expected)

    assert BillingService._price_for_currency(currency.lower(), product_code, interval) == expected


def test_team_plan_limits() -> None:
    assert BillingService.PLAN_MEMBER_LIMITS["rubrica_intermediate"] == 3
    assert BillingService.PLAN_MEMBER_LIMITS["rubrica_team"] == 10
    assert BillingService.PLAN_FILE_LIMITS["rubrica_team"] == 220


@pytest.mark.parametrize(
    ("seats", "interval", "product", "amount", "documents"),
    [
        (3, "month", "rubrica_intermediate", 6990, 80),
        (9, "month", "rubrica_intermediate", 13848, 80),
        (10, "month", "rubrica_team", 14990, 220),
        (10, "month", "rubrica_intermediate", 14991, 80),
        (11, "month", "rubrica_team", 16133, 220),
        (9, "year", "rubrica_intermediate", 138564, 80),
        (10, "year", "rubrica_team", 149990, 220),
    ],
)
def test_seat_quote_normalizes_plan_price_and_documents(
    seats: int,
    interval: str,
    product: str,
    amount: int,
    documents: int,
) -> None:
    assert BillingService._seat_quote_values(seats, interval, product) == (
        product,
        amount,
        documents,
    )


@pytest.mark.parametrize(
    "status",
    ["active", "pending", "past_due", "unpaid", "paused"],
)
def test_existing_subscription_must_be_changed_through_portal(status: str) -> None:
    account = SimpleNamespace(
        status=status,
        provider_subscription_id="sub_existing",
    )

    assert BillingService._subscription_requires_portal(account)


def test_cancelled_subscription_can_start_a_new_checkout() -> None:
    account = SimpleNamespace(
        status="cancelled",
        provider_subscription_id="sub_cancelled",
    )

    assert not BillingService._subscription_requires_portal(account)


class BillingDatabaseStub:
    def __init__(self, account, *, workspace_closed_at=None) -> None:
        self.account = account
        self.workspace_closed_at = workspace_closed_at

    def scalar(self, statement):
        if statement.column_descriptions[0]["name"] == "workspace_closed_at":
            return self.workspace_closed_at
        return self.account


@pytest.mark.parametrize("method", ["consume_document", "consume_signature"])
def test_closed_workspace_cannot_consume_billing_allowance(method):
    database = BillingDatabaseStub(SimpleNamespace(), workspace_closed_at=datetime.now(UTC))
    with pytest.raises(WorkflowError) as error:
        getattr(BillingService(), method)(database, uuid4())
    assert error.value.status_code == 410


def test_completed_checkout_does_not_unlock_unlimited_signatures(monkeypatch) -> None:
    account = SimpleNamespace(
        status="not_configured",
        provider=None,
        provider_customer_id=None,
        provider_subscription_id=None,
        current_product_code=None,
        current_period_ends_at=None,
    )
    monkeypatch.setattr(
        BillingService, "_account_entity", lambda *_args, **_kwargs: account
    )

    BillingService._apply_event(
        object(),
        "checkout.session.completed",
        {"subscription": "sub_test"},
        uuid4(),
    )

    assert account.status == "pending"
    assert account.provider_subscription_id == "sub_test"


@pytest.mark.parametrize("delay", [timedelta(), timedelta(minutes=1)])
def test_checkout_cannot_overwrite_a_more_authoritative_subscription_event(monkeypatch, delay):
    current = datetime(2026, 9, 10, tzinfo=UTC)
    account = SimpleNamespace(
        status="active", provider="stripe", provider_customer_id="cus_current",
        provider_subscription_id="sub_current", current_product_code="rubrica_team",
        contracted_seats=14, last_provider_event_created_at=current,
    )
    before = vars(account).copy()
    monkeypatch.setattr(BillingService, "_account_entity", lambda *_args, **_kwargs: account)

    applied = BillingService._apply_event(
        object(), "checkout.session.completed",
        {"subscription": "sub_previous", "customer": "cus_previous",
         "metadata": {"product_code": "rubrica_base"}},
        uuid4(), current - delay,
    )

    assert applied is False
    assert vars(account) == before


def test_professional_event_applies_stripe_cnpj_to_tenant(monkeypatch) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "core_api.modules.billing.billing_service.tenant_service.apply_billing_business_identity",
        lambda _database, tenant_id, **values: captured.update(
            {"tenant_id": tenant_id, **values}
        ),
    )
    tenant_id = uuid4()
    identity = ProviderBusinessIdentity(
        name="Empresa Teste Ltda.",
        tax_ids=(
            ProviderTaxId(
                id="txi_cnpj",
                type="br_cnpj",
                value="11222333000181",
            ),
        ),
    )

    BillingService._apply_business_identity(
        object(), tenant_id, "rubrica_intermediate", identity
    )

    assert captured == {
        "tenant_id": tenant_id,
        "legal_name": "Empresa Teste Ltda.",
        "cnpj": "11222333000181",
        "provider_reference": "txi_cnpj",
    }


def test_free_account_consumes_each_completed_signer_signature() -> None:
    account = SimpleNamespace(
        status="not_configured",
        signatures_used=4,
        free_signatures_limit=5,
        deleted_at=None,
    )

    BillingService().consume_signature(BillingDatabaseStub(account), uuid4())
    assert account.signatures_used == 5


def test_free_account_rejects_the_sixth_signer_signature() -> None:
    account = SimpleNamespace(
        status="cancelled",
        signatures_used=5,
        free_signatures_limit=5,
        deleted_at=None,
    )

    with pytest.raises(WorkflowError) as error:
        BillingService().consume_signature(BillingDatabaseStub(account), uuid4())

    assert error.value.status_code == 402
    assert account.signatures_used == 5


def test_active_subscription_does_not_consume_free_signature_allowance() -> None:
    account = SimpleNamespace(
        status="active",
        signatures_used=31,
        free_signatures_limit=5,
        deleted_at=None,
        grace_period_ends_at=None,
    )

    BillingService().consume_signature(BillingDatabaseStub(account), uuid4())
    assert account.signatures_used == 31
    assert not BillingService._has_unlimited_signatures(account)


def test_complimentary_lifetime_account_is_unlimited_without_stripe() -> None:
    account = SimpleNamespace(
        status="not_configured",
        complimentary_lifetime=True,
        signatures_used=50,
        free_signatures_limit=5,
        deleted_at=None,
    )

    BillingService().consume_signature(BillingDatabaseStub(account), uuid4())

    assert account.signatures_used == 50
    assert BillingService._has_unlimited_signatures(account)


def test_scheduled_cancellation_keeps_access_until_period_end(monkeypatch) -> None:
    account = SimpleNamespace(
        status="active",
        provider=None,
        provider_customer_id=None,
        provider_subscription_id="sub_test",
        current_product_code="rubrica_base",
        current_period_ends_at=None,
        grace_period_ends_at=None,
        last_provider_event_created_at=None,
        usage_period_starts_at=None,
        files_uploaded_in_period=7,
    )
    monkeypatch.setattr(
        BillingService, "_account_entity", lambda *_args, **_kwargs: account
    )
    monkeypatch.setattr(
        "core_api.modules.billing.billing_service.tenant_service.reconcile_single_member_plan",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "core_api.modules.billing.billing_service.tenant_service.apply_due_seat_roster",
        lambda *_args, **_kwargs: None,
    )

    period_end = 1_800_000_000
    BillingService._apply_event(
        object(),
        "customer.subscription.updated",
        {
            "id": "sub_test",
            "status": "active",
            "cancel_at_period_end": True,
            "items": {
                "data": [
                    {
                        "current_period_start": 1_799_000_000,
                        "current_period_end": period_end,
                    }
                ]
            },
        },
        uuid4(),
    )

    assert account.status == "active"
    assert account.cancel_at_period_end is True
    assert account.cancels_at == datetime.fromtimestamp(period_end, tz=UTC)
    assert account.files_uploaded_in_period == 7


def test_subscription_deleted_ends_paid_access(monkeypatch) -> None:
    account = SimpleNamespace(
        status="active",
        provider=None,
        provider_customer_id=None,
        provider_subscription_id="sub_test",
        current_product_code="rubrica_base",
        current_period_ends_at=None,
        grace_period_ends_at=None,
        last_provider_event_created_at=None,
        usage_period_starts_at=None,
        files_uploaded_in_period=7,
    )
    monkeypatch.setattr(
        BillingService, "_account_entity", lambda *_args, **_kwargs: account
    )
    monkeypatch.setattr(
        "core_api.modules.billing.billing_service.tenant_service.reconcile_single_member_plan",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        "core_api.modules.billing.billing_service.tenant_service.apply_due_seat_roster",
        lambda *_args, **_kwargs: None,
    )

    BillingService._apply_event(
        object(),
        "customer.subscription.deleted",
        {
            "id": "sub_test",
            "status": "canceled",
            "cancel_at_period_end": True,
            "items": {
                "data": [
                    {
                        "current_period_start": 1_799_000_000,
                        "current_period_end": 1_800_000_000,
                    }
                ]
            },
        },
        uuid4(),
    )

    assert account.status == "cancelled"
    assert not BillingService._paid_access_enabled(account)


def test_essential_plan_limits_new_files_to_20_per_period() -> None:
    account = SimpleNamespace(
        status="active",
        current_product_code="rubrica_base",
        files_uploaded_in_period=19,
        complimentary_lifetime=False,
        deleted_at=None,
        grace_period_ends_at=None,
    )

    service = BillingService()
    service.consume_document(BillingDatabaseStub(account), uuid4())
    assert account.files_uploaded_in_period == 20

    with pytest.raises(WorkflowError) as error:
        service.consume_document(BillingDatabaseStub(account), uuid4())

    assert error.value.status_code == 402
    assert account.files_uploaded_in_period == 20


def test_professional_plan_limits_new_files_to_80_per_period() -> None:
    account = SimpleNamespace(
        status="active",
        current_product_code="rubrica_intermediate",
        files_uploaded_in_period=79,
        complimentary_lifetime=False,
        deleted_at=None,
        grace_period_ends_at=None,
    )

    BillingService().consume_document(BillingDatabaseStub(account), uuid4())

    assert account.files_uploaded_in_period == 80


def test_switching_plan_does_not_reset_usage_in_the_same_period() -> None:
    period_start = datetime(2026, 9, 1, tzinfo=UTC)
    account = SimpleNamespace(
        usage_period_starts_at=period_start,
        files_uploaded_in_period=10,
        current_period_ends_at=None,
    )

    BillingService._sync_usage_period(
        account,
        period_start,
        datetime(2026, 10, 1, tzinfo=UTC),
        reset_usage=False,
    )

    assert account.files_uploaded_in_period == 10


def test_upgrade_only_expands_the_same_period_allowance() -> None:
    account = SimpleNamespace(
        status="active",
        current_product_code="rubrica_intermediate",
        files_uploaded_in_period=25,
        complimentary_lifetime=False,
        deleted_at=None,
        grace_period_ends_at=None,
    )

    BillingService().consume_document(BillingDatabaseStub(account), uuid4())

    assert account.files_uploaded_in_period == 26


def test_downgrade_does_not_erase_usage_or_documents() -> None:
    account = SimpleNamespace(
        status="active",
        current_product_code="rubrica_base",
        files_uploaded_in_period=27,
        complimentary_lifetime=False,
        deleted_at=None,
        grace_period_ends_at=None,
    )

    with pytest.raises(WorkflowError) as error:
        BillingService().consume_document(BillingDatabaseStub(account), uuid4())

    assert error.value.status_code == 402
    assert account.files_uploaded_in_period == 27


def test_new_billing_period_resets_file_usage_once() -> None:
    account = SimpleNamespace(
        usage_period_starts_at=datetime(2026, 9, 1, tzinfo=UTC),
        files_uploaded_in_period=25,
        current_period_ends_at=None,
    )

    BillingService._sync_usage_period(
        account,
        datetime(2026, 10, 1, tzinfo=UTC),
        datetime(2026, 11, 1, tzinfo=UTC),
        reset_usage=True,
    )

    assert account.files_uploaded_in_period == 0
    assert account.usage_period_starts_at == datetime(2026, 10, 1, tzinfo=UTC)


def test_plan_change_with_new_stripe_anchor_does_not_reset_usage() -> None:
    original_start = datetime(2026, 9, 1, tzinfo=UTC)
    account = SimpleNamespace(
        usage_period_starts_at=original_start,
        files_uploaded_in_period=18,
        current_period_ends_at=None,
    )

    BillingService._sync_usage_period(
        account,
        datetime(2026, 9, 15, tzinfo=UTC),
        datetime(2026, 10, 15, tzinfo=UTC),
        reset_usage=False,
    )

    assert account.files_uploaded_in_period == 18
    assert account.usage_period_starts_at == original_start


def test_subscription_price_takes_precedence_over_old_plan_metadata(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "core_api.modules.billing.billing_service.settings.STRIPE_PRICE_PROFESSIONAL_MONTHLY_BRL",
        "price_intermediate",
    )

    product_code = BillingService._product_code(
        {
            "metadata": {"product_code": "rubrica_base"},
            "items": {"data": [{"price": {"id": "price_intermediate"}}]},
        }
    )

    assert product_code == "rubrica_intermediate"


def test_subscription_period_supports_stripe_item_level_periods() -> None:
    start, end = BillingService._subscription_period(
        {
            "items": {
                "data": [
                    {
                        "current_period_start": 1_799_000_000,
                        "current_period_end": 1_801_000_000,
                    }
                ]
            }
        }
    )

    assert start == datetime.fromtimestamp(1_799_000_000, tz=UTC)
    assert end == datetime.fromtimestamp(1_801_000_000, tz=UTC)


def test_only_active_intermediate_plan_enables_signature_invitation_email() -> None:
    intermediate = SimpleNamespace(
        status="active",
        current_product_code="rubrica_intermediate",
        deleted_at=None,
        grace_period_ends_at=None,
    )
    base = SimpleNamespace(
        status="active",
        current_product_code="rubrica_base",
        deleted_at=None,
        grace_period_ends_at=None,
    )

    assert BillingService.email_invitations_enabled(
        BillingDatabaseStub(intermediate), uuid4()
    )
    assert not BillingService.email_invitations_enabled(
        BillingDatabaseStub(base), uuid4()
    )


def test_complimentary_lifetime_account_enables_signature_invitation_email() -> None:
    account = SimpleNamespace(
        status="not_configured",
        current_product_code=None,
        complimentary_lifetime=True,
        deleted_at=None,
        grace_period_ends_at=None,
    )

    assert BillingService.email_invitations_enabled(
        BillingDatabaseStub(account), uuid4()
    )

def test_older_subscription_event_is_ignored(monkeypatch) -> None:
    tenant_id = uuid4()
    current = datetime(2026, 9, 10, tzinfo=UTC)
    account = SimpleNamespace(status="active", provider=None, provider_customer_id=None, provider_subscription_id="sub_test", current_product_code="rubrica_mvp", current_period_ends_at=None, grace_period_ends_at=None, last_provider_event_created_at=current)
    monkeypatch.setattr(
        BillingService, "_account_entity", lambda *_args, **_kwargs: account
    )
    applied = BillingService._apply_event(object(), "customer.subscription.updated", {"id": "sub_test", "status": "canceled", "metadata": {}}, tenant_id, current - timedelta(minutes=1))
    assert applied is False
    assert account.status == "active"


def test_deleting_a_previous_subscription_does_not_cancel_the_current_one(monkeypatch):
    current = datetime(2026, 9, 10, tzinfo=UTC)
    account = SimpleNamespace(
        status="active", provider_subscription_id="sub_current",
        last_provider_event_created_at=current,
    )
    before = vars(account).copy()
    monkeypatch.setattr(BillingService, "_account_entity", lambda *_args, **_kwargs: account)

    applied = BillingService._apply_event(
        object(), "customer.subscription.deleted", {"id": "sub_previous", "status": "canceled"},
        uuid4(), current + timedelta(minutes=1),
    )

    assert applied is False
    assert vars(account) == before


def test_past_due_account_keeps_access_during_grace_period() -> None:
    account = SimpleNamespace(status="past_due", signatures_used=5, free_signatures_limit=5, deleted_at=None, grace_period_ends_at=datetime.now(UTC) + timedelta(days=1))
    BillingService().consume_signature(BillingDatabaseStub(account), uuid4())
    assert account.signatures_used == 5


def test_default_payment_grace_period_is_ten_days() -> None:
    assert settings.BILLING_GRACE_PERIOD_DAYS == 10


def test_runtime_stripe_webhook_secret_overrides_static_secret(
    monkeypatch, tmp_path
) -> None:
    runtime_secret = tmp_path / "stripe_webhook_secret"
    runtime_secret.write_text("whsec_runtime\n", encoding="utf-8")
    monkeypatch.setattr(settings, "STRIPE_RUNTIME_WEBHOOK_SECRET_FILE", str(runtime_secret))
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_static")

    assert StripeBillingProvider._webhook_secret() == "whsec_runtime"


def test_missing_runtime_stripe_webhook_secret_uses_static_secret(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(
        settings,
        "STRIPE_RUNTIME_WEBHOOK_SECRET_FILE",
        str(tmp_path / "missing"),
    )
    monkeypatch.setattr(settings, "STRIPE_WEBHOOK_SECRET", "whsec_static")

    assert StripeBillingProvider._webhook_secret() == "whsec_static"


def test_failed_invoice_starts_grace_period_and_records_payment(monkeypatch) -> None:
    account = SimpleNamespace(
        status="active",
        provider=None,
        provider_customer_id=None,
        provider_subscription_id="sub_test",
        pending_provider_invoice_id=None,
        grace_period_ends_at=None,
        current_period_ends_at=None,
    )
    recorded: dict[str, object] = {}

    def record_payment(_db, _tenant_id, event_type, resource, event_id):
        recorded.update(event_type=event_type, invoice_id=resource["id"], event_id=event_id)
        return True

    monkeypatch.setattr(
        BillingService, "_account_entity", lambda *_args, **_kwargs: account
    )
    monkeypatch.setattr(
        BillingService,
        "_record_payment",
        record_payment,
    )

    BillingService._apply_event(
        object(),
        "invoice.payment_failed",
        {
            "id": "in_test",
            "subscription": "sub_test",
            "lines": {
                "data": [
                    {"period": {"start": 1_790_000_000, "end": 1_800_000_000}}
                ]
            },
        },
        uuid4(),
        provider_event_id="evt_test",
    )

    assert account.status == "past_due"
    assert account.grace_period_ends_at is not None
    assert account.current_period_ends_at is None
    assert recorded == {
        "event_type": "invoice.payment_failed",
        "invoice_id": "in_test",
        "event_id": "evt_test",
    }


def test_successful_invoice_restores_active_access(monkeypatch) -> None:
    account = SimpleNamespace(
        status="past_due",
        provider=None,
        provider_customer_id=None,
        provider_subscription_id="sub_test",
        pending_provider_invoice_id=None,
        grace_period_ends_at=datetime.now(UTC) + timedelta(days=1),
        current_period_ends_at=None,
    )
    monkeypatch.setattr(
        BillingService, "_account_entity", lambda *_args, **_kwargs: account
    )
    monkeypatch.setattr(BillingService, "_record_payment", lambda *_args: True)

    BillingService._apply_event(
        object(),
        "invoice.payment_succeeded",
        {"id": "in_test", "subscription": "sub_test"},
        uuid4(),
    )

    assert account.status == "active"
    assert account.grace_period_ends_at is None


@pytest.mark.parametrize(
    ("event_type", "account_status"),
    [("invoice.payment_failed", "active"), ("invoice.payment_succeeded", "cancelled")],
)
def test_replayed_invoice_preserves_paid_record_and_account(monkeypatch, event_type, account_status):
    account = SimpleNamespace(status=account_status, grace_period_ends_at=None,
                              provider_subscription_id="sub_test", pending_provider_invoice_id=None)
    payment = SimpleNamespace(
        status="paid", provider_event_id="evt_paid", amount_paid_minor=2990,
        paid_at=datetime(2026, 9, 10, tzinfo=UTC),
    )
    before = vars(payment).copy()
    database = SimpleNamespace(scalar=lambda _query: payment)
    monkeypatch.setattr(BillingService, "_account_entity", lambda *_args, **_kwargs: account)

    applied = BillingService._apply_event(
        database, event_type, {"id": "in_test", "subscription": "sub_test", "amount_paid": 0},
        uuid4(), provider_event_id="evt_delayed_failure",
    )

    assert applied is False
    assert account.status == account_status
    assert account.grace_period_ends_at is None
    assert vars(payment) == before


@pytest.mark.parametrize(
    "invoice",
    [
        {"subscription": "sub_previous", "billing_reason": "subscription_cycle"},
        {"billing_reason": "manual"},
    ],
)
@pytest.mark.parametrize("event_type", ["invoice.payment_succeeded", "invoice.payment_failed"])
def test_unrelated_invoice_preserves_current_subscription(monkeypatch, invoice, event_type):
    account = SimpleNamespace(
        status="active", provider_subscription_id="sub_current",
        provider_customer_id="cus_test", grace_period_ends_at=None,
    )
    previous = vars(account).copy()
    monkeypatch.setattr(BillingService, "_account_entity", lambda *_args, **_kwargs: account)
    record_calls = []
    monkeypatch.setattr(BillingService, "_record_payment", lambda *args: record_calls.append(args) or True)

    applied = BillingService._apply_event(
        object(), event_type, invoice | {"id": "in_unrelated", "customer": "cus_test"}, uuid4()
    )

    assert not applied
    assert not record_calls
    assert vars(account) == previous


def test_failed_paid_add_on_attempt_preserves_current_access_and_pending_upgrade(monkeypatch):
    account = SimpleNamespace(
        status="active", provider="stripe", provider_customer_id="cus_test",
        provider_subscription_id="sub_current", grace_period_ends_at=None,
        current_product_code="rubrica_intermediate", contracted_seats=3,
        pending_contracted_seats=4, pending_provider_invoice_id="in_upgrade",
    )
    monkeypatch.setattr(BillingService, "_account_entity", lambda *_args, **_kwargs: account)
    record_calls = []
    monkeypatch.setattr(BillingService, "_record_payment", lambda *args: record_calls.append(args) or True)
    invoice = {
        "id": "in_upgrade", "customer": "cus_test", "billing_reason": "subscription_update",
        "parent": {"subscription_details": {"subscription": "sub_current"}},
    }

    assert BillingService._apply_event(object(), "invoice.payment_failed", invoice, uuid4())
    assert len(record_calls) == 1
    assert (account.status, account.grace_period_ends_at) == ("active", None)
    assert (account.contracted_seats, account.pending_contracted_seats) == (3, 4)
    assert account.pending_provider_invoice_id == "in_upgrade"


def test_voided_proration_clears_only_the_matching_pending_upgrade(monkeypatch):
    account = SimpleNamespace(
        status="active", provider_subscription_id="sub_current",
        current_product_code="rubrica_intermediate", contracted_seats=3,
        pending_product_code="rubrica_intermediate", pending_contracted_seats=4,
        pending_change_kind="upgrade", pending_change_effective_at=None,
        pending_provider_invoice_id="in_upgrade",
    )
    monkeypatch.setattr(BillingService, "_account_entity", lambda *_args, **_kwargs: account)

    assert not BillingService._apply_event(
        object(), "invoice.voided", {"id": "in_older", "subscription": "sub_current"}, uuid4()
    )
    assert account.pending_provider_invoice_id == "in_upgrade"
    assert BillingService._apply_event(
        object(), "invoice.voided", {"id": "in_upgrade", "subscription": "sub_current"}, uuid4()
    )
    assert (account.status, account.contracted_seats) == ("active", 3)
    assert (account.pending_provider_invoice_id, account.pending_contracted_seats) == (None, None)


def test_paid_proration_invoice_activates_pending_seat_upgrade(monkeypatch) -> None:
    account = SimpleNamespace(
        status="active",
        provider=None,
        provider_customer_id=None,
        provider_subscription_id="sub_test",
        grace_period_ends_at=None,
        current_period_ends_at=None,
        current_product_code="rubrica_intermediate",
        contracted_seats=3,
        pending_product_code="rubrica_intermediate",
        pending_contracted_seats=4,
        pending_change_kind="upgrade",
        pending_change_effective_at=None,
        pending_provider_invoice_id="in_upgrade",
    )
    monkeypatch.setattr(
        BillingService, "_account_entity", lambda *_args, **_kwargs: account
    )
    monkeypatch.setattr(BillingService, "_record_payment", lambda *_args: True)

    BillingService._apply_event(
        object(),
        "invoice.payment_succeeded",
        {"id": "in_upgrade", "subscription": "sub_test"},
        uuid4(),
    )

    assert account.contracted_seats == 4
    assert account.pending_contracted_seats is None
    assert account.pending_provider_invoice_id is None


def test_unrelated_paid_invoice_does_not_activate_pending_upgrade(monkeypatch) -> None:
    account = SimpleNamespace(
        status="active",
        provider=None,
        provider_customer_id=None,
        provider_subscription_id="sub_test",
        grace_period_ends_at=None,
        current_period_ends_at=None,
        current_product_code="rubrica_intermediate",
        contracted_seats=3,
        pending_product_code="rubrica_intermediate",
        pending_contracted_seats=4,
        pending_change_kind="upgrade",
        pending_change_effective_at=None,
        pending_provider_invoice_id="in_upgrade",
    )
    monkeypatch.setattr(
        BillingService, "_account_entity", lambda *_args, **_kwargs: account
    )
    monkeypatch.setattr(BillingService, "_record_payment", lambda *_args: True)

    BillingService._apply_event(
        object(),
        "invoice.payment_succeeded",
        {"id": "in_renewal", "subscription": "sub_test"},
        uuid4(),
    )

    assert account.contracted_seats == 3
    assert account.pending_contracted_seats == 4
    assert account.pending_provider_invoice_id == "in_upgrade"


@pytest.mark.parametrize("locale", ["en", "pt-BR", "es", "ja-JP"])
def test_billing_messages_are_localized(locale: str) -> None:
    message = BillingService._billing_message(locale, "invoice.payment_failed")

    assert message is not None
    assert "{tenant}" in message[1]


def test_irrelevant_stripe_event_does_not_send_billing_email() -> None:
    assert BillingService._billing_message("en", "customer.updated") is None


def test_subscription_email_reflects_provider_status() -> None:
    message = BillingService._billing_message(
        "en",
        "customer.subscription.created",
        "incomplete",
    )

    assert message is not None
    assert message[0] == "Rubrica payment failed"


def test_unchanged_subscription_status_does_not_send_duplicate_status_email() -> None:
    assert (
        BillingService._billing_message(
            "en",
            "customer.subscription.updated",
            "active",
            "active",
        )
        is None
    )


def test_plan_change_has_dedicated_localized_email() -> None:
    message = BillingService._billing_message(
        "pt-BR",
        "customer.subscription.updated",
        "active",
        "active",
        "rubrica_base",
        "rubrica_intermediate",
    )

    assert message is not None
    assert message[0] == "Plano Rubrica atualizado"
    assert "Essencial para Profissional" in message[1]
    assert "80 PDFs" in message[1]
    assert message[2] == "ATUALIZAÇÃO DE PLANO"


def test_invoice_service_period_prefers_subscription_line_period() -> None:
    start, end = BillingService._invoice_service_period(
        {
            "period_start": 1,
            "period_end": 2,
            "lines": {"data": [{"period": {"start": 10, "end": 20}}]},
        }
    )

    assert start == datetime.fromtimestamp(10, tz=UTC)
    assert end == datetime.fromtimestamp(20, tz=UTC)


@pytest.mark.parametrize(("unrelated_line", "subscription_line"), [
    ({"type": "invoiceitem"}, {"type": "subscription", "proration": False}),
    ({"type": "subscription", "proration": True}, {"type": "subscription", "proration": False}),
    ({"parent": {"type": "invoice_item_details"}},
     {"parent": {"type": "subscription_item_details", "subscription_item_details": {"proration": False}}}),
    ({"parent": {"type": "subscription_item_details", "subscription_item_details": {"proration": True}}},
     {"parent": {"type": "subscription_item_details", "subscription_item_details": {"proration": False}}}),
])
def test_recurring_invoice_uses_renewal_period_even_when_an_extra_line_comes_first(unrelated_line, subscription_line):
    start, end = BillingService._invoice_service_period({
        "period_start": 1, "period_end": 2,
        "lines": {"data": [
            unrelated_line | {"period": {"start": 5, "end": 10}},
            subscription_line | {"period": {"start": 10, "end": 20}},
        ]},
    })
    assert (start, end) == (datetime.fromtimestamp(10, tz=UTC), datetime.fromtimestamp(20, tz=UTC))


def test_only_professional_or_complimentary_accounts_enable_business_features() -> None:
    tenant_id = uuid4()
    professional = SimpleNamespace(
        deleted_at=None,
        complimentary_lifetime=False,
        current_product_code="rubrica_intermediate",
        status="active",
        grace_period_ends_at=None,
    )
    essential = SimpleNamespace(
        deleted_at=None,
        complimentary_lifetime=False,
        current_product_code="rubrica_base",
        status="active",
        grace_period_ends_at=None,
    )
    complimentary = SimpleNamespace(
        deleted_at=None,
        complimentary_lifetime=True,
        current_product_code=None,
        status="not_configured",
        grace_period_ends_at=None,
    )

    assert BillingService.business_features_enabled(BillingDatabaseStub(professional), tenant_id)
    assert not BillingService.business_features_enabled(BillingDatabaseStub(essential), tenant_id)
    assert BillingService.business_features_enabled(BillingDatabaseStub(complimentary), tenant_id)
