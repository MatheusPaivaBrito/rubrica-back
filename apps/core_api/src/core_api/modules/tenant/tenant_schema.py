from datetime import datetime
from uuid import UUID

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from shared_kernel.localization import (
    SupportedLocale,
    normalize_country_code,
    normalize_currency,
    normalize_locale,
    normalize_timezone,
)


class TenantCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    default_locale: SupportedLocale = "en"
    country_code: str | None = None
    timezone: str = "UTC"
    currency: str = "USD"

    @field_validator("default_locale", mode="before")
    @classmethod
    def normalize_default_locale(cls, value: object) -> SupportedLocale:
        return normalize_locale(value)

    @field_validator("country_code", mode="before")
    @classmethod
    def validate_country_code(cls, value: object) -> str | None:
        return normalize_country_code(value)

    @field_validator("timezone", mode="before")
    @classmethod
    def validate_timezone(cls, value: object) -> str:
        return normalize_timezone(value)

    @field_validator("currency", mode="before")
    @classmethod
    def validate_currency(cls, value: object) -> str:
        return normalize_currency(value)


class PersonalWorkspaceCreate(TenantCreate):
    name: str = "Personal"


class TenantRead(BaseModel):
    id: UUID
    name: str
    slug: str
    status: str
    role: str
    created_at: datetime
    default_locale: SupportedLocale
    country_code: str | None
    timezone: str
    currency: str
    kind: Literal["personal", "business"] = "personal"
    workspace_selectable: bool = False
    legal_name: str | None = None
    registration_country: str | None = None
    registration_type: str | None = None
    registration_masked: str | None = None
    registration_verification_status: str | None = None


class SuspendedTenantAccess(BaseModel):
    tenant_id: UUID
    tenant_name: str
    tenant_kind: Literal["personal", "business"]
    role: Literal["admin", "member", "auditor"]
    default_locale: SupportedLocale
    country_code: str | None
    currency: str


class TenantAccessState(BaseModel):
    active_tenant_count: int
    suspended_tenants: list[SuspendedTenantAccess]
    can_create_personal_tenant: bool


class TenantBusinessConversion(BaseModel):
    legal_name: str = Field(min_length=2, max_length=240)
    cnpj: str | None = Field(default=None, min_length=14, max_length=18)
    registration_country: Literal["BR", "US", "PT", "ES", "JP"] | None = None
    registration_value: str | None = Field(default=None, min_length=4, max_length=40)
    use_parent_registration: bool = False


class TenantPreferencesUpdate(BaseModel):
    default_locale: SupportedLocale
    country_code: str | None = None
    timezone: str
    currency: str

    @field_validator("default_locale", mode="before")
    @classmethod
    def normalize_default_locale(cls, value: object) -> SupportedLocale:
        return normalize_locale(value)

    @field_validator("country_code", mode="before")
    @classmethod
    def validate_country_code(cls, value: object) -> str | None:
        return normalize_country_code(value)

    @field_validator("timezone", mode="before")
    @classmethod
    def validate_timezone(cls, value: object) -> str:
        return normalize_timezone(value)

    @field_validator("currency", mode="before")
    @classmethod
    def validate_currency(cls, value: object) -> str:
        return normalize_currency(value)


class TenantMemberCreate(BaseModel):
    auth_user_id: str = Field(min_length=3, max_length=255)
    role: str = Field(default="member", pattern=r"^(admin|member|auditor)$")


class TenantMemberInvitation(BaseModel):
    name: str = Field(min_length=2, max_length=180)
    email: str = Field(min_length=5, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    document: str = Field(min_length=4, max_length=80)
    document_country: Literal["BR", "US", "PT", "ES", "JP"] | None = None
    document_type: Literal["BR_CPF", "PT_NIF", "PASSPORT", "ES_DNI", "ES_NIE", "RESIDENCE_CARD"] | None = None
    role: str = Field(default="member", pattern=r"^(member|auditor)$")


DocumentScope = Literal["own", "all", "since_joined"]


class TenantDocumentScopeUpdate(BaseModel):
    document_scope: DocumentScope | None = None
    sign_company_only: bool | None = None


class TenantMemberAccessUpdate(BaseModel):
    action: Literal["offboard", "restore", "fresh"]


class TenantMemberRead(BaseModel):
    id: UUID
    auth_user_id: str
    role: Literal["admin", "member", "auditor"]
    status: str
    joined_at: datetime | None = None
    document_scope: Literal["legacy", "own", "all", "since_joined"] = "own"
    sign_company_only: bool = True
    document_limit: int | None = None
    show_workspace_quota: bool = False
    stamp_access: Literal["default", "placement", "configure"] = "placement"
    edit_request_logo: bool = False
    edit_branch_logo: bool = False


class TenantProvision(BaseModel):
    owner_user_id: UUID | None = None
    owner_email: str = Field(
        min_length=5,
        max_length=255,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    )
    name: str = Field(min_length=2, max_length=180)
    default_locale: SupportedLocale = "en"
    country_code: str | None = None

    @field_validator("default_locale", mode="before")
    @classmethod
    def normalize_provision_locale(cls, value: object) -> SupportedLocale:
        return normalize_locale(value)

    @field_validator("country_code", mode="before")
    @classmethod
    def normalize_provision_country(cls, value: object) -> str | None:
        return normalize_country_code(value)


class TenantTeamUpdate(BaseModel):
    active_member_ids: list[UUID] = Field(min_length=1, max_length=1000)

    @field_validator("active_member_ids")
    @classmethod
    def unique_members(cls, value: list[UUID]) -> list[UUID]:
        if len(value) != len(set(value)):
            raise ValueError("Duplicate members")
        return value


class TenantSeatRosterUpdate(BaseModel):
    member_ids: list[UUID] = Field(min_length=1, max_length=1000)

    @field_validator("member_ids")
    @classmethod
    def unique_members(cls, value: list[UUID]) -> list[UUID]:
        if len(value) != len(set(value)):
            raise ValueError("Duplicate members")
        return value


class MemberDocumentQuotaUpdate(BaseModel):
    limit: int | None = Field(default=None, ge=0, le=1_000_000, strict=True)
    show_workspace_quota: bool


class TenantMemberRoleUpdate(BaseModel):
    document_quota: MemberDocumentQuotaUpdate | None = None
    role: Literal["admin", "member", "auditor"]
    document_scope: Literal["own", "all", "since_joined"] | None = None
    sign_company_only: bool | None = None
    stamp_access: Literal["default", "placement", "configure"] | None = None
    edit_request_logo: bool | None = None
    edit_branch_logo: bool | None = None


class WorkspaceClosureUpdate(BaseModel):
    requested: bool


class TenantTeamRead(BaseModel):
    closure_requested_at: datetime | None = None
    export_until: datetime | None = None
    members: list[TenantMemberRead]
    member_limit: int | None
    active_count: int
    requires_selection: bool
    can_manage: bool
    can_request_branch: bool = False
    organization_root: bool = False
    current_member_id: UUID
    current_seat_member_ids: list[UUID] = Field(default_factory=list)
    next_cycle_member_ids: list[UUID] = Field(default_factory=list)
    next_cycle_starts_at: datetime | None = None
    seat_roster_locked: bool = True
