import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID

from core_api.infrastructure.settings import settings
from core_api.modules.signature_request.workflow_service import WorkflowError


def resolve_auth_user(email: str) -> UUID:
    endpoint = f"{settings.AUTH_API_URL.rstrip('/')}/users/internal/resolve?{urlencode({'email': email})}"
    request = Request(
        endpoint,
        headers={
            "X-Rubrica-Service": "core_api",
            "X-Rubrica-Service-Key": settings.CORE_INTERNAL_SERVICE_KEY,
        },
    )
    try:
        with urlopen(request, timeout=3) as response:
            return UUID(json.loads(response.read())["user_id"])
    except HTTPError as exc:
        if exc.code == 404:
            raise WorkflowError("The invited user does not exist or is inactive", 422) from exc
        raise WorkflowError("Auth service is unavailable", 503) from exc
    except (URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise WorkflowError("Auth service is unavailable", 503) from exc


def resolve_signing_profiles(user_ids: list[UUID]) -> dict[UUID, tuple[str, str | None]]:
    endpoint = f"{settings.AUTH_API_URL.rstrip('/')}/users/internal/signing-profiles"
    profiles: dict[UUID, tuple[str, str | None]] = {}
    for index in range(0, len(user_ids), 100):
        batch = user_ids[index:index + 100]
        request = Request(
            endpoint,
            data=json.dumps({"user_ids": [str(user_id) for user_id in batch]}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Rubrica-Service": "core_api",
                "X-Rubrica-Service-Key": settings.CORE_INTERNAL_SERVICE_KEY,
            },
        )
        try:
            with urlopen(request, timeout=3) as response:
                for profile in json.loads(response.read()):
                    user_id = UUID(profile["user_id"])
                    if user_id in batch:
                        profiles[user_id] = (profile["email"], profile.get("name"))
        except (URLError, TimeoutError, ValueError, KeyError, TypeError) as exc:
            raise WorkflowError("Auth service is unavailable", 503) from exc
    return profiles


def invite_auth_user(*, name: str, email: str, document: str, locale: str, country: str, document_type: str | None = None) -> UUID:
    endpoint = f"{settings.AUTH_API_URL.rstrip('/')}/users/internal/invite"
    payload = json.dumps({
        "name": name, "email": email,
        "identity_document_type": document_type or ("BR_CPF" if country == "BR" else "PASSPORT"),
        "identity_document_country": country,
        "identity_document_value": document,
        "preferred_locale": locale,
    }).encode("utf-8")
    request = Request(endpoint, data=payload, method="POST", headers={
        "Content-Type": "application/json", "X-Rubrica-Service": "core_api",
        "X-Rubrica-Service-Key": settings.CORE_INTERNAL_SERVICE_KEY,
    })
    try:
        with urlopen(request, timeout=5) as response:
            return UUID(json.loads(response.read())["user_id"])
    except HTTPError as exc:
        detail = ""
        try:
            detail = str(json.loads(exc.read()).get("detail", ""))
        except (ValueError, json.JSONDecodeError):
            pass
        if exc.code in {409, 422}:
            raise WorkflowError(detail or "E-mail or identity document is already registered", exc.code) from exc
        raise WorkflowError("Auth invitation service is unavailable", 503) from exc
    except (URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise WorkflowError("Auth invitation service is unavailable", 503) from exc


def invite_signer_account(*, name: str, email: str, locale: str) -> bool:
    endpoint = f"{settings.AUTH_API_URL.rstrip('/')}/users/internal/invite-signer"
    payload = json.dumps({"name": name, "email": email, "preferred_locale": locale}).encode("utf-8")
    request = Request(endpoint, data=payload, method="POST", headers={
        "Content-Type": "application/json", "X-Rubrica-Service": "core_api",
        "X-Rubrica-Service-Key": settings.CORE_INTERNAL_SERVICE_KEY,
    })
    try:
        with urlopen(request, timeout=5) as response:
            return bool(json.loads(response.read()).get("activation_sent"))
    except HTTPError as exc:
        raise WorkflowError("Account invitation could not be sent", exc.code if exc.code < 500 else 503) from exc
    except (URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as exc:
        raise WorkflowError("Auth invitation service is unavailable", 503) from exc
