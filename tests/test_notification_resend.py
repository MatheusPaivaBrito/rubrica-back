from urllib.error import HTTPError

import orjson
import pytest
from fastapi import HTTPException

from auth_api.modules.accounts.notification_client import (
    AccountEmailDeliveryError,
    request_account_email,
)
from auth_api.modules.accounts.tenant_client import provision_account_tenant
from auth_api.modules.accounts.account_schema import PublicRegistration
from notification_api.infrastructure.settings import settings as notification_settings
from notification_api.modules.messaging.domains.resend.resend_router import send_resend_email
from notification_api.modules.messaging.domains.resend.resend_schema import ResendEmailRequest
from notification_api.modules.messaging.contracts.provider import ProviderDelivery
from notification_api.modules.messaging.domains.resend.resend_service import (
    ResendEmailProvider,
)
from notification_api.modules.messaging.domains.resend.resend_schema import (
    InlineEmailImage,
)
from shared_kernel.email_templates import branded_message_email


def test_resend_internal_endpoint_requires_service_authentication() -> None:
    with pytest.raises(HTTPException) as error:
        send_resend_email(ResendEmailRequest(**{
            "recipient": "person@example.com",
            "subject": "Verify",
            "content": "Body",
            "idempotency_key": "verification-123",
        }))
    assert error.value.status_code == 403


def test_resend_internal_endpoint_delivers_with_valid_service_key(monkeypatch) -> None:
    monkeypatch.setattr(notification_settings, "NOTIFICATION_INTERNAL_SERVICE_KEY", "test-key")
    monkeypatch.setattr(
        ResendEmailProvider,
        "deliver",
        lambda self, **kwargs: ProviderDelivery(
            provider_message_id="email_123",
            status="accepted",
        ),
    )

    response = send_resend_email(
        ResendEmailRequest(**{
            "recipient": "person@example.com",
            "subject": "Verify",
            "content": "Body",
            "idempotency_key": "verification-123",
        }),
        x_rubrica_service="auth_api",
        x_rubrica_service_key="test-key",
    )
    assert response.provider == "resend"
    assert response.delivery_id == "email_123"


