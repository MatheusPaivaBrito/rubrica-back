import json
from typing import Any, Mapping
from uuid import uuid4

from core_api.modules.billing.providers.protocol import (
    ProviderBusinessIdentity,
    ProviderCustomer,
    ProviderSession,
    ProviderSubscriptionChange,
)


class FakeBillingProvider:
    """Local provider for exercising billing screens without external charges."""

    def create_customer(
        self,
        *,
        email: str,
        name: str,
        metadata: Mapping[str, str],
    ) -> ProviderCustomer:
        return ProviderCustomer(id=f"fake_customer_{uuid4()}")

    def create_checkout_session(
        self,
        *,
        customer_id: str,
        price_id: str,
        product_code: str,
        tenant_id: str,
        success_url: str,
        cancel_url: str,
    ) -> ProviderSession:
        return ProviderSession(url=success_url)

    def create_portal_session(
        self,
        *,
        customer_id: str,
        return_url: str,
        subscription_id: str | None = None,
        completion_url: str | None = None,
        price_id: str | None = None,
        update_card: bool = False,
    ) -> ProviderSession:
        return ProviderSession(url=return_url)

    def retrieve_subscription(self, subscription_id: str) -> Mapping[str, Any]:
        return {
            "id": subscription_id,
            "status": "active",
            "metadata": {"product_code": "rubrica_base"},
        }

    def update_subscription_seats(self, **_kwargs) -> ProviderSubscriptionChange:
        return ProviderSubscriptionChange(invoice_id="in_fake_seat_change")

    def retrieve_customer_business_identity(
        self, customer_id: str
    ) -> ProviderBusinessIdentity:
        return ProviderBusinessIdentity(name=None, tax_ids=())

    def construct_webhook_event(
        self,
        *,
        payload: bytes,
        signature: str,
    ) -> Mapping[str, Any]:
        value = json.loads(payload)
        if not isinstance(value, dict):
            raise ValueError("Fake billing event must be a JSON object")
        return value
