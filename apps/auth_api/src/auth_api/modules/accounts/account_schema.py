from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from auth_api.modules.users.passwords import validate_password_length

from shared_kernel.localization import (
    SupportedLocale,
    normalize_country_code,
    normalize_locale,
)
from auth_api.modules.users.user_identifier_service import (
    IdentifierType,
    normalize_identifier_type,
    validate_identifier,
    validate_personal_identifier,
)


IdentityDocumentType = IdentifierType


def validate_new_password(value: str) -> str:
    validate_password_length(value)
    requirements = (
        any("A" <= character <= "Z" for character in value),
        any("a" <= character <= "z" for character in value),
        any("0" <= character <= "9" for character in value),
        any(not character.isalnum() and not character.isspace() for character in value),
    )
    if not all(requirements):
        raise ValueError(
            "password must contain an uppercase letter, a lowercase letter, "
            "a number, and a special character"
        )
    return value


class PublicRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=180)]
    email: str = Field(
        min_length=5, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
    )
    preferred_locale: SupportedLocale = "en"
    turnstile_token: str | None = Field(default=None, min_length=1, max_length=2048)
    return_url: str | None = Field(default=None, max_length=512, pattern=r"^/signing/[A-Za-z0-9_-]+$")
    country_code: str
    identity_document_type: IdentityDocumentType
    identity_document_country: str
    identity_document_value: str = Field(min_length=4, max_length=80)

    @field_validator("preferred_locale", mode="before")
    @classmethod
    def normalize_preferred_locale(cls, value: object) -> SupportedLocale:
        return normalize_locale(value)

    @field_validator("country_code", "identity_document_country", mode="before")
    @classmethod
    def normalize_registration_country(cls, value: object) -> str | None:
        return normalize_country_code(value)

    @field_validator("identity_document_type", mode="before")
    @classmethod
    def normalize_identity_type(cls, value: object) -> object:
        return normalize_identifier_type(str(value)) if value else value

    @model_validator(mode="after")
    def validate_identity_fields(self) -> "PublicRegistration":
        if self.identity_document_type == "BR_CNPJ":
            validate_identifier("BR_CNPJ", self.identity_document_value, issuing_country=self.identity_document_country)
            raise ValueError("A personal document is required to register an account")
        validate_personal_identifier(self.identity_document_type, self.identity_document_value, issuing_country=self.identity_document_country)
        return self


class AccountActionAccepted(BaseModel):
    accepted: bool = True


class InternalMemberInvitation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=180)]
    email: str = Field(min_length=5, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    identity_document_type: IdentityDocumentType
    identity_document_country: str
    identity_document_value: str = Field(min_length=4, max_length=80)
    preferred_locale: SupportedLocale = "pt-BR"

    @field_validator("preferred_locale", mode="before")
    @classmethod
    def normalize_invitation_locale(cls, value: object) -> SupportedLocale:
        return normalize_locale(value)

    @field_validator("identity_document_country", mode="before")
    @classmethod
    def normalize_invitation_country(cls, value: object) -> str:
        country = normalize_country_code(value)
        if not country:
            raise ValueError("The document issuing country is required")
        return country

    @model_validator(mode="after")
    def validate_invitation_identity(self) -> "InternalMemberInvitation":
        self.identity_document_type = normalize_identifier_type(self.identity_document_type)
        if self.identity_document_type == "BR_CNPJ":
            raise ValueError("A personal document is required for a member invitation")
        validate_personal_identifier(self.identity_document_type, self.identity_document_value, issuing_country=self.identity_document_country)
        return self


class InternalMemberInvitationResult(BaseModel):
    user_id: str
    email: str
    activation_sent: bool


class InternalSignerInvitation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=2, max_length=180)
    email: str = Field(min_length=5, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    preferred_locale: SupportedLocale = "pt-BR"

    @field_validator("preferred_locale", mode="before")
    @classmethod
    def normalize_signer_locale(cls, value: object) -> SupportedLocale:
        return normalize_locale(value)


class EmailVerification(BaseModel):
    token: str = Field(min_length=32, max_length=255)
    new_password: str = Field(min_length=8, max_length=128)
    identity_document_type: IdentityDocumentType | None = None
    identity_document_country: str | None = None
    identity_document_value: str | None = Field(default=None, min_length=4, max_length=80)

    country_code: str | None = None
    _normalize_country = field_validator("country_code", "identity_document_country", mode="before")(normalize_country_code)

    _validate_new_password = field_validator("new_password")(validate_new_password)

    @model_validator(mode="after")
    def validate_activation_identity(self) -> "EmailVerification":
        provided = (self.identity_document_type, self.identity_document_country, self.identity_document_value)
        if any(provided) and not all(provided):
            raise ValueError("identity document type, country, and value must be provided together")
        if self.identity_document_type and self.identity_document_value:
            self.identity_document_type = normalize_identifier_type(self.identity_document_type)
            validate_personal_identifier(self.identity_document_type, self.identity_document_value, issuing_country=self.identity_document_country or "")
        return self


class EmailVerificationRequest(BaseModel):
    email: str = Field(min_length=5, max_length=255)


class PasswordRecoveryRequest(EmailVerificationRequest):
    turnstile_token: str | None = Field(default=None, min_length=1, max_length=2048)
    return_url: str | None = Field(default=None, max_length=512, pattern=r"^/signing/[A-Za-z0-9_-]+$")


class PasswordReset(BaseModel):
    token: str = Field(min_length=32, max_length=255)
    new_password: str = Field(min_length=8, max_length=128)

    _validate_new_password = field_validator("new_password")(validate_new_password)
