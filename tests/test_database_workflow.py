import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from hmac import new as hmac_new
from io import BytesIO
from itertools import permutations
from pathlib import Path
from queue import Queue
from threading import Barrier, Event
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

import httpx
import pytest
import stripe
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from redis import Redis
from sqlalchemy import create_engine, delete, event as sqlalchemy_event, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, TimeoutError as PoolTimeout
from pypdf import PdfReader, PdfWriter
from sqlalchemy.orm import Session, sessionmaker

from auth_api.infrastructure.database.connection import SessionLocal as AuthSessionLocal
from auth_api.infrastructure.settings import settings as auth_settings
from auth_api.main import app as auth_app
from auth_api.modules.accounts import account_service, tenant_client
from auth_api.modules.sessions.session_service import session_service
from auth_api.modules.users.user_entity import UserEntity
from core_api.infrastructure import auth_context
from core_api.infrastructure.database.connection import SessionLocal, engine
from core_api.infrastructure.settings import settings as core_settings
from core_api.main import app as core_app
from core_api.modules.billing.billing_entity import BillingAccountEntity, BillingEventEntity, BillingPaymentEntity
from core_api.modules.billing.billing_schema import BillingCheckoutRead
from core_api.modules.billing.billing_service import BillingService, billing_service
from core_api.modules.billing.notification_client import BillingEmailDeliveryError
from core_api.modules.billing.providers.fake_provider import FakeBillingProvider
from core_api.modules.billing.providers.protocol import BillingProviderError, ProviderSubscriptionChange
from core_api.modules.billing.providers.stripe_provider import StripeBillingProvider
from core_api.modules.document import document_router
from core_api.modules.document.document_entity import DocumentEntity, DocumentVersionEntity
from core_api.modules.document.document_schema import DocumentCreate
from core_api.modules.document.storage import LocalDocumentStorage, document_version_storage_scope
from core_api.modules.signature_request.database_workflow_service import DatabaseSignatureWorkflowService
from core_api.modules.signature_request.signature_request_entity import (
    AuditEventEntity,
    SignatureEntity,
    SignatureOperationEntity,
    SignatureRequestEntity,
    SignerEntity,
)
from core_api.modules.signature_request import identity_client
from core_api.modules.signature_request.workflow_schema import ReopenSignatureRequest, RequestStatus, SignatureMode, SignatureRequestCreate, SignerCreate, StampPosition
from core_api.modules.tenant.tenant_entity import TenantEntity, TenantMemberEntity, TenantSeatRosterEntity
from core_api.modules.tenant.tenant_identity import protect_cnpj
from core_api.modules.tenant.tenant_schema import TenantSeatRosterUpdate, TenantTeamUpdate
from core_api.modules.tenant.tenant_service import tenant_service
from core_api.modules.signature_request.workflow_service import WorkflowError
from shared_kernel.time.datetime_service import DateTimeService
from toolbox.seeds.local_test_accounts import _ensure_test_cpf


pytestmark = pytest.mark.skipif(os.getenv("RUBRICA_DATABASE_TESTS") != "1", reason="requires Rubrica PostgreSQL")


@pytest.fixture(scope="module", autouse=True)
def isolated_core_database() -> None:
    """Keep integration records isolated without bypassing append-only triggers."""
    with SessionLocal.begin() as db:
        db.execute(text("TRUNCATE TABLE tenants CASCADE"))
    yield
    with SessionLocal.begin() as db:
        db.execute(text("TRUNCATE TABLE tenants CASCADE"))


@pytest.fixture
def auth_identities(monkeypatch: pytest.MonkeyPatch):
    users = []
    emails = ("database@example.com", "second@example.com", "signed@example.com", "pending@example.com")
    with AuthSessionLocal.begin() as db:
        for index, email in enumerate(emails, start=1000):
            user = UserEntity(email=email, email_verified=True, password_hash="unused")
            db.add(user)
            db.flush()
            _ensure_test_cpf(db, user, index)
            users.append(user.id)

    service_key = "qa-core-to-auth"
    monkeypatch.setattr(auth_settings, "CORE_INTERNAL_SERVICE_KEY", service_key)
    monkeypatch.setattr(core_settings, "CORE_INTERNAL_SERVICE_KEY", service_key)
    try:
        with TestClient(auth_app) as client:
            def get_identity(url, *, params, headers, timeout):
                return client.get(url, params=params, headers=headers)

            monkeypatch.setattr(
                identity_client, "httpx",
                SimpleNamespace(get=get_identity, HTTPError=identity_client.httpx.HTTPError),
            )
            yield
    finally:
        with AuthSessionLocal.begin() as db:
            db.execute(delete(UserEntity).where(UserEntity.id.in_(users)))


@pytest.fixture
def trusted_timestamp(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    calls = {"count": 0, "failures_remaining": 0}

    def apply_timestamp(pdf: bytes) -> tuple[bytes, dict[str, object]]:
        calls["count"] += 1
        # The external provider callback must run after the preparation
        # transaction released its request lock.
        with SessionLocal.begin() as db:
            operation = db.scalar(
                select(SignatureOperationEntity).where(
                    SignatureOperationEntity.status == "processing"
                )
            )
            assert operation is not None
            locked_request = db.scalar(
                select(SignatureRequestEntity)
                .where(SignatureRequestEntity.id == operation.signature_request_id)
                .with_for_update(nowait=True)
            )
            assert locked_request is not None
        if calls["failures_remaining"]:
            calls["failures_remaining"] -= 1
            raise RuntimeError("simulated timestamp outage")
        return pdf, {
            "provider": "integration-test",
            "token_sha256": "0" * 64,
            "policy_oid": "2.16.76.1.2",
        }

    monkeypatch.setattr(
        "core_api.modules.signature_request.serpro_timestamp_service.apply_serpro_timestamp",
        apply_timestamp,
    )
    return calls


@pytest.mark.skipif(not os.getenv("RUBRICA_TEST_REDIS_URL"), reason="requires isolated Redis")
def test_registration_provisions_one_workspace_and_rejects_duplicates(monkeypatch: pytest.MonkeyPatch) -> None:
    unique = uuid4().hex
    email = f"registration-{unique}@example.test"
    payload = {
        "name": "Test registration",
        "email": email,
        "country_code": "BR",
        "identity_document_type": "PASSPORT",
        "identity_document_country": "JP",
        "identity_document_value": unique[:12],
    }
    sent = []
    service_key = "qa-auth-to-core"
    monkeypatch.setattr(auth_settings, "CORE_INTERNAL_SERVICE_KEY", service_key)
    monkeypatch.setattr(core_settings, "CORE_INTERNAL_SERVICE_KEY", service_key)
    monkeypatch.setattr(
        account_service, "request_account_email", lambda **message: sent.append(message)
    )
    with (
        Redis.from_url(os.environ["RUBRICA_TEST_REDIS_URL"], decode_responses=True) as redis,
        TestClient(auth_app) as auth,
        TestClient(core_app) as core,
    ):
        monkeypatch.setattr(session_service, "_redis", redis)

        def provision(url, *, json, headers, timeout):
            return core.post(url, json=json, headers=headers)

        monkeypatch.setattr(
            tenant_client, "httpx",
            SimpleNamespace(post=provision, HTTPError=tenant_client.httpx.HTTPError),
        )
        try:
            for missing in ("country_code", "identity_document_value"):
                invalid = {key: value for key, value in payload.items() if key != missing}
                assert auth.post("/auth/register", json=invalid).status_code == 422
            assert auth.post("/auth/register", json=payload).status_code == 202
            for duplicate in (
                payload | {"email": email.upper(), "identity_document_value": unique[-12:]},
                payload | {"email": f"duplicate-{email}"},
            ):
                conflict = auth.post("/auth/register", json=duplicate)
                assert conflict.status_code == 409
                assert conflict.json() == {"detail": "E-mail or identity document is already registered"}
            assert len(sent) == 1
            assert sent[0]["recipient"] == email
            credentials = {"email": email, "password": "Qa-Example-Password-123!"}
            assert auth.post("/auth/login", json=credentials).status_code == 401
            activation_link = next(
                line for line in sent[0]["email"].text.splitlines() if "/verify-email?" in line
            )
            token = parse_qs(urlsplit(activation_link).query)["token"][0]
            activation = {"token": token, "new_password": credentials["password"]}
            assert auth.post("/auth/verify-email", json=activation).status_code == 200
            assert auth.post("/auth/verify-email", json=activation).status_code == 422
            login = auth.post("/auth/login", json=credentials)
            assert login.status_code == 200
            assert login.json()["access_token"]

            with AuthSessionLocal() as db:
                user = db.scalar(select(UserEntity).where(UserEntity.email == email))
                assert user is not None and user.is_active and user.email_verified
                user_id = user.id
                assert db.scalar(select(UserEntity.id).where(UserEntity.email == f"duplicate-{email}")) is None
            with SessionLocal() as db:
                workspace, = db.scalars(
                    select(TenantEntity)
                    .join(TenantMemberEntity, TenantMemberEntity.tenant_id == TenantEntity.id)
                    .where(TenantMemberEntity.auth_user_uuid == user_id)
                )
                assert (workspace.kind, workspace.country_code, workspace.currency) == ("personal", "BR", "BRL")
        finally:
            with AuthSessionLocal.begin() as db:
                db.execute(delete(UserEntity).where(UserEntity.email.in_((email, f"duplicate-{email}"))))


def test_signature_entitlement_limit_and_active_subscription() -> None:
    tenant_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(TenantEntity(id=tenant_id, name="Entitlement test", slug=f"entitlement-{tenant_id}"))
        db.flush()
        db.add(
            BillingAccountEntity(
                tenant_id=tenant_id,
                status="not_configured",
                signatures_used=4,
                free_signatures_limit=5,
            )
        )

    try:
        with SessionLocal.begin() as db:
            billing_service.consume_signature(db, tenant_id)

        with pytest.raises(WorkflowError) as error:
            with SessionLocal.begin() as db:
                billing_service.consume_signature(db, tenant_id)
        assert error.value.status_code == 402

        with SessionLocal.begin() as db:
            account = db.scalar(
                select(BillingAccountEntity).where(BillingAccountEntity.tenant_id == tenant_id)
            )
            assert account is not None
            assert account.signatures_used == 5
            account.status = "active"

        with SessionLocal.begin() as db:
            billing_service.consume_signature(db, tenant_id)

        with SessionLocal() as db:
            account = db.scalar(
                select(BillingAccountEntity).where(BillingAccountEntity.tenant_id == tenant_id)
            )
            assert account is not None
            assert account.signatures_used == 5
    finally:
        pass


@pytest.fixture
def subscription_webhook(monkeypatch):
    tenant_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(TenantEntity(id=tenant_id, name="Webhook QA", slug=f"webhook-{tenant_id}"))
        db.flush()
        db.add(BillingAccountEntity(tenant_id=tenant_id, signatures_used=3))
    monkeypatch.setattr(billing_service, "_get_provider", FakeBillingProvider)
    event_id = f"evt_qa_{uuid4().hex}"
    now = int(DateTimeService.utc_now().timestamp())
    payload = json.dumps({
        "id": event_id,
        "type": "customer.subscription.created",
        "created": now,
        "data": {"object": {
            "id": f"sub_{tenant_id.hex}",
            "status": "active",
            "current_period_start": now,
            "current_period_end": now + 30 * 24 * 3600,
            "metadata": {"tenant_id": str(tenant_id), "product_code": "rubrica_base"},
        }},
    }).encode()
    return tenant_id, event_id, payload


def test_signed_stripe_webhook_route_applies_valid_event_and_rejects_tampering(monkeypatch, subscription_webhook):
    tenant_id, event_id, payload = subscription_webhook
    event = json.loads(payload) | {"object": "event"}
    payload = json.dumps(event).encode()
    webhook_secret = "whsec_local_rubrica_fixture"
    monkeypatch.setattr(core_settings, "STRIPE_SECRET_KEY", "sk_test_local_fixture")
    monkeypatch.setattr(core_settings, "STRIPE_RUNTIME_WEBHOOK_SECRET_FILE", None)
    monkeypatch.setattr(core_settings, "STRIPE_WEBHOOK_SECRET", webhook_secret)
    monkeypatch.setattr(billing_service, "_get_provider", StripeBillingProvider)
    timestamp = str(event["created"])
    signature = hmac_new(webhook_secret.encode(), timestamp.encode() + b"." + payload, sha256).hexdigest()
    headers = {"Stripe-Signature": f"t={timestamp},v1={signature}", "Content-Type": "application/json"}

    with TestClient(core_app) as http:
        path = "/billing/webhooks/stripe"
        assert http.post(path, content=payload + b" ", headers=headers).status_code == 400
        with SessionLocal() as db:
            assert db.scalar(select(BillingEventEntity.id).filter_by(provider_event_id=event_id)) is None
        accepted = http.post(path, content=payload, headers=headers)
        assert accepted.status_code == 200
        assert accepted.json()["duplicate"] is False
        repeated = http.post(path, content=payload, headers=headers)
        assert repeated.status_code == 200
        assert repeated.json()["duplicate"] is True
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.status, account.signatures_used) == ("active", 3)


@pytest.mark.parametrize("late_event_type", [
    "customer.subscription.updated", "invoice.payment_succeeded", "invoice.payment_failed",
    "checkout.session.completed",
])
def test_cancelled_subscription_survives_redelivery_and_backend_restart(subscription_webhook, late_event_type):
    tenant_id, activation_id, activation_payload = subscription_webhook
    activation = json.loads(activation_payload)
    subscription = activation["data"]["object"]
    now = activation["created"]
    period_end = subscription["current_period_end"]
    invoice = {
        "id": f"in_{tenant_id.hex}", "subscription": subscription["id"],
        "metadata": subscription["metadata"], "status": "paid",
        "billing_reason": "subscription_create", "currency": "brl", "amount_paid": 2990,
    }

    def event_payload(event_type, created, resource):
        return json.dumps({
            "id": f"evt_qa_{uuid4().hex}", "type": event_type, "created": created,
            "data": {"object": resource},
        }).encode()

    checkout = event_payload("checkout.session.completed", now - 1, {
        "id": f"cs_{tenant_id.hex}", "subscription": subscription["id"],
        "payment_status": "paid", "metadata": subscription["metadata"],
    })
    paid = event_payload("invoice.payment_succeeded", now + 1, invoice)
    cancellation = event_payload("customer.subscription.updated", now + 2, subscription | {
        "cancel_at_period_end": True, "cancel_at": period_end,
    })

    # Only webhooks reach the Core after payment. The browser never returns.
    original_service = BillingService(FakeBillingProvider())
    assert not original_service.receive_webhook(checkout, "qa").duplicate
    assert not original_service.receive_webhook(activation_payload, "qa").duplicate
    assert not original_service.receive_webhook(paid, "qa").duplicate
    assert original_service.receive_webhook(activation_payload, "qa").duplicate
    assert not original_service.receive_webhook(cancellation, "qa").duplicate

    engine.dispose()
    restarted_service = BillingService(FakeBillingProvider())
    assert restarted_service.receive_webhook(activation_payload, "qa").duplicate
    assert restarted_service.receive_webhook(paid, "qa").duplicate
    assert restarted_service.receive_webhook(cancellation, "qa").duplicate
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.status, account.cancel_at_period_end, account.signatures_used) == ("active", True, 3)
        assert account.cancels_at.timestamp() == period_end
        assert restarted_service._paid_access_enabled(account)

    deletion = event_payload("customer.subscription.deleted", period_end, subscription | {"status": "canceled"})
    assert not restarted_service.receive_webhook(deletion, "qa").duplicate
    assert restarted_service.receive_webhook(deletion, "qa").duplicate
    assert restarted_service.receive_webhook(paid, "qa").duplicate
    if late_event_type == "customer.subscription.updated":
        late_resource = subscription
    elif late_event_type == "checkout.session.completed":
        late_resource = json.loads(checkout)["data"]["object"]
    else:
        late_resource = invoice | {"id": f"in_late_{tenant_id.hex}", "billing_reason": "subscription_cycle"}
    if late_event_type == "invoice.payment_failed":
        late_resource |= {"status": "open", "amount_paid": 0}
    late_created_at = period_end + 1 if late_event_type == "checkout.session.completed" else period_end
    late_event = event_payload(late_event_type, late_created_at, late_resource)
    assert not restarted_service.receive_webhook(late_event, "qa").duplicate
    assert restarted_service.receive_webhook(late_event, "qa").duplicate

    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.status, account.cancel_at_period_end, account.signatures_used) == ("cancelled", False, 3)
        assert account.grace_period_ends_at is None
        assert not restarted_service._paid_access_enabled(account)
        assert db.scalars(select(BillingEventEntity.status).filter_by(provider_event_id=activation_id)).one() == "processed"
        assert db.scalars(select(BillingEventEntity.status).filter_by(
            provider_event_id=json.loads(late_event)["id"],
        )).one() == "ignored_stale"
        payments = {payment.provider_payment_id: payment for payment in db.scalars(
            select(BillingPaymentEntity).filter_by(tenant_id=tenant_id),
        )}
        assert (payments[invoice["id"]].status, payments[invoice["id"]].amount_paid_minor) == ("paid", 2990)
        if late_event_type.startswith("invoice."):
            assert payments.keys() == {invoice["id"], late_resource["id"]}
            assert payments[late_resource["id"]].status == ("paid" if late_resource["status"] == "paid" else "failed")
        else:
            assert payments.keys() == {invoice["id"]}

    # A truly new subscription can still be purchased after terminal cancellation.
    replacement_id = f"sub_replacement_{tenant_id.hex}"
    replacement = event_payload("customer.subscription.created", period_end + 2, subscription | {
        "id": replacement_id, "current_period_start": period_end + 2, "current_period_end": period_end + 3600,
    })
    assert not restarted_service.receive_webhook(replacement, "qa").duplicate
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.provider_subscription_id, account.status) == (replacement_id, "active")


def test_concurrent_checkout_reuses_the_same_customer_and_session(monkeypatch):
    tenant_id = uuid4()
    subject = "checkout-owner@example.test"
    price_id = "price_qa_essential_monthly_brl"
    with SessionLocal.begin() as db:
        db.add(TenantEntity(id=tenant_id, name="Checkout QA", slug=f"checkout-{tenant_id}", country_code="BR"))
        db.flush()
        db.add(TenantMemberEntity(tenant_id=tenant_id, auth_user_id=subject, role="admin"))

    customers = []
    sessions = []
    def create_customer(**parameters):
        customers.append(parameters)
        return SimpleNamespace(id="cus_qa_concurrent")

    def create_session(**parameters):
        sessions.append(stripe.StripeObject.construct_from({
            "id": "cs_qa_concurrent", "status": "open", "payment_status": "unpaid",
            "url": "https://checkout.stripe.test/session", **parameters,
        }, None))
        return sessions[-1]

    monkeypatch.setattr(core_settings, "STRIPE_SECRET_KEY", "sk_test_local_fixture")
    monkeypatch.setattr(core_settings, "STRIPE_PRICE_ESSENTIAL_MONTHLY_BRL", price_id)
    monkeypatch.setattr(stripe.Customer, "create", create_customer)
    monkeypatch.setattr(stripe.checkout.Session, "create", create_session)
    monkeypatch.setattr(stripe.checkout.Session, "list", lambda **_: SimpleNamespace(auto_paging_iter=lambda: iter(sessions)))
    monkeypatch.setattr(stripe.checkout.Session, "list_line_items", lambda *_args, **_: {
        "data": [{"price": {"id": price_id}, "quantity": 1}],
    })
    service = BillingService(StripeBillingProvider())
    simultaneous = Barrier(2)

    def open_checkout():
        simultaneous.wait(timeout=10)
        return service.create_checkout(tenant_id, subject, "rubrica_base").checkout_url

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(open_checkout) for _ in range(2)]
        assert [result.result(timeout=10) for result in results] == ["https://checkout.stripe.test/session"] * 2

    assert len(customers) == len(sessions) == 1
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.provider_customer_id, account.status) == ("cus_qa_concurrent", "not_configured")


@pytest.mark.parametrize("delivery_order", list(permutations(("checkout", "subscription", "invoice"))))
def test_first_payment_is_recorded_once_in_each_delivery_order(subscription_webhook, delivery_order):
    tenant_id, _, subscription_payload = subscription_webhook
    subscription = json.loads(subscription_payload)
    resource = subscription["data"]["object"]
    customer = f"cus_{tenant_id.hex}"
    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        account.provider_customer_id = customer

    def payload(event_type, obj):
        return json.dumps({
            "id": f"evt_{uuid4().hex}", "type": event_type, "created": subscription["created"],
            "data": {"object": obj},
        }).encode()

    invoice = {"id": f"in_{tenant_id.hex}", "customer": customer, "billing_reason": "subscription_create",
               "status": "paid", "currency": "jpy", "amount_due": 3900, "amount_paid": 3900,
               "parent": {"subscription_details": {"subscription": resource["id"], "metadata": resource["metadata"]}}}
    events = {
        "checkout": payload("checkout.session.completed", {
            "id": f"cs_{tenant_id.hex}", "subscription": resource["id"], "customer": customer,
            "metadata": resource["metadata"], "payment_status": "paid",
        }),
        "subscription": subscription_payload,
        "invoice": payload("invoice.payment_succeeded", invoice),
    }
    for key in delivery_order:
        assert not billing_service.receive_webhook(events[key], "qa").duplicate
    for key in reversed(delivery_order):
        assert billing_service.receive_webhook(events[key], "qa").duplicate
    # A separate delivery ID for the very same invoice must also have only one financial effect.
    assert not billing_service.receive_webhook(payload("invoice.payment_succeeded", invoice), "qa").duplicate
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        payment = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.status, account.provider_subscription_id, account.signatures_used) == ("active", resource["id"], 3)
        assert (payment.status, payment.currency, payment.amount_paid_minor) == ("paid", "JPY", 3900)


def test_seat_upgrade_retry_recovers_payment_webhook_received_after_timeout(monkeypatch, subscription_webhook):
    tenant_id, _, activation_payload = subscription_webhook
    assert not billing_service.receive_webhook(activation_payload, "qa").duplicate
    activation = json.loads(activation_payload)
    subscription = activation["data"]["object"]
    invoice_id = f"in_{tenant_id.hex}"
    attempts = []

    class LostResponseProvider(FakeBillingProvider):
        def update_subscription_seats(self, **params):
            attempts.append(params)
            if len(attempts) == 1:
                raise BillingProviderError("Simulated response loss")
            return ProviderSubscriptionChange(invoice_id=invoice_id)

    with SessionLocal.begin() as db:
        db.get(TenantEntity, tenant_id).currency = "BRL"
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        account.current_product_code = "rubrica_intermediate"
        account.contracted_seats = 3
    paid = json.dumps({
        "id": f"evt_{uuid4().hex}", "type": "invoice.payment_succeeded", "created": activation["created"] + 1,
        "data": {"object": {
            "id": invoice_id, "subscription": subscription["id"], "metadata": subscription["metadata"],
            "billing_reason": "subscription_update", "status": "paid", "currency": "brl", "amount_paid": 1143,
        }},
    }).encode()
    monkeypatch.setattr("core_api.modules.billing.billing_service.tenant_service.require_role", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(core_settings, "STRIPE_PRICE_PROFESSIONAL_MONTHLY_BRL", "price_base")
    monkeypatch.setattr(core_settings, "STRIPE_PRICE_SEAT_MONTHLY_BRL", "price_seat")
    service = BillingService(LostResponseProvider())
    with pytest.raises(WorkflowError, match="Simulated response loss"):
        service.change_seats(tenant_id, "test-admin", 4, "month")
    assert not service.receive_webhook(paid, "qa").duplicate
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.contracted_seats, account.pending_provider_invoice_id) == (3, None)
    assert service.change_seats(tenant_id, "test-admin", 4, "month").status == "applied"
    assert service.receive_webhook(paid, "qa").duplicate
    assert attempts[0] == attempts[1]
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        payment = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.contracted_seats, account.pending_provider_invoice_id) == (4, None)
        assert (payment.status, payment.amount_paid_minor) == ("paid", 1143)


@pytest.mark.parametrize("late_event_type", ["invoice.payment_succeeded", "invoice.payment_failed"])
def test_invoice_from_a_previous_cycle_cannot_change_current_cycle(subscription_webhook, late_event_type):
    tenant_id, _, activation_payload = subscription_webhook
    assert not billing_service.receive_webhook(activation_payload, "qa").duplicate
    activation = json.loads(activation_payload)
    subscription = activation["data"]["object"]
    previous_start, current_start = subscription["current_period_start"], subscription["current_period_end"]
    current_end = current_start + current_start - previous_start

    def renewal(event_type, start, end):
        succeeded = event_type == "invoice.payment_succeeded"
        invoice = {
            "id": f"in_{uuid4().hex}", "subscription": subscription["id"],
            "metadata": subscription["metadata"], "billing_reason": "subscription_cycle",
            "status": "paid" if succeeded else "open", "currency": "brl",
            "amount_paid": 2990 if succeeded else 0, "amount_due": 2990,
            "lines": {"data": [{"period": {"start": start, "end": end}}]},
        }
        return json.dumps({
            "id": f"evt_{uuid4().hex}", "type": event_type, "created": current_start + 1,
            "data": {"object": invoice},
        }).encode()

    # Late failures cannot revoke a paid renewal, and old payments cannot cover a failed renewal.
    current_event_type = (
        "invoice.payment_failed" if late_event_type == "invoice.payment_succeeded" else "invoice.payment_succeeded"
    )
    current_renewal = renewal(current_event_type, current_start, current_end)
    assert not billing_service.receive_webhook(current_renewal, "qa").duplicate
    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        account.files_uploaded_in_period = 7
        expected_status = account.status
        expected_grace = account.grace_period_ends_at
    late_renewal = renewal(late_event_type, previous_start, current_start)
    assert not billing_service.receive_webhook(late_renewal, "qa").duplicate
    assert billing_service.receive_webhook(late_renewal, "qa").duplicate
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert account.status == expected_status
        assert account.grace_period_ends_at == expected_grace
        assert account.current_period_ends_at.timestamp() == current_end
        assert account.files_uploaded_in_period == 7
        assert len(db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).all()) == 2


@pytest.mark.parametrize(("event_type", "initial_status", "matching"), [
    ("invoice.payment_succeeded", "past_due", False),
    ("invoice.payment_succeeded", "past_due", True),
    ("invoice.payment_failed", "active", False),
    ("invoice.payment_failed", "active", True),
])
def test_proration_payment_does_not_change_renewal_status(subscription_webhook, event_type, initial_status, matching):
    tenant_id, _, activation_payload = subscription_webhook
    assert not billing_service.receive_webhook(activation_payload, "qa").duplicate
    activation = json.loads(activation_payload)
    subscription = activation["data"]["object"]
    succeeded = event_type == "invoice.payment_succeeded"
    invoice = {
        "id": f"in_{uuid4().hex}", "subscription": subscription["id"],
        "metadata": subscription["metadata"], "billing_reason": "subscription_update",
        "status": "paid" if succeeded else "open", "amount_due": 1143,
        "amount_paid": 1143 if succeeded else 0, "currency": "brl",
    }
    grace = DateTimeService.utc_now() + timedelta(days=1) if initial_status == "past_due" else None
    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        account.status = initial_status
        account.grace_period_ends_at = grace
        account.pending_provider_invoice_id = invoice["id"] if matching else "in_other_upgrade"
        account.pending_contracted_seats = 4
        account.pending_product_code = "rubrica_intermediate"
        expected_seats = 4 if matching and succeeded else account.contracted_seats
    event = json.dumps({
        "id": f"evt_{uuid4().hex}", "type": event_type, "created": activation["created"] + 1,
        "data": {"object": invoice},
    }).encode()
    assert not billing_service.receive_webhook(event, "qa").duplicate
    assert billing_service.receive_webhook(event, "qa").duplicate
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        payment = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.status, account.grace_period_ends_at) == (initial_status, grace)
        assert account.contracted_seats == expected_seats
        assert account.pending_contracted_seats == (None if matching and succeeded else 4)
        assert payment.status == ("paid" if succeeded else "failed")


