from base64 import urlsafe_b64encode
from hashlib import sha256
from hmac import new as hmac_new

from cryptography.fernet import Fernet

from core_api.infrastructure.settings import settings


from shared_kernel.identity_documents import COMPANY_DOCUMENT_TYPES, normalize_company_document


class InvalidBusinessIdentifierError(ValueError):
    pass


def normalize_cnpj(value: str) -> str:
    try:
        return normalize_company_document("BR", value)
    except ValueError as exc:
        raise InvalidBusinessIdentifierError(str(exc)) from exc


def protect_company_identifier(country: str, value: str) -> tuple[str, str, str]:
    try:
        normalized = normalize_company_document(country, value)
    except ValueError as exc:
        raise InvalidBusinessIdentifierError(str(exc)) from exc
    encryption_key = urlsafe_b64encode(
        sha256(settings.TENANT_IDENTITY_ENCRYPTION_KEY.encode("utf-8")).digest()
    )
    encrypted = Fernet(encryption_key).encrypt(normalized.encode("utf-8")).decode("ascii")
    # Keep Brazilian lookup values compatible with existing records and seeds.
    lookup_value = normalized if country == "BR" else f"{country}:{COMPANY_DOCUMENT_TYPES[country]}:{normalized}"
    lookup = hmac_new(
        settings.TENANT_IDENTITY_HMAC_KEY.encode("utf-8"),
        lookup_value.encode("utf-8"),
        "sha256",
    ).hexdigest()
    masked = f"••.•••.•••/••••-{normalized[-2:]}" if country == "BR" else f"••••{normalized[-4:]}"
    return encrypted, lookup, masked


def protect_cnpj(value: str) -> tuple[str, str, str]:
    return protect_company_identifier("BR", value)
