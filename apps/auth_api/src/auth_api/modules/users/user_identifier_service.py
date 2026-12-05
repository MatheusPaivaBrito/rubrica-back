from base64 import urlsafe_b64encode
from hashlib import sha256
from hmac import new as hmac_new
import re
from typing import Literal

from cryptography.fernet import Fernet

from auth_api.infrastructure.settings import settings
from auth_api.modules.users.user_identifier_entity import UserIdentifierEntity

from shared_kernel.identity_documents import (
    PERSONAL_DOCUMENT_COUNTRIES,
    PERSONAL_DOCUMENT_TYPES, normalize_brazilian_cnpj, valid_portuguese_tax_number, valid_spanish_personal_number,
)


IdentifierType = Literal[
    "BR_CPF",
    "BR_CNPJ",
    "PT_NIF",
    "PASSPORT",
    "NATIONAL_ID",
    "RESIDENCE_CARD",
    "DRIVER_LICENSE",
    "TAX_ID",
    "OTHER",
    "JP_MY_NUMBER",
    "ES_DNI",
    "ES_NIE",
]

ALIASES = {
    "passport": "PASSPORT",
    "national_id": "NATIONAL_ID",
    "residence_card": "RESIDENCE_CARD",
    "driver_license": "DRIVER_LICENSE",
    "tax_id": "TAX_ID",
    "other": "OTHER",
    "br_cpf": "BR_CPF",
    "br_cnpj": "BR_CNPJ",
    "pt_nif": "PT_NIF",
    "jp_my_number": "JP_MY_NUMBER",
}


class InvalidIdentifierError(ValueError):
    pass


def normalize_identifier_type(value: str) -> str:
    normalized = value.strip().lower()
    return ALIASES.get(normalized, value.strip().upper())


def normalize_identifier(value: str) -> str:
    return "".join(
        character for character in value.upper().strip() if character.isalnum()
    )


def validate_identifier(identifier_type: str, value: str, *, issuing_country: str | None = None) -> str:
    normalized_type = normalize_identifier_type(identifier_type)
    normalized = normalize_identifier(value)
    country = issuing_country.strip().upper() if issuing_country is not None else None
    if country is not None and not re.fullmatch(r"[A-Z]{2}", country):
        raise InvalidIdentifierError("Invalid issuing country")
    expected = PERSONAL_DOCUMENT_COUNTRIES.get(normalized_type)
    if country and expected and country != expected:
        raise InvalidIdentifierError("Document type and issuing country do not match")
    if normalized_type == "JP_MY_NUMBER" and not settings.AUTH_JP_MY_NUMBER_ENABLED:
        raise InvalidIdentifierError("JP My Number is not enabled")
    if normalized_type == "BR_CPF":
        if (
            len(normalized) != 11
            or not normalized.isascii() or not normalized.isdigit()
            or normalized == normalized[0] * 11
        ):
            raise InvalidIdentifierError("Invalid Brazilian CPF")
        for size in (9, 10):
            total = sum(
                int(digit) * weight
                for digit, weight in zip(
                    normalized[:size], range(size + 1, 1, -1), strict=True
                )
            )
            if (total * 10 % 11) % 10 != int(normalized[size]):
                raise InvalidIdentifierError("Invalid Brazilian CPF")
    elif normalized_type == "BR_CNPJ":
        try:
            return normalize_brazilian_cnpj(value)
        except ValueError as exc:
            raise InvalidIdentifierError(str(exc)) from exc
    elif normalized_type == "PT_NIF":
        if not valid_portuguese_tax_number(normalized):
            raise InvalidIdentifierError("Invalid Portuguese NIF")
    elif normalized_type in {"ES_DNI", "ES_NIE"}:
        if not valid_spanish_personal_number(normalized_type, normalized):
            raise InvalidIdentifierError("Invalid Spanish identity document")
    elif country == "JP" and normalized_type == "RESIDENCE_CARD":
        if not re.fullmatch(r"[A-Z0-9]{12}", normalized):
            raise InvalidIdentifierError("Invalid Japanese residence card format")
    elif not 4 <= len(normalized) <= 80:
        raise InvalidIdentifierError("Invalid identity document format")
    return normalized


def validate_personal_identifier(identifier_type: str, value: str, *, issuing_country: str) -> str:
    kind = normalize_identifier_type(identifier_type)
    country = issuing_country.strip().upper()
    normalized = validate_identifier(kind, value, issuing_country=country)
    if kind == "JP_MY_NUMBER" and settings.AUTH_JP_MY_NUMBER_ENABLED:
        return normalized
    if kind not in PERSONAL_DOCUMENT_TYPES.get(country, {"PASSPORT"}):
        raise InvalidIdentifierError("Personal document type is not accepted for the selected country")
    if kind == "PASSPORT" and not normalized.isascii():
        raise InvalidIdentifierError("Invalid passport number format")
    return normalized


def protect_identifier(value: str) -> tuple[str, str]:
    encryption_key = urlsafe_b64encode(
        sha256(settings.AUTH_IDENTITY_ENCRYPTION_KEY.encode("utf-8")).digest()
    )
    encrypted = Fernet(encryption_key).encrypt(value.encode("utf-8")).decode("ascii")
    lookup = hmac_new(
        settings.AUTH_IDENTITY_HMAC_KEY.encode("utf-8"),
        value.encode("utf-8"),
        "sha256",
    ).hexdigest()
    return encrypted, lookup


def masked_identifier(value: str) -> str:
    visible = value[-3:] if len(value) == 4 else value[-4:]
    return f"{'•' * max(len(value) - 4, 4)}{visible}"


def add_identifier(
    database, *, user_id, issuing_country: str, identifier_type: str, value: str
) -> UserIdentifierEntity:
    normalized_country = issuing_country.strip().upper()
    if (
        len(normalized_country) != 2
        or not normalized_country.isascii()
        or not normalized_country.isalpha()
    ):
        raise InvalidIdentifierError("Invalid issuing country")
    normalized_type = normalize_identifier_type(identifier_type)
    normalized = validate_identifier(normalized_type, value, issuing_country=normalized_country)
    encrypted, lookup = protect_identifier(normalized)
    item = UserIdentifierEntity(
        user_id=user_id,
        issuing_country=normalized_country,
        identifier_type=normalized_type,
        normalized_value_encrypted=encrypted,
        lookup_hmac=lookup,
        masked_display=masked_identifier(normalized),
        verification_status="format_valid",
        key_version=1,
    )
    database.add(item)
    return item