def test_invoice_waiting_on_update_checks_the_committed_subscription(monkeypatch, subscription_webhook):
    tenant_id, _, payload = subscription_webhook
    assert not billing_service.receive_webhook(payload, "qa").duplicate
    old_subscription = f"sub_{tenant_id.hex}"
    invoice_event = json.loads(payload) | {
        "id": f"evt_qa_{uuid4().hex}",
        "type": "invoice.payment_failed",
        "data": {"object": {
            "id": "in_old", "subscription": old_subscription, "metadata": {"tenant_id": str(tenant_id)},
        }},
    }
    webhook_lookup_started = Event()
    get_account = billing_service._account_entity

    def observed_lookup(db, lookup_tenant_id, *, lock=False):
        if lock:
            webhook_lookup_started.set()
        account = get_account(db, lookup_tenant_id, lock=lock)
        webhook_lookup_started.set()
        return account

    monkeypatch.setattr(billing_service, "_account_entity", observed_lookup)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with SessionLocal.begin() as db:
            account = get_account(db, tenant_id, lock=True)
            account.provider_subscription_id = "sub_replacement"
            delivery = pool.submit(billing_service.receive_webhook, json.dumps(invoice_event).encode(), "qa")
            assert webhook_lookup_started.wait(10)
        assert not delivery.result(timeout=10).duplicate

    with SessionLocal() as db:
        account = get_account(db, tenant_id)
        event = db.scalar(select(BillingEventEntity).filter_by(provider_event_id=invoice_event["id"]))
        assert account.status == "active"
        assert account.provider_subscription_id == "sub_replacement"
        assert event.status == "ignored_stale"


def test_webhook_retry_success_is_preserved_when_an_earlier_attempt_records_failure(
    monkeypatch, subscription_webhook,
):
    tenant_id, event_id, payload = subscription_webhook
    rolled_back = Event()
    retry_finished = Event()
    original_begin = SessionLocal.begin
    apply_event = billing_service._apply_event
    should_fail = True

    class TransientFailure(RuntimeError):
        pass

    def apply_then_fail_once(*args):
        nonlocal should_fail
        result = apply_event(*args)
        if should_fail:
            should_fail = False
            raise TransientFailure("First delivery rolled back")
        return result

    @contextmanager
    def pause_after_rollback():
        try:
            with original_begin() as db:
                yield db
        except TransientFailure:
            rolled_back.set()
            assert retry_finished.wait(10), "Parallel retry did not finish"
            raise

    monkeypatch.setattr(billing_service, "_apply_event", apply_then_fail_once)
    monkeypatch.setattr(SessionLocal, "begin", pause_after_rollback)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(billing_service.receive_webhook, payload, "qa")
        try:
            assert rolled_back.wait(10), "First delivery did not reach rollback"
            assert not billing_service.receive_webhook(payload, "qa").duplicate
        finally:
            retry_finished.set()
        with pytest.raises(TransientFailure):
            first.result(timeout=10)

    with SessionLocal() as db:
        event = db.scalars(select(BillingEventEntity).filter_by(provider_event_id=event_id)).one()
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert (event.status, event.error_code) == ("processed", None)
        assert (account.status, account.signatures_used) == ("active", 3)
    assert billing_service.receive_webhook(payload, "qa").duplicate


def test_webhook_email_outage_does_not_roll_back_subscription_or_reapply_it(
    monkeypatch, subscription_webhook,
):
    tenant_id, event_id, payload = subscription_webhook
    notifications = []

    def unavailable(_db, delivered_event_id, *_args):
        notifications.append(delivered_event_id)
        raise BillingEmailDeliveryError("Simulated local email outage")

    monkeypatch.setattr(billing_service, "_notify_billing_event", unavailable)
    assert not billing_service.receive_webhook(payload, "qa").duplicate
    assert billing_service.receive_webhook(payload, "qa").duplicate
    assert notifications == [event_id]
    with SessionLocal() as db:
        assert db.scalar(select(BillingAccountEntity.status).filter_by(tenant_id=tenant_id)) == "active"
        assert db.scalar(select(BillingEventEntity.status).filter_by(provider_event_id=event_id)) == "processed"


def test_webhook_persistence_error_is_not_reported_as_duplicate(subscription_webhook):
    _, event_id, payload = subscription_webhook
    event = json.loads(payload)
    event["data"]["object"]["metadata"]["tenant_id"] = str(uuid4())

    with pytest.raises(IntegrityError):
        billing_service.receive_webhook(json.dumps(event).encode(), "qa")
    with SessionLocal() as db:
        assert db.scalar(select(BillingEventEntity.id).filter_by(provider_event_id=event_id)) is None


def test_webhook_insert_collision_resumes_the_unprocessed_event(monkeypatch, subscription_webhook):
    tenant_id, event_id, payload = subscription_webhook
    original_begin = SessionLocal.begin
    first_insert = True

    @contextmanager
    def insert_from_competing_delivery():
        nonlocal first_insert
        if first_insert:
            first_insert = False
            with original_begin() as db:
                db.add(BillingEventEntity(
                    tenant_id=tenant_id,
                    provider="stripe",
                    provider_event_id=event_id,
                    event_type="customer.subscription.created",
                    resource_id=f"sub_{tenant_id.hex}",
                    payload_hash=sha256(payload).hexdigest(),
                    status="received",
                ))
        with original_begin() as db:
            yield db

    monkeypatch.setattr(SessionLocal, "begin", insert_from_competing_delivery)
    assert not billing_service.receive_webhook(payload, "qa").duplicate
    assert billing_service.receive_webhook(payload, "qa").duplicate
    with SessionLocal() as db:
        assert db.scalar(select(BillingEventEntity.status).filter_by(provider_event_id=event_id)) == "processed"


def _stripe_event_payload(event_type, resource):
    return json.dumps({
        "id": f"evt_qa_{uuid4().hex}", "object": "event", "type": event_type,
        "created": int(DateTimeService.utc_now().timestamp()), "data": {"object": resource},
    }).encode()


@pytest.fixture
def paid_stripe_invoice(subscription_webhook):
    tenant_id, _, subscription = subscription_webhook
    customer = f"cus_{tenant_id.hex}"
    with SessionLocal.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        account.provider_customer_id = customer
        account.files_uploaded_in_period = 7
    assert not billing_service.receive_webhook(subscription, "qa").duplicate
    return tenant_id, {
        "id": f"in_{tenant_id.hex}", "customer": customer, "subscription": f"sub_{tenant_id.hex}",
        "metadata": {"tenant_id": str(tenant_id)}, "billing_reason": "subscription_create",
        "status": "paid", "currency": "brl", "amount_due": 2990, "amount_paid": 2990,
    }


@pytest.mark.parametrize("same_event", [True, False], ids=["same-event-id", "same-invoice-distinct-events"])
def test_parallel_workers_apply_a_paid_invoice_once(paid_stripe_invoice, monkeypatch, same_event):
    tenant_id, invoice = paid_stripe_invoice
    first = _stripe_event_payload("invoice.payment_succeeded", invoice)
    second = first if same_event else _stripe_event_payload("invoice.payment_succeeded", invoice)
    ready = Barrier(2)

    class ConcurrentProvider(FakeBillingProvider):
        def construct_webhook_event(self, *, payload, signature):
            ready.wait(timeout=10)
            return super().construct_webhook_event(payload=payload, signature=signature)

    notifications = []
    monkeypatch.setattr(BillingService, "_notify_billing_event", staticmethod(
        lambda _db, event_id, *_args: notifications.append(event_id),
    ))
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(BillingService(ConcurrentProvider()).receive_webhook, payload, "qa")
                    for payload in (first, second)]
        assert sorted(request.result(timeout=10).duplicate for request in requests) == [False, same_event]

    with SessionLocal() as db:
        payment = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        events = db.scalars(select(BillingEventEntity.status).filter_by(
            tenant_id=tenant_id, event_type="invoice.payment_succeeded",
        )).all()
        assert (payment.status, payment.amount_paid_minor) == ("paid", 2990)
        assert sorted(events) == (["processed"] if same_event else ["ignored_stale", "processed"])
        assert notifications == [payment.provider_event_id]


def test_paid_webhook_retries_after_postgres_connection_failure(paid_stripe_invoice):
    tenant_id, invoice = paid_stripe_invoice
    payload = _stripe_event_payload("invoice.payment_succeeded", invoice)
    event_id = json.loads(payload)["id"]
    failures = []

    def unavailable(*_args):
        failures.append(True)
        raise OperationalError(None, None, ConnectionRefusedError("Simulated PostgreSQL outage"))

    engine.dispose()
    with TestClient(core_app, raise_server_exceptions=False) as http:
        path = "/billing/webhooks/stripe"
        headers = {"Stripe-Signature": "qa"}
        sqlalchemy_event.listen(engine, "do_connect", unavailable)
        try:
            assert http.post(path, content=payload, headers=headers).status_code == 500
        finally:
            sqlalchemy_event.remove(engine, "do_connect", unavailable)
        assert failures
        with SessionLocal() as db:
            assert db.scalar(select(BillingEventEntity.id).filter_by(provider_event_id=event_id)) is None
            assert db.scalar(select(BillingPaymentEntity.id).filter_by(tenant_id=tenant_id)) is None
        response = http.post(path, content=payload, headers=headers)
        assert response.status_code == 200 and response.json()["duplicate"] is False
        repeated = http.post(path, content=payload, headers=headers)
        assert repeated.status_code == 200 and repeated.json()["duplicate"] is True
    with SessionLocal() as db:
        payment = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        assert (payment.status, payment.amount_paid_minor) == ("paid", 2990)


def test_postgres_rollback_after_paid_invoice_flush_can_be_retried(paid_stripe_invoice, monkeypatch):
    tenant_id, invoice = paid_stripe_invoice
    payload = _stripe_event_payload("invoice.payment_succeeded", invoice)
    event_id = json.loads(payload)["id"]
    with SessionLocal.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        account.status = "past_due"
    apply_event = billing_service._apply_event

    def apply_and_rollback(db, *args):
        assert apply_event(db, *args)
        db.flush()
        db.execute(text("SELECT 1 / 0"))

    with monkeypatch.context() as changes:
        changes.setattr(billing_service, "_apply_event", apply_and_rollback)
        with pytest.raises(DBAPIError) as error:
            billing_service.receive_webhook(payload, "qa")
    assert error.value.orig.sqlstate == "22012"
    with SessionLocal() as db:
        assert db.scalar(select(BillingAccountEntity.status).filter_by(tenant_id=tenant_id)) == "past_due"
        assert db.scalar(select(BillingPaymentEntity.id).filter_by(tenant_id=tenant_id)) is None
        assert db.scalar(select(BillingEventEntity.status).filter_by(provider_event_id=event_id)) == "failed"

    assert not billing_service.receive_webhook(payload, "qa").duplicate
    assert billing_service.receive_webhook(payload, "qa").duplicate
    with SessionLocal() as db:
        assert db.scalar(select(BillingAccountEntity.status).filter_by(tenant_id=tenant_id)) == "active"
        assert db.scalars(select(BillingPaymentEntity.amount_paid_minor).filter_by(tenant_id=tenant_id)).one() == 2990
        assert db.scalar(select(BillingEventEntity.status).filter_by(provider_event_id=event_id)) == "processed"


@pytest.mark.parametrize(("event_type", "fields"), [
    ("charge.refunded", {"amount": 2990, "amount_refunded": 1000, "refunded": False}),
    ("charge.refunded", {"amount": 2990, "amount_refunded": 2990, "refunded": True}),
    ("charge.dispute.created", {"amount": 2990, "status": "needs_response"}),
    ("charge.dispute.closed", {"amount": 2990, "status": "lost"}),
], ids=["partial-refund", "full-refund", "dispute-opened", "dispute-lost"])
def test_refund_and_dispute_deliveries_preserve_subscription_and_original_invoice(paid_stripe_invoice, event_type, fields):
    tenant_id, invoice = paid_stripe_invoice
    assert not billing_service.receive_webhook(_stripe_event_payload("invoice.payment_succeeded", invoice), "qa").duplicate
    resource = {"id": f"stripe_qa_{uuid4().hex}", "currency": "brl", **fields}
    if event_type == "charge.refunded":
        resource |= {"object": "charge", "customer": invoice["customer"]}
    else:
        resource |= {"object": "dispute", "charge": "ch_qa_disputed", "payment_intent": "pi_qa_disputed"}
    payload = _stripe_event_payload(event_type, resource)
    assert not billing_service.receive_webhook(payload, "qa").duplicate
    assert billing_service.receive_webhook(payload, "qa").duplicate
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        payment = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        delivery = db.scalars(select(BillingEventEntity).filter_by(provider_event_id=json.loads(payload)["id"])).one()
        assert (account.status, account.cancel_at_period_end, account.files_uploaded_in_period) == ("active", False, 7)
        assert (payment.status, payment.amount_paid_minor, payment.provider_payment_id) == ("paid", 2990, invoice["id"])
        assert (delivery.status, delivery.event_type) == ("processed", event_type)


@pytest.mark.parametrize("conflicting_reference", ["customer", "subscription"])
def test_signed_webhook_cannot_move_a_stripe_reference_to_the_wrong_workspace(
    paid_stripe_invoice, monkeypatch, conflicting_reference,
):
    owner_id, invoice = paid_stripe_invoice
    other_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(TenantEntity(id=other_id, name="Other Workspace", slug=f"other-{other_id}"))
        db.flush()
        db.add(BillingAccountEntity(tenant_id=other_id))

    customer_event = conflicting_reference == "customer"
    resource = {"metadata": {"tenant_id": str(other_id)}, "status": "active"}
    if customer_event:
        resource |= {"id": "cs_local_wrong_workspace", "customer": invoice["customer"], "subscription": "sub_new_qa"}
    else:
        resource["id"] = invoice["subscription"]
    event_type = "checkout.session.completed" if customer_event else "customer.subscription.updated"
    payload = _stripe_event_payload(event_type, resource)
    event = json.loads(payload)
    timestamp = str(event["created"])
    secret = "whsec_local_scope_fixture"
    signature = hmac_new(secret.encode(), timestamp.encode() + b"." + payload, sha256).hexdigest()
    monkeypatch.setattr(core_settings, "STRIPE_SECRET_KEY", "sk_test_local_fixture")
    monkeypatch.setattr(core_settings, "STRIPE_RUNTIME_WEBHOOK_SECRET_FILE", None)
    monkeypatch.setattr(core_settings, "STRIPE_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(billing_service, "_get_provider", StripeBillingProvider)

    with TestClient(core_app, raise_server_exceptions=False) as http:
        path = "/billing/webhooks/stripe"
        headers = {"Stripe-Signature": f"t={timestamp},v1={signature}"}
        response = http.post(path, content=payload, headers=headers)
        assert response.status_code == 200 and response.json()["duplicate"] is False
        retry = http.post(path, content=payload, headers=headers)
        assert retry.status_code == 200 and retry.json()["duplicate"] is True
    with SessionLocal() as db:
        owner = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=owner_id))
        other = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=other_id))
        delivery = db.scalars(select(BillingEventEntity).filter_by(provider_event_id=event["id"])).one()
        assert (owner.status, owner.provider_customer_id, owner.provider_subscription_id) == (
            "active", invoice["customer"], invoice["subscription"],
        )
        assert (other.status, other.provider_customer_id, other.provider_subscription_id) == ("not_configured", None, None)
        assert (delivery.status, delivery.error_code, delivery.tenant_id) == ("ignored_stale", "workspace_scope_conflict", None)


def test_paid_invoice_without_metadata_is_routed_by_linked_subscription(paid_stripe_invoice):
    tenant_id, invoice = paid_stripe_invoice
    resource = {key: value for key, value in invoice.items() if key not in {"customer", "metadata"}}
    assert not billing_service.receive_webhook(_stripe_event_payload("invoice.payment_succeeded", resource), "qa").duplicate
    with SessionLocal() as db:
        payment = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        assert payment.provider_payment_id == invoice["id"]


@pytest.mark.parametrize(("field", "value"), [
    ("price_id", "price_unconfigured_qa"), ("quantity", 100), ("customer_id", "cus_unrelated_qa"),
])
def test_checkout_rejects_client_supplied_provider_fields(monkeypatch, field, value):
    checkout_attempts = []

    def checkout(*args, **kwargs):
        checkout_attempts.append((args, kwargs))
        return BillingCheckoutRead(checkout_url="https://checkout.stripe.test/session")

    monkeypatch.setattr(billing_service, "create_checkout", checkout)
    monkeypatch.setattr(auth_context, "_resolve_context", lambda _token: auth_context.AuthContext(
        subject="checkout-qa@example.test", roles=frozenset(), permission_keys=frozenset({"documents:write"}),
    ))
    with TestClient(core_app) as http:
        response = http.post(f"/billing/tenants/{uuid4()}/checkout", headers={"Authorization": "Bearer qa"},
                             json={"product_code": "rubrica_base", "billing_interval": "month", field: value})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    assert not checkout_attempts


def test_workspace_admin_cannot_open_checkout_for_another_workspace(monkeypatch):
    owner_id, other_id = uuid4(), uuid4()
    subject = "checkout-scope-qa@example.test"
    with SessionLocal.begin() as db:
        for tenant_id in (owner_id, other_id):
            db.add(TenantEntity(id=tenant_id, name="Checkout scope", slug=f"checkout-{tenant_id}", country_code="BR"))
        db.flush()
        db.add(TenantMemberEntity(tenant_id=owner_id, auth_user_id=subject, role="admin"))

    def unexpected_customer(**_kwargs):
        pytest.fail("An unrelated workspace reached the Stripe customer API")

    monkeypatch.setattr(core_settings, "STRIPE_SECRET_KEY", "sk_test_local_fixture")
    monkeypatch.setattr(billing_service, "_get_provider", StripeBillingProvider)
    monkeypatch.setattr(stripe.Customer, "create", unexpected_customer)
    monkeypatch.setattr(auth_context, "_resolve_context", lambda _token: auth_context.AuthContext(
        subject=subject, roles=frozenset(), permission_keys=frozenset({"documents:write"}),
    ))
    with TestClient(core_app) as http:
        response = http.post(f"/billing/tenants/{other_id}/checkout", headers={"Authorization": "Bearer qa"},
                             json={"product_code": "rubrica_base", "billing_interval": "month"})
    assert response.status_code == 403
    with SessionLocal() as db:
        assert db.scalar(select(BillingAccountEntity.id).filter_by(tenant_id=other_id)) is None


@pytest.mark.usefixtures("auth_identities")
def test_database_workflow_round_trip(
    tmp_path: Path, trusted_timestamp: dict[str, int]
) -> None:
    service = DatabaseSignatureWorkflowService(LocalDocumentStorage(tmp_path / "objects"))
    organization = f"database-smoke-{uuid4()}"
    try:
        with SessionLocal.begin() as db:
            tenant = TenantEntity(name="Database smoke test", slug=organization)
            db.add(tenant)
            db.flush()
            db.add(
                TenantMemberEntity(
                    tenant_id=tenant.id,
                    auth_user_id="operator",
                    role="admin",
                )
            )
            db.add(
                BillingAccountEntity(
                    tenant_id=tenant.id,
                    status="active",
                    current_product_code="rubrica_base",
                )
            )
        source = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        writer.write(source)
        original = source.getvalue()
        document = service.create_document(DocumentCreate(organization_id=organization, title="Smoke", original_filename="smoke.pdf", content_type="application/pdf", created_by="operator"), original)
        with SessionLocal.begin() as db:
            foreign_tenant = TenantEntity(
                name="Foreign tenant",
                slug=f"foreign-{uuid4()}",
            )
            db.add(foreign_tenant)
            db.flush()
            db.add(
                TenantMemberEntity(
                    tenant_id=foreign_tenant.id,
                    auth_user_id="foreign-user@example.com",
                    role="admin",
                    status="active",
                )
            )
        with pytest.raises(WorkflowError) as cross_tenant_error:
            service.get_content(
                document.id,
                actor_id="foreign-user@example.com",
            )
        assert cross_tenant_error.value.status_code == 403
        request = service.create_request(SignatureRequestCreate(document_id=document.id, expires_at=DateTimeService.utc_now() + timedelta(hours=1), created_by="operator"))
        first_signer = service.add_signer(request.id, SignerCreate(name="Database User", email="database@example.com"), "operator")
        second_signer = service.add_signer(request.id, SignerCreate(name="Second User", email="second@example.com"), "operator")
        for signer in (first_signer, second_signer):
            service.update_signer_signature_mode(request.id, signer.id, "operator", SignatureMode.SERPRO_TIMESTAMP)
        service.open_request(request.id, "operator")
        link = service.create_signing_link(request.id, "operator")
        token = link.signing_url.rsplit("/", maxsplit=1)[-1]
        stamp = StampPosition(page=1, x=0.65, y=0.8)
        trusted_timestamp["failures_remaining"] = 1
        with pytest.raises(RuntimeError, match="simulated timestamp outage"):
            service.sign(token, "database@example.com", True, stamp)
        with SessionLocal() as db:
            failed_operation = db.scalar(
                select(SignatureOperationEntity).where(
                    SignatureOperationEntity.signature_request_id == request.id
                )
            )
            assert failed_operation is not None
            assert failed_operation.status == "failed"
            assert failed_operation.attempt_count == 1
            tenant_id = db.scalar(
                select(DocumentEntity.tenant_id).where(DocumentEntity.id == document.id)
            )
            billing_account = db.scalar(
                select(BillingAccountEntity).where(
                    BillingAccountEntity.tenant_id == tenant_id
                )
            )
            assert billing_account is not None
            assert billing_account.signatures_used == 0
        service.sign(token, "database@example.com", True, stamp)
        service.sign(token, "database@example.com", True, stamp)
        assert trusted_timestamp["count"] == 2
        assert service.get_request(request.id, "operator").status == RequestStatus.OPEN
        assert service.signing_signed_document(token, "second@example.com")[2].startswith(b"%PDF")
        service.sign(token, "second@example.com", True, StampPosition(page=1, x=0.35, y=0.7))
        assert trusted_timestamp["count"] == 3
        consolidated = service.signing_signed_document(token, "second@example.com")[2]
        consolidated_text = "\n".join((page.extract_text() or "") for page in PdfReader(BytesIO(consolidated)).pages)
        assert "Database User" in consolidated_text
        assert "Second User" in consolidated_text
        with SessionLocal() as db:
            signatures = list(db.scalars(
                select(SignatureEntity)
                .where(SignatureEntity.signature_request_id == request.id)
                .order_by(SignatureEntity.signed_at, SignatureEntity.id)
            ).all())
            assert signatures[1].document_sha256 == signatures[0].artifact_sha256

        completed_request = service.get_request(request.id, "operator")
        assert completed_request.status == RequestStatus.COMPLETED
        assert completed_request.document_title == "Smoke"
        assert completed_request.original_filename == "smoke.pdf"
        listed_document = next(
            item for item in service.list_documents("operator") if item.id == document.id
        )
        assert listed_document.size_bytes == len(original)
        assert listed_document.signature_request_count == 1
        assert listed_document.completed_signature_count == 2
        assert service.get_content(document.id)[1] == original
        with SessionLocal.begin() as db:
            persisted_request = db.scalar(select(SignatureRequestEntity).where(SignatureRequestEntity.id == request.id))
            persisted_request.expires_at = DateTimeService.utc_now() - timedelta(days=730)
        assert service.signing_context(token, "database@example.com").stamp == stamp.model_copy(
            update={"country_code": "BR", "template": "BR", "show_flag": True, "locale": "pt-BR"}
        )
        assert service.signing_signed_document(token, "database@example.com")[2].startswith(b"%PDF")
        assert service.get_signing_link(request.id, "operator").signing_url == link.signing_url
        historical_link = service.create_signing_link(request.id, "operator")
        historical_token = historical_link.signing_url.rsplit("/", maxsplit=1)[-1]
        assert service.signing_signed_document(historical_token, "database@example.com")[2].startswith(b"%PDF")
        with pytest.raises(WorkflowError) as denied:
            service.signing_context(historical_token, "outside-admin@example.com", administrator=True)
        assert denied.value.status_code == 403
        with pytest.raises(WorkflowError) as denied:
            service.signing_document(historical_token, "outside-admin@example.com", administrator=True)
        assert denied.value.status_code == 403
        with pytest.raises(WorkflowError) as denied:
            service.signing_signed_document(historical_token, "outside-admin@example.com", administrator=True)
        assert denied.value.status_code == 403
        with SessionLocal() as db:
            owner_tenant_id = db.scalar(select(DocumentEntity.tenant_id).where(DocumentEntity.id == document.id))
        contacts = service.list_signer_contacts(owner_tenant_id, "operator")
        assert [(contact.name, contact.email) for contact in contacts] == [("Second User", "second@example.com"), ("Database User", "database@example.com")]
        assert [contact.email for contact in service.list_signer_contacts(owner_tenant_id, "operator", "database")] == ["database@example.com"]
        with pytest.raises(WorkflowError) as denied:
            service.list_signer_contacts(owner_tenant_id, "outside-admin@example.com")
        assert denied.value.status_code == 403
        administrator_view = service.signing_context(historical_token, "operator", administrator=True)
        assert administrator_view.viewer_mode == "administrator"
        assert administrator_view.request.status == RequestStatus.COMPLETED
        assert service.signing_signed_document(historical_token, "operator", administrator=True)[2].startswith(b"%PDF")
        signer_view = service.signing_context(historical_token, "database@example.com", administrator=True)
        assert signer_view.viewer_mode == "signer"
        filename, artifact_hash, artifact = service.signed_document(request.id)
        assert filename.endswith("signed.pdf")
        assert artifact_hash
        assert artifact.startswith(b"%PDF")
        artifact_metadata = PdfReader(BytesIO(artifact)).metadata
        assert artifact_metadata.get("/RubricaEvidenceJSON")
        evidence = service.signature_evidence(request.id, "operator")
        assert len(evidence) == 2
        assert evidence[0].evidence_sha256
        assert evidence[0].subject_hmac_sha256 != "database@example.com"
        assert "signature.completed" in [event.action for event in service.audit_events(request.id, "operator")]
        with pytest.raises(IntegrityError):
            with SessionLocal.begin() as db:
                signature_id = db.scalar(
                    select(SignatureEntity.id).where(
                        SignatureEntity.signature_request_id == request.id
                    ).limit(1)
                )
                db.execute(
                    update(SignatureEntity)
                    .where(SignatureEntity.id == signature_id)
                    .values(document_sha256="f" * 64)
                )
        with SessionLocal() as db:
            tenant_id = db.scalar(
                select(DocumentEntity.tenant_id).where(DocumentEntity.id == document.id)
            )
            billing_account = db.scalar(
                select(BillingAccountEntity).where(
                    BillingAccountEntity.tenant_id == tenant_id
                )
            )
            assert billing_account is not None
            assert billing_account.signatures_used == 0
            assert billing_account.free_signatures_limit == 5
    finally:
        pass


@pytest.mark.usefixtures("auth_identities")
def test_expired_request_reopens_as_immutable_round_with_signed_base(tmp_path: Path) -> None:
    service = DatabaseSignatureWorkflowService(LocalDocumentStorage(tmp_path / "round-objects"))
    organization = f"reopen-{uuid4()}"
    with SessionLocal.begin() as db:
        tenant = TenantEntity(name="Reopening test", slug=organization)
        db.add(tenant)
        db.flush()
        db.add(TenantMemberEntity(tenant_id=tenant.id, auth_user_id="operator", role="admin"))
        db.add(BillingAccountEntity(tenant_id=tenant.id, status="active", current_product_code="rubrica_base"))
    source = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.write(source)
    document = service.create_document(DocumentCreate(organization_id=organization, title="Round test", original_filename="round.pdf", content_type="application/pdf", created_by="operator"), source.getvalue())
    first = service.create_request(SignatureRequestCreate(document_id=document.id, expires_at=DateTimeService.utc_now() + timedelta(hours=1), created_by="operator"))
    service.add_signer(first.id, SignerCreate(name="Signed User", email="signed@example.com"), "operator")
    pending = service.add_signer(first.id, SignerCreate(name="Pending User", email="pending@example.com"), "operator")
    service.open_request(first.id, "operator")
    token = service.create_signing_link(first.id, "operator").signing_url.rsplit("/", 1)[-1]
    service.sign(token, "signed@example.com", True, StampPosition(page=1, x=0.5, y=0.5))
    signed_bytes = service.signed_document(first.id, "operator")[2]
    with SessionLocal.begin() as db:
        persisted = db.get(SignatureRequestEntity, first.id)
        assert persisted is not None
        persisted.expires_at = DateTimeService.utc_now() - timedelta(minutes=1)

    assert service.get_request(first.id, "operator").status == RequestStatus.EXPIRED
    with pytest.raises(WorkflowError) as expired_link:
        service.create_signing_link(first.id, "operator")
    assert expired_link.value.status_code == 409
    payload = ReopenSignatureRequest(
        expires_at=DateTimeService.utc_now() + timedelta(days=2),
        reason="Prazo solicitado pelo emissor",
        pending_signer_ids=[pending.id],
    )
    reopened = service.reopen_request(first.id, "operator", payload)
    duplicate = service.reopen_request(first.id, "operator", payload)

    assert duplicate.id == reopened.id
    assert reopened.parent_request_id == first.id
    assert reopened.round_number == 2
    assert reopened.preserved_signature_count == 1
    assert reopened.status == RequestStatus.DRAFT
    assert [item.email for item in service.list_signers(reopened.id, "operator")] == ["pending@example.com"]
    with SessionLocal() as db:
        unchanged = db.get(SignatureRequestEntity, first.id)
        child = db.get(SignatureRequestEntity, reopened.id)
        assert unchanged is not None and unchanged.status == RequestStatus.OPEN.value
        assert child is not None and child.base_artifact_sha256 == sha256(signed_bytes).hexdigest()

    service.open_request(reopened.id, "operator")
    reopened_token = service.create_signing_link(reopened.id, "operator").signing_url.rsplit("/", 1)[-1]
    metadata, presented = service.signing_document(reopened_token, "pending@example.com")
    assert presented == signed_bytes
    assert metadata.sha256 == sha256(signed_bytes).hexdigest()
    service.sign(reopened_token, "pending@example.com", True, StampPosition(page=1, x=0.3, y=0.7))
    final = service.signed_document(reopened.id, "operator")[2]
    evidence = PdfReader(BytesIO(final)).metadata["/RubricaEvidenceJSON"]
    assert evidence.count('"schema":"rubrica-signature-evidence-v1"') == 2


