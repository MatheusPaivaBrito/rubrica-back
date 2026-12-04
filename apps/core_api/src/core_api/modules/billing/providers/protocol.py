from dataclasses import dataclass
from typing import Any, Mapping, Protocol


class BillingProviderError(Exception):
    pass


class CheckoutConflictError(BillingProviderError):
    pass


class InvalidWebhookSignatureError(BillingProviderError):
    pass


@dataclass(frozen=True)
class ProviderCustomer:
    id: str


@dataclass(frozen=True)
class ProviderSession:
    url: str


@dataclass(frozen=True)
class ProviderSubscriptionChange:
    invoice_id: str


@dataclass(frozen=True)
class ProviderTaxId:
    id: str
    type: str
    value: str


@dataclass(frozen=True)
class ProviderBusinessIdentity:
    name: str | None
    tax_ids: tuple[ProviderTaxId, ...]


class BillingProvider(Protocol):
    def create_customer(
        self,
        *,
        email: str,
        name: str,
        metadata: Mapping[str, str],
    ) -> ProviderCustomer: ...

    def create_checkout_session(
        self,
        *,
        customer_id: str,
        price_id: str,
        product_code: str,
        tenant_id: str,
        success_url: str,
        cancel_url: str,
    ) -> ProviderSession: ...

    def create_portal_session(
        self,
        *,
        customer_id: str,
        return_url: str,
        subscription_id: str | None = None,
        completion_url: str | None = None,
        price_id: str | None = None,
        update_card: bool = False,
    ) -> ProviderSession: ...

    def retrieve_subscription(self, subscription_id: str) -> Mapping[str, Any]: ...

    def update_subscription_seats(
        self,
        *,
        subscription_id: str,
        product_code: str,
        billing_interval: str,
        base_price_id: str,
        seat_price_id: str,
        seat_price_ids: frozenset[str],
        additional_seats: int,
    ) -> ProviderSubscriptionChange: ...

    def retrieve_customer_business_identity(
        self, customer_id: str
    ) -> ProviderBusinessIdentity: ...

    def construct_webhook_event(
        self,
        *,
        payload: bytes,
        signature: str,
    ) -> Mapping[str, Any]: ...
