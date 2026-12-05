from base64 import urlsafe_b64encode
from hashlib import sha256
from hmac import new as hmac_new

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from auth_api.modules.accounts.account_schema import EmailVerification, InternalMemberInvitation, PublicRegistration
from auth_api.modules.users.user_identifier_service import (
    InvalidIdentifierError,
    masked_identifier,
    validate_personal_identifier,
)
from core_api.infrastructure.settings import settings
from core_api.modules.tenant.tenant_identity import protect_company_identifier
from shared_kernel.identity_documents import normalize_company_document


@pytest.mark.parametrize(("issuer", "kind", "value", "expected"), [
    ("BR", "BR_CPF", "529.982.247-25", "52998224725"),
    ("PT", "PT_NIF", "123 456 789", "123456789"),
    ("ES", "ES_DNI", "12345678z", "12345678Z"),
    ("ES", "ES_NIE", "x1234567l", "X1234567L"),
    ("JP", "RESIDENCE_CARD", "ab12345678cd", "AB12345678CD"),
    ("US", "PASSPORT", "AB1234567", "AB1234567"),
])
def test_personal_catalog_validates_authoritative_formats(issuer, kind, value, expected):
    assert validate_personal_identifier(kind, value, issuing_country=issuer) == expected


@pytest.mark.parametrize(("issuer", "kind", "value"), [
    ("JP", "BR_CPF", "52998224725"),
    ("BR", "ES_DNI", "12345678Z"),
    ("PT", "PT_NIF", "123456788"),
    ("ES", "ES_DNI", "12345678X"),
    ("ES", "ES_NIE", "X1234567A"),
    ("JP", "RESIDENCE_CARD", "AB1234567CD"),
    ("US", "TAX_ID", "123456789"),
    ("US", "DRIVER_LICENSE", "AB123456"),
    ("BR", "BR_CNPJ", "12.ABC.345/01DE-35"),
])
def test_wrong_issuer_invalid_check_digit_and_excessive_personal_types_are_rejected(issuer, kind, value):
    with pytest.raises(InvalidIdentifierError):
        validate_personal_identifier(kind, value, issuing_country=issuer)


@pytest.mark.parametrize(("country", "value", "expected"), [
    ("BR", "11.222.333/0001-81", "11222333000181"),
    ("BR", "12.abc.345/01de-35", "12ABC34501DE35"),
    ("PT", "501 964 843", "501964843"),
    ("ES", "B12345674", "B12345674"),
    ("JP", "8700110005901", "8700110005901"),
    ("US", "12-3456789", "123456789"),
])
def test_company_value_is_encrypted_and_can_be_recognized_by_canonical_lookup(country, value, expected):
    assert normalize_company_document(country, value) == expected
    protected, lookup, mask = protect_company_identifier(country, value)
    next_protected, next_lookup, next_mask = protect_company_identifier(country, expected)
    key = urlsafe_b64encode(sha256(settings.TENANT_IDENTITY_ENCRYPTION_KEY.encode()).digest())
    assert Fernet(key).decrypt(protected.encode()).decode() == expected
    assert protected != next_protected and lookup == next_lookup and mask == next_mask
    assert expected not in mask and expected not in lookup
    if country == "BR":
        assert lookup == hmac_new(settings.TENANT_IDENTITY_HMAC_KEY.encode(), expected.encode(), sha256).hexdigest()


@pytest.mark.parametrize(("country", "value"), [
    ("BR", "12.ABC.345/01DE-36"), ("BR", "12.ABC.345/01DE-XY"),
    ("PT", "501964842"), ("ES", "B12345675"), ("JP", "9700110005901"),
    ("US", "12-345678"), ("US", "00-0000000"), ("US", "11.222.333/0001-81"),
])
def test_rejects_company_numbers_that_fail_the_jurisdiction_rule(country, value):
    with pytest.raises(ValueError):
        normalize_company_document(country, value)


def test_validating_another_country_of_residence_keeps_the_document_issuer():
    fields = dict(name="Synthetic Person", email="person@example.local", country_code="JP",
                  identity_document_type="BR_CPF", identity_document_country="BR",
                  identity_document_value="529.982.247-25")
    assert PublicRegistration(**fields).identity_document_country == "BR"
    fields["identity_document_country"] = "JP"
    with pytest.raises(ValidationError, match="issuing country do not match"):
        PublicRegistration(**fields)


@pytest.mark.parametrize("schema", [InternalMemberInvitation, EmailVerification])
def test_invitation_and_activation_validate_issuer(schema):
    fields = dict(identity_document_type="ES_NIE", identity_document_country=" es ", identity_document_value="X1234567L")
    if schema is InternalMemberInvitation:
        fields.update(name="Synthetic Person", email="person@example.local")
    else:
        fields.update(token="x" * 32, new_password="Strong-Passw0rd", country_code="JP")
    assert schema(**fields).identity_document_country == "ES"
    with pytest.raises(ValidationError, match="issuing country do not match"):
        schema(**{**fields, "identity_document_country": "JP"})


def test_short_document_never_appears_in_full_in_a_mask():
    assert masked_identifier("A123") == "••••123"