@pytest.fixture
def storage_workspaces(tmp_path, monkeypatch):
    storage = LocalDocumentStorage(tmp_path / "objects")
    workflow = DatabaseSignatureWorkflowService(storage)
    monkeypatch.setattr(document_router, "workflow_service", workflow)
    owner, foreign, member = (
        f"storage-{role}-{uuid4().hex}@example.test" for role in ("owner", "foreign", "member")
    )

    resolve_auth = auth_context._resolve_context

    def resolve_context(token):
        if not token:
            return resolve_auth(token)
        assert token in (owner, foreign, member)
        return auth_context.AuthContext(
            subject=token,
            roles=frozenset(),
            permission_keys=frozenset({"documents:read", "documents:write"}),
        )

    monkeypatch.setattr(auth_context, "_resolve_context", resolve_context)
    tenant_id, foreign_id = uuid4(), uuid4()
    with SessionLocal.begin() as db:
        for identifier in (tenant_id, foreign_id):
            db.add(TenantEntity(id=identifier, name="Storage QA", slug=f"qa-{identifier}", country_code="BR"))
        db.flush()
        for identifier, subject, role in (
            (tenant_id, owner, "admin"), (foreign_id, foreign, "admin"), (tenant_id, member, "member"),
        ):
            db.add(TenantMemberEntity(
                tenant_id=identifier, auth_user_id=subject, role=role, status="active", document_scope="all",
            ))
        db.add(BillingAccountEntity(
            tenant_id=tenant_id, status="active", current_product_code="rubrica_team",
        ))

    pdf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.write(pdf)
    return SimpleNamespace(
        storage=storage, workflow=workflow, tenant_id=tenant_id, foreign_id=foreign_id, owner=owner, foreign=foreign,
        member=member, pdf=pdf.getvalue(),
        payload=DocumentCreate(
            organization_id=f"qa-{tenant_id}", title="QA", original_filename="qa.pdf",
            content_type="application/pdf", created_by=owner,
        ),
    )


def test_storage_routes_preserve_workspace_and_role_boundaries(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    path = f"/documents/{document.id}"
    owner = {"Authorization": f"Bearer {case.owner}"}
    foreign = {"Authorization": f"Bearer {case.foreign}"}
    member = {"Authorization": f"Bearer {case.member}"}
    with TestClient(core_app) as http:
        assert http.get(path, headers=foreign).status_code == 403
        assert str(document.id) not in {row["id"] for row in http.get("/documents", headers=foreign).json()}
        denied = http.get(f"{path}/download", headers={**foreign, "Range": "bytes=0-15"})
        assert denied.status_code == 403
        assert "content-range" not in denied.headers
        assert denied.headers["content-type"] == "application/json"
        key = next(case.storage.root.rglob("*/versions/*")).relative_to(case.storage.root)
        assert http.get(f"/documents/{key}/download", headers=foreign).status_code == 404
        assert http.get(f"/documents/{key.name}/download", headers=foreign).status_code == 404
        assert http.delete(path, headers=member).status_code == 403
        assert http.post(
            f"{path}/versions", params={"filename": "qa.pdf"},
            headers={**foreign, "Content-Type": "application/pdf"}, content=case.pdf,
        ).status_code == 403
        assert http.post(
            "/documents", params={"organization_id": case.payload.organization_id, "title": "QA", "filename": "qa.pdf"},
            headers={**foreign, "Content-Type": "application/pdf"}, content=case.pdf,
        ).status_code == 403
        assert http.get(f"{path}/download", headers=member).content == case.pdf
        with SessionLocal.begin() as db:
            membership = db.scalar(select(TenantMemberEntity).filter_by(
                tenant_id=case.tenant_id, auth_user_id=case.member,
            ))
            membership.status = "inactive"
        assert http.get(f"{path}/download", headers=member).status_code == 403
        download = http.get(f"{path}/download", headers=owner)
        assert download.status_code == 200
        assert download.content == case.pdf
        assert download.headers["cache-control"] == "private, no-store"
        assert http.get(path, headers=owner).json()["version"] == 1
    assert len(list(case.storage.root.rglob("*/versions/*"))) == 1


@pytest.mark.parametrize("same_workspace", [False, True])
def test_storage_download_checks_reference_scope_before_opening(storage_workspaces, monkeypatch, same_workspace):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    # A misplaced reference uses a well-formed key, with a valid canonical hash.
    other_scope = document_version_storage_scope(
        case.tenant_id if same_workspace else uuid4(), uuid4(), uuid4()
    )
    key, _ = case.storage.put(BytesIO(case.pdf), filename="qa.pdf", scope=other_scope)
    with SessionLocal.begin() as db:
        row = db.scalar(select(DocumentVersionEntity).filter_by(document_id=document.id, version=1))
        db.add(DocumentVersionEntity(
            document_id=row.document_id, version=2, original_filename=row.original_filename,
            content_type=row.content_type, storage_key=key, sha256=row.sha256,
            size_bytes=row.size_bytes, created_by=row.created_by,
        ))

    reads = []
    original_get = case.storage.get

    def record_read(storage_key):
        reads.append(storage_key)
        return original_get(storage_key)

    monkeypatch.setattr(case.storage, "get", record_read)
    with TestClient(core_app) as http:
        response = http.get(
            f"/documents/{document.id}/download",
            params={"version": 2},
            headers={"Authorization": f"Bearer {case.owner}"},
        )
    assert response.status_code == 409
    assert response.json()["detail"] == "Stored document scope does not match its reference"
    assert not reads


@pytest.mark.parametrize("failed_operation", ["upload", "persist", "locked_cleanup"])
def test_storage_upload_failures_preserve_documents_and_quota(
    storage_workspaces, monkeypatch, failed_operation,
):
    case = storage_workspaces
    put, discard = case.storage.put, case.storage.discard_uncommitted
    unrelated_key, _ = put(BytesIO(b"other workspace"), filename="qa.pdf", scope="tenants/other")
    cleanup = []

    def report_cleanup(key):
        cleanup.append(key)
        if failed_operation != "locked_cleanup":
            discard(key)

    monkeypatch.setattr(case.storage, "discard_uncommitted", report_cleanup)

    def fail(*_args, **_kwargs):
        raise OSError("synthetic upload failure")

    if failed_operation == "upload":
        monkeypatch.setattr(case.storage, "put", fail)
    else:
        monkeypatch.setattr(case.workflow, "_audit", fail)
    with pytest.raises(OSError, match="synthetic upload failure"):
        case.workflow.create_document(case.payload, case.pdf)

    with SessionLocal() as db:
        assert db.scalar(select(DocumentEntity.id).filter_by(tenant_id=case.tenant_id)) is None
        assert db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).files_uploaded_in_period == 0
    assert len(cleanup) == int(failed_operation != "upload")
    assert unrelated_key not in cleanup
    with case.storage.get(unrelated_key) as untouched:
        assert untouched.read() == b"other workspace"
    if failed_operation == "persist":
        with pytest.raises(FileNotFoundError):
            case.storage.get(cleanup[0])
    if failed_operation == "locked_cleanup":
        assert list(case.storage.root.rglob("*/versions/*"))


@pytest.mark.parametrize("change", ["delete", "revoke_member"])
def test_storage_open_stream_does_not_grant_a_new_download(storage_workspaces, change):
    case = storage_workspaces
    content = case.pdf * 1024
    document = case.workflow.create_document(case.payload, content)
    _, stream = case.workflow.get_content_stream(document.id, actor_id=case.member)
    first_chunk = next(stream)
    assert 0 < len(first_chunk) < len(content)

    if change == "delete":
        case.workflow.delete_document(document.id, case.owner)
        expected_status = 404
    else:
        with SessionLocal.begin() as db:
            membership = db.scalar(select(TenantMemberEntity).filter_by(
                tenant_id=case.tenant_id, auth_user_id=case.member,
            ))
            membership.status = "inactive"
        expected_status = 403

    with pytest.raises(WorkflowError) as rejected:
        case.workflow.get_content_stream(document.id, actor_id=case.member)
    assert rejected.value.status_code == expected_status
    assert first_chunk + b"".join(stream) == content
    assert len(list(case.storage.root.rglob("*/versions/*"))) == 1


def test_storage_rechecks_workspace_closed_while_uploading(storage_workspaces, monkeypatch):
    case = storage_workspaces
    put = case.storage.put

    def close_during_upload(*args, **kwargs):
        uploaded = put(*args, **kwargs)
        with SessionLocal.begin() as db:
            db.get(TenantEntity, case.tenant_id).workspace_closed_at = DateTimeService.utc_now()
        return uploaded

    monkeypatch.setattr(case.storage, "put", close_during_upload)
    with pytest.raises(WorkflowError) as rejected:
        case.workflow.create_document(case.payload, case.pdf)
    assert rejected.value.status_code == 410
    with SessionLocal() as db:
        assert db.scalar(select(DocumentEntity.id).filter_by(tenant_id=case.tenant_id)) is None
        assert db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).files_uploaded_in_period == 0
    assert not list(case.storage.root.rglob("*/versions/*"))


def test_storage_keeps_object_if_commit_acknowledgement_is_lost(storage_workspaces):
    case = storage_workspaces

    def fail_after_commit(_db):
        raise OSError("synthetic commit acknowledgement lost")

    sqlalchemy_event.listen(SessionLocal.class_, "after_commit", fail_after_commit, once=True)
    try:
        with pytest.raises(OSError, match="synthetic commit acknowledgement lost"):
            case.workflow.create_document(case.payload, case.pdf)
    finally:
        sqlalchemy_event.remove(SessionLocal.class_, "after_commit", fail_after_commit)

    with SessionLocal() as db:
        document = db.scalar(select(DocumentEntity).filter_by(tenant_id=case.tenant_id))
        assert document is not None
        key = document.storage_key
    with case.storage.get(key) as retained:
        assert retained.read() == case.pdf


def test_storage_failed_cleanup_preserves_original_failure(storage_workspaces, monkeypatch, caplog):
    case = storage_workspaces

    def fail_persistence(*_args, **_kwargs):
        raise RuntimeError("synthetic persistence failure")

    def fail_cleanup(*_args, **_kwargs):
        raise OSError("synthetic private provider diagnostic")

    monkeypatch.setattr(case.workflow, "_audit", fail_persistence)
    monkeypatch.setattr(case.storage, "discard_uncommitted", fail_cleanup)
    with pytest.raises(RuntimeError, match="synthetic persistence failure"):
        case.workflow.create_document(case.payload, case.pdf)

    with SessionLocal() as db:
        assert db.scalar(select(DocumentEntity.id).filter_by(tenant_id=case.tenant_id)) is None
        assert db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).files_uploaded_in_period == 0
    assert "document_storage_cleanup_failed" in caplog.text
    assert "synthetic private provider diagnostic" not in caplog.text


@pytest.mark.parametrize("condition", ["missing", "unavailable", "wrong_size"])
def test_storage_download_reports_failure_before_pdf_response(
    storage_workspaces, monkeypatch, caplog, condition,
):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    path = f"/documents/{document.id}/download"
    params = {}
    if condition == "wrong_size":
        with SessionLocal.begin() as db:
            row = db.scalar(select(DocumentVersionEntity).filter_by(document_id=document.id, version=1))
            key, _ = case.storage.put(BytesIO(case.pdf), filename="qa.pdf")
            db.add(DocumentVersionEntity(
                document_id=row.document_id, version=2, original_filename=row.original_filename,
                content_type=row.content_type, storage_key=key, sha256=row.sha256,
                size_bytes=row.size_bytes + 1, created_by=row.created_by,
            ))
        params = {"version": 2}
        expected_status = 409
    else:
        def get_failed(_key):
            reason = "synthetic private diagnostic"
            if condition == "missing":
                raise FileNotFoundError(reason)
            raise OSError(reason)

        monkeypatch.setattr(case.storage, "get", get_failed)
        expected_status = 404 if condition == "missing" else 503

    with TestClient(core_app, raise_server_exceptions=False) as http:
        response = http.get(path, params=params, headers={"Authorization": f"Bearer {case.owner}"})
    assert response.status_code == expected_status
    assert response.headers["content-type"] == "application/json"
    assert "synthetic private diagnostic" not in response.text
    assert "synthetic private diagnostic" not in caplog.text


def test_storage_signing_download_does_not_log_link_token(storage_workspaces, caplog):
    case = storage_workspaces
    link_token = "synthetic-private-signing-link"
    with TestClient(core_app) as http:
        response = http.get(
            f"/signing/links/{link_token}/download",
            headers={"Authorization": f"Bearer {case.owner}"},
        )
    assert response.status_code == 404
    assert link_token not in caplog.text
    assert "/signing/[redacted]" in caplog.text


@pytest.mark.parametrize("child", ["signature", "operation", "round"])
def test_pg_rejects_inconsistent_signature_relationships(storage_workspaces, child):
    case = storage_workspaces
    first = case.workflow.create_document(case.payload, case.pdf)
    second = case.workflow.create_document(
        case.payload.model_copy(update={"organization_id": f"qa-{case.foreign_id}", "created_by": case.foreign}),
        case.pdf,
    )
    first_request = case.workflow.create_request(SignatureRequestCreate(
        document_id=first.id, expires_at=DateTimeService.utc_now() + timedelta(hours=1), created_by=case.owner,
    ))
    other_request = case.workflow.create_request(SignatureRequestCreate(
        document_id=second.id, expires_at=DateTimeService.utc_now() + timedelta(hours=1), created_by=case.foreign,
    ))
    with SessionLocal.begin() as db:
        signer = SignerEntity(
            signature_request_id=other_request.id, auth_user_id=case.foreign,
            name="Synthetic signer", email=case.foreign, signing_token_hash=uuid4().hex,
            token_expires_at=other_request.expires_at, status="pending",
        )
        db.add(signer)
        db.flush()
        signer_id = signer.id

    if child == "round":
        record = SignatureRequestEntity(
            document_id=first.id, document_version=1, document_sha256=first_request.document_sha256,
            status="draft", expires_at=first_request.expires_at,
            created_by=case.owner, parent_request_id=other_request.id,
        )
    else:
        shared = dict(signature_request_id=first_request.id, signer_id=signer_id,
                      auth_user_id=case.foreign, document_sha256=first_request.document_sha256, evidence_json={})
        record = (
            SignatureEntity(**shared, signed_at=DateTimeService.utc_now())
            if child == "signature" else
            SignatureOperationEntity(**shared, status="processing", document_version=1,
                                     expected_signature_count=0, evidence_sha256="0" * 64)
        )

    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        db.add(record)
        db.flush()
    assert rejected.value.orig.sqlstate == "23503"


def test_pg_rejects_negative_pdf_size(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        db.add(DocumentVersionEntity(
            document_id=document.id, version=2, original_filename="qa.pdf", content_type="application/pdf",
            storage_key=uuid4().hex, sha256="0" * 64, size_bytes=-1, created_by=case.owner,
        ))
        db.flush()
    assert rejected.value.orig.sqlstate == "23514"


def test_pg_errors_do_not_log_database_values(storage_workspaces, monkeypatch, caplog):
    case = storage_workspaces

    def fail_insert(_payload, _content):
        with SessionLocal.begin() as db:
            db.add(TenantEntity(
                name="synthetic-private-database-value", slug=case.payload.organization_id,
            ))
            db.flush()

    monkeypatch.setattr(case.workflow, "create_document", fail_insert)
    with TestClient(core_app) as http:
        response = http.post(
            "/documents",
            params={"organization_id": case.payload.organization_id, "title": "QA", "filename": "qa.pdf"},
            headers={"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"},
            content=case.pdf,
        )

    assert response.status_code == 500
    assert response.json()["detail"] == "Database operation failed"
    assert "database_operation_failed" in caplog.text
    assert "23505" in caplog.text
    assert "synthetic-private-database-value" not in caplog.text
    assert case.payload.organization_id not in caplog.text


@pytest.mark.parametrize("amount", [2990.5, True])
def test_pg_billing_rejects_non_integer_minor_units(paid_stripe_invoice, amount):
    tenant_id, invoice = paid_stripe_invoice
    payload = _stripe_event_payload("invoice.payment_succeeded", invoice | {"amount_paid": amount})
    with pytest.raises(WorkflowError, match="Invalid Stripe invoice amount") as rejected:
        billing_service.receive_webhook(payload, "qa")
    assert rejected.value.status_code == 422
    with SessionLocal() as db:
        assert db.scalar(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)) is None


def test_pg_payments_lookup_is_scoped_and_minor_units_are_exact(storage_workspaces):
    case = storage_workspaces
    amounts = (("BRL", 2147483647), ("JPY", 3900))
    with SessionLocal.begin() as db:
        for tenant_id, (currency, amount) in zip((case.tenant_id, case.foreign_id), amounts, strict=True):
            db.add(BillingPaymentEntity(
                tenant_id=tenant_id, provider="stripe", provider_payment_id=uuid4().hex,
                provider_event_id=uuid4().hex, status="paid", currency=currency,
                amount_due_minor=amount, amount_paid_minor=amount,
            ))

    with TestClient(core_app) as http:
        for tenant, foreign_tenant, subject, (currency, amount) in (
            (case.tenant_id, case.foreign_id, case.owner, amounts[0]),
            (case.foreign_id, case.tenant_id, case.foreign, amounts[1]),
        ):
            headers = {"Authorization": f"Bearer {subject}"}
            denied = http.get(f"/billing/tenants/{foreign_tenant}/payments", headers=headers)
            allowed = http.get(f"/billing/tenants/{tenant}/payments", headers=headers)
            assert denied.status_code == 403
            assert allowed.status_code == 200
            assert [(row["currency"], row["amount_paid_minor"]) for row in allowed.json()] == [(currency, amount)]


def test_pg_mixed_workspace_batch_rolls_back_entire_team_update(storage_workspaces):
    case = storage_workspaces
    with SessionLocal() as db:
        owner_id = db.scalar(select(TenantMemberEntity.id).filter_by(auth_user_id=case.owner))
        foreign_id = db.scalar(select(TenantMemberEntity.id).filter_by(auth_user_id=case.foreign))
    with pytest.raises(WorkflowError) as rejected:
        tenant_service.update_team(
            case.tenant_id, TenantTeamUpdate(active_member_ids=[owner_id, foreign_id]), case.owner,
        )
    assert rejected.value.status_code == 422
    with SessionLocal() as db:
        members = db.scalars(select(TenantMemberEntity).where(
            TenantMemberEntity.tenant_id.in_((case.tenant_id, case.foreign_id)),
        )).all()
        assert {row.auth_user_id: row.status for row in members} == {
            case.owner: "active", case.foreign: "active", case.member: "active",
        }


def test_pg_query_keeps_stored_punctuation_and_json_literal(storage_workspaces):
    case = storage_workspaces
    label = "QA 'quoted' ; punctuation"
    document = case.workflow.create_document(case.payload.model_copy(update={"title": label}), case.pdf)
    with SessionLocal.begin() as db:
        tenant = db.get(TenantEntity, case.tenant_id)
        tenant.name = label
        item = db.scalar(select(DocumentEntity).where(DocumentEntity.title == label))
        assert item.id == document.id
        serialized = db.scalar(text("SELECT CAST(:data AS json)"), {"data": json.dumps({"label": label})})
        assert serialized == {"label": label}
    assert case.workflow.get_document(document.id, case.owner).title == label
    assert not case.workflow.list_documents(case.foreign)


def test_pg_last_document_unit_is_consumed_once(storage_workspaces):
    case = storage_workspaces
    with SessionLocal.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id))
        account.files_uploaded_in_period = billing_service._active_plan_file_limit(account) - 1
    start = Barrier(2, timeout=5)

    def upload():
        start.wait()
        try:
            case.workflow.create_document(case.payload, case.pdf)
        except WorkflowError as exc:
            return exc.status_code
        return 201

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.submit(upload), workers.submit(upload)
        assert sorted([first.result(timeout=10), second.result(timeout=10)]) == [201, 402]
    with SessionLocal() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id))
        assert account.files_uploaded_in_period == billing_service._active_plan_file_limit(account)
        assert len(db.scalars(select(DocumentEntity.id).filter_by(tenant_id=case.tenant_id)).all()) == 1
    assert len(list(case.storage.root.rglob("*/versions/*"))) == 1


def test_pg_session_reuse_preserves_workspace_boundaries_and_pool_recovers(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    alternative = create_engine(engine.url, pool_size=1, max_overflow=0, pool_timeout=0.1, pool_pre_ping=True)
    monkeypatch.setattr(
        "core_api.modules.signature_request.database_workflow_service.SessionLocal",
        sessionmaker(bind=alternative),
    )
    try:
        with alternative.connect() as used:
            pid = used.scalar(text("SELECT pg_backend_pid()"))
            assert alternative.pool.checkedout() == 1
            with pytest.raises(PoolTimeout):
                case.workflow.get_document(document.id, case.owner)
        assert case.workflow.get_document(document.id, case.owner).id == document.id
        with pytest.raises(WorkflowError) as denied:
            case.workflow.get_document(document.id, case.foreign)
        assert denied.value.status_code == 403
        with alternative.connect() as next_user:
            assert next_user.scalar(text("SELECT pg_backend_pid()")) == pid
        assert alternative.pool.checkedout() == 0
    finally:
        alternative.dispose()


@pytest.mark.parametrize(("violation", "sqlstate"), [
    ("missing_workspace", "23503"),
    ("null_subject", "23502"),
    ("duplicate_member", "23505"),
])
def test_pg_rejects_invalid_memberships(storage_workspaces, violation, sqlstate):
    case = storage_workspaces
    tenant_id = uuid4() if violation == "missing_workspace" else case.tenant_id
    subject = None if violation == "null_subject" else (
        case.member if violation == "duplicate_member" else "pg-constraint@example.test"
    )
    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        db.add(TenantMemberEntity(tenant_id=tenant_id, auth_user_id=subject, role="member"))
        db.flush()
    assert rejected.value.orig.sqlstate == sqlstate
    with SessionLocal() as db:
        assert len(db.scalars(select(TenantMemberEntity.id).where(
            TenantMemberEntity.tenant_id.in_((case.tenant_id, case.foreign_id)),
        )).all()) == 3


def test_pg_delete_is_scoped_and_relational_cleanup_keeps_other_workspace(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    with TestClient(core_app) as http:
        denied = http.delete(f"/documents/{document.id}", headers={"Authorization": f"Bearer {case.foreign}"})
        assert denied.status_code == 403
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf

    with SessionLocal.begin() as db:
        db.execute(delete(TenantEntity).where(TenantEntity.id == case.foreign_id))
    with SessionLocal() as db:
        assert db.scalar(select(TenantMemberEntity.id).filter_by(tenant_id=case.foreign_id)) is None
        assert db.scalar(select(TenantMemberEntity.id).filter_by(auth_user_id=case.owner))
        assert db.get(DocumentEntity, document.id).deleted_at is None

    case.workflow.delete_document(document.id, case.owner)
    recreated = case.workflow.create_document(case.payload, case.pdf)
    assert recreated.id != document.id
    with SessionLocal() as db:
        old = db.get(DocumentEntity, document.id)
        assert old.deleted_at is not None
        assert len(db.scalars(select(DocumentVersionEntity.id).filter_by(document_id=old.id)).all()) == 1


@pytest.mark.parametrize("change", ["revoke_member", "delete_document"])
def test_pg_in_flight_upload_revalidates_permission_and_record(storage_workspaces, monkeypatch, change):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    put = case.storage.put

    def concurrent_change(*args, **kwargs):
        receipt = put(*args, **kwargs)
        if change == "delete_document":
            case.workflow.delete_document(document.id, case.owner)
        else:
            with SessionLocal.begin() as db:
                member = db.scalar(select(TenantMemberEntity).filter_by(auth_user_id=case.member))
                member.status = "offboarded"
        return receipt

    monkeypatch.setattr(case.storage, "put", concurrent_change)
    with pytest.raises(WorkflowError) as denied:
        case.workflow.add_version(
            document.id, filename="qa.pdf", content_type="application/pdf",
            actor_id=case.member, content=case.pdf,
        )
    assert denied.value.status_code == (404 if change == "delete_document" else 403)
    with SessionLocal() as db:
        existing = db.get(DocumentEntity, document.id)
        assert existing.version == 1
        assert (existing.deleted_at is not None) == (change == "delete_document")
        assert len(db.scalars(select(DocumentVersionEntity.id).filter_by(document_id=existing.id)).all()) == 1
    assert len(list(case.storage.root.rglob("*/versions/*"))) == 1


def test_pg_rejects_expired_request_and_unrepresentable_database_timestamp(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    with pytest.raises(WorkflowError, match="Expiration must be in the future"):
        case.workflow.create_request(SignatureRequestCreate(
            document_id=document.id, expires_at=DateTimeService.utc_now() - timedelta(days=1), created_by=case.owner,
        ))
    with pytest.raises(DBAPIError) as rejected, SessionLocal.begin() as db:
        db.execute(text("SELECT CAST(:value AS timestamptz)"), {"value": "10000000-01-01"})
    assert rejected.value.orig.sqlstate == "22008"
    with SessionLocal() as db:
        assert db.scalar(select(SignatureRequestEntity.id).filter_by(document_id=document.id)) is None


def test_upload_validation_keeps_core_responsive_and_hides_pending_document(storage_workspaces, monkeypatch):
    case = storage_workspaces
    started, release = Event(), Event()
    original_validate = document_router.validate_pdf_upload

    def hold_validation(*args, **kwargs):
        started.set()
        if not release.wait(timeout=1):
            raise RuntimeError("upload validation held the event loop")
        return original_validate(*args, **kwargs)

    monkeypatch.setattr(document_router, "validate_pdf_upload", hold_validation)
    headers = {"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"}

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core_app), base_url="http://test") as http:
            pending = asyncio.create_task(http.post(
                "/documents", params={"organization_id": case.payload.organization_id, "title": "QA", "filename": "qa.pdf"},
                headers=headers, content=case.pdf,
            ))
            try:
                assert await asyncio.to_thread(started.wait, 2)
                visible = await http.get("/documents", headers=headers)
                assert visible.status_code == 200
                assert visible.json() == []
                assert not pending.done()
            finally:
                release.set()
            created = await pending
            assert created.status_code == 201
            document_id = created.json()["id"]
            assert (await http.get(f"/documents/{document_id}/download", headers=headers)).content == case.pdf

    asyncio.run(exercise())


@pytest.mark.parametrize(("media", "body", "expected"), [
    ("application/pdf", b"", 400),
    ("image/png", b"<html>synthetic</html>", 415),
    ("application/pdf", b"%PDF-1.4\n", 415),
])
def test_upload_bad_body_preserves_storage_and_quota(storage_workspaces, media, body, expected):
    case = storage_workspaces
    with TestClient(core_app) as http:
        response = http.post(
            "/documents", params={"organization_id": case.payload.organization_id, "title": "QA", "filename": "qa.pdf"},
            headers={"Authorization": f"Bearer {case.owner}", "Content-Type": media}, content=body,
        )
    assert response.status_code == expected
    with SessionLocal() as db:
        assert db.scalar(select(DocumentEntity.id).filter_by(tenant_id=case.tenant_id)) is None
        assert db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).files_uploaded_in_period == 0
    assert not list(case.storage.root.rglob("*/versions/*"))


