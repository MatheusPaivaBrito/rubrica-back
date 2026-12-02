from uuid import UUID
from dataclasses import dataclass

import httpx

from core_api.infrastructure.settings import settings


@dataclass(frozen=True)
class IdentitySummary:
    name: str | None = None
    country_code: str | None = None
    account_status: str | None = None
    identifier_type: str | None = None
    issuing_country: str | None = None
    masked_display: str | None = None


def identity_summary(email: str, identifier_id: UUID | None = None, *, personal_only: bool = False) -> IdentitySummary:
    params = {"email": email.strip().lower()}
    if identifier_id is not None:
        params["identifier_id"] = str(identifier_id)
    if personal_only:
        params["personal_only"] = "true"
    try:
        response = httpx.get(
            f"{settings.AUTH_API_URL.rstrip('/')}/users/internal/identity-summary",
            params=params,
            headers={
                "X-Rubrica-Service": "core_api",
                "X-Rubrica-Service-Key": settings.CORE_INTERNAL_SERVICE_KEY,
            },
            timeout=5.0,
        )
        response.raise_for_status()
        payload = response.json()
        return IdentitySummary(
            name=payload.get("name"),
            country_code=payload.get("country_code"),
            account_status=payload.get("account_status"),
            identifier_type=payload.get("identifier_type"),
            issuing_country=payload.get("issuing_country"),
            masked_display=payload.get("masked_display"),
        )
    except (httpx.HTTPError, ValueError, AttributeError):
        if personal_only:
            raise
        return IdentitySummary()


def identity_matches_certificate(email: str, identifier_type: str, identifier: str) -> bool:
    try:
        response = httpx.post(
            f"{settings.AUTH_API_URL.rstrip('/')}/users/internal/identity-match",
            json={"email": email.strip().lower(), "identifier_type": identifier_type, "identifier": identifier},
            headers={
                "X-Rubrica-Service": "core_api",
                "X-Rubrica-Service-Key": settings.CORE_INTERNAL_SERVICE_KEY,
            },
            timeout=5.0,
        )
        response.raise_for_status()
        return response.json().get("matches") is True
    except (httpx.HTTPError, ValueError, AttributeError):
        return False
