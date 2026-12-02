from pydantic import BaseModel, Field

from shared_kernel.localization import SupportedLocale


class LoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=255)
    password: str = Field(min_length=8, max_length=128)
    turnstile_token: str | None = Field(default=None, min_length=1, max_length=2048)


class LoginResponse(BaseModel):
    access_token: str
    refresh_token: str
    session_id: str
    token_type: str = "bearer"


class BrowserLoginResponse(BaseModel):
    access_token: str
    session_id: str
    token_type: str = "bearer"


class MfaChallengeResponse(BaseModel):
    mfa_required: bool = True
    mfa_ticket: str
    expires_in: int


class MfaChallengeRequest(BaseModel):
    mfa_ticket: str = Field(min_length=32, max_length=255)
    code: str = Field(min_length=6, max_length=32)


class RefreshRequest(BaseModel):
    refresh_token: str | None = Field(default=None, min_length=20)


class SessionRead(BaseModel):
    session_id: str
    subject: str


class LogoutResponse(BaseModel):
    logged_out: bool = True


class AccountProfileDisplay(BaseModel):
    name: str | None = None
    document_type: str | None = None
    document_masked: str | None = None


class UiContextResponse(BaseModel):
    version: int = 2
    subject: str
    user_id: str | None = None
    email: str | None = None
    account_public_slug: str
    preferred_locale: SupportedLocale = "en"
    mfa_enabled: bool = False
    mfa_setup_required: bool = False
    roles: list[str] = Field(default_factory=lambda: ["project_user"])
    permission_keys: list[str]
    capability_hash: str
    account_profile: AccountProfileDisplay | None = None