def test_upload_uses_real_size_owner_and_filename_at_the_configured_limit(storage_workspaces, monkeypatch):
    case = storage_workspaces
    size = len(case.pdf)
    monkeypatch.setattr(core_settings, "DOCUMENT_MAX_SIZE_BYTES", size)
    filename = "Ação <inert> 📄.pdf"
    params = {
        "organization_id": case.payload.organization_id, "title": "QA", "filename": filename,
        "created_by": case.foreign, "size_bytes": "1", "cost": "0",
    }
    with TestClient(core_app) as http:
        headers = {"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"}
        assert http.post("/documents", params=params, headers=headers, content=case.pdf + b" ").status_code == 413
        assert http.post("/documents", params=params | {"filename": "a" * 117 + ".pdf"}, headers=headers, content=case.pdf).status_code == 422
        created = http.post("/documents", params=params, headers=headers, content=case.pdf)
        assert created.status_code == 201
        document_id = created.json()["id"]
        downloaded = http.get(f"/documents/{document_id}/download", headers=headers)
        assert downloaded.content == case.pdf
        assert "%F0%9F%93%84" in downloaded.headers["content-disposition"]
        assert http.post(
            f"/documents/{document_id}/versions",
            params={"filename": "a" * 117 + ".pdf"}, headers=headers, content=case.pdf,
        ).status_code == 422
    with SessionLocal() as db:
        document = db.get(DocumentEntity, document_id)
        version = db.scalar(select(DocumentVersionEntity).filter_by(document_id=document.id))
        assert document.created_by == case.owner
        assert document.original_filename == filename
        assert version.size_bytes == size
        assert db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).files_uploaded_in_period == 1
        assert "<inert>" not in version.storage_key


@pytest.mark.parametrize("transition", ["renewed", "grace", "grace_expired", "grace_expired_single_member"])
def test_upload_charges_entitlement_current_at_persistence(storage_workspaces, monkeypatch, transition):
    case = storage_workspaces
    now = DateTimeService.utc_now()
    earlier = now - timedelta(days=31)
    with SessionLocal.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id))
        initial_limit = billing_service._active_plan_file_limit(account)
        account.files_uploaded_in_period = initial_limit
        account.usage_period_starts_at = earlier
        if transition == "grace_expired_single_member":
            member = db.scalar(select(TenantMemberEntity).filter_by(auth_user_id=case.member))
            member.status = "offboarded"
    put = case.storage.put

    def transition_during_upload(*args, **kwargs):
        result = put(*args, **kwargs)
        with SessionLocal.begin() as db:
            account = db.scalar(
                select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id).with_for_update()
            )
            if transition == "renewed":
                billing_service._sync_usage_period(account, now, now + timedelta(days=31), reset_usage=True)
            else:
                account.status = "past_due"
                account.grace_period_ends_at = now + timedelta(days=1 if transition == "grace" else -1)
        return result

    monkeypatch.setattr(case.storage, "put", transition_during_upload)

    if transition in {"grace", "grace_expired"}:
        with pytest.raises(WorkflowError) as error:
            case.workflow.create_document(case.payload, case.pdf)
        assert error.value.status_code == (402 if transition == "grace" else 409)
    else:
        case.workflow.create_document(case.payload, case.pdf)
    with SessionLocal() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id))
        assert account.files_uploaded_in_period == (1 if transition == "renewed" else initial_limit)
        assert account.usage_period_starts_at == (now if transition == "renewed" else earlier)
        assert len(db.scalars(select(DocumentEntity.id).filter_by(tenant_id=case.tenant_id)).all()) == int(transition in {"renewed", "grace_expired_single_member"})


@pytest.mark.parametrize("delivery", ["concurrent", "lost_response"])
def test_upload_repeated_request_is_a_distinct_chargeable_document(storage_workspaces, delivery):
    case = storage_workspaces
    request = {
        "params": {"organization_id": case.payload.organization_id, "title": "QA", "filename": "qa.pdf"},
        "headers": {"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"},
        "content": case.pdf,
    }

    async def lose_response(scope, receive, send):
        async def discard(message):
            if message["type"] == "http.response.start" and message["status"] == 201:
                raise httpx.ReadError("synthetic client lost committed response")
            await send(message)

        await core_app(scope, receive, discard)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core_app), base_url="http://test") as http:
            if delivery == "concurrent":
                first, second = await asyncio.gather(
                    http.post("/documents", **request), http.post("/documents", **request),
                )
                assert first.status_code == second.status_code == 201
                assert first.json()["id"] != second.json()["id"]
            else:
                lost = httpx.ASGITransport(app=lose_response)
                async with httpx.AsyncClient(transport=lost, base_url="http://test") as other:
                    with pytest.raises(httpx.ReadError, match="synthetic client lost committed response"):
                        await other.post("/documents", **request)
                with SessionLocal() as db:
                    assert db.scalar(select(DocumentEntity.id).filter_by(tenant_id=case.tenant_id))
                assert (await http.post("/documents", **request)).status_code == 201

    asyncio.run(exercise())
    with SessionLocal() as db:
        versions = db.scalars(
            select(DocumentVersionEntity).join(DocumentEntity).where(DocumentEntity.tenant_id == case.tenant_id)
        ).all()
        assert len(versions) == 2
        assert len({version.sha256 for version in versions}) == 1
        assert len({version.storage_key for version in versions}) == 2
        assert db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).files_uploaded_in_period == 2


def test_upload_concurrent_workspaces_keep_distinct_bytes_and_names(storage_workspaces):
    case = storage_workspaces
    ready = Barrier(2, timeout=5)

    def upload(tenant_id, subject, filename, content):
        payload = case.payload.model_copy(update={
            "organization_id": f"qa-{tenant_id}", "original_filename": filename, "created_by": subject,
        })
        ready.wait()
        return case.workflow.create_document(payload, content)

    first_bytes, second_bytes = case.pdf, case.pdf + b" "
    with ThreadPoolExecutor(max_workers=2) as workers:
        one = workers.submit(upload, case.tenant_id, case.owner, "Café.pdf", first_bytes)
        two = workers.submit(upload, case.foreign_id, case.foreign, "Cafe\u0301.pdf", second_bytes)
        first, second = one.result(timeout=10), two.result(timeout=10)
    assert first.id != second.id
    assert first.original_filename == "Café.pdf"
    assert second.original_filename == "Cafe\u0301.pdf"
    for owner, foreign, document, expected in (
        (case.owner, case.foreign, first, first_bytes), (case.foreign, case.owner, second, second_bytes),
    ):
        assert case.workflow.get_content(document.id, actor_id=owner)[1] == expected
        with pytest.raises(WorkflowError) as denied:
            case.workflow.get_content(document.id, actor_id=foreign)
        assert denied.value.status_code == 403
    same_workspace = case.workflow.create_document(
        case.payload.model_copy(update={"original_filename": "Cafe\u0301.pdf"}),
        case.pdf,
    )
    assert same_workspace.id not in {first.id, second.id}
    assert same_workspace.original_filename == second.original_filename
    paths = list(case.storage.root.rglob("*/versions/*"))
    assert len(paths) == 3
    assert all(path.stat().st_mode & 0o777 == 0o400 for path in paths)


def test_upload_storage_exhaustion_is_generic_and_does_not_charge(storage_workspaces, monkeypatch, caplog):
    import errno

    case = storage_workspaces
    put = case.storage.put

    class FailingSource(BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise OSError(errno.ENOSPC, "synthetic private storage location")
            return super().read(4)

    def exhaust_storage(stream, **kwargs):
        return put(FailingSource(stream.read()), **kwargs)

    monkeypatch.setattr(case.storage, "put", exhaust_storage)
    with TestClient(core_app) as http:
        response = http.post(
            "/documents", params={"organization_id": case.payload.organization_id, "title": "QA", "filename": "qa.pdf"},
            headers={"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"},
            content=case.pdf,
        )
    assert response.status_code == 503
    assert response.json()["detail"] == "Document storage is temporarily unavailable"
    assert "synthetic private storage location" not in caplog.text + response.text
    with SessionLocal() as db:
        assert db.scalar(select(DocumentEntity.id).filter_by(tenant_id=case.tenant_id)) is None
        assert db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).files_uploaded_in_period == 0
    assert not list(case.storage.root.rglob("*/versions/*"))


def test_qa_st_01_billing_email_is_only_sent_after_the_payment_commits(paid_stripe_invoice, monkeypatch):
    tenant_id, invoice = paid_stripe_invoice
    payload = _stripe_event_payload("invoice.payment_succeeded", invoice)
    event_id = json.loads(payload)["id"]
    observations = []

    def observe(_db, seen_event_id, *_args):
        with SessionLocal() as reader:
            paid = reader.scalar(select(BillingPaymentEntity.id).filter_by(tenant_id=tenant_id))
            observations.append((seen_event_id, paid is not None))

    def abort_before_commit(db):
        if any(isinstance(item, BillingEventEntity) and item.provider_event_id == event_id
               and item.status == "processed" for item in db.dirty):
            raise RuntimeError("synthetic payment commit failure")

    monkeypatch.setattr(billing_service, "_notify_billing_event", observe)
    sqlalchemy_event.listen(SessionLocal.class_, "before_commit", abort_before_commit)
    try:
        with pytest.raises(RuntimeError, match="synthetic payment commit failure"):
            billing_service.receive_webhook(payload, "qa")
    finally:
        sqlalchemy_event.remove(SessionLocal.class_, "before_commit", abort_before_commit)

    assert observations == []
    with SessionLocal() as db:
        assert db.scalar(select(BillingPaymentEntity.id).filter_by(tenant_id=tenant_id)) is None
        assert db.scalar(select(BillingEventEntity.status).filter_by(provider_event_id=event_id)) == "failed"
    assert not billing_service.receive_webhook(payload, "qa").duplicate
    assert billing_service.receive_webhook(payload, "qa").duplicate
    assert observations == [(event_id, True)]


def test_qa_st_02_billing_mail_excludes_inactive_and_unrelated_admins(paid_stripe_invoice, monkeypatch):
    tenant_id, invoice = paid_stripe_invoice
    with SessionLocal.begin() as db:
        foreign = TenantEntity(name="Unrelated", slug=f"unrelated-{uuid4()}")
        db.add(foreign)
        db.flush()
        for label, workspace, status, deleted in (
            ("current", tenant_id, "active", None),
            ("suspended", tenant_id, "suspended", None),
            ("removed", tenant_id, "offboarded", None),
            ("deleted", tenant_id, "active", DateTimeService.utc_now()),
            ("foreign", foreign.id, "active", None),
        ):
            db.add(TenantMemberEntity(
                tenant_id=workspace, auth_user_id=f"{label}-{tenant_id}@example.test",
                role="admin", status=status, deleted_at=deleted,
            ))

    recipients = []
    monkeypatch.setattr(
        "core_api.modules.billing.billing_service.request_billing_email",
        lambda **message: recipients.append(message["recipient"]),
    )
    assert not billing_service.receive_webhook(_stripe_event_payload("invoice.payment_succeeded", invoice), "qa").duplicate
    assert recipients == [f"current-{tenant_id}@example.test"]


@pytest.fixture
def qa_stripe_signed_route(subscription_webhook, monkeypatch):
    tenant_id, event_id, original = subscription_webhook
    payload = json.dumps(json.loads(original) | {"object": "event"}).encode()
    secret = "synthetic-webhook-signing-value"
    monkeypatch.setattr(core_settings, "STRIPE_SECRET_KEY", "sk_test_synthetic")
    monkeypatch.setattr(core_settings, "STRIPE_RUNTIME_WEBHOOK_SECRET_FILE", None)
    monkeypatch.setattr(core_settings, "STRIPE_WEBHOOK_SECRET", secret)
    monkeypatch.setattr(billing_service, "_get_provider", StripeBillingProvider)
    return tenant_id, event_id, payload, secret


def _qa_post_signed_webhook(http, payload, secret, *, age=0):
    timestamp = str(int(DateTimeService.utc_now().timestamp()) - age)
    mac = hmac_new(secret.encode(), timestamp.encode() + b"." + payload, sha256).hexdigest()
    return http.post(
        "/billing/webhooks/stripe", content=payload,
        headers={"Stripe-Signature": f"t={timestamp},v1={mac}", "Content-Type": "application/json"},
    )


def test_qa_st_03_old_webhook_signature_does_not_create_an_event(qa_stripe_signed_route):
    tenant_id, event_id, payload, secret = qa_stripe_signed_route
    with TestClient(core_app) as http:
        assert _qa_post_signed_webhook(http, payload, secret, age=3600).status_code == 400
        with SessionLocal() as db:
            assert db.scalar(select(BillingEventEntity.id).filter_by(provider_event_id=event_id)) is None
            account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
            assert account.provider_subscription_id is None
        assert _qa_post_signed_webhook(http, payload, secret).status_code == 200


def test_qa_st_04_webhook_uses_rotated_file_without_recreating_provider(qa_stripe_signed_route, monkeypatch, tmp_path):
    _, event_id, payload, old_secret = qa_stripe_signed_route
    keyfile = tmp_path / "test-signing-key"
    keyfile.write_text(old_secret, encoding="utf-8")
    monkeypatch.setattr(core_settings, "STRIPE_RUNTIME_WEBHOOK_SECRET_FILE", str(keyfile))
    provider = StripeBillingProvider()
    monkeypatch.setattr(billing_service, "_get_provider", lambda: provider)

    with TestClient(core_app) as http:
        assert _qa_post_signed_webhook(http, payload, old_secret).status_code == 200
        keyfile.write_text("synthetic-rotated-signing-value", encoding="utf-8")
        assert _qa_post_signed_webhook(http, payload, old_secret).status_code == 400
        current = _qa_post_signed_webhook(http, payload, "synthetic-rotated-signing-value")
        assert current.status_code == 200 and current.json()["duplicate"] is True
    with SessionLocal() as db:
        assert len(db.scalars(select(BillingEventEntity.id).filter_by(provider_event_id=event_id)).all()) == 1


def test_qa_st_05_webhook_audit_preserves_hash_without_sensitive_fields(paid_stripe_invoice):
    tenant_id, invoice = paid_stripe_invoice
    marker = "synthetic-private-value"
    resource = invoice | {"customer_email": marker, "payment_method_details": {"sample": marker},
                          "metadata": invoice["metadata"] | {"extra_private_value": marker}}
    payload = _stripe_event_payload("invoice.payment_succeeded", resource)
    assert not billing_service.receive_webhook(payload, "qa").duplicate
    with SessionLocal() as db:
        event_id = json.loads(payload)["id"]
        row = db.scalars(select(BillingEventEntity).filter_by(provider_event_id=event_id)).one()
        assert row.tenant_id == tenant_id and row.resource_id == invoice["id"]
        assert row.payload_hash == sha256(payload).hexdigest()
        assert marker not in json.dumps(row.payload_sanitized)
        assert "metadata" not in row.payload_sanitized
        assert "customer_email" not in row.payload_sanitized


def test_qa_st_06_modern_expanded_invoice_uses_linked_customer_and_subscription(paid_stripe_invoice):
    tenant_id, original = paid_stripe_invoice
    changed = {key: value for key, value in original.items() if key not in {"metadata", "subscription", "customer"}}
    changed["customer"] = {"id": original["customer"], "object": "customer"}
    changed["parent"] = {
        "type": "subscription_details",
        "subscription_details": {"subscription": {"id": original["subscription"], "object": "subscription"}},
    }
    assert not billing_service.receive_webhook(_stripe_event_payload("invoice.payment_succeeded", changed), "qa").duplicate
    with SessionLocal() as db:
        row = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        assert row.provider_subscription_id == original["subscription"]
        assert row.provider_payment_id == original["id"] and row.amount_paid_minor == original["amount_paid"]


def test_qa_st_07_second_collection_failure_does_not_extend_grace(paid_stripe_invoice, monkeypatch):
    tenant_id, original = paid_stripe_invoice
    original = original | {"status": "open", "amount_paid": 0}
    now = DateTimeService.utc_now()
    monkeypatch.setattr(DateTimeService, "utc_now", staticmethod(lambda: now))
    first = _stripe_event_payload("invoice.payment_failed", original)
    assert not billing_service.receive_webhook(first, "qa").duplicate
    with SessionLocal() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        assert account.status == "past_due"
        deadline = account.grace_period_ends_at
        assert deadline > now

    now += timedelta(minutes=10)
    second = _stripe_event_payload("invoice.payment_failed", original | {"id": f"in_again_{tenant_id.hex}"})
    assert not billing_service.receive_webhook(second, "qa").duplicate
    with SessionLocal() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        assert account.status == "past_due" and account.grace_period_ends_at == deadline
        assert len(db.scalars(select(BillingPaymentEntity.id).filter_by(tenant_id=tenant_id)).all()) == 2


def test_qa_st_08_pause_and_resume_in_same_period_preserve_usage(paid_stripe_invoice):
    tenant_id, invoice = paid_stripe_invoice
    with SessionLocal() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        assert account.files_uploaded_in_period == 7
        start, end = account.usage_period_starts_at, account.current_period_ends_at
    resource = {
        "id": invoice["subscription"], "customer": invoice["customer"], "metadata": invoice["metadata"],
        "current_period_start": int(start.timestamp()), "current_period_end": int(end.timestamp()),
    }
    for transition, status in (("paused", "paused"), ("resumed", "active")):
        payload = _stripe_event_payload(f"customer.subscription.{transition}", resource | {"status": status})
        assert not billing_service.receive_webhook(payload, "qa").duplicate
        with SessionLocal() as db:
            account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
            assert account.status == status
            assert account.files_uploaded_in_period == 7 and account.usage_period_starts_at == start
            assert BillingService._paid_access_enabled(account) == (status == "active")


def test_qa_st_09_billing_idempotency_key_is_stable_and_scoped_by_recipient(paid_stripe_invoice, monkeypatch):
    tenant_id, invoice = paid_stripe_invoice
    recipients = [f"{role}-{tenant_id}@example.test" for role in ("first", "second")]
    with SessionLocal.begin() as db:
        db.add_all(TenantMemberEntity(tenant_id=tenant_id, auth_user_id=email, role="admin", status="active")
                   for email in recipients)
    delivered = []
    monkeypatch.setattr("core_api.modules.billing.billing_service.request_billing_email",
                        lambda **message: delivered.append((message["recipient"], message["idempotency_key"])))
    payload = _stripe_event_payload("invoice.payment_succeeded", invoice)
    event_id = json.loads(payload)["id"]

    assert not billing_service.receive_webhook(payload, "qa").duplicate
    assert billing_service.receive_webhook(payload, "qa").duplicate
    assert sorted(delivered) == sorted(
        (email, f"stripe:{event_id}:{sha256(email.encode()).hexdigest()[:16]}") for email in recipients
    )


def test_qa_st_14_valid_zero_amount_invoice_records_exact_currency_and_values(paid_stripe_invoice):
    tenant_id, invoice = paid_stripe_invoice
    payload = _stripe_event_payload("invoice.payment_succeeded", invoice | {
        "amount_due": 0, "amount_paid": 0, "currency": "jpy",
    })
    assert not billing_service.receive_webhook(payload, "qa").duplicate
    with SessionLocal() as db:
        payment = db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).one()
        assert (payment.currency, payment.amount_due_minor, payment.amount_paid_minor) == ("JPY", 0, 0)
        assert payment.provider_payment_id == invoice["id"]


def test_qa_st_15_signed_malformed_json_is_rejected_before_the_ledger(qa_stripe_signed_route):
    tenant_id, event_id, payload, secret = qa_stripe_signed_route
    assert payload.endswith(b"}")
    with TestClient(core_app) as http:
        assert _qa_post_signed_webhook(http, payload[:-1], secret).status_code == 400
        with SessionLocal() as db:
            assert db.scalar(select(BillingEventEntity.id).filter_by(provider_event_id=event_id)) is None
            account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
            assert account.provider_subscription_id is None
        assert _qa_post_signed_webhook(http, payload, secret).status_code == 200


def _qa_create_signature_request(case, document, *, actor=None):
    return case.workflow.create_request(SignatureRequestCreate(
        document_id=document.id, expires_at=DateTimeService.utc_now() + timedelta(hours=1),
        created_by=actor or case.owner,
    ))


def _qa_membership(db, tenant_id, actor):
    return db.scalars(select(TenantMemberEntity).filter_by(tenant_id=tenant_id, auth_user_id=actor)).one()


def _qa_set_member_document_scope(case, scope):
    with SessionLocal.begin() as db:
        _qa_membership(db, case.tenant_id, case.member).document_scope = scope


def test_qa_pg_01_concurrent_first_signatures_create_one_billing_account(storage_workspaces):
    tenant_id = storage_workspaces.foreign_id
    ready = Barrier(2)

    class AlignedSession(Session):
        def scalar(self, statement, *args, **kwargs):
            result = super().scalar(statement, *args, **kwargs)
            if result is None and statement.column_descriptions[0]["expr"] is BillingAccountEntity:
                ready.wait(timeout=5)
            return result

    concurrent_session = sessionmaker(bind=engine, class_=AlignedSession)

    def consume(_):
        with concurrent_session.begin() as db:
            billing_service.consume_signature(db, tenant_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(consume, range(2)))

    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert account.signatures_used == 2


def test_qa_pg_02_membership_uuid_is_unique_per_workspace(storage_workspaces):
    case = storage_workspaces
    identity_id = uuid4()
    with SessionLocal.begin() as db:
        _qa_membership(db, case.tenant_id, case.member).auth_user_uuid = identity_id
        _qa_membership(db, case.foreign_id, case.foreign).auth_user_uuid = identity_id

    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        db.add(TenantMemberEntity(
            tenant_id=case.tenant_id, auth_user_id="new-address@example.test", auth_user_uuid=identity_id,
        ))
        db.flush()
    assert rejected.value.orig.sqlstate == "23505"
    assert rejected.value.orig.diag.constraint_name == "uq_tenant_member_user_uuid"

    with SessionLocal() as db:
        memberships = db.scalars(select(TenantMemberEntity).filter_by(auth_user_uuid=identity_id)).all()
        assert {row.tenant_id for row in memberships} == {case.tenant_id, case.foreign_id}


def test_qa_pg_03_rejoin_keeps_membership_history_for_same_identity(storage_workspaces):
    case = storage_workspaces
    identity_id = uuid4()
    with SessionLocal.begin() as db:
        previous = _qa_membership(db, case.tenant_id, case.member)
        previous.auth_user_uuid = identity_id
        previous.deleted_at = DateTimeService.utc_now()
        db.flush()
        db.add(TenantMemberEntity(
            tenant_id=case.tenant_id, auth_user_id="returning-address@example.test", auth_user_uuid=identity_id,
        ))

    with SessionLocal() as db:
        memberships = db.scalars(select(TenantMemberEntity).filter_by(
            tenant_id=case.tenant_id, auth_user_uuid=identity_id,
        )).all()
        assert len(memberships) == 2
        assert {row.auth_user_id: row.deleted_at is None for row in memberships} == {
            case.member: False, "returning-address@example.test": True,
        }