def test_auth_client_uses_internal_resend_contract(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class Response:
        @staticmethod
        def raise_for_status() -> None:
            return None

    def fake_post(url, **kwargs):
        captured.update({"url": url, **kwargs})
        return Response()

    monkeypatch.setattr(
        "auth_api.modules.accounts.notification_client.settings.NOTIFICATION_INTERNAL_SERVICE_KEY",
        "shared-key",
    )
    monkeypatch.setattr("auth_api.modules.accounts.notification_client.httpx.post", fake_post)

    email = branded_message_email(
        subject="Reset",
        body="Use the link",
        public_url="https://rubricasignature.com",
    )
    request_account_email(
        recipient="person@example.com",
        email=email,
        idempotency_key="reset-123",
    )

    assert str(captured["url"]).endswith("/internal/providers/resend/emails")
    assert captured["headers"] == {
        "X-Rubrica-Service": "auth_api",
        "X-Rubrica-Service-Key": "shared-key",
    }
    assert captured["json"] == email.as_payload(
        recipient="person@example.com",
        idempotency_key="reset-123",
    )


def test_auth_client_surfaces_notification_failure(monkeypatch) -> None:
    def fail(*_args, **_kwargs):
        raise __import__("httpx").ConnectError("offline")

    monkeypatch.setattr("auth_api.modules.accounts.notification_client.httpx.post", fail)

    with pytest.raises(AccountEmailDeliveryError):
        request_account_email(
            recipient="person@example.com",
            email=branded_message_email(
                subject="Reset",
                body="Use the link",
                public_url="https://rubricasignature.com",
            ),
            idempotency_key="reset-123",
        )


def test_resend_sends_html_and_inline_images(monkeypatch) -> None:
    monkeypatch.setattr(notification_settings, "RESEND_API_KEY", "test-api-key")
    captured: dict[str, object] = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        @staticmethod
        def read() -> bytes:
            return b'{"id":"email_123"}'

    def deliver(request, timeout):
        captured["payload"] = orjson.loads(request.data)
        captured["timeout"] = timeout
        return Response()

    monkeypatch.setattr(
        "notification_api.modules.messaging.domains.resend.resend_service.urlopen",
        deliver,
    )
    provider = ResendEmailProvider(
        subject="Signature requested",
        idempotency_key="signature-123",
        html='<img src="cid:signing-qr">',
        inline_images=[
            InlineEmailImage(
                content="aW1hZ2U=",
                filename="qr.png",
                content_id="signing-qr",
                content_type="image/png",
            )
        ],
    )

    result = provider.deliver(
        recipient="signer@example.com",
        content="Open the signing link",
        media=None,
    )

    payload = captured["payload"]
    assert result.provider_message_id == "email_123"
    assert payload["text"] == "Open the signing link"
    assert payload["html"] == '<img src="cid:signing-qr">'
    assert payload["attachments"] == [
        {
            "content": "aW1hZ2U=",
            "filename": "qr.png",
            "content_id": "signing-qr",
            "content_type": "image/png",
        }
    ]


def test_auth_client_provisions_tenant_with_internal_contract(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class Response:
        @staticmethod
        def raise_for_status() -> None:
            return None

    def fake_post(url, **kwargs):
        captured.update({"url": url, **kwargs})
        return Response()

    monkeypatch.setattr(
        "auth_api.modules.accounts.tenant_client.settings.CORE_INTERNAL_SERVICE_KEY",
        "core-key",
    )
    monkeypatch.setattr("auth_api.modules.accounts.tenant_client.httpx.post", fake_post)

    provision_account_tenant(
        PublicRegistration(
            name="Owner",
            email="OWNER@example.com",
            preferred_locale="pt-BR",
            country_code="BR",
            identity_document_type="PASSPORT",
            identity_document_country="jp",
            identity_document_value="TR1234567",
        )
    )

    assert str(captured["url"]).endswith("/internal/tenants/provision")
    assert captured["headers"] == {
        "X-Rubrica-Service": "auth_api",
        "X-Rubrica-Service-Key": "core-key",
    }
    assert captured["json"] == {
        "owner_email": "owner@example.com",
        "name": "Owner",
        "default_locale": "pt-BR",
        "country_code": "BR",
    }


def test_resend_http_errors_do_not_expose_raw_response(monkeypatch) -> None:
    monkeypatch.setattr(notification_settings, "RESEND_API_KEY", "test-api-key")

    def fail(_request, timeout):
        raise HTTPError(
            url="https://api.resend.com/emails",
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr(
        "notification_api.modules.messaging.domains.resend.resend_service.urlopen",
        fail,
    )

    try:
        ResendEmailProvider(subject="Reset", idempotency_key="reset-123").deliver(
            recipient="person@example.com",
            content="Body",
            media=None,
        )
    except RuntimeError as exc:
        assert "HTTP 401" in str(exc)
        assert "test-api-key" not in str(exc)
    else:
        raise AssertionError("Resend provider should reject an HTTP 401 response")

@pytest.fixture
def extended_resend(monkeypatch):
    from fastapi.testclient import TestClient
    from notification_api.main import app

    monkeypatch.setattr(notification_settings, "RESEND_API_KEY", "synthetic-provider-key")
    monkeypatch.setattr(notification_settings, "NOTIFICATION_INTERNAL_SERVICE_KEY", "synthetic-service-key")
    headers = {"X-Rubrica-Service": "auth_api", "X-Rubrica-Service-Key": "synthetic-service-key"}
    payload = {
        "recipient": "qa@example.test", "subject": "Account verification",
        "content": "Synthetic body", "idempotency_key": "verification-qa-123",
    }
    with TestClient(app, raise_server_exceptions=False) as http:
        def send(service=None):
            return http.post(
                "/internal/providers/resend/emails", json=payload,
                headers=headers | ({"X-Rubrica-Service": service} if service else {}),
            )
        yield send


def test_qa400_dn_01_resend_retry_after_timeout_reuses_provider_key(extended_resend, monkeypatch):
    from io import BytesIO

    calls = []

    def deliver(request, timeout):
        calls.append((request.get_header("Idempotency-key"), orjson.loads(request.data), timeout))
        if len(calls) == 1:
            raise TimeoutError("synthetic provider timeout")
        return BytesIO(b'{"id":"test-delivery"}')

    monkeypatch.setattr("notification_api.modules.messaging.domains.resend.resend_service.urlopen", deliver)
    initial = extended_resend()
    retry = extended_resend()
    assert initial.status_code == 502
    assert retry.status_code == 202 and retry.json()["delivery_id"] == "test-delivery"
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0][0] == "verification-qa-123"
    assert calls[0][1]["to"] == ["qa@example.test"]


def test_qa400_dn_02_resend_rejects_an_unapproved_service_even_with_a_matching_key(extended_resend, monkeypatch):
    def unwarranted(*_args, **_kwargs):
        pytest.fail("Unauthorized service reached the provider")

    monkeypatch.setattr("notification_api.modules.messaging.domains.resend.resend_service.urlopen", unwarranted)
    response = extended_resend(service="unrelated_service")
    assert response.status_code == 403
    assert response.json()["error"]["message"] == "Service authentication failed"


def test_qa400_dn_03_resend_missing_configuration_stops_before_transport(extended_resend, monkeypatch):
    monkeypatch.setattr(notification_settings, "RESEND_API_KEY", None)

    def unwarranted(*_args, **_kwargs):
        pytest.fail("Missing configuration reached the provider")

    monkeypatch.setattr("notification_api.modules.messaging.domains.resend.resend_service.urlopen", unwarranted)
    response = extended_resend()
    assert response.status_code == 502
    assert response.json()["error"]["message"] == "Email delivery is temporarily unavailable"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"synthetic non-JSON body", id="qa400-dn-04-provider-response-invalid-json"),
        pytest.param(b'{"status":"queued"}', id="qa400-dn-05-provider-response-without-receipt"),
    ],
)
def test_extended_resend_never_accepts_an_invalid_provider_response(extended_resend, monkeypatch, body):
    from io import BytesIO

    monkeypatch.setattr(
        "notification_api.modules.messaging.domains.resend.resend_service.urlopen",
        lambda *_args, **_kwargs: BytesIO(body),
    )
    response = extended_resend()
    assert response.status_code == 502
    assert response.json()["error"]["message"] == "Email delivery is temporarily unavailable"


def test_qa400_dn_06_resend_http_error_does_not_leak_provider_body(extended_resend, monkeypatch):
    from io import BytesIO

    def reject(request, _timeout=None, **_kwargs):
        raise HTTPError(
            url=request.full_url, code=429, msg="Rate limit", hdrs=None,
            fp=BytesIO(b'{"message":"synthetic private provider detail"}'),
        )

    monkeypatch.setattr("notification_api.modules.messaging.domains.resend.resend_service.urlopen", reject)
    failed = extended_resend()
    assert failed.status_code == 502
    assert failed.json()["error"]["message"] == "Email delivery is temporarily unavailable"
    assert "private provider detail" not in failed.text