def test_qa_pg_04_document_audit_event_cannot_be_rewritten(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        db.execute(update(AuditEventEntity).where(AuditEventEntity.entity_id == document.id).values(action="other"))
    assert rejected.value.orig.sqlstate == "23000"
    with SessionLocal() as db:
        audit = db.scalars(select(AuditEventEntity).filter_by(entity_id=document.id)).one()
        assert audit.action == "document.uploaded"
        assert audit.metadata_sanitized["sha256"] == sha256(case.pdf).hexdigest()


@pytest.fixture
def qa_signature_artifact(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    request = _qa_create_signature_request(case, document)
    digest = sha256(case.pdf).hexdigest()
    key, _ = case.storage.put(BytesIO(case.pdf), filename="signed.pdf", sha256=digest)
    with SessionLocal.begin() as db:
        signers = [
            SignerEntity(
                signature_request_id=request.id, auth_user_id=actor, name="QA signer", email=actor,
                signing_token_hash=uuid4().hex, token_expires_at=request.expires_at,
                status="signed" if actor == case.owner else "pending",
            )
            for actor in (case.owner, case.member)
        ]
        db.add_all(signers)
        db.flush()
        signature = SignatureEntity(
            signature_request_id=request.id, signer_id=signers[0].id, auth_user_id=case.owner,
            signed_at=DateTimeService.utc_now(), document_sha256=digest, evidence_json={},
            artifact_storage_key=key, artifact_sha256=digest,
        )
        db.add(signature)
        db.flush()
        return case, request.id, signature.id, signers[1].id, key, digest


def test_qa_pg_05_signature_cannot_be_physically_deleted(qa_signature_artifact):
    case, _, signature_id, _, key, digest = qa_signature_artifact
    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        db.execute(delete(SignatureEntity).where(SignatureEntity.id == signature_id))
    assert rejected.value.orig.sqlstate == "23000"
    with SessionLocal() as db:
        assert db.get(SignatureEntity, signature_id).artifact_storage_key == key
    with case.storage.get(key) as content:
        assert sha256(content.read()).hexdigest() == digest


def test_qa_pg_06_tenant_delete_preserves_documents_and_members_on_rollback(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        db.execute(delete(BillingAccountEntity).where(BillingAccountEntity.tenant_id == case.tenant_id))
        db.execute(delete(TenantEntity).where(TenantEntity.id == case.tenant_id))
    assert rejected.value.orig.sqlstate == "23503"
    assert rejected.value.orig.diag.table_name == "documents"
    with SessionLocal() as db:
        assert _qa_membership(db, case.tenant_id, case.member).status == "active"
        assert db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one().status == "active"
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf


def test_qa_pg_07_only_one_signature_consumes_last_free_unit(storage_workspaces):
    tenant_id = storage_workspaces.foreign_id
    with SessionLocal.begin() as db:
        db.add(BillingAccountEntity(
            tenant_id=tenant_id, status="not_configured", signatures_used=4, free_signatures_limit=5,
        ))
    ready = Barrier(2)

    def consume(_):
        ready.wait(timeout=5)
        try:
            with SessionLocal.begin() as db:
                billing_service.consume_signature(db, tenant_id)
        except WorkflowError as exc:
            return exc.status_code
        return 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(consume, range(2))) == [200, 402]
    with SessionLocal() as db:
        assert db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one().signatures_used == 5


def test_qa_pg_08_only_workspace_admin_can_download_during_export_window(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    assert case.workflow.get_content(document.id, actor_id=case.member)[1] == case.pdf
    with SessionLocal.begin() as db:
        tenant = db.get(TenantEntity, case.tenant_id)
        tenant.workspace_closed_at = DateTimeService.utc_now() - timedelta(days=1)

    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf
    for actor, expected in ((case.member, 410), (case.foreign, 403)):
        with pytest.raises(WorkflowError) as denied:
            case.workflow.get_content(document.id, actor_id=actor)
        assert denied.value.status_code == expected


@pytest.fixture
def qa_team_cycle(storage_workspaces):
    case = storage_workspaces
    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one()
        account.current_period_ends_at = DateTimeService.utc_now() + timedelta(days=7)
        return SimpleNamespace(
            case=case,
            owner_id=_qa_membership(db, case.tenant_id, case.owner).id,
            member_id=_qa_membership(db, case.tenant_id, case.member).id,
            foreign_id=_qa_membership(db, case.foreign_id, case.foreign).id,
        )


def test_qa_pg_09_foreign_member_rejects_the_whole_seat_roster(qa_team_cycle):
    team = qa_team_cycle
    tenant_id = team.case.tenant_id
    with pytest.raises(WorkflowError) as denied:
        tenant_service.schedule_seat_roster(
            tenant_id, TenantSeatRosterUpdate(member_ids=[team.owner_id, team.foreign_id]), team.case.owner,
        )
    assert denied.value.status_code == 422
    with SessionLocal() as db:
        assert db.scalars(select(TenantSeatRosterEntity).filter_by(tenant_id=tenant_id)).first() is None

    tenant_service.schedule_seat_roster(
        tenant_id, TenantSeatRosterUpdate(member_ids=[team.owner_id, team.member_id]), team.case.owner,
    )
    with SessionLocal() as db:
        roster = db.scalars(select(TenantSeatRosterEntity).filter_by(tenant_id=tenant_id)).one()
        assert set(roster.member_ids) == {str(team.owner_id), str(team.member_id)}


def test_qa_pg_10_hidden_document_cannot_be_used_to_create_a_request(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    _qa_set_member_document_scope(case, "own")
    with pytest.raises(WorkflowError) as hidden:
        case.workflow.get_document(document.id, case.member)
    assert hidden.value.status_code == 403
    with pytest.raises(WorkflowError) as denied:
        _qa_create_signature_request(case, document, actor=case.member)
    assert denied.value.status_code == 403
    with SessionLocal() as db:
        assert db.scalars(select(SignatureRequestEntity).filter_by(document_id=document.id)).first() is None

    own = case.workflow.create_document(case.payload.model_copy(update={"created_by": case.member}), case.pdf)
    assert _qa_create_signature_request(case, own, actor=case.member).status == RequestStatus.DRAFT


def test_qa_pg_11_document_read_access_does_not_allow_cancelling_another_request(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    request = _qa_create_signature_request(case, document)
    assert case.workflow.get_document(document.id, case.member).id == document.id

    with pytest.raises(WorkflowError) as denied:
        case.workflow.cancel_request(request.id, case.member)
    assert denied.value.status_code == 403
    with SessionLocal() as db:
        assert db.get(SignatureRequestEntity, request.id).status == RequestStatus.DRAFT.value
    assert case.workflow.cancel_request(request.id, case.owner).status == RequestStatus.CANCELLED


def test_qa_pg_12_signature_artifact_key_cannot_be_reused(qa_signature_artifact):
    case, request_id, signature_id, second_signer_id, key, digest = qa_signature_artifact
    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        db.add(SignatureEntity(
            signature_request_id=request_id, signer_id=second_signer_id, auth_user_id=case.member,
            signed_at=DateTimeService.utc_now(), document_sha256=digest, evidence_json={},
            artifact_storage_key=key, artifact_sha256=digest,
        ))
        db.flush()
    assert rejected.value.orig.sqlstate == "23505"
    with SessionLocal() as db:
        record = db.scalars(select(SignatureEntity).filter_by(artifact_storage_key=key)).one()
        assert record.id == signature_id
        assert record.artifact_sha256 == digest


def test_qa_pg_13_seat_roster_updates_roll_back_if_audit_fails(qa_team_cycle, monkeypatch):
    team = qa_team_cycle
    tenant_id = team.case.tenant_id
    tenant_service.schedule_seat_roster(
        tenant_id, TenantSeatRosterUpdate(member_ids=[team.owner_id]), team.case.owner,
    )
    with SessionLocal() as db:
        previous = db.scalars(select(TenantSeatRosterEntity).filter_by(tenant_id=tenant_id)).one()
        previous_id = previous.id

    def fail_audit(*_args, **_kwargs):
        raise RuntimeError("synthetic audit interruption")

    monkeypatch.setattr(tenant_service, "_audit", fail_audit)
    with pytest.raises(RuntimeError, match="synthetic audit interruption"):
        tenant_service.schedule_seat_roster(
            tenant_id, TenantSeatRosterUpdate(member_ids=[team.owner_id, team.member_id]), team.case.owner,
        )

    with SessionLocal() as db:
        roster = db.scalars(select(TenantSeatRosterEntity).filter_by(tenant_id=tenant_id)).one()
        assert roster.id == previous_id
        assert roster.member_ids == [str(team.owner_id)]


def _qa_upload_version(case, document, content, *, actor=None):
    return case.workflow.add_version(
        document.id, filename="v2.pdf", content_type="application/pdf", actor_id=actor or case.owner,
        content=content,
    )


def test_qa_upl_01_member_with_own_scope_cannot_write_another_members_document(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    _qa_set_member_document_scope(case, "own")

    def unexpected_put(*_args, **_kwargs):
        pytest.fail("Storage received a write for a document outside the member's scope")

    monkeypatch.setattr(case.storage, "put", unexpected_put)
    with pytest.raises(WorkflowError) as denied:
        _qa_upload_version(case, document, case.pdf, actor=case.member)
    assert denied.value.status_code == 403
    assert case.workflow.get_document(document.id, case.owner).version == 1
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf


def test_qa_upl_02_upload_rolls_back_if_visibility_changes_after_storage(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    put = case.storage.put

    def restrict_after_put(*args, **kwargs):
        receipt = put(*args, **kwargs)
        _qa_set_member_document_scope(case, "own")
        return receipt

    monkeypatch.setattr(case.storage, "put", restrict_after_put)
    with pytest.raises(WorkflowError) as denied:
        _qa_upload_version(case, document, case.pdf + b"\n", actor=case.member)
    assert denied.value.status_code == 403
    assert case.workflow.get_document(document.id, case.owner).version == 1
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf
    assert len(list(case.storage.root.rglob("*/versions/*"))) == 1


def test_qa_upl_03_competing_uploads_persist_only_one_next_version(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    ready = Barrier(2)
    put = case.storage.put

    def aligned_put(*args, **kwargs):
        result = put(*args, **kwargs)
        ready.wait(timeout=5)
        return result

    def upload(content):
        try:
            result = _qa_upload_version(case, document, content)
        except WorkflowError as exc:
            return exc.status_code, content
        assert result.version == 2
        return 200, content

    monkeypatch.setattr(case.storage, "put", aligned_put)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = dict(pool.map(upload, (case.pdf + b"\n", case.pdf + b"\r\n")))

    assert set(responses) == {200, 409}
    assert case.workflow.get_content(document.id, version=1, actor_id=case.owner)[1] == case.pdf
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == responses[200]
    assert len(list(case.storage.root.rglob("*/versions/*"))) == 2


def test_qa_upl_04_open_request_preserves_pdf_against_in_flight_version(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    request = _qa_create_signature_request(case, document)
    with SessionLocal.begin() as db:
        db.add(SignerEntity(
            signature_request_id=request.id, auth_user_id=case.member, name="QA signer", email=case.member,
            signing_token_hash=uuid4().hex, token_expires_at=request.expires_at, status="pending",
            signature_mode="serpro_timestamp",
        ))
    put = case.storage.put

    def open_after_put(*args, **kwargs):
        result = put(*args, **kwargs)
        assert case.workflow.open_request(request.id, case.owner).status == RequestStatus.OPEN
        return result

    monkeypatch.setattr(case.storage, "put", open_after_put)
    with pytest.raises(WorkflowError) as frozen:
        _qa_upload_version(case, document, case.pdf + b"\n")
    assert frozen.value.status_code == 409
    with SessionLocal() as db:
        opened = db.get(SignatureRequestEntity, request.id)
        assert opened.document_version == 1
        assert opened.document_sha256 == sha256(case.pdf).hexdigest()
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf
    assert len(list(case.storage.root.rglob("*/versions/*"))) == 1


def test_qa_upl_05_download_current_and_previous_versions_keeps_distinct_hashes(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    version2 = case.pdf + b"\n"
    path = f"/documents/{document.id}"
    headers = {"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"}
    with TestClient(core_app) as http:
        saved = http.post(f"{path}/versions", params={"filename": "v2.pdf"}, headers=headers, content=version2)
        assert saved.status_code == 200
        assert saved.json()["version"] == 2
        historical = http.get(f"{path}/download?version=1", headers=headers)
        current = http.get(f"{path}/download", headers=headers)
    for response, pdf in ((historical, case.pdf), (current, version2)):
        assert response.status_code == 200
        assert response.content == pdf
        assert response.headers["X-Document-SHA256"] == sha256(pdf).hexdigest()


def test_qa_upl_06_failed_version_storage_does_not_change_most_recent_pdf(storage_workspaces, monkeypatch, caplog):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    path = f"/documents/{document.id}"
    headers = {"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"}

    def temporarily_unavailable(*_args, **_kwargs):
        raise ClientError({"Error": {"Code": "SlowDown", "Message": "synthetic private R2 diagnostic"}}, "PutObject")

    monkeypatch.setattr(case.storage, "put", temporarily_unavailable)
    with TestClient(core_app) as http:
        failed = http.post(f"{path}/versions", headers=headers, params={"filename": "v2.pdf"}, content=case.pdf)
        current = http.get(f"{path}/download", headers=headers)
    assert failed.status_code == 503
    assert failed.json() == {"detail": "Document storage is temporarily unavailable"}
    assert "synthetic private R2 diagnostic" not in caplog.text
    assert current.status_code == 200 and current.content == case.pdf
    with SessionLocal() as db:
        versions = db.scalars(select(DocumentVersionEntity).filter_by(document_id=document.id)).all()
        assert [row.version for row in versions] == [1]


def _qa_upload_params(case):
    return {"organization_id": case.payload.organization_id, "title": "QA", "filename": "qa.pdf"}


def test_qa_upl_10_valid_pdf_media_type_is_normalized_on_persistence(storage_workspaces):
    case = storage_workspaces
    headers = {"Authorization": f"Bearer {case.owner}", "Content-Type": "Application/PDF; charset=binary"}
    with TestClient(core_app) as http:
        response = http.post("/documents", params=_qa_upload_params(case), headers=headers, content=case.pdf)
        assert response.status_code == 201
        assert response.json()["content_type"] == "application/pdf"
        saved = http.get(f"/documents/{response.json()['id']}/download", headers=headers)
    assert saved.status_code == 200 and saved.content == case.pdf


def test_qa_upl_11_fragmented_body_without_content_length_persists_actual_size(storage_workspaces):
    case = storage_workspaces
    headers = {"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"}

    async def fragments():
        yield case.pdf[:11]
        yield case.pdf[11:143]
        yield case.pdf[143:]

    async def upload():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core_app), base_url="http://test") as http:
            return await http.post("/documents", params=_qa_upload_params(case), headers=headers, content=fragments())

    response = asyncio.run(upload())
    assert "content-length" not in response.request.headers
    assert response.status_code == 201
    with SessionLocal() as db:
        document_id = db.scalars(select(DocumentEntity.id).where(DocumentEntity.tenant_id == case.tenant_id)).one()
        persisted = db.scalars(select(DocumentVersionEntity).filter_by(document_id=document_id)).one()
        assert str(document_id) == response.json()["id"]
        assert persisted.size_bytes == len(case.pdf)
        assert persisted.sha256 == sha256(case.pdf).hexdigest()


def test_qa_upl_13_open_request_waits_for_an_uncommitted_version(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    request = _qa_create_signature_request(case, document)
    with SessionLocal.begin() as db:
        db.add(SignerEntity(
            signature_request_id=request.id, auth_user_id=case.member, name="QA signer", email=case.member,
            signing_token_hash=uuid4().hex, token_expires_at=request.expires_at, status="pending",
            signature_mode="serpro_timestamp",
        ))
    uploaded, release = Event(), Event()
    opening_backend = Queue()
    load_document = case.workflow._document

    def pause_version_commit(db):
        if any(isinstance(item, AuditEventEntity) and item.action == "document.version_created"
               and item.entity_id == document.id for item in db.new):
            uploaded.set()
            assert release.wait(10)

    def observe_document_read(db, document_id, lock=False):
        if uploaded.is_set() and not release.is_set():
            opening_backend.put(db.scalar(text("SELECT pg_backend_pid()")))
        return load_document(db, document_id, lock=lock)

    def open_request():
        try:
            case.workflow.open_request(request.id, case.owner)
        except WorkflowError as exc:
            return exc.status_code
        return 200

    monkeypatch.setattr(case.workflow, "_document", observe_document_read)
    sqlalchemy_event.listen(SessionLocal.class_, "before_commit", pause_version_commit)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            version = pool.submit(_qa_upload_version, case, document, case.pdf + b"\n")
            try:
                assert uploaded.wait(5)
                opening = pool.submit(open_request)
                pid = opening_backend.get(timeout=5)
                deadline = monotonic() + 5
                with SessionLocal() as observer:
                    while not opening.done() and monotonic() < deadline:
                        if observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}):
                            break
                        sleep(0.01)
                    else:
                        assert opening.done(), "The request did not find the document or wait for its lock"
            finally:
                release.set()
            assert version.result(timeout=5).version == 2
            assert opening.result(timeout=5) == 409
    finally:
        sqlalchemy_event.remove(SessionLocal.class_, "before_commit", pause_version_commit)

    with SessionLocal() as db:
        persisted = db.get(SignatureRequestEntity, request.id)
        assert persisted.status == RequestStatus.DRAFT.value
        assert persisted.document_version == 1
        assert db.get(DocumentEntity, document.id).version == 2


def test_qa_st_16_unknown_signed_event_is_recorded_without_financial_effect(qa_stripe_signed_route):
    tenant_id, event_id, payload, secret = qa_stripe_signed_route
    event = json.loads(payload)
    event["type"] = "synthetic.unhandled_event"
    payload = json.dumps(event).encode()
    with SessionLocal() as db:
        initial = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        state = (initial.status, initial.provider_subscription_id, initial.files_uploaded_in_period)
    with TestClient(core_app) as http:
        first = _qa_post_signed_webhook(http, payload, secret)
        assert first.status_code == 200 and not first.json()["duplicate"]
        second = _qa_post_signed_webhook(http, payload, secret)
        assert second.status_code == 200 and second.json()["duplicate"]
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert (account.status, account.provider_subscription_id, account.files_uploaded_in_period) == state
        assert db.scalars(select(BillingPaymentEntity).filter_by(tenant_id=tenant_id)).first() is None
        logged = db.scalars(select(BillingEventEntity).filter_by(provider_event_id=event_id)).one()
        assert logged.event_type == event["type"] and logged.payload_hash == sha256(payload).hexdigest()


def test_qa_st_17_signed_event_with_non_object_resource_is_rejected(qa_stripe_signed_route):
    tenant_id, event_id, payload, secret = qa_stripe_signed_route
    event = json.loads(payload)
    event["data"]["object"] = ["synthetic"]
    with TestClient(core_app) as http:
        response = _qa_post_signed_webhook(http, json.dumps(event).encode(), secret)
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid Stripe webhook event"}
    with SessionLocal() as db:
        assert db.scalars(select(BillingEventEntity).filter_by(provider_event_id=event_id)).first() is None
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert account.provider_subscription_id is None


def test_qa_st_19_missing_runtime_file_uses_configured_webhook_secret(qa_stripe_signed_route, monkeypatch, tmp_path):
    tenant_id, event_id, payload, secret = qa_stripe_signed_route
    monkeypatch.setattr(core_settings, "STRIPE_RUNTIME_WEBHOOK_SECRET_FILE", str(tmp_path / "missing"))
    with TestClient(core_app) as http:
        assert _qa_post_signed_webhook(http, payload, "different-synthetic-secret").status_code == 400
        assert _qa_post_signed_webhook(http, payload, secret).status_code == 200
    with SessionLocal() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=tenant_id)).one()
        assert account.status == "active"
        logged = db.scalars(select(BillingEventEntity).filter_by(provider_event_id=event_id)).one()
        assert logged.status == "processed"


def _qa_copy_document_version(original, **overrides):
    values = {
        field: getattr(original, field)
        for field in (
            "document_id", "version", "original_filename", "content_type",
            "storage_key", "sha256", "size_bytes", "created_by",
        )
    }
    return DocumentVersionEntity(**(values | overrides))


def test_qa_pg_14_version_number_cannot_be_duplicated(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        original = db.scalars(select(DocumentVersionEntity).filter_by(document_id=document.id)).one()
        db.add(_qa_copy_document_version(original, storage_key=uuid4().hex))
        db.flush()
    assert rejected.value.orig.sqlstate == "23505"
    with SessionLocal() as db:
        retained = db.scalars(select(DocumentVersionEntity).filter_by(document_id=document.id)).one()
        assert retained.version == 1 and retained.sha256 == sha256(case.pdf).hexdigest()


def test_qa_pg_15_version_storage_key_cannot_alias_another_document(storage_workspaces):
    case = storage_workspaces
    first = case.workflow.create_document(case.payload, case.pdf)
    second = case.workflow.create_document(
        case.payload.model_copy(update={"organization_id": f"qa-{case.foreign_id}", "created_by": case.foreign}),
        case.pdf,
    )
    with pytest.raises(IntegrityError) as rejected, SessionLocal.begin() as db:
        original = db.scalars(select(DocumentVersionEntity).filter_by(document_id=first.id)).one()
        key = original.storage_key
        db.add(_qa_copy_document_version(original, document_id=second.id, version=2, created_by=case.foreign))
        db.flush()
    assert rejected.value.orig.sqlstate == "23505"
    with SessionLocal() as db:
        retained = db.scalars(select(DocumentVersionEntity).filter_by(storage_key=key)).one()
        assert retained.document_id == first.id
        assert db.get(DocumentEntity, second.id).version == 1


def test_qa_pg_16_failed_request_audit_rolls_back_insert(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("synthetic audit rollback")

    with monkeypatch.context() as changes:
        changes.setattr(case.workflow, "_audit", unavailable)
        with pytest.raises(RuntimeError, match="synthetic audit rollback"):
            _qa_create_signature_request(case, document)
    with SessionLocal() as db:
        assert db.scalars(select(SignatureRequestEntity).filter_by(document_id=document.id)).first() is None
    assert _qa_create_signature_request(case, document).status == RequestStatus.DRAFT


def test_qa_pg_17_deleted_document_history_is_unavailable_and_other_workspace_retains_pdf(storage_workspaces):
    case = storage_workspaces
    own = case.workflow.create_document(case.payload, case.pdf)
    foreign = case.workflow.create_document(
        case.payload.model_copy(update={"organization_id": f"qa-{case.foreign_id}", "created_by": case.foreign}),
        case.pdf,
    )
    _qa_upload_version(case, own, case.pdf + b"\n")
    path = f"/documents/{own.id}/download?version=1"
    headers = {"Authorization": f"Bearer {case.owner}"}
    with TestClient(core_app) as http:
        assert http.get(path, headers=headers).content == case.pdf
        assert http.delete(f"/documents/{own.id}", headers=headers).status_code == 204
        assert http.get(path, headers=headers).status_code == 404
        assert http.get(
            f"/documents/{foreign.id}/download", headers={"Authorization": f"Bearer {case.foreign}"},
        ).content == case.pdf
    with SessionLocal() as db:
        versions = db.scalars(select(DocumentVersionEntity).filter_by(document_id=own.id)).all()
        assert {version.version for version in versions} == {1, 2}


def test_qa_upl_14_invalid_content_is_rejected_before_version_storage(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)

    def unexpected_put(*_args, **_kwargs):
        pytest.fail("The invalid PDF reached storage")

    monkeypatch.setattr(case.storage, "put", unexpected_put)
    headers = {"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"}
    with TestClient(core_app) as http:
        response = http.post(
            f"/documents/{document.id}/versions", headers=headers,
            params={"filename": "invalid.pdf"}, content=b"%PDF-1.7\n",
        )
    assert response.status_code == 415
    assert case.workflow.get_document(document.id, case.owner).version == 1
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf


def test_qa_upl_15_cancelled_request_keeps_previous_pdf_and_allows_new_version(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    request = _qa_create_signature_request(case, document)
    assert case.workflow.cancel_request(request.id, case.owner).status == RequestStatus.CANCELLED
    amended = case.pdf + b"\n"
    assert _qa_upload_version(case, document, amended).version == 2
    assert case.workflow.get_content(document.id, version=1, actor_id=case.owner)[1] == case.pdf
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == amended
    with SessionLocal() as db:
        record = db.get(SignatureRequestEntity, request.id)
        assert record.status == "cancelled" and record.document_version == 1
        assert record.document_sha256 == sha256(case.pdf).hexdigest()


def test_qa_upl_16_version_filename_is_utf8_on_download(storage_workspaces):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    filename = "Revisão 合同.pdf"
    headers = {"Authorization": f"Bearer {case.owner}", "Content-Type": "application/pdf"}
    with TestClient(core_app) as http:
        saved = http.post(
            f"/documents/{document.id}/versions", params={"filename": filename}, headers=headers, content=case.pdf,
        )
        assert saved.status_code == 200
        downloaded = http.get(f"/documents/{document.id}/download", headers=headers)
    assert downloaded.status_code == 200 and downloaded.content == case.pdf
    disposition = downloaded.headers["Content-Disposition"]
    assert unquote(disposition.split("filename*=UTF-8''", 1)[1]) == filename
    with SessionLocal() as db:
        latest = db.scalars(select(DocumentVersionEntity).filter_by(document_id=document.id, version=2)).one()
        assert latest.original_filename == filename


def test_qa_upl_17_in_flight_version_is_discarded_when_workspace_closes(storage_workspaces, monkeypatch):
    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    put = case.storage.put

    def close_after_put(*args, **kwargs):
        receipt = put(*args, **kwargs)
        with SessionLocal.begin() as db:
            tenant = db.get(TenantEntity, case.tenant_id)
            tenant.workspace_closed_at = DateTimeService.utc_now()
        return receipt

    monkeypatch.setattr(case.storage, "put", close_after_put)
    with pytest.raises(WorkflowError) as closed:
        _qa_upload_version(case, document, case.pdf + b"\n")
    assert closed.value.status_code == 410
    assert case.workflow.get_document(document.id, case.owner).version == 1
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf
    assert len(list(case.storage.root.rglob("*/versions/*"))) == 1


@pytest.mark.parametrize(
    ("scope", "is_owner", "seconds", "fallback", "visible"),
    [
        pytest.param("own", True, -1, False, False, id="qa400-ws-01-own-before-history-reset"),
        pytest.param("own", True, 0, False, True, id="qa400-ws-02-own-at-history-reset"),
        pytest.param("own", True, 1, False, True, id="qa400-ws-03-own-after-history-reset"),
        pytest.param("since_joined", False, -1, False, False, id="qa400-ws-04-document-before-invitation"),
        pytest.param("since_joined", False, 0, False, True, id="qa400-ws-05-document-at-invitation"),
        pytest.param("since_joined", False, -1, True, False, id="qa400-ws-06-legacy-join-before-membership"),
        pytest.param("since_joined", False, 0, True, True, id="qa400-ws-07-legacy-join-at-membership"),
        pytest.param("all", False, -1, False, True, id="qa400-ws-08-team-history-explicitly-allowed"),
    ],
)
def test_extended_document_visibility_has_equal_listing_and_download_cutoffs(
    storage_workspaces, scope, is_owner, seconds, fallback, visible,
):
    case = storage_workspaces
    actor = case.member if is_owner else case.owner
    document = case.workflow.create_document(case.payload.model_copy(update={"created_by": actor}), case.pdf)
    joined_at = DateTimeService.utc_now()
    with SessionLocal.begin() as db:
        member = _qa_membership(db, case.tenant_id, case.member)
        member.document_scope = scope
        member.joined_at = None if fallback else joined_at
        member.created_at = joined_at
        member.own_files_since = joined_at if scope == "own" else None
        db.get(DocumentEntity, document.id).created_at = joined_at + timedelta(seconds=seconds)

    assert (document.id in {item.id for item in case.workflow.list_documents(case.member)}) == visible
    if visible:
        assert case.workflow.get_content(document.id, actor_id=case.member)[1] == case.pdf
    else:
        with pytest.raises(WorkflowError) as denied:
            case.workflow.get_content(document.id, actor_id=case.member)
        assert denied.value.status_code == 403
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param("add version", id="qa400-ws-09-auditor-version"),
        pytest.param("create request", id="qa400-ws-10-auditor-signature-request"),
        pytest.param("delete", id="qa400-ws-11-auditor-delete"),
        pytest.param("schedule seats", id="qa400-ws-12-auditor-seat-roster"),
        pytest.param("change permission", id="qa400-ws-13-auditor-permission"),
        pytest.param("checkout", id="qa400-ws-14-auditor-checkout"),
    ],
)
def test_extended_auditor_keeps_read_access_without_mutating_workspace(qa_team_cycle, operation):
    team = qa_team_cycle
    case = team.case
    owned = case.payload.model_copy(update={"created_by": case.member})
    document = case.workflow.create_document(owned, case.pdf)
    with SessionLocal.begin() as db:
        _qa_membership(db, case.tenant_id, case.member).role = "auditor"

    actions = {
        "add version": lambda: _qa_upload_version(case, document, case.pdf, actor=case.member),
        "create request": lambda: _qa_create_signature_request(case, document, actor=case.member),
        "delete": lambda: case.workflow.delete_document(document.id, case.member),
        "schedule seats": lambda: tenant_service.schedule_seat_roster(
            case.tenant_id, TenantSeatRosterUpdate(member_ids=[team.owner_id]), case.member,
        ),
        "change permission": lambda: tenant_service.update_document_scope(
            case.tenant_id, team.owner_id, "own", case.member,
        ),
        "checkout": lambda: BillingService(FakeBillingProvider()).create_checkout(
            case.tenant_id, case.member, "rubrica_base", "month",
        ),
    }
    with pytest.raises(WorkflowError) as denied:
        actions[operation]()
    assert denied.value.status_code == 403
    assert case.workflow.get_content(document.id, actor_id=case.member)[1] == case.pdf
    with SessionLocal() as db:
        assert db.get(DocumentEntity, document.id).version == 1
        assert db.scalars(select(SignatureRequestEntity).filter_by(document_id=document.id)).first() is None
        assert db.scalars(select(TenantSeatRosterEntity).filter_by(tenant_id=case.tenant_id)).first() is None
        assert db.get(TenantMemberEntity, team.owner_id).document_scope == "all"
        assert db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one().provider_customer_id is None


@pytest.mark.parametrize(
    ("offset_microseconds", "retry"),
    [
        pytest.param(-1, False, id="qa400-ws-15-roster-just-before-cutover"),
        pytest.param(0, False, id="qa400-ws-16-roster-at-cutover"),
        pytest.param(1, False, id="qa400-ws-17-roster-first-read-after-cutover"),
        pytest.param(0, True, id="qa400-ws-18-roster-retry-preserves-application-time"),
    ],
)
def test_extended_cutover_preserves_members_outside_the_roster(qa_team_cycle, monkeypatch, offset_microseconds, retry):
    team = qa_team_cycle
    case = team.case
    now = DateTimeService.utc_now()
    monkeypatch.setattr(DateTimeService, "utc_now", staticmethod(lambda: now))
    tenant_service.schedule_seat_roster(
        case.tenant_id, TenantSeatRosterUpdate(member_ids=[team.owner_id]), case.owner,
    )
    with SessionLocal.begin() as db:
        roster = db.scalars(select(TenantSeatRosterEntity).filter_by(tenant_id=case.tenant_id)).one()
        cutover = roster.cycle_starts_at
        for status in ("pending", "offboarded"):
            db.add(TenantMemberEntity(tenant_id=case.tenant_id, auth_user_id=f"{status}@example.test", status=status))

    now = cutover + timedelta(microseconds=offset_microseconds)
    with SessionLocal.begin() as db:
        tenant_service.apply_due_seat_roster(db, case.tenant_id)
    if retry:
        now += timedelta(seconds=2)
        with SessionLocal.begin() as db:
            tenant_service.apply_due_seat_roster(db, case.tenant_id)

    with SessionLocal() as db:
        roster = db.scalars(select(TenantSeatRosterEntity).filter_by(tenant_id=case.tenant_id)).one()
        applied = offset_microseconds >= 0
        assert roster.status == ("applied" if applied else "scheduled")
        assert roster.applied_at == (cutover + timedelta(microseconds=offset_microseconds) if applied else None)
        assert db.get(TenantMemberEntity, team.member_id).status == ("without_seat" if applied else "active")
        assert db.get(TenantMemberEntity, team.owner_id).status == "active"
        assert db.get(TenantMemberEntity, team.foreign_id).status == "active"
        for state in ("pending", "offboarded"):
            assert _qa_membership(db, case.tenant_id, f"{state}@example.test").status == state


@pytest.mark.parametrize(
    "branch_closed",
    [
        pytest.param(False, id="qa400-ws-19-open-branch-blocks-parent-closure"),
        pytest.param(True, id="qa400-ws-20-closed-branch-allows-parent-closure"),
    ],
)
def test_extended_organization_closure_checks_child_workspaces(storage_workspaces, branch_closed):
    from toolbox.seeds.staging_workspace_scenarios import _fixture_cnpj

    case = storage_workspaces
    document = case.workflow.create_document(case.payload, case.pdf)
    request = _qa_create_signature_request(case, document)
    branch_closed_at = DateTimeService.utc_now() if branch_closed else None
    with SessionLocal.begin() as db:
        company = db.get(TenantEntity, case.tenant_id)
        branch = db.get(TenantEntity, case.foreign_id)
        index = 700_000 + 2 * int(branch_closed)
        for position, tenant in enumerate((company, branch), index):
            encrypted, lookup, masked = protect_cnpj(_fixture_cnpj(position))
            tenant.kind = "business"
            tenant.legal_name = tenant.name
            tenant.registration_country = "BR"
            tenant.registration_type = "BR_CNPJ"
            tenant.registration_value_encrypted = encrypted
            tenant.registration_lookup_hmac = lookup
            tenant.registration_masked = masked
        company.closure_requested_at = DateTimeService.utc_now()
        branch.parent_workspace_id = company.id
        branch.workspace_closed_at = branch_closed_at

    if branch_closed:
        tenant_service.close_workspace(case.tenant_id, case.owner)
    else:
        with pytest.raises(WorkflowError, match="branches") as denied:
            tenant_service.close_workspace(case.tenant_id, case.owner)
        assert denied.value.status_code == 409

    with SessionLocal() as db:
        assert (db.get(TenantEntity, case.tenant_id).workspace_closed_at is not None) == branch_closed
        assert db.get(TenantEntity, case.foreign_id).workspace_closed_at == branch_closed_at
        assert db.get(SignatureRequestEntity, request.id).status == ("cancelled" if branch_closed else "draft")
        assert db.get(DocumentEntity, document.id).deleted_at is None
    assert case.workflow.get_content(document.id, actor_id=case.owner)[1] == case.pdf


@pytest.mark.parametrize(
    ("status", "grace_microseconds", "paid"),
    [
        pytest.param("past_due", 1, True, id="qa400-bl-01-last-microsecond-in-grace"),
        pytest.param("past_due", 0, False, id="qa400-bl-02-grace-at-exact-deadline"),
        pytest.param("past_due", -1, False, id="qa400-bl-03-grace-ended"),
        pytest.param("past_due", None, False, id="qa400-bl-04-grace-unconfigured"),
        pytest.param("active", -1, True, id="qa400-bl-05-active-with-historic-grace"),
        pytest.param("paused", 1, False, id="qa400-bl-06-paused-despite-future-grace"),
        pytest.param("unpaid", 1, False, id="qa400-bl-07-unpaid-despite-future-grace"),
        pytest.param("cancelled", 1, False, id="qa400-bl-08-cancelled-despite-future-grace"),
    ],
)
def test_extended_billing_api_and_signature_consumption_agree_at_grace_boundary(
    storage_workspaces, monkeypatch, status, grace_microseconds, paid,
):
    case = storage_workspaces
    now = DateTimeService.utc_now()
    monkeypatch.setattr(DateTimeService, "utc_now", staticmethod(lambda: now))
    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one()
        account.status = status
        account.grace_period_ends_at = (
            now + timedelta(microseconds=grace_microseconds) if grace_microseconds is not None else None
        )
        account.signatures_used = 4
        account.files_uploaded_in_period = 2

    before = billing_service.account(case.tenant_id, case.owner)
    assert before.trusted_timestamp == before.email_invitations_enabled == paid
    assert before.files_remaining == (218 if paid else None)
    assert before.signatures_remaining == (None if paid else 1)
    with SessionLocal.begin() as db:
        billing_service.consume_signature(db, case.tenant_id)
        assert billing_service.signature_mode_enabled(db, case.tenant_id, "serpro_timestamp") == paid
    after = billing_service.account(case.tenant_id, case.owner)
    assert after.signatures_used == (4 if paid else 5)
    assert after.files_uploaded_in_period == 2


@pytest.mark.parametrize(
    ("product", "status", "seats", "legacy_documents", "lifetime", "plan", "expected_seats", "files"),
    [
        pytest.param("rubrica_mvp", "active", 30, 0, False, "rubrica_base", 1, 20, id="qa400-bl-09-legacy-essential-ignores-seats"),
        pytest.param("rubrica_intermediate", "active", 5, 40, False, "rubrica_intermediate", 5, 120, id="qa400-bl-10-legacy-document-benefit-preserved"),
        pytest.param("rubrica_intermediate", "active", 5, 0, False, "rubrica_intermediate", 5, 80, id="professional-extra-seats-keep-document-limit"),
        pytest.param("rubrica_team", "active", 2, 0, False, "rubrica_team", 10, 220, id="qa400-bl-11-team-capacity-floor"),
        pytest.param("rubrica_base", "cancelled", 15, 0, True, "rubrica_lifetime", 10, None, id="qa400-bl-12-lifetime-survives-stripe-cancellation"),
    ],
)
def test_extended_billing_capacity_and_entitlements_are_scoped(
    storage_workspaces, product, status, seats, legacy_documents, lifetime, plan, expected_seats, files,
):
    case = storage_workspaces
    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one()
        account.status = status
        account.current_product_code = product
        account.contracted_seats = seats
        account.legacy_seat_documents = legacy_documents
        account.complimentary_lifetime = lifetime
        account.files_uploaded_in_period = 4
    own = billing_service.account(case.tenant_id, case.owner)
    assert (own.plan_code, own.contracted_seats, own.files_limit) == (plan, expected_seats, files)
    assert own.files_remaining == (None if files is None else files - 4)
    assert own.unlimited_files == own.unlimited_signatures == lifetime
    assert own.team_management == (plan != "rubrica_base")
    foreign = billing_service.account(case.foreign_id, case.foreign)
    assert (foreign.plan_code, foreign.contracted_seats, foreign.signatures_remaining) == ("rubrica_free", 1, 5)


@pytest.fixture
def extended_signing_round(storage_workspaces, monkeypatch):
    from core_api.modules.signature_request import database_workflow_service as workflow_module

    case = storage_workspaces
    clock = SimpleNamespace(now=DateTimeService.utc_now())
    monkeypatch.setattr(DateTimeService, "utc_now", staticmethod(lambda: clock.now))
    identity = identity_client.IdentitySummary(
        account_status="active", identifier_type="BR_CPF", issuing_country="BR", masked_display="••••0000",
    )
    monkeypatch.setattr(workflow_module, "identity_summary", lambda *_args: identity)
    monkeypatch.setattr(workflow_module, "send_signature_invitation", lambda **_invitation: None)
    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one()
        account.status = "not_configured"
        account.current_product_code = None
        _qa_membership(db, case.tenant_id, case.member).status = "inactive"
    document = case.workflow.create_document(case.payload, case.pdf)
    request = _qa_create_signature_request(case, document)
    first, second = (f"{label}-{uuid4().hex}@example.test" for label in ("primary-signer", "secondary-signer"))
    signers = [
        case.workflow.add_signer(request.id, SignerCreate(name=label, email=email), case.owner)
        for label, email in (("Primary signer", first), ("Secondary signer", second))
    ]
    case.workflow.open_request(request.id, case.owner)
    link = case.workflow.create_signing_link(request.id, case.owner)
    token = urlsplit(link.signing_url).path.rsplit("/", 1)[1]
    return SimpleNamespace(
        case=case, document=document, request=request, signers=signers, first=first, second=second, token=token,
        stamp=StampPosition(page=1, x=0.2, y=0.2, width=0.3, height=0.1),
        clock=clock, workflow_module=workflow_module,
    )


def _extended_signature_rows(round_):
    with SessionLocal() as db:
        operations = db.scalars(select(SignatureOperationEntity).filter_by(signature_request_id=round_.request.id)).all()
        signatures = db.scalars(select(SignatureEntity).filter_by(signature_request_id=round_.request.id)).all()
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=round_.case.tenant_id)).one()
        return operations, signatures, account.signatures_used


@pytest.mark.parametrize(
    ("scenario", "status"),
    [
        pytest.param("no consent", 400, id="qa400-sg-01-consent-required"),
        pytest.param("pending identity", 409, id="qa400-sg-02-pending-identity-cannot-sign"),
        pytest.param("expired", 410, id="qa400-sg-03-signing-deadline-exact"),
        pytest.param("cancelled", 409, id="qa400-sg-04-cancelled-request-cannot-sign"),
        pytest.param("revoked", 410, id="qa400-sg-05-revoked-signer-cannot-sign"),
        pytest.param("different identity", 403, id="qa400-sg-06-link-requires-invited-identity"),
        pytest.param("no stamp", 422, id="qa400-sg-07-stamp-placement-required"),
    ],
)
def test_extended_signing_preconditions_leave_frozen_pdf_and_quota_intact(extended_signing_round, monkeypatch, scenario, status):
    round_ = extended_signing_round
    workflow = round_.case.workflow
    if scenario == "expired":
        round_.clock.now = round_.request.expires_at
    elif scenario == "cancelled":
        workflow.cancel_request(round_.request.id, round_.case.owner)
    elif scenario == "revoked":
        workflow.revoke_signer_link(round_.request.id, round_.signers[0].id, round_.case.owner)
    elif scenario == "pending identity":
        monkeypatch.setattr(round_.workflow_module, "identity_summary",
                            lambda *_args: identity_client.IdentitySummary(account_status="pending"))
    with pytest.raises(WorkflowError) as rejected:
        workflow.sign(
            round_.token, round_.case.foreign if scenario == "different identity" else round_.first,
            scenario != "no consent", None if scenario == "no stamp" else round_.stamp,
        )
    assert rejected.value.status_code == status
    assert _extended_signature_rows(round_) == ([], [], 0)
    assert workflow.get_content(round_.document.id, actor_id=round_.case.owner)[1] == round_.case.pdf
    if scenario == "revoked":
        assert workflow.sign(round_.token, round_.second, True, round_.stamp).status.value == "signed"
        operations, signatures, used = _extended_signature_rows(round_)
        assert len(operations) == len(signatures) == used == 1
        assert signatures[0].auth_user_id == round_.second


@pytest.mark.parametrize(
    ("interruption", "ready", "objects_after_failure"),
    [
        pytest.param("read", False, 0, id="qa400-sg-08-read-fails-and-retries"),
        pytest.param("put", False, 0, id="qa400-sg-09-artifact-write-fails-and-retries"),
        pytest.param("finalize", True, 1, id="qa400-sg-10-audit-rollback-reuses-artifact"),
        pytest.param("acknowledgement", True, 1, id="qa400-sg-11-lost-artifact-commit-acknowledgement"),
        pytest.param("record", False, 0, id="qa400-sg-12-unrecorded-artifact-is-compensated"),
        pytest.param("discard", False, 1, id="qa400-sg-13-compensation-failure-does-not-block-retry"),
    ],
)
def test_extended_signature_recovers_after_failures_at_persistence_boundaries(
    extended_signing_round, monkeypatch, interruption, ready, objects_after_failure,
):
    round_ = extended_signing_round
    workflow = round_.case.workflow
    storage = round_.case.storage

    def interruption_error(*_args, **_kwargs):
        raise RuntimeError("synthetic processing interruption")

    with monkeypatch.context() as changes:
        if interruption in {"read", "put"}:
            changes.setattr(storage, "get" if interruption == "read" else "put", interruption_error)
        elif interruption == "finalize":
            audit = workflow._audit

            def fail_audit(db, request, actor, action, *details):
                if action == "signature.completed":
                    interruption_error()
                return audit(db, request, actor, action, *details)

            changes.setattr(workflow, "_audit", fail_audit)
        elif interruption == "acknowledgement":
            record = workflow._record_signature_artifact

            def lose_acknowledgement(*args):
                record(*args)
                interruption_error()

            changes.setattr(workflow, "_record_signature_artifact", lose_acknowledgement)
        else:
            changes.setattr(workflow, "_record_signature_artifact", interruption_error)
            if interruption == "discard":
                def fail_cleanup(_key):
                    raise OSError("synthetic cleanup interruption")
                changes.setattr(storage, "discard_uncommitted", fail_cleanup)
        with pytest.raises(RuntimeError, match="synthetic processing interruption"):
            workflow.sign(round_.token, round_.first, True, round_.stamp)

    operations, signatures, used = _extended_signature_rows(round_)
    operation, = operations
    assert signatures == [] and used == 0
    assert operation.status == ("artifact_ready" if ready else "failed")
    assert len(list(storage.root.rglob("*/signed-artifacts/*"))) == objects_after_failure
    if ready:
        with storage.get(operation.artifact_storage_key) as persisted:
            assert sha256(persisted.read()).hexdigest() == operation.artifact_sha256

    assert workflow.sign(round_.token, round_.first, True, round_.stamp).status.value == "signed"
    operations, signatures, used = _extended_signature_rows(round_)
    completed, = operations
    signature, = signatures
    assert used == 1 and completed.id == operation.id and completed.status == "completed"
    assert completed.attempt_count == (1 if ready else 2)
    if ready:
        assert signature.artifact_storage_key == operation.artifact_storage_key
    with storage.get(signature.artifact_storage_key) as result:
        assert signature.artifact_sha256 == sha256(result.read()).hexdigest()


def test_qa400_sg_14_two_signatures_complete_one_round_and_replay_does_not_consume_quota(extended_signing_round):
    round_ = extended_signing_round
    workflow = round_.case.workflow
    workflow.sign(round_.token, round_.first, True, round_.stamp)
    assert workflow.get_request(round_.request.id, round_.case.owner).status == RequestStatus.OPEN
    round_.clock.now += timedelta(seconds=1)
    workflow.sign(round_.token, round_.second, True, round_.stamp)
    assert workflow.get_request(round_.request.id, round_.case.owner).status == RequestStatus.COMPLETED
    workflow.sign(round_.token, round_.first, True, round_.stamp)
    operations, signatures, used = _extended_signature_rows(round_)
    assert len(operations) == len(signatures) == used == 2
    assert {record.auth_user_id for record in signatures} == {round_.first, round_.second}


def test_qa400_sg_15_pending_signer_download_matches_the_latest_signed_artifact(extended_signing_round):
    round_ = extended_signing_round
    workflow = round_.case.workflow
    workflow.sign(round_.token, round_.first, True, round_.stamp)
    _, records, _ = _extended_signature_rows(round_)
    signed, = records
    _, digest, stream = workflow.signing_signed_document_stream(round_.token, round_.second)
    content = b"".join(stream)
    assert digest == signed.artifact_sha256 == sha256(content).hexdigest()
    pdf = PdfReader(BytesIO(content))
    assert pdf.metadata["/RubricaOriginalSHA256"] == sha256(round_.case.pdf).hexdigest()
    evidence = json.loads(pdf.metadata["/RubricaEvidenceJSON"])
    assert [item["signer_name"] for item in evidence] == ["Primary signer"]


def test_qa400_sg_16_empty_round_serves_only_the_original_pdf(extended_signing_round):
    round_ = extended_signing_round
    workflow = round_.case.workflow
    with pytest.raises(WorkflowError) as missing:
        workflow.signing_signed_document_stream(round_.token, round_.first)
    assert missing.value.status_code == 404
    metadata, original = workflow.signing_document_stream(round_.token, round_.first)
    assert b"".join(original) == round_.case.pdf
    assert metadata.sha256 == sha256(round_.case.pdf).hexdigest()


def test_qa400_sg_17_link_rotation_preserves_pdf_but_retires_the_previous_link(extended_signing_round):
    round_ = extended_signing_round
    workflow = round_.case.workflow
    link = workflow.create_signing_link(round_.request.id, round_.case.owner)
    token = urlsplit(link.signing_url).path.rsplit("/", 1)[1]
    with pytest.raises(WorkflowError) as previous:
        workflow.signing_document_stream(round_.token, round_.first)
    assert previous.value.status_code == 404
    _, fresh = workflow.signing_document_stream(token, round_.first)
    assert b"".join(fresh) == round_.case.pdf
    assert _extended_signature_rows(round_) == ([], [], 0)


@pytest.mark.parametrize(
    ("change", "status"),
    [
        pytest.param("cancel request", 409, id="qa400-sg-18-cancel-during-artifact-write"),
        pytest.param("revoke signer", 410, id="qa400-sg-19-revoke-during-artifact-write"),
        pytest.param("close workspace", 410, id="qa400-sg-20-close-during-artifact-write"),
    ],
)
def test_extended_in_flight_signature_cannot_bypass_lifecycle_changes(extended_signing_round, monkeypatch, change, status):
    round_ = extended_signing_round
    case = round_.case
    put = case.storage.put

    def change_access(*args, **kwargs):
        receipt = put(*args, **kwargs)
        if change == "cancel request":
            case.workflow.cancel_request(round_.request.id, case.owner)
        elif change == "revoke signer":
            case.workflow.revoke_signer_link(round_.request.id, round_.signers[0].id, case.owner)
        else:
            with SessionLocal.begin() as db:
                db.get(TenantEntity, case.tenant_id).workspace_closed_at = DateTimeService.utc_now()
        return receipt

    monkeypatch.setattr(case.storage, "put", change_access)
    with pytest.raises(WorkflowError) as denied:
        case.workflow.sign(round_.token, round_.first, True, round_.stamp)
    assert denied.value.status_code == status
    operations, signatures, used = _extended_signature_rows(round_)
    assert signatures == [] and used == 0
    assert len(operations) == 1
    with SessionLocal() as db:
        signer = db.get(SignerEntity, round_.signers[0].id)
        assert signer.status != "signed"
    assert case.workflow.get_content(round_.document.id, actor_id=case.owner)[1] == case.pdf
    if change == "revoke signer":
        monkeypatch.setattr(case.storage, "put", put)
        assert case.workflow.sign(round_.token, round_.second, True, round_.stamp).status.value == "signed"
        _, signatures, used = _extended_signature_rows(round_)
        assert used == 1 and [item.auth_user_id for item in signatures] == [round_.second]


@pytest.fixture
def expanded_outbox():
    from eventing_api.infrastructure.database.connection import SessionLocal as EventSession
    from eventing_api.modules.outbox.outbox_entity import OutboxEvent
    from eventing_api.modules.outbox.outbox_repository import OutboxRepository
    from eventing_api.modules.outbox.outbox_schema import EventIn
    from eventing_api.modules.outbox.outbox_service import outbox_service

    prefix = f"qa-outbox-{uuid4().hex}"

    def register(db, suffix, **kwargs):
        return outbox_service.register(
            EventIn(event_type=f"{prefix}.{suffix}", source="pytest", **kwargs), OutboxRepository(db),
        )

    yield SimpleNamespace(
        session=EventSession, register=register, repository=OutboxRepository, entity=OutboxEvent, prefix=prefix,
    )
    with EventSession.begin() as db:
        db.execute(delete(OutboxEvent).where(OutboxEvent.event_type.startswith(f"{prefix}.")))


def test_qa400_dn_07_outbox_does_not_replace_an_existing_event_on_duplicate_id(expanded_outbox):
    outbox = expanded_outbox
    event_id = uuid4()
    with outbox.session.begin() as db:
        outbox.register(db, "registered", event_id=event_id, payload={"value": "first"})
    with pytest.raises(IntegrityError) as rejected, outbox.session.begin() as db:
        outbox.register(db, "other", event_id=event_id, payload={"value": "second"})
    assert rejected.value.orig.sqlstate == "23505"
    with outbox.session() as db:
        event = outbox.repository(db).get(event_id)
        assert event.payload == {"value": "first"}
        assert event.event_type == f"{outbox.prefix}.registered"


def test_qa400_dn_08_outbox_rollback_cancels_only_the_uncommitted_event(expanded_outbox):
    outbox = expanded_outbox
    with outbox.session.begin() as db:
        first = outbox.register(db, "persistent").event_id
    with pytest.raises(RuntimeError, match="synthetic rollback"), outbox.session.begin() as db:
        cancelled = outbox.register(db, "uncommitted").event_id
        raise RuntimeError("synthetic rollback")
    with outbox.session() as db:
        repo = outbox.repository(db)
        assert repo.get(first) is not None
        assert repo.get(cancelled) is None


def test_qa400_dn_09_outbox_counts_events_only_within_the_requested_family(expanded_outbox):
    outbox = expanded_outbox
    with outbox.session.begin() as db:
        outbox.register(db, "auth.login").mark_published()
        outbox.register(db, "auth.recovery")
        outbox.register(db, "notification.failed").mark_failed("synthetic interruption")
    with outbox.session() as db:
        repo = outbox.repository(db)
        family = f"{outbox.prefix}.auth"
        assert repo.status_counts(event_type_prefix=family) == {"pending": 1, "published": 1}
        assert repo.event_type_counts(event_type_prefix=family) == {f"{family}.login": 1, f"{family}.recovery": 1}
        assert [event.event_type for event in repo.list(status="pending", event_type_prefix=family)] == [
            f"{family}.recovery",
        ]


def test_qa400_dn_10_outbox_preserves_source_time_and_explicit_topic(expanded_outbox, monkeypatch):
    outbox = expanded_outbox
    now = DateTimeService.utc_now()
    occurred_at = now - timedelta(minutes=15)
    monkeypatch.setattr(DateTimeService, "utc_now", staticmethod(lambda: now))
    with outbox.session.begin() as db:
        identifier = outbox.register(
            db, "delayed", occurred_at=occurred_at, topic="qa.explicit", version=2,
        ).event_id
    with outbox.session() as db:
        persisted = outbox.repository(db).get(identifier)
        assert persisted.topic == "qa.explicit" and persisted.version == 2
        assert persisted.occurred_at == occurred_at
        assert persisted.available_at == now


def test_qa400_dn_11_outbox_publication_clears_prior_error_but_preserves_attempts(expanded_outbox):
    outbox = expanded_outbox
    with outbox.session.begin() as db:
        event = outbox.register(db, "recoverable")
        event.mark_failed("e" * 2500)
        assert len(event.last_error) == 2000
        event_id = event.event_id
    with outbox.session.begin() as db:
        outbox.repository(db).get(event_id).mark_published()
    with outbox.session() as db:
        final = outbox.repository(db).get(event_id)
        assert final.status == "published" and final.attempts == 1
        assert final.last_error is None and final.published_at is not None


def test_qa400_dn_12_outbox_pending_order_uses_availability_and_ignores_terminal_states(expanded_outbox):
    outbox = expanded_outbox
    now = DateTimeService.utc_now()
    with outbox.session.begin() as db:
        first = outbox.register(db, "later")
        first.available_at = now - timedelta(minutes=1)
        earlier = outbox.register(db, "earlier")
        earlier.available_at = now - timedelta(minutes=2)
        outbox.register(db, "done").mark_published()
        outbox.register(db, "failed").mark_failed("synthetic interruption")
        expected = [earlier.event_id, first.event_id]
    with outbox.session() as db:
        pending = [event.event_id for event in outbox.repository(db).pending(limit=1000)
                   if event.event_type.startswith(outbox.prefix)]
    assert pending == expected


@pytest.mark.parametrize(
    ("condition", "expected_code"),
    [
        pytest.param("wrong content", 409, id="qa1000-ar-01-signed-artifact-digest-mismatch"),
        pytest.param("empty", 409, id="qa1000-ar-02-signed-artifact-empty"),
        pytest.param("missing", 404, id="qa1000-ar-03-signed-artifact-not-found"),
        pytest.param("unavailable", 503, id="qa1000-ar-04-signed-artifact-transport-unavailable"),
        pytest.param("decryption", 409, id="qa1000-ar-05-signed-artifact-authentication-failure"),
        pytest.param("wrong scope", 409, id="qa1000-ar-06-signed-artifact-outside-workspace"),
        pytest.param("no digest", 409, id="qa1000-ar-07-signed-artifact-without-metadata-hash"),
        pytest.param("healthy", None, id="qa1000-ar-08-signed-artifact-valid-reuses-object"),
    ],
)
def test_qa1000_signature_recovery_checks_stored_pdf_before_consuming_quota(
    extended_signing_round, monkeypatch, condition, expected_code,
):
    from core_api.modules.document.storage import DocumentDecryptionError

    round_ = extended_signing_round
    case = round_.case

    def interrupted(*_args):
        raise RuntimeError("synthetic finalization interruption")

    with monkeypatch.context() as changes:
        changes.setattr(case.workflow, "_finalize_signature_operation", interrupted)
        with pytest.raises(RuntimeError, match="synthetic finalization interruption"):
            case.workflow.sign(round_.token, round_.first, True, round_.stamp)
    operations, signatures, used = _extended_signature_rows(round_)
    operation, = operations
    assert operation.status == "artifact_ready"
    assert signatures == [] and used == 0

    if expected_code is not None:
        original_get = case.storage.get

        def read(key):
            if key == operation.artifact_storage_key:
                if condition == "missing":
                    raise FileNotFoundError(key)
                if condition == "unavailable":
                    raise OSError("synthetic retryable storage failure")
                if condition == "decryption":
                    raise DocumentDecryptionError("synthetic encryption failure")
                if condition in {"empty", "wrong content"}:
                    return BytesIO(b"" if condition == "empty" else case.pdf)
            return original_get(key)

        if condition in {"wrong scope", "no digest"}:
            with SessionLocal.begin() as db:
                row = db.get(SignatureOperationEntity, operation.id)
                if condition == "wrong scope":
                    row.artifact_storage_key = (
                        f"tenants/{case.foreign_id}/accounts/{uuid4()}/"
                        f"documents/{round_.document.id}/signed-artifacts/{uuid4().hex}"
                    )
                else:
                    row.artifact_sha256 = None
        with monkeypatch.context() as changes:
            changes.setattr(case.storage, "get", read)
            with pytest.raises(WorkflowError) as rejected:
                case.workflow.sign(round_.token, round_.first, True, round_.stamp)
        assert rejected.value.status_code == expected_code
        operations, signatures, used = _extended_signature_rows(round_)
        assert operations[0].status == "artifact_ready"
        assert signatures == [] and used == 0
        if condition in {"wrong scope", "no digest"}:
            with SessionLocal.begin() as db:
                row = db.get(SignatureOperationEntity, operation.id)
                row.artifact_storage_key = operation.artifact_storage_key
                row.artifact_sha256 = operation.artifact_sha256

    def duplicate_put(*_args, **_kwargs):
        pytest.fail("A verified existing signature artifact does not require another write")

    monkeypatch.setattr(case.storage, "put", duplicate_put)
    assert case.workflow.sign(round_.token, round_.first, True, round_.stamp).status.value == "signed"
    operations, signatures, used = _extended_signature_rows(round_)
    assert len(operations) == len(signatures) == used == 1
    assert signatures[0].artifact_storage_key == operation.artifact_storage_key


@pytest.mark.parametrize(
    "action",
    [
        pytest.param("add signer", id="qa1000-pm-01-auditor-cannot-add-signers"),
        pytest.param("open", id="qa1000-pm-02-auditor-cannot-open-request"),
        pytest.param("cancel request", id="qa1000-pm-03-auditor-cannot-cancel-request"),
        pytest.param("create link", id="qa1000-pm-04-auditor-cannot-issue-link"),
        pytest.param("invited member", id="qa1000-pm-05-invited-member-cannot-cancel-request"),
        pytest.param("revoke link", id="qa1000-pm-06-auditor-cannot-revoke-signer"),
        pytest.param("save stamps", id="qa1000-pm-07-auditor-cannot-save-stamps"),
        pytest.param("change mode", id="qa1000-pm-08-auditor-cannot-change-signature-mode"),
    ],
)
def test_qa1000_existing_request_management_requires_a_current_write_role(
    storage_workspaces, monkeypatch, action,
):
    from core_api.modules.signature_request import database_workflow_service as workflow_module
    from core_api.modules.signature_request.workflow_schema import StampConfiguration

    case = storage_workspaces
    subject = case.member
    owner = case.owner if action == "invited member" else subject
    document = case.workflow.create_document(case.payload.model_copy(update={"created_by": owner}), case.pdf)
    request = _qa_create_signature_request(case, document, actor=owner)
    invited = subject if action == "invited member" else "other-signer@example.test"
    signer = case.workflow.add_signer(request.id, SignerCreate(name="QA existing signer", email=invited), owner)
    if action in {"create link", "revoke link"}:
        case.workflow.open_request(request.id, owner)
    before = case.workflow.get_request(request.id, owner)
    outbound = []
    monkeypatch.setattr(workflow_module, "send_signature_invitation", lambda **email: outbound.append(email))
    if action != "invited member":
        with SessionLocal.begin() as db:
            _qa_membership(db, case.tenant_id, subject).role = "auditor"

    actions = {
        "add signer": lambda: case.workflow.add_signer(
            request.id, SignerCreate(name="Second", email="second-signer@example.test"), subject,
        ),
        "open": lambda: case.workflow.open_request(request.id, subject),
        "cancel request": lambda: case.workflow.cancel_request(request.id, subject),
        "create link": lambda: case.workflow.create_signing_link(request.id, subject),
        "invited member": lambda: case.workflow.cancel_request(request.id, subject),
        "revoke link": lambda: case.workflow.revoke_signer_link(request.id, signer.id, subject),
        "save stamps": lambda: case.workflow.save_stamp_configuration(
            request.id, subject, StampConfiguration(
                placements=[StampPosition(page=1, x=0.4, y=0.4, signer_id=signer.id)],
                signer_signature_modes={signer.id: "serpro_timestamp"},
            ),
        ),
        "change mode": lambda: case.workflow.update_signer_signature_mode(
            request.id, signer.id, subject, SignatureMode.SERPRO_TIMESTAMP,
        ),
    }
    assert case.workflow.get_request(request.id, subject).id == request.id
    with pytest.raises(WorkflowError) as denied:
        actions[action]()
    assert denied.value.status_code == 403
    assert outbound == []
    with SessionLocal() as db:
        stored = db.get(SignatureRequestEntity, request.id)
        assert stored.status == before.status.value and stored.signing_token_hash is None
        assert not stored.stamp_placements
        retained = db.scalars(select(SignerEntity).filter_by(signature_request_id=request.id)).one()
        assert retained.id == signer.id and retained.link_revoked_at is None
        assert retained.signature_mode == signer.signature_mode.value
    if action == "save stamps":
        configuration = StampConfiguration(placements=[StampPosition(page=1, x=0.3, y=0.3, signer_id=signer.id)])
        saved = case.workflow.save_stamp_configuration(request.id, case.owner, configuration)
        assert saved == case.workflow.stamp_configuration(request.id, case.owner)
        assert saved.placements == configuration.placements
        assert saved.signer_signature_modes == {signer.id: signer.signature_mode.value}
    assert case.workflow.cancel_request(request.id, case.owner).status == RequestStatus.CANCELLED


def _as_signer_workspace_user(case, actor, operation, /, *args, **kwargs):
    context = auth_context._active_auth_context.get()
    try:
        auth_context.AuthContext(
            subject=actor, user_id=str(case.registered_users[actor]),
            roles=frozenset(), permission_keys=frozenset(),
        )
        return operation(*args, **kwargs)
    finally:
        auth_context._active_auth_context.set(context)


@pytest.fixture
def representative_draft(storage_workspaces, monkeypatch):
    from toolbox.seeds.staging_workspace_scenarios import _fixture_cnpj

    case = storage_workspaces
    case.registered_users = {}
    with SessionLocal.begin() as db:
        tenant = db.get(TenantEntity, case.tenant_id)
        encrypted, lookup, masked = protect_cnpj(_fixture_cnpj(case.tenant_id.int % 1_000_000))
        tenant.kind = "business"
        tenant.legal_name = tenant.name
        tenant.registration_country = "BR"
        tenant.registration_type = "BR_CNPJ"
        tenant.registration_value_encrypted = encrypted
        tenant.registration_lookup_hmac = lookup
        tenant.registration_masked = masked
        for email in (case.owner, case.member):
            member = _qa_membership(db, case.tenant_id, email)
            member.auth_user_uuid = case.registered_users[email] = uuid4()
            if email == case.member:
                member.sign_company_only = True
                member.document_scope = "own"
        selected = _qa_membership(db, case.tenant_id, case.member)
        case.member_id, case.member_user_id = selected.id, selected.auth_user_uuid
        foreign = _qa_membership(db, case.foreign_id, case.foreign)
        foreign.auth_user_uuid = case.registered_users[case.foreign] = uuid4()
        case.foreign_member_id = foreign.id
        for role, status, registered in (
            ("member", "active", True),
            ("auditor", "active", True),
            ("member", "suspended", True),
            ("member", "without_seat", True),
            ("member", "offboarded", True),
            ("member", "active", False),
        ):
            db.add(TenantMemberEntity(
                tenant_id=case.tenant_id, auth_user_id=f"{uuid4().hex}@example.test",
                role=role, status=status, auth_user_uuid=uuid4() if registered else None,
            ))
    def resolve(user_ids):
        return {
            user_id: (email, "Registered Representative")
            for email, user_id in case.registered_users.items() if user_id in user_ids
        }

    monkeypatch.setattr(
        "core_api.modules.signature_request.database_workflow_service.resolve_signing_profiles", resolve,
    )
    case.as_user = lambda subject, operation, *args, **kwargs: _as_signer_workspace_user(case, subject, operation, *args, **kwargs)
    case.options = lambda request_id, actor: case.as_user(actor, case.workflow.list_signer_representatives, request_id, actor)
    case.add_signer = lambda request_id, payload, actor: case.as_user(actor, case.workflow.add_signer, request_id, payload, actor)
    case.contacts = lambda actor: case.as_user(actor, case.workflow.list_signer_contacts, case.tenant_id, actor)
    document = case.as_user(case.member, case.workflow.create_document, case.payload.model_copy(update={"created_by": case.member}), case.pdf)
    case.request = case.as_user(case.member, _qa_create_signature_request, case, document, actor=case.member)
    return case


def _representative_payload(case, member_id):
    return SignerCreate(
        name="Client supplied name", email="external@example.test",
        participant_role="company_representative", represented_tenant_id=case.tenant_id,
        representative_member_id=member_id,
    )


def test_signer_representative_picker_is_scoped_and_preserves_external_signing(representative_draft):
    case = representative_draft
    options = case.options(case.request.id, case.member)
    assert {option.email for option in options} == {case.owner, case.member}
    assert all(option.tenant_id == case.tenant_id for option in options)

    representative = case.add_signer(
        case.request.id, _representative_payload(case, case.member_id), case.member,
    )
    external = case.add_signer(
        case.request.id, SignerCreate(name="External", email="external@example.test"), case.member,
    )
    assert representative.name == "Registered Representative"
    assert representative.email == case.member
    assert representative.represented_tenant_id == case.tenant_id
    assert external.participant_role == "external_signer"
    assert external.represented_tenant_id is None
    assert {option.email for option in case.options(case.request.id, case.member)} == {case.owner}
    assert [item.email for item in case.contacts(case.member)] == [external.email]


@pytest.mark.parametrize("candidate", ["foreign", "revoked", "identity_changed"])
def test_signer_representative_selection_is_revalidated(representative_draft, candidate):
    case = representative_draft
    assert case.member_id in {
        option.member_id for option in case.options(case.request.id, case.member)
    }
    with SessionLocal.begin() as db:
        if candidate == "revoked":
            # Keep the emitter authorized while the selected representative loses access.
            _qa_membership(db, case.tenant_id, case.member).role = "auditor"
        elif candidate == "identity_changed":
            _qa_membership(db, case.tenant_id, case.member).auth_user_uuid = uuid4()
    chosen = case.foreign_member_id if candidate == "foreign" else case.member_id
    with pytest.raises(WorkflowError) as denied:
        case.add_signer(case.request.id, _representative_payload(case, chosen), case.owner)
    assert denied.value.status_code == 422
    with SessionLocal() as db:
        assert not db.scalars(select(SignerEntity).filter_by(signature_request_id=case.request.id)).all()


def test_signer_picker_and_memory_respect_request_and_document_permissions(representative_draft):
    case = representative_draft
    other_document = case.as_user(case.owner, case.workflow.create_document, case.payload, case.pdf)
    other_request = case.as_user(case.owner, _qa_create_signature_request, case, other_document)
    restricted_contact = "restricted@example.test"
    case.add_signer(other_request.id, SignerCreate(name="Érica Restrita", email=restricted_contact), case.owner)
    for request_id, actor in ((case.request.id, case.foreign), (other_request.id, case.member)):
        with pytest.raises(WorkflowError) as denied:
            case.options(request_id, actor)
        assert denied.value.status_code == 403
    assert not case.contacts(case.member)
    assert [contact.email for contact in case.contacts(case.owner)] == [restricted_contact]
    search = case.as_user(
        case.owner, case.workflow.list_signer_contacts, case.tenant_id, case.owner, "erica",
    )
    assert [contact.email for contact in search] == [restricted_contact]


def test_auth_signing_profiles_are_private_and_require_active_verified_accounts(monkeypatch):
    service_key = "synthetic-signing-profiles-test-key"
    monkeypatch.setattr(auth_settings, "CORE_INTERNAL_SERVICE_KEY", service_key)
    ids = [uuid4() for _ in range(4)]
    with AuthSessionLocal.begin() as db:
        for index, (active, verified) in enumerate(((True, True), (False, True), (True, False), (True, True))):
            user_id = ids[index]
            db.add(UserEntity(
                id=user_id, email=f"{user_id.hex}@example.test", name=f"QA signing profile {index}",
                password_hash="unused-test-password-hash", is_active=active, email_verified=verified,
                deleted_at=DateTimeService.utc_now() if index == 3 else None,
            ))
    headers = {"X-Rubrica-Service": "core_api", "X-Rubrica-Service-Key": service_key}
    payload = {"user_ids": [str(user_id) for user_id in ids]}
    with TestClient(auth_app) as http:
        path = "/users/internal/signing-profiles"
        assert http.post(path, json=payload).status_code == 403
        assert http.post(path, json=payload, headers={**headers, "X-Rubrica-Service": "other"}).status_code == 403
        response = http.post(path, json=payload, headers=headers)
        assert response.status_code == 200
        assert response.json() == [{
            "user_id": str(ids[0]), "email": f"{ids[0].hex}@example.test", "name": "QA signing profile 0",
        }]
        oversized = {"user_ids": [str(ids[0])] * 101}
        assert http.post(path, json=oversized, headers=headers).status_code == 422


def test_stamp_controls_follow_the_draft_workspace_and_its_emitter(representative_draft):
    case = representative_draft
    lookup = case.workflow.stamp_capabilities
    assert case.as_user(case.member, lookup, case.request.id, case.member).model_dump() == {
        "signature_modes": ["serpro_timestamp", "serproid"], "placement": True, "branding": False, "manage_branding": False, "edit_request_logo": False, "self_personal_signer": True,
    }
    with SessionLocal.begin() as db:
        _qa_membership(db, case.tenant_id, case.member).stamp_access = "configure"
    assert case.as_user(case.member, lookup, case.request.id, case.member).model_dump() == {
        "signature_modes": ["serpro_timestamp", "serproid"], "placement": True, "branding": True, "manage_branding": False, "edit_request_logo": False, "self_personal_signer": True,
    }
    with SessionLocal.begin() as db:
        _qa_membership(db, case.tenant_id, case.member).stamp_access = "default"
    assert not case.as_user(case.member, lookup, case.request.id, case.member).placement

    with pytest.raises(WorkflowError) as denied:
        case.as_user(case.foreign, lookup, case.request.id, case.foreign)
    assert denied.value.status_code == 403

    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one()
        account.current_product_code = "rubrica_base"
        for member in db.scalars(select(TenantMemberEntity).where(
            TenantMemberEntity.tenant_id == case.tenant_id,
            TenantMemberEntity.auth_user_id != case.owner,
        )):
            member.status = "suspended"
    assert case.as_user(case.owner, lookup, case.request.id, case.owner).model_dump() == {
        "signature_modes": ["serpro_timestamp", "serproid"], "placement": True, "branding": False, "manage_branding": False, "edit_request_logo": False, "self_personal_signer": False,
    }

    with SessionLocal.begin() as db:
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one()
        account.current_product_code = "rubrica_team"
        db.scalar(select(SignatureRequestEntity).where(SignatureRequestEntity.id == case.request.id)).status = "open"
    assert case.as_user(case.owner, lookup, case.request.id, case.owner).model_dump() == {
        "signature_modes": [], "placement": False, "branding": False, "manage_branding": False, "edit_request_logo": False, "self_personal_signer": False,
    }


def test_restricted_member_cannot_be_added_as_a_personal_signer(representative_draft):
    case = representative_draft
    for actor in (case.member, case.owner):
        with pytest.raises(WorkflowError) as denied:
            case.add_signer(case.request.id, SignerCreate(name="Different Name", email=case.member.upper()), actor)
        assert denied.value.status_code == 403
    own = case.as_user(case.member, case.workflow.add_self_signer, case.request.id, case.member, "pt-BR")
    assert not own.allow_workspace_choice
    assert own.participant_role == "company_representative"
    assert own.represented_tenant_id == case.tenant_id

    external = case.add_signer(
        case.request.id, SignerCreate(name="Cliente", email="customer@example.test"), case.member,
    )
    assert external.participant_role == "external_signer"



@pytest.mark.parametrize("company_only", [False, True])
def test_company_invitation_locks_the_issuer_even_when_personal_signing_is_permitted(representative_draft, monkeypatch, company_only):
    case = representative_draft
    monkeypatch.setattr(
        "core_api.modules.signature_request.database_workflow_service.send_signature_invitation", lambda **_kwargs: None,
    )
    with SessionLocal.begin() as db:
        _qa_membership(db, case.tenant_id, case.member).sign_company_only = company_only
    payload = _representative_payload(case, case.member_id).model_copy(update={"allow_workspace_choice": True})
    signer = case.add_signer(case.request.id, payload, case.owner)
    assert not signer.allow_workspace_choice and signer.represented_tenant_id == case.tenant_id
    case.as_user(case.owner, case.workflow.open_request, case.request.id, case.owner)
    link = case.as_user(case.owner, case.workflow.create_signing_link, case.request.id, case.owner)
    token = urlsplit(link.signing_url).path.rsplit("/", 1)[1]
    context = case.as_user(case.member, case.workflow.signing_context, token, case.member)
    assert not context.can_sign_personally
    assert not context.representation_options
    assert context.signer.represented_tenant_id == case.tenant_id


def test_business_member_personal_signing_uses_evidence_and_can_be_replaced(representative_draft):
    case = representative_draft
    payload = SignerCreate(
        name="Registered Representative", email=case.member, participant_role="personal_signer",
    )
    assert not next(item for item in case.options(case.request.id, case.owner) if item.email == case.member).can_sign_personally
    with pytest.raises(WorkflowError) as denied:
        case.add_signer(case.request.id, payload, case.owner)
    assert denied.value.status_code == 403
    with SessionLocal.begin() as db:
        _qa_membership(db, case.tenant_id, case.member).sign_company_only = False
        db.get(TenantEntity, case.tenant_id).country_code = "BR"
    assert next(item for item in case.options(case.request.id, case.owner) if item.email == case.member).can_sign_personally
    signer = case.add_signer(case.request.id, payload, case.owner)
    assert signer.participant_role == "personal_signer"
    assert signer.represented_tenant_id is None and not signer.allow_workspace_choice
    assert signer.signature_mode == "evidence"
    with pytest.raises(WorkflowError) as mode_denied:
        case.as_user(case.owner, case.workflow.update_signer_signature_mode,
                     case.request.id, signer.id, case.owner, SignatureMode.SERPRO_TIMESTAMP)
    assert mode_denied.value.status_code == 403
    assert all(item.email != case.member for item in case.options(case.request.id, case.owner))
    with pytest.raises(WorkflowError) as duplicate:
        case.add_signer(case.request.id, _representative_payload(case, case.member_id), case.owner)
    assert duplicate.value.status_code == 409


    with SessionLocal.begin() as db:
        draft = db.get(SignatureRequestEntity, case.request.id)
        draft.stamp_placements = [{"signer_id": str(signer.id), "page": 1}]
        draft.stamp_customization_snapshot = {
            "schema": "per-signer-v1", "default": {"show_logo": False},
            "by_signer": {str(signer.id): {"show_logo": True}},
        }
    updated = case.as_user(case.owner, case.workflow.remove_draft_signer, case.request.id, signer.id, case.owner)
    assert updated.signer_count == 0
    with SessionLocal() as db:
        draft = db.get(SignatureRequestEntity, case.request.id)
        assert draft.stamp_placements is None
        assert draft.stamp_customization_snapshot == {"show_logo": False}
    assert next(item for item in case.options(case.request.id, case.owner) if item.email == case.member).can_sign_personally
    company = case.add_signer(case.request.id, _representative_payload(case, case.member_id), case.owner)
    assert company.id != signer.id
    assert company.represented_tenant_id == case.tenant_id


def test_open_request_preserves_signer_when_removal_is_attempted(representative_draft, monkeypatch):
    case = representative_draft
    monkeypatch.setattr(
        "core_api.modules.signature_request.database_workflow_service.send_signature_invitation", lambda **_kwargs: None,
    )
    signer = case.add_signer(case.request.id, _representative_payload(case, case.member_id), case.owner)
    case.as_user(case.owner, case.workflow.open_request, case.request.id, case.owner)
    with pytest.raises(WorkflowError) as denied:
        case.as_user(case.owner, case.workflow.remove_draft_signer, case.request.id, signer.id, case.owner)
    assert denied.value.status_code == 409
    with SessionLocal() as db:
        assert db.get(SignerEntity, signer.id) is not None


def test_self_signer_uses_registered_identity_and_prevents_duplicates(representative_draft):
    case = representative_draft
    assert case.as_user(case.owner, case.workflow.stamp_capabilities, case.request.id, case.owner).self_personal_signer
    signer = case.as_user(case.owner, case.workflow.add_self_signer, case.request.id, case.owner, "pt-BR")
    assert (signer.name, signer.email, signer.participant_role) == (
        "Registered Representative", case.owner, "company_representative",
    )
    with pytest.raises(WorkflowError) as denied:
        case.as_user(case.owner, case.workflow.add_self_signer, case.request.id, case.owner, "pt-BR")
    assert denied.value.status_code == 409


def test_branch_logo_delegation_preserves_scope_and_draft_snapshots(representative_draft):
    from base64 import b64encode

    from PIL import Image

    from core_api.modules.signature_request.workflow_schema import StampCustomization
    from toolbox.seeds.staging_workspace_scenarios import _fixture_cnpj

    case = representative_draft

    def logo(color):
        buffer = BytesIO()
        Image.new("RGBA", (2, 2), color).save(buffer, format="PNG")
        return "data:image/png;base64," + b64encode(buffer.getvalue()).decode()

    old_logo, branch_logo = logo("blue"), logo("red")
    with SessionLocal.begin() as db:
        branch = db.get(TenantEntity, case.foreign_id)
        branch.kind, branch.legal_name = "business", "Regional QA"
        branch.parent_workspace_id = case.tenant_id
        branch.registration_country, branch.registration_type = "BR", "BR_CNPJ"
        cnpj = _fixture_cnpj(case.foreign_id.int % 1_000_000)
        branch.registration_value_encrypted, branch.registration_lookup_hmac, branch.registration_masked = protect_cnpj(cnpj)
        root = db.get(TenantEntity, case.tenant_id)
        root.stamp_customization = StampCustomization(show_logo=True, logo_png_data_url=old_logo).model_dump(mode="json")
        auditor = _qa_membership(db, case.foreign_id, case.foreign)
        auditor.role = "auditor"
        auditor.edit_branch_logo = True
        db.add(BillingAccountEntity(tenant_id=branch.id, status="active", current_product_code="rubrica_team"))

    workflow = case.workflow
    identity = case.as_user(case.foreign, workflow.workspace_stamp_identity, case.foreign_id, case.foreign)
    assert identity.inherited and identity.can_edit and not identity.can_restore
    assert identity.customization == StampCustomization(show_logo=True, logo_png_data_url=old_logo)
    assert not identity.can_configure
    with pytest.raises(WorkflowError) as denied:
        case.as_user(
            case.foreign, workflow.update_workspace_stamp_identity, case.foreign_id, case.foreign,
            StampCustomization(primary_color="#551111"), identity.revision,
        )
    assert denied.value.status_code == 403
    document = case.as_user(case.owner, workflow.create_document, case.payload.model_copy(update={
        "organization_id": f"qa-{case.foreign_id}",
    }), case.pdf)
    first = case.as_user(case.owner, _qa_create_signature_request, case, document)
    changed = case.as_user(case.foreign, workflow.update_workspace_stamp_logo, case.foreign_id, case.foreign, branch_logo, identity.revision)
    assert not changed.inherited and changed.can_restore
    assert changed.customization == StampCustomization(show_logo=True, logo_png_data_url=branch_logo)
    second = case.as_user(case.owner, _qa_create_signature_request, case, document)
    for request, expected in ((first, old_logo), (second, branch_logo)):
        config = case.as_user(case.owner, workflow.stamp_configuration, request.id, case.owner)
        assert config.customization == StampCustomization(show_logo=True, logo_png_data_url=expected)
    with pytest.raises(WorkflowError) as denied:
        case.as_user(case.foreign, workflow.update_workspace_stamp_logo, case.tenant_id, case.foreign, branch_logo, changed.revision)
    assert denied.value.status_code == 403
    with pytest.raises(WorkflowError) as stale:
        case.as_user(case.foreign, workflow.update_workspace_stamp_logo, case.foreign_id, case.foreign, None, identity.revision)
    assert stale.value.status_code == 409
    restored = case.as_user(case.foreign, workflow.update_workspace_stamp_logo, case.foreign_id, case.foreign, None, changed.revision)
    assert restored.inherited and restored.customization == identity.customization
    with SessionLocal.begin() as db:
        _qa_membership(db, case.foreign_id, case.foreign).edit_branch_logo = False
    with pytest.raises(WorkflowError) as denied:
        case.as_user(case.foreign, workflow.update_workspace_stamp_logo, case.foreign_id, case.foreign, branch_logo, restored.revision)
    assert denied.value.status_code == 403
    owner_state = case.as_user(case.owner, workflow.workspace_stamp_identity, case.foreign_id, case.owner)
    assert owner_state.can_configure
    customized = case.as_user(
        case.owner, workflow.update_workspace_stamp_identity, case.foreign_id, case.owner,
        StampCustomization(primary_color="#551111", template="business", require_drawn_signature=True),
        owner_state.revision,
    )
    assert customized.customization.primary_color == "#551111"
    assert customized.customization.template == "business"
    assert customized.customization.require_drawn_signature
    assert not customized.inherited
    with pytest.raises(WorkflowError) as stale:
        case.as_user(
            case.owner, workflow.update_workspace_stamp_identity, case.foreign_id, case.owner,
            StampCustomization(), owner_state.revision,
        )
    assert stale.value.status_code == 409



def test_member_stamp_levels_are_enforced_at_save(representative_draft):
    from core_api.modules.signature_request.workflow_schema import StampConfiguration, StampCustomization

    case = representative_draft
    signer = case.add_signer(
        case.request.id, SignerCreate(name="Cliente", email="customer@example.test"), case.member,
    )
    position = StampPosition(page=1, x=0.5, y=0.5, signer_id=signer.id, display_variant="full")
    save = case.workflow.save_stamp_configuration

    def set_level(level):
        with SessionLocal.begin() as db:
            _qa_membership(db, case.tenant_id, case.member).stamp_access = level

    def save_as_member(payload):
        return case.as_user(case.member, save, case.request.id, case.member, payload)

    set_level("default")
    with pytest.raises(WorkflowError) as denied:
        save_as_member(StampConfiguration(placements=[position]))
    assert denied.value.status_code == 403

    set_level("placement")
    assert save_as_member(StampConfiguration(placements=[position])).placements == [position]
    with pytest.raises(WorkflowError) as denied:
        save_as_member(StampConfiguration(placements=[position.model_copy(update={"display_variant": "drawn"})]))
    assert denied.value.status_code == 403

    set_level("configure")
    customization = StampCustomization(template="business", require_drawn_signature=True)
    assert save_as_member(StampConfiguration(
        placements=[position], signer_customizations={signer.id: customization},
    )).signer_customizations[signer.id] == customization
    with pytest.raises(WorkflowError) as denied:
        save_as_member(StampConfiguration(placements=[position], signer_customizations={
            signer.id: customization.model_copy(update={"primary_color": "#550000"}),
        }))
    assert denied.value.status_code == 403


@pytest.mark.parametrize("product", ["free", "rubrica_base"])
def test_first_personal_draft_offers_self_signer_without_history(storage_workspaces, monkeypatch, product):
    case = storage_workspaces
    user_id = uuid4()
    case.registered_users = {case.owner: user_id}
    with SessionLocal.begin() as db:
        member = _qa_membership(db, case.tenant_id, case.owner)
        member.auth_user_uuid = user_id
        _qa_membership(db, case.tenant_id, case.member).status = "suspended"
        account = db.scalars(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).one()
        account.status = "not_configured" if product == "free" else "active"
        account.current_product_code = None if product == "free" else product

    monkeypatch.setattr(
        "core_api.modules.signature_request.database_workflow_service.resolve_signing_profiles",
        lambda ids: {user_id: (case.owner, "Titular")} if user_id in ids else {},
    )
    document = _as_signer_workspace_user(case, case.owner, case.workflow.create_document, case.payload, case.pdf)
    request = _as_signer_workspace_user(case, case.owner, _qa_create_signature_request, case, document)
    options = _as_signer_workspace_user(
        case, case.owner, case.workflow.stamp_capabilities, request.id, case.owner,
    )
    assert options.self_personal_signer
    can_customize = product != "free"
    assert options.placement is can_customize
    assert options.branding is can_customize
    assert options.manage_branding is can_customize
    assert not options.edit_request_logo
    expected_modes = [SignatureMode.EVIDENCE] if product == "free" else [
        SignatureMode.SERPRO_TIMESTAMP, SignatureMode.SERPROID,
    ]
    assert options.signature_modes == expected_modes
    signer = _as_signer_workspace_user(case, case.owner, case.workflow.add_self_signer, request.id, case.owner, "pt-BR")
    assert signer.name == "Titular" and signer.email == case.owner
    assert not signer.allow_workspace_choice


    from core_api.modules.signature_request.workflow_schema import StampConfiguration, StampCustomization

    customization = StampCustomization(primary_color="#663399", require_drawn_signature=True)
    position = StampPosition(signer_id=signer.id, page=1, x=0.3, y=0.5, width=0.2, height=0.1, display_variant="drawn")
    def save():
        return _as_signer_workspace_user(
            case, case.owner, case.workflow.save_stamp_configuration, request.id, case.owner,
            StampConfiguration(placements=[position], signer_customizations={signer.id: customization}),
        )

    if not can_customize:
        with pytest.raises(WorkflowError) as denied:
            save()
        assert denied.value.status_code == 403
        with pytest.raises(WorkflowError, match="plan does not include"):
            _as_signer_workspace_user(
                case, case.owner, case.workflow.update_signer_signature_mode,
                request.id, signer.id, case.owner, SignatureMode.SERPRO_TIMESTAMP,
            )
    else:
        updated = save()
        assert updated.placements == [position]
        assert updated.signer_customizations[signer.id] == customization
        assert _as_signer_workspace_user(
            case, case.owner, case.workflow.update_signer_signature_mode,
            request.id, signer.id, case.owner, SignatureMode.SERPRO_TIMESTAMP,
        ).signature_mode == SignatureMode.SERPRO_TIMESTAMP


def test_workspace_drawing_requirement_cannot_be_disabled_in_a_draft(representative_draft):
    from core_api.modules.signature_request.workflow_schema import StampConfiguration, StampCustomization

    case = representative_draft
    signer = case.add_signer(
        case.request.id, SignerCreate(name="Cliente", email="customer@example.test"), case.member,
    )
    inherited = StampCustomization(require_drawn_signature=True)
    with SessionLocal.begin() as db:
        request = db.scalar(select(SignatureRequestEntity).where(SignatureRequestEntity.id == case.request.id))
        request.stamp_customization_snapshot = inherited.model_dump(mode="json")
        _qa_membership(db, case.tenant_id, case.member).stamp_access = "configure"

    save = case.workflow.save_stamp_configuration
    for actor, payload in (
        (case.owner, StampConfiguration(customization=StampCustomization())),
        (case.member, StampConfiguration(signer_customizations={signer.id: StampCustomization()})),
    ):
        with pytest.raises(WorkflowError) as denied:
            case.as_user(actor, save, case.request.id, actor, payload)
        assert denied.value.status_code == 403

    saved = case.as_user(
        case.member, save, case.request.id, case.member,
        StampConfiguration(signer_customizations={signer.id: inherited.model_copy(update={"display_variant": "minimal"})}),
    )
    assert saved.customization.require_drawn_signature
    assert saved.signer_customizations[signer.id].display_variant == "minimal"
    assert saved.signer_customizations[signer.id].require_drawn_signature


def test_drawn_workspace_default_wins_over_legacy_signer_override():
    signer_id = uuid4()
    snapshot = {
        "schema": "per-signer-v1",
        "default": {"require_drawn_signature": True},
        "by_signer": {
            str(signer_id): {"display_variant": "minimal", "require_drawn_signature": False},
        },
    }

    customization = DatabaseSignatureWorkflowService._signer_stamp_customization(snapshot, signer_id)

    assert customization == {"display_variant": "minimal", "require_drawn_signature": True}
    assert snapshot["by_signer"][str(signer_id)]["require_drawn_signature"] is False


def test_duplicate_submission_can_finalize_the_same_ready_signature_concurrently(extended_signing_round, monkeypatch):
    round_ = extended_signing_round
    workflow = round_.case.workflow
    artifact_ready = Event()
    retry_has_request = Event()
    finalizer_requests_lock = Event()
    original_finalize = workflow._finalize_signature_operation
    original_resolve = workflow._resolve_request
    original_request = workflow._request

    def resolve(*args, **kwargs):
        result = original_resolve(*args, **kwargs)
        if kwargs.get("lock") and artifact_ready.is_set():
            retry_has_request.set()
            assert finalizer_requests_lock.wait(5)
        return result

    def request(*args, **kwargs):
        if kwargs.get("lock") and retry_has_request.is_set():
            finalizer_requests_lock.set()
        return original_request(*args, **kwargs)

    def finalize(*args, **kwargs):
        if not artifact_ready.is_set():
            artifact_ready.set()
            assert retry_has_request.wait(5)
        return original_finalize(*args, **kwargs)

    monkeypatch.setattr(workflow, "_resolve_request", resolve)
    monkeypatch.setattr(workflow, "_request", request)
    monkeypatch.setattr(workflow, "_finalize_signature_operation", finalize)
    with ThreadPoolExecutor(max_workers=2) as workers:
        original = workers.submit(workflow.sign, round_.token, round_.first, True, round_.stamp)
        assert artifact_ready.wait(5)
        duplicate = workers.submit(workflow.sign, round_.token, round_.first, True, round_.stamp)
        assert original.result(timeout=10).status.value == "signed"
        assert duplicate.result(timeout=10).status.value == "signed"

    operations, signatures, used = _extended_signature_rows(round_)
    assert len(operations) == len(signatures) == used == 1
    assert operations[0].status == "completed"
    assert signatures[0].artifact_storage_key == operations[0].artifact_storage_key


def test_second_signer_retries_after_in_flight_pdf_write(extended_signing_round, monkeypatch):
    round_ = extended_signing_round
    workflow = round_.case.workflow
    writing = Event()
    release = Event()
    put = round_.case.storage.put

    def block_first_write(*args, **kwargs):
        if not writing.is_set():
            writing.set()
            assert release.wait(5)
        return put(*args, **kwargs)

    monkeypatch.setattr(round_.case.storage, "put", block_first_write)
    with ThreadPoolExecutor(max_workers=1) as worker:
        first = worker.submit(workflow.sign, round_.token, round_.first, True, round_.stamp)
        try:
            assert writing.wait(5)
            with pytest.raises(WorkflowError) as busy:
                workflow.sign(round_.token, round_.second, True, round_.stamp)
            assert busy.value.status_code == 409
            assert busy.value.code == "signature_request_busy"
            operations, signatures, used = _extended_signature_rows(round_)
            assert len(operations) == 1 and operations[0].status == "processing"
            assert signatures == [] and used == 0
        finally:
            release.set()
        assert first.result(timeout=10).status.value == "signed"

    round_.clock.now += timedelta(seconds=1)
    assert workflow.sign(round_.token, round_.second, True, round_.stamp).status.value == "signed"
    operations, signatures, used = _extended_signature_rows(round_)
    assert len(operations) == len(signatures) == used == 2
    by_user = {signature.auth_user_id: signature for signature in signatures}
    assert by_user[round_.second].document_sha256 == by_user[round_.first].artifact_sha256
    assert workflow.get_request(round_.request.id, round_.case.owner).status == RequestStatus.COMPLETED


@pytest.fixture
def configured_stamp_draft(representative_draft):
    from core_api.modules.signature_request.workflow_schema import StampConfiguration, StampCustomization

    case = representative_draft
    first, second = (
        case.add_signer(
            case.request.id, SignerCreate(name=label, email=f"{label}-{uuid4().hex}@example.test"), case.member,
        )
        for label in ("first-stamp-signer", "second-stamp-signer")
    )
    first_position = StampPosition(page=1, x=0.25, y=0.3, signer_id=first.id, display_variant="full")
    with SessionLocal.begin() as db:
        _qa_membership(db, case.tenant_id, case.member).stamp_access = "configure"
    saved = case.as_user(
        case.owner, case.workflow.save_stamp_configuration, case.request.id, case.owner,
        StampConfiguration(placements=[first_position], customization=StampCustomization(primary_color="#503991")),
    )
    return SimpleNamespace(case=case, first=first, second=second, position=first_position, saved=saved)


@pytest.mark.parametrize("invalid", [
    "unrelated position", "unrelated mode", "unrelated customization", "missing page", "overlap",
])
def test_failed_stamp_update_keeps_existing_placements_and_branding(configured_stamp_draft, invalid):
    from core_api.modules.signature_request.workflow_schema import StampConfiguration, StampCustomization

    draft = configured_stamp_draft
    case = draft.case
    workflow = case.workflow
    unknown = uuid4()
    replacements = {
        "unrelated position": {"placements": [draft.position.model_copy(update={"signer_id": unknown})]},
        "unrelated mode": {"signer_signature_modes": {unknown: "serpro_timestamp"}},
        "unrelated customization": {"signer_customizations": {unknown: StampCustomization()}},
        "missing page": {"placements": [draft.position.model_copy(update={"page": 999})]},
        "overlap": {"placements": [draft.position, draft.position.model_copy(update={"signer_id": draft.second.id})]},
    }
    payload = StampConfiguration(
        customization=StampCustomization(primary_color="#ac1029"), **replacements[invalid],
    )
    with pytest.raises(WorkflowError) as denied:
        case.as_user(case.owner, workflow.save_stamp_configuration, case.request.id, case.owner, payload)
    assert denied.value.status_code == 422
    assert case.as_user(case.owner, workflow.stamp_configuration, case.request.id, case.owner) == draft.saved


@pytest.mark.parametrize(("event", "status"), [
    ("member permission revoked", 403), ("downgraded to free", 409), ("request opened", 409),
])
def test_stamp_save_rechecks_state_after_reading_the_frozen_pdf(configured_stamp_draft, monkeypatch, event, status):
    from core_api.modules.signature_request.workflow_schema import StampConfiguration

    draft = configured_stamp_draft
    case = draft.case
    workflow = case.workflow
    get_content = workflow.get_content

    def changed_while_reading(*args, **kwargs):
        content = get_content(*args, **kwargs)
        if event == "request opened":
            case.as_user(case.owner, workflow.open_request, case.request.id, case.owner)
        else:
            with SessionLocal.begin() as db:
                if event == "member permission revoked":
                    _qa_membership(db, case.tenant_id, case.member).stamp_access = "default"
                else:
                    account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id))
                    account.current_product_code = None
                    account.status = "not_configured"
        return content

    monkeypatch.setattr(workflow, "get_content", changed_while_reading)
    actor = case.member if event == "member permission revoked" else case.owner
    moved = draft.position.model_copy(update={"x": 0.75})
    with pytest.raises(WorkflowError) as denied:
        case.as_user(actor, workflow.save_stamp_configuration, case.request.id, actor, StampConfiguration(placements=[moved]))
    assert denied.value.status_code == status

    with SessionLocal() as db:
        row = db.get(SignatureRequestEntity, case.request.id)
        assert row.stamp_placements == [draft.position.model_dump(mode="json")]
        assert row.stamp_customization_snapshot["default"]["primary_color"] == "#503991"


@pytest.mark.parametrize("current", ["configuring", "closed", "paused-plan", "foreign"])
def test_workspace_branding_uses_live_role_plan_and_tenant(representative_draft, current):
    from core_api.modules.signature_request.workflow_schema import StampCustomization

    case = representative_draft
    workflow = case.workflow
    root = case.as_user(case.owner, workflow.workspace_stamp_identity, case.tenant_id, case.owner)
    assert root.can_configure
    if current == "configuring":
        with SessionLocal.begin() as db:
            _qa_membership(db, case.tenant_id, case.member).stamp_access = "configure"
        actor = case.member
    elif current == "foreign":
        actor = case.foreign
    else:
        actor = case.owner
        with SessionLocal.begin() as db:
            if current == "closed":
                db.get(TenantEntity, case.tenant_id).workspace_closed_at = DateTimeService.utc_now()
            else:
                db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id)).status = "paused"
    with pytest.raises(WorkflowError) as denied:
        case.as_user(
            actor, workflow.update_workspace_stamp_identity, case.tenant_id, actor,
            StampCustomization(template="business"), root.revision,
        )
    expected = {"configuring": 403, "closed": 410, "paused-plan": 409, "foreign": 403}
    assert denied.value.status_code == expected[current]
    with SessionLocal() as db:
        assert db.get(TenantEntity, case.tenant_id).stamp_customization is None


def test_only_one_concurrent_branding_update_wins_a_workspace_revision(representative_draft):
    from core_api.modules.signature_request.workflow_schema import StampCustomization

    case = representative_draft
    workflow = case.workflow
    initial = case.as_user(case.owner, workflow.workspace_stamp_identity, case.tenant_id, case.owner)
    simultaneous = Barrier(2, timeout=5)

    def save(color):
        simultaneous.wait()
        try:
            return case.as_user(
                case.owner, workflow.update_workspace_stamp_identity, case.tenant_id, case.owner,
                StampCustomization(primary_color=color), initial.revision,
            )
        except WorkflowError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.map(save, ("#123456", "#654321"))
    results = [first, second]
    rejected, = [result for result in results if isinstance(result, WorkflowError)]
    saved, = [result for result in results if not isinstance(result, WorkflowError)]
    assert rejected.status_code == 409
    current = case.as_user(case.owner, workflow.workspace_stamp_identity, case.tenant_id, case.owner)
    assert current == saved and current.revision != initial.revision


@pytest.mark.parametrize(("role", "status"), [
    ("anonymous", 401), ("member", 403), ("auditor", 403), ("foreign", 403), ("owner", 200),
])
def test_price_preview_route_restricts_stripe_catalog_to_workspace_admins(storage_workspaces, monkeypatch, role, status):
    case = storage_workspaces
    if role == "auditor":
        with SessionLocal.begin() as db:
            _qa_membership(db, case.tenant_id, case.member).role = "auditor"
    actor = case.member if role in {"member", "auditor"} else getattr(case, role, None)
    monkeypatch.setattr(core_settings, "BILLING_PROVIDER", "stripe")
    monkeypatch.setattr(core_settings, "STRIPE_SECRET_KEY", "sk_test_catalog_fixture")
    for plan in ("ESSENTIAL", "PROFESSIONAL", "TEAM"):
        for period in ("MONTHLY", "ANNUAL"):
            monkeypatch.setattr(core_settings, f"STRIPE_PRICE_{plan}_{period}_BRL", None)
    monkeypatch.setattr(core_settings, "STRIPE_PRICE_ESSENTIAL_MONTHLY_BRL", "price_preview_brl")
    calls = []

    def price(_, price_id):
        calls.append(price_id)
        return {"active": True, "currency": "brl", "unit_amount": 1190,
                "recurring": {"interval": "month", "interval_count": 1}}

    monkeypatch.setattr(StripeBillingProvider, "catalog_price", price)
    headers = {"Authorization": f"Bearer {actor}"} if actor else {}
    with TestClient(core_app) as client:
        response = client.get(f"/billing/tenants/{case.tenant_id}/plan-prices", headers=headers)

    assert response.status_code == status
    if role == "owner":
        assert calls == ["price_preview_brl"]
        assert response.json() == [{
            "product_code": "rubrica_base", "billing_interval": "month", "currency": "BRL", "unit_amount": 1190,
        }]
    else:
        assert calls == []


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("country", ["BR", "JP"])
def test_signature_mode_changes_follow_the_workspace_country(representative_draft, admin, country):
    from core_api.modules.signature_request.workflow_schema import SignatureMode, StampConfiguration

    case = representative_draft
    signer = case.add_signer(case.request.id, SignerCreate(name="QA", email="qa-mode@example.test"), case.member)
    update_mode = case.workflow.update_signer_signature_mode
    actor = case.owner if admin else case.member

    def change(mode):
        return case.as_user(actor, update_mode, str(case.request.id), str(signer.id), actor, mode)

    assert change(SignatureMode.SERPRO_TIMESTAMP).signature_mode == SignatureMode.SERPRO_TIMESTAMP
    case.as_user(actor, case.workflow.save_stamp_configuration, case.request.id, actor, StampConfiguration())
    if country == "JP":
        with SessionLocal.begin() as db:
            db.get(TenantEntity, case.tenant_id).country_code = country
        assert change(SignatureMode.EVIDENCE).signature_mode == SignatureMode.EVIDENCE
        rejected = SignatureMode.SERPRO_TIMESTAMP
        expected = SignatureMode.EVIDENCE
    else:
        rejected = SignatureMode.EVIDENCE
        expected = SignatureMode.SERPRO_TIMESTAMP
    with pytest.raises(WorkflowError) as denied:
        change(rejected)
    assert denied.value.status_code == 403
    with SessionLocal() as db:
        assert db.get(SignerEntity, signer.id).signature_mode == expected.value


@pytest.mark.parametrize(("country", "plan", "status", "document", "expected"), [
    ("BR", "rubrica_team", "active", "BR_CPF", "serpro_timestamp"),
    ("BR", "rubrica_team", "active", "BR_CNPJ", "serpro_timestamp"),
    ("BR", "rubrica_team", "active", "PASSPORT", "serpro_timestamp"),
    ("BR", "rubrica_team", "pending", None, "serpro_timestamp"),
    ("JP", "rubrica_team", "active", "BR_CPF", "evidence"),
    ("BR", None, "active", "BR_CPF", "evidence"),
])
def test_new_signer_defaults_to_timestamp_for_brazilian_workspace_with_entitlement(
    representative_draft, monkeypatch, country, plan, status, document, expected,
):
    case = representative_draft
    from core_api.modules.signature_request import database_workflow_service as module

    monkeypatch.setattr(module, "identity_summary", lambda _email: identity_client.IdentitySummary(
        account_status=status, issuing_country="BR", identifier_type=document,
    ))
    with SessionLocal.begin() as db:
        db.get(TenantEntity, case.tenant_id).country_code = country
        if plan is None:
            account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id))
            account.current_product_code, account.status = None, "not_configured"
            for member in db.scalars(select(TenantMemberEntity).filter_by(tenant_id=case.tenant_id)):
                if member.auth_user_id != case.owner:
                    member.status = "suspended"
    signer = case.add_signer(case.request.id, SignerCreate(name="QA", email="qa-default-mode@example.test"), case.owner)
    assert signer.signature_mode.value == expected
    with SessionLocal() as db:
        assert db.get(SignerEntity, signer.id).signature_mode == expected


@pytest.mark.parametrize(("allowed", "action", "expected"), [
    (False, "replace", 403), (False, "remove", 403),
    (True, "replace", None), (True, "remove", None), (True, "change color", 403),
])
def test_request_logo_delegation_is_checked_when_saving(configured_stamp_draft, allowed, action, expected):
    from base64 import b64encode

    from PIL import Image

    from core_api.modules.signature_request.workflow_schema import StampConfiguration, StampCustomization

    draft = configured_stamp_draft
    case = draft.case

    def logo(color):
        buffer = BytesIO()
        Image.new("RGB", (16, 8), color).save(buffer, format="PNG")
        return "data:image/png;base64," + b64encode(buffer.getvalue()).decode()

    inherited = StampCustomization(primary_color="#503991", show_logo=True, logo_png_data_url=logo("red"))
    with SessionLocal.begin() as db:
        row = db.get(SignatureRequestEntity, case.request.id)
        row.stamp_customization_snapshot = inherited.model_dump(mode="json")

    if allowed:
        case.as_user(
            case.owner, tenant_service.update_member_role,
            case.tenant_id, case.member_id, "member", case.owner, edit_request_logo=True,
        )

    capabilities = case.as_user(case.member, case.workflow.stamp_capabilities, case.request.id, case.member)
    assert capabilities.edit_request_logo is allowed
    assert not capabilities.manage_branding

    changes = {
        "replace": {"logo_png_data_url": logo("blue")},
        "remove": {"show_logo": False, "logo_png_data_url": None},
        "change color": {"primary_color": "#111111"},
    }[action]
    candidate = StampCustomization.model_validate(inherited.model_dump() | changes)
    payload = StampConfiguration(placements=[draft.position], signer_customizations={draft.first.id: candidate})
    if expected:
        with pytest.raises(WorkflowError) as denied:
            case.as_user(case.member, case.workflow.save_stamp_configuration, case.request.id, case.member, payload)
        assert denied.value.status_code == expected
    else:
        case.as_user(case.member, case.workflow.save_stamp_configuration, case.request.id, case.member, payload)

    stored = case.as_user(case.member, case.workflow.stamp_configuration, case.request.id, case.member)
    assert stored.customization == inherited
    assert stored.signer_customizations.get(draft.first.id) == (None if expected else candidate)


@pytest.fixture
def signing_representation(extended_signing_round):
    from base64 import b64encode

    from PIL import Image

    from core_api.modules.signature_request.workflow_schema import StampCustomization
    from toolbox.seeds.staging_workspace_scenarios import _fixture_cnpj

    def logo(color):
        buffer = BytesIO()
        Image.new("RGBA", (2, 2), color).save(buffer, format="PNG")
        return "data:image/png;base64," + b64encode(buffer.getvalue()).decode()

    round_ = extended_signing_round
    issuer_stamp = StampCustomization(show_logo=True, logo_png_data_url=logo("blue"))
    company_stamp = StampCustomization(show_logo=True, logo_png_data_url=logo("red"))
    round_.company_logo = company_stamp.logo_png_data_url
    with SessionLocal.begin() as db:
        request = db.get(SignatureRequestEntity, round_.request.id)
        request.stamp_customization_snapshot = issuer_stamp.model_dump(mode="json")
        companies = []
        for name, role in (("North Company", "member"), ("South Company", "admin"), ("Audit Company", "auditor")):
            tenant_id = uuid4()
            encrypted, lookup, masked = protect_cnpj(_fixture_cnpj(tenant_id.int % 1_000_000))
            tenant = TenantEntity(
                id=tenant_id, name=name, slug=f"qa-{tenant_id}", kind="business", status="active",
                legal_name=name, registration_country="BR", registration_type="BR_CNPJ",
                registration_value_encrypted=encrypted, registration_lookup_hmac=lookup, registration_masked=masked,
            )
            tenant.stamp_customization = company_stamp.model_dump(mode="json")
            db.add(tenant)
            db.flush()
            companies.append(tenant.id)
            db.add(BillingAccountEntity(tenant_id=tenant.id, status="active", current_product_code="rubrica_team"))
            db.add(TenantMemberEntity(tenant_id=tenant.id, auth_user_id=round_.first, role=role, status="active"))
    return round_, companies


def test_open_personal_invitation_cannot_switch_to_any_company(signing_representation):
    round_, companies = signing_representation
    workflow = round_.case.workflow
    assert not workflow.signing_context(round_.token, round_.first).representation_options
    with pytest.raises(WorkflowError) as frozen:
        workflow.update_signer_workspace_choice(round_.request.id, round_.signers[0].id, round_.case.owner, True)
    assert frozen.value.status_code == 409
    for company in companies:
        with pytest.raises(WorkflowError) as denied:
            workflow.sign(round_.token, round_.first, True, round_.stamp, represented_tenant_id=company)
        assert denied.value.status_code == 403
    assert _extended_signature_rows(round_) == ([], [], 0)
    result = workflow.sign(round_.token, round_.first, True, round_.stamp)
    assert result.represented_tenant_id is None
    _, signatures, used = _extended_signature_rows(round_)
    assert len(signatures) == used == 1
    assert signatures[0].evidence_json["stamp_identity_bound"] is True
    assert signatures[0].evidence_json["stamp_customization"]["logo_png_data_url"] is None


def _fixed_company_invitation(round_, company):
    with SessionLocal.begin() as db:
        signer = db.get(SignerEntity, round_.signers[0].id)
        signer.participant_role = "company_representative"
        signer.represented_tenant_id = company
        signer.representation_snapshot = tenant_service.issuer_snapshot(db.get(TenantEntity, company))


def test_fixed_company_invitation_does_not_fall_back_to_personal(signing_representation):
    round_, (north, south, _) = signing_representation
    workflow = round_.case.workflow
    _fixed_company_invitation(round_, north)
    with SessionLocal.begin() as db:
        _qa_membership(db, north, round_.first).status = "offboarded"
    with pytest.raises(WorkflowError) as revoked:
        workflow.sign(round_.token, round_.first, True, round_.stamp)
    assert revoked.value.code == "representation_unavailable"
    with pytest.raises(WorkflowError) as another_company:
        workflow.sign(round_.token, round_.first, True, round_.stamp, represented_tenant_id=south)
    assert another_company.value.status_code == 403
    assert _extended_signature_rows(round_) == ([], [], 0)
    with SessionLocal.begin() as db:
        _qa_membership(db, north, round_.first).status = "active"
    result = workflow.sign(round_.token, round_.first, True, round_.stamp)
    assert result.represented_tenant_id == north
    _, signatures, used = _extended_signature_rows(round_)
    assert len(signatures) == used == 1
    assert signatures[0].evidence_json["represented_tenant_id"] == str(north)
    assert signatures[0].evidence_json["stamp_customization"]["logo_png_data_url"] == round_.company_logo
    with SessionLocal() as db:
        assert db.scalar(select(BillingAccountEntity.signatures_used).filter_by(tenant_id=north)) == 0


def test_fixed_representation_revoked_during_pdf_write_blocks_retry(signing_representation, monkeypatch):
    round_, (north, _, _) = signing_representation
    workflow = round_.case.workflow
    storage = round_.case.storage
    _fixed_company_invitation(round_, north)
    put = storage.put

    def write_and_revoke(*args, **kwargs):
        receipt = put(*args, **kwargs)
        with SessionLocal.begin() as db:
            _qa_membership(db, north, round_.first).status = "offboarded"
        return receipt

    with monkeypatch.context() as changes:
        changes.setattr(storage, "put", write_and_revoke)
        with pytest.raises(WorkflowError) as revoked:
            workflow.sign(round_.token, round_.first, True, round_.stamp, represented_tenant_id=north)
    assert revoked.value.code == "representation_unavailable"
    operations, signatures, used = _extended_signature_rows(round_)
    assert signatures == [] and used == 0 and len(operations) == 1
    with pytest.raises(WorkflowError) as retry:
        workflow.sign(round_.token, round_.first, True, round_.stamp)
    assert retry.value.code == "representation_unavailable"
    operations, signatures, used = _extended_signature_rows(round_)
    assert signatures == [] and used == 0 and len(operations) == 1


def test_dashboard_scopes_documents_and_requests_even_when_account_administers_both(storage_workspaces, monkeypatch):
    from core_api.modules.signature_request import signature_request_router
    from toolbox.seeds.staging_workspace_scenarios import _fixture_cnpj

    case = storage_workspaces
    monkeypatch.setattr(signature_request_router, "workflow_service", case.workflow)
    monkeypatch.setattr(auth_context, "_resolve_context", lambda _: auth_context.AuthContext(
        subject=case.owner, roles=frozenset(), permission_keys=frozenset({"*"}),
    ))
    with SessionLocal.begin() as db:
        business = db.get(TenantEntity, case.foreign_id)
        encrypted, lookup, masked = protect_cnpj(_fixture_cnpj(case.foreign_id.int % 1_000_000))
        business.kind, business.legal_name = "business", "QA Enterprise"
        business.registration_country, business.registration_type = "BR", "BR_CNPJ"
        business.registration_value_encrypted, business.registration_lookup_hmac = encrypted, lookup
        business.registration_masked = masked
        db.add(TenantMemberEntity(tenant_id=business.id, auth_user_id=case.owner, role="admin", status="active"))
        db.add(BillingAccountEntity(tenant_id=business.id, status="active", current_product_code="rubrica_team"))
    personal = case.workflow.create_document(case.payload, case.pdf)
    business = case.workflow.create_document(case.payload.model_copy(update={"organization_id": f"qa-{case.foreign_id}"}), case.pdf)
    personal_request = _qa_create_signature_request(case, personal)
    business_request = _qa_create_signature_request(case, business)
    headers = {"Authorization": f"Bearer {case.owner}"}
    with TestClient(core_app) as http:
        for workspace, document, request in (
            (case.tenant_id, personal, personal_request),
            (case.foreign_id, business, business_request),
        ):
            params = {"workspace_id": str(workspace)}
            assert [row["id"] for row in http.get("/documents", params=params, headers=headers).json()] == [str(document.id)]
            assert [row["id"] for row in http.get("/signature-requests", params=params, headers=headers).json()] == [str(request.id)]
        personal_scope = {"workspace_id": str(case.tenant_id)}
        assert http.get(f"/documents/{business.id}/preview", params=personal_scope, headers=headers).status_code == 404
        assert http.delete(f"/documents/{business.id}", params=personal_scope, headers=headers).status_code == 404
        assert http.get(f"/signature-requests/{business_request.id}/signers", params=personal_scope, headers=headers).status_code == 404
        assert http.get(f"/documents/{business.id}/preview", params={"workspace_id": str(case.foreign_id)}, headers=headers).content == case.pdf


def test_personal_signature_keeps_issuer_out_of_pdf_stamp(extended_signing_round):
    round_ = extended_signing_round
    with SessionLocal.begin() as db:
        request = db.get(SignatureRequestEntity, round_.request.id)
        request.issuer_snapshot = {
            "legal_name": "QA Issuing Enterprise",
            "registration_type": "BR_CNPJ",
            "registration_masked": "0000-81",
        }
    workflow = round_.case.workflow
    workflow.sign(round_.token, round_.first, True, round_.stamp)
    _, signatures, _ = _extended_signature_rows(round_)
    evidence = signatures[0].evidence_json
    assert evidence["identity_document_type"] == "BR_CPF"
    assert evidence["issuer_snapshot"]["legal_name"] == "QA Issuing Enterprise"
    assert evidence["representation_snapshot"] is None
    with round_.case.storage.get(signatures[0].artifact_storage_key) as pdf:
        signed = PdfReader(pdf)
        stamp_text = signed.pages[0].extract_text()
    assert "CPF" in stamp_text
    assert "CNPJ" not in stamp_text
    assert "QA Issuing Enterprise" not in stamp_text


@pytest.mark.parametrize("mode", [SignatureMode.SERPRO_TIMESTAMP, SignatureMode.SERPROID])
def test_personal_downgrade_freezes_unavailable_draft_modes_until_corrected(storage_workspaces, mode):
    from core_api.modules.signature_request.workflow_schema import StampConfiguration, StampCustomization

    case = storage_workspaces
    with SessionLocal.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id))
        account.current_product_code = "rubrica_base"
        _qa_membership(db, case.tenant_id, case.member).status = "suspended"

    document = case.workflow.create_document(case.payload, case.pdf)
    request = _qa_create_signature_request(case, document)
    signer = case.workflow.add_signer(request.id, SignerCreate(name="QA", email=case.owner), case.owner)
    case.workflow.update_signer_signature_mode(request.id, signer.id, case.owner, mode)
    with SessionLocal.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=case.tenant_id))
        account.status = "not_configured"
        account.current_product_code = None

    capabilities = case.workflow.stamp_capabilities(request.id, case.owner)
    assert capabilities.signature_modes == [SignatureMode.EVIDENCE]
    assert not capabilities.placement and not capabilities.branding
    with pytest.raises(WorkflowError, match="plan does not include"):
        case.workflow.open_request(request.id, case.owner)
    with pytest.raises(WorkflowError) as denied:
        case.workflow.save_stamp_configuration(
            request.id, case.owner,
            StampConfiguration(signer_customizations={signer.id: StampCustomization(primary_color="#550011")}),
        )
    assert denied.value.status_code == 403
    assert case.workflow.get_request(request.id, case.owner).status == RequestStatus.DRAFT
    assert case.workflow.list_signers(request.id, case.owner)[0].signature_mode == mode
    assert case.workflow.update_signer_signature_mode(
        request.id, signer.id, case.owner, SignatureMode.EVIDENCE,
    ).signature_mode == SignatureMode.EVIDENCE


def test_batch_stamp_configuration_rejects_evidence_mode_override(configured_stamp_draft):
    from pydantic import ValidationError

    from core_api.modules.signature_request.workflow_schema import StampConfiguration

    draft = configured_stamp_draft
    case = draft.case
    request = case.request.id
    first = draft.first.id
    case.as_user(
        case.owner, case.workflow.update_signer_signature_mode,
        request, first, case.owner, SignatureMode.SERPRO_TIMESTAMP,
    )
    with pytest.raises(ValidationError, match="serpro_timestamp.*serproid"):
        StampConfiguration(
            placements=[draft.position],
            signer_signature_modes={first: SignatureMode.EVIDENCE},
        )
    unchanged = case.as_user(case.owner, case.workflow.stamp_configuration, request, case.owner)
    assert unchanged.signer_signature_modes[first] == SignatureMode.SERPRO_TIMESTAMP
    assert unchanged.placements == draft.saved.placements
    assert unchanged.signer_customizations == draft.saved.signer_customizations
    with pytest.raises(WorkflowError) as denied:
        case.as_user(
            case.owner, case.workflow.update_signer_signature_mode,
            request, first, case.owner, SignatureMode.EVIDENCE,
        )
    assert denied.value.status_code == 403
