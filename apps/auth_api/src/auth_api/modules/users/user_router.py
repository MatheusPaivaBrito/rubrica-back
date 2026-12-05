from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from auth_api.infrastructure.database.connection import SessionLocal
from auth_api.modules.access_control.access_control_entity import UserRoleEntity
from auth_api.modules.access_control.access_control_service import (
    access_control_service,
)
from auth_api.modules.sessions.session_router import require_authenticated_session, require_mfa_session
from auth_api.modules.sessions.session_schema import SessionRead
from auth_api.modules.users.passwords import hash_password
from auth_api.modules.users.user_entity import UserEntity
from auth_api.modules.users.user_identifier_entity import UserIdentifierEntity
from auth_api.modules.users.user_identifier_service import InvalidIdentifierError, add_identifier, validate_identifier, validate_personal_identifier
from hmac import compare_digest, new as hmac_new
from pydantic import BaseModel, Field, field_validator
from shared_kernel.localization import normalize_country_code
from uuid import UUID
from auth_api.modules.users.user_schema import (
    UserCreate,
    UserIdentifierRead,
    UserIdentitySummary,
    UserPreferencesUpdate,
    UserRead,
)
from auth_api.modules.accounts.account_schema import IdentityDocumentType, InternalMemberInvitation, InternalMemberInvitationResult, InternalSignerInvitation
from auth_api.modules.accounts.account_service import AccountConflictError, account_service
from auth_api.modules.accounts.notification_client import AccountEmailDeliveryError


router = APIRouter(prefix="/users", tags=["users - command"])


class InternalIdentityMatch(BaseModel):
    email: str
    identifier_type: str
    identifier: str


class InternalUserResolve(BaseModel):
    user_id: UUID
    email: str


class InternalProfileLookup(BaseModel):
    user_ids: list[UUID] = Field(min_length=1, max_length=100)


class InternalSigningProfile(InternalUserResolve):
    name: str | None = None


@router.post("/internal/invite", response_model=InternalMemberInvitationResult, include_in_schema=False)
async def internal_member_invite(
    payload: InternalMemberInvitation,
    x_rubrica_service: str | None = Header(default=None),
    x_rubrica_service_key: str | None = Header(default=None),
) -> InternalMemberInvitationResult:
    from auth_api.infrastructure.settings import settings
    from shared_kernel.security.service_tokens import verify_service_token
    if x_rubrica_service != "core_api" or not settings.CORE_INTERNAL_SERVICE_KEY or not verify_service_token(x_rubrica_service_key or "", settings.CORE_INTERNAL_SERVICE_KEY):
        raise HTTPException(status_code=403, detail="Service authentication failed")
    try:
        return account_service.invite_member(payload)
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="E-mail or identity document is already registered") from exc
    except (AccountConflictError, AccountEmailDeliveryError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/internal/invite-signer", response_model=InternalMemberInvitationResult, include_in_schema=False)
async def internal_signer_invite(
    payload: InternalSignerInvitation,
    x_rubrica_service: str | None = Header(default=None),
    x_rubrica_service_key: str | None = Header(default=None),
) -> InternalMemberInvitationResult:
    from auth_api.infrastructure.settings import settings
    from shared_kernel.security.service_tokens import verify_service_token
    if x_rubrica_service != "core_api" or not settings.CORE_INTERNAL_SERVICE_KEY or not verify_service_token(x_rubrica_service_key or "", settings.CORE_INTERNAL_SERVICE_KEY):
        raise HTTPException(status_code=403, detail="Service authentication failed")
    try:
        return account_service.invite_signer(payload)
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="E-mail or identity document is already registered") from exc
    except (AccountConflictError, AccountEmailDeliveryError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/internal/resolve", response_model=InternalUserResolve, include_in_schema=False)
async def internal_user_resolve(
    email: str,
    x_rubrica_service: str | None = Header(default=None),
    x_rubrica_service_key: str | None = Header(default=None),
) -> InternalUserResolve:
    from auth_api.infrastructure.settings import settings
    from shared_kernel.security.service_tokens import verify_service_token

    if (
        x_rubrica_service != "core_api"
        or not settings.CORE_INTERNAL_SERVICE_KEY
        or not verify_service_token(x_rubrica_service_key or "", settings.CORE_INTERNAL_SERVICE_KEY)
    ):
        raise HTTPException(status_code=403, detail="Service authentication failed")
    normalized = email.strip().lower()
    with SessionLocal() as database:
        user = database.scalar(
            select(UserEntity).where(
                UserEntity.email == normalized,
                UserEntity.deleted_at.is_(None),
                UserEntity.is_active.is_(True),
            )
        )
        if user is None:
            raise HTTPException(status_code=404, detail="User not found")
        return InternalUserResolve(user_id=user.id, email=user.email)


@router.post("/internal/signing-profiles", response_model=list[InternalSigningProfile], include_in_schema=False)
def internal_signing_profiles(
    payload: InternalProfileLookup,
    x_rubrica_service: str | None = Header(default=None),
    x_rubrica_service_key: str | None = Header(default=None),
) -> list[InternalSigningProfile]:
    from auth_api.infrastructure.settings import settings
    from shared_kernel.security.service_tokens import verify_service_token

    if (
        x_rubrica_service != "core_api"
        or not settings.CORE_INTERNAL_SERVICE_KEY
        or not verify_service_token(x_rubrica_service_key or "", settings.CORE_INTERNAL_SERVICE_KEY)
    ):
        raise HTTPException(status_code=403, detail="Service authentication failed")
    with SessionLocal() as database:
        users = database.scalars(select(UserEntity).where(
            UserEntity.id.in_(payload.user_ids),
            UserEntity.deleted_at.is_(None),
            UserEntity.is_active.is_(True),
            UserEntity.email_verified.is_(True),
        ))
        return [InternalSigningProfile(user_id=user.id, email=user.email, name=user.name) for user in users]


@router.post("/internal/identity-match", include_in_schema=False)
async def internal_identity_match(
    payload: InternalIdentityMatch,
    x_rubrica_service: str | None = Header(default=None),
    x_rubrica_service_key: str | None = Header(default=None),
) -> dict[str, bool]:
    from auth_api.infrastructure.settings import settings
    from shared_kernel.security.service_tokens import verify_service_token

    if (
        x_rubrica_service != "core_api"
        or not settings.CORE_INTERNAL_SERVICE_KEY
        or not verify_service_token(x_rubrica_service_key or "", settings.CORE_INTERNAL_SERVICE_KEY)
    ):
        raise HTTPException(status_code=403, detail="Service authentication failed")
    if payload.identifier_type not in {"BR_CPF", "BR_CNPJ"}:
        return {"matches": False}
    try:
        normalized = validate_identifier(payload.identifier_type, payload.identifier)
    except ValueError:
        return {"matches": False}
    digest = hmac_new(settings.AUTH_IDENTITY_HMAC_KEY.encode(), normalized.encode(), "sha256").hexdigest()
    with SessionLocal() as database:
        identifiers = database.scalars(
            select(UserIdentifierEntity)
            .join(UserEntity, UserEntity.id == UserIdentifierEntity.user_id)
            .where(
                UserEntity.email == payload.email.strip().lower(),
                UserEntity.deleted_at.is_(None),
                UserEntity.is_active.is_(True),
                UserEntity.email_verified.is_(True),
                UserIdentifierEntity.deleted_at.is_(None),
                UserIdentifierEntity.identifier_type == payload.identifier_type,
                UserIdentifierEntity.issuing_country == "BR",
                UserIdentifierEntity.verification_status.notin_(("legacy", "needs_review")),
            )
        ).all()
        return {"matches": any(compare_digest(item.lookup_hmac, digest) for item in identifiers)}


@router.get("/internal/identity-summary", response_model=UserIdentitySummary, include_in_schema=False)
async def identity_summary(
    email: str,
    identifier_id: UUID | None = None,
    personal_only: bool = False,
    x_rubrica_service: str | None = Header(default=None),
    x_rubrica_service_key: str | None = Header(default=None),
) -> UserIdentitySummary:
    from auth_api.infrastructure.settings import settings
    from shared_kernel.security.service_tokens import verify_service_token

    if (
        x_rubrica_service != "core_api"
        or not settings.CORE_INTERNAL_SERVICE_KEY
        or not verify_service_token(
            x_rubrica_service_key or "", settings.CORE_INTERNAL_SERVICE_KEY
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Service authentication failed",
        )
    with SessionLocal() as database:
        user = database.scalar(
            select(UserEntity).where(
                UserEntity.email == email.strip().lower(),
                UserEntity.deleted_at.is_(None),
            )
        )
        if user is None:
            return UserIdentitySummary()
        account_status = "active" if user.is_active and user.email_verified else "pending"
        if account_status != "active":
            return UserIdentitySummary(account_status=account_status)
        identifiers = select(UserIdentifierEntity).where(
            UserIdentifierEntity.user_id == user.id,
            UserIdentifierEntity.deleted_at.is_(None),
            UserIdentifierEntity.verification_status.notin_(("legacy", "needs_review")),
        )
        if personal_only:
            identifiers = identifiers.where(UserIdentifierEntity.identifier_type != "BR_CNPJ")
        if identifier_id is not None:
            identifiers = identifiers.where(UserIdentifierEntity.id == identifier_id)
        order = [UserIdentifierEntity.created_at, UserIdentifierEntity.id]
        if user.preferred_identifier_id is not None:
            order.insert(0, (UserIdentifierEntity.id == user.preferred_identifier_id).desc())
        identifier = database.scalar(identifiers.order_by(*order).limit(1))
        if identifier is None:
            return UserIdentitySummary(account_status=account_status, name=user.name, country_code=user.country_code)
        return UserIdentitySummary(
            name=user.name,
            country_code=user.country_code,
            account_status=account_status,
            identifier_type=identifier.identifier_type,
            issuing_country=identifier.issuing_country,
            masked_display=identifier.masked_display,
        )


@router.get("/signers", response_model=list[UserRead], tags=["users - query"])
async def list_signers(
    session: SessionRead = Depends(require_authenticated_session),
) -> list[UserRead]:
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Global signer discovery was removed; invite a signer by e-mail",
    )

    # Kept temporarily for migration history; this branch is intentionally
    # unreachable until a tenant-scoped directory replaces it.
    with SessionLocal() as database:
        actor = database.scalar(
            select(UserEntity).where(UserEntity.email == session.subject).limit(1)
        )
        if actor is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        roles, _ = access_control_service.context_for_user(actor.id)
        if not ({"signature_admin", "signature_operator"} & set(roles)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Operator role is required",
            )
        rows = database.scalars(
            select(UserEntity)
            .join(UserRoleEntity, UserRoleEntity.user_id == UserEntity.id)
            .where(
                UserEntity.is_active.is_(True),
                UserEntity.deleted_at.is_(None),
                UserRoleEntity.role.in_(["signature_signer", "signature_admin"]),
            )
            .distinct()
            .order_by(UserEntity.name, UserEntity.email)
        ).all()
        return [
            UserRead(
                id=item.id,
                name=item.name or item.email,
                email=item.email,
                role="signature_signer",
                is_active=item.is_active,
                preferred_locale=item.preferred_locale,
            )
            for item in rows
        ]


@router.patch("/me/preferences", response_model=UserRead)
async def update_my_preferences(
    payload: UserPreferencesUpdate,
    session: SessionRead = Depends(require_mfa_session),
) -> UserRead:
    with SessionLocal.begin() as database:
        item = database.scalar(
            select(UserEntity).where(UserEntity.email == session.subject).limit(1)
        )
        if item is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        roles, _ = access_control_service.context_for_user(item.id)
        role = next(
            (candidate for candidate in roles if candidate.startswith("signature_")),
            "signature_signer",
        )
        item.preferred_locale = payload.preferred_locale
        database.flush()
        return UserRead(
            id=item.id,
            name=item.name or item.email,
            email=item.email,
            role=role,
            is_active=item.is_active,
            preferred_locale=item.preferred_locale,
        )


class PersonalProfile(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=180)
    country_code: str | None = None

    _normalize_country = field_validator("country_code", mode="before")(normalize_country_code)

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value):
        return value.strip() if isinstance(value, str) else value


@router.get("/me/personal-profile", response_model=PersonalProfile)
def personal_profile(session: SessionRead = Depends(require_mfa_session)):
    with SessionLocal() as db:
        user = db.scalar(select(UserEntity).filter_by(email=session.subject, is_active=True, email_verified=True, deleted_at=None))
        if user is None:
            raise HTTPException(status_code=403, detail="An active verified account is required")
        return PersonalProfile(name=user.name if user.name and len(user.name.strip()) >= 2 else None, country_code=user.country_code)


@router.patch("/me/personal-profile", response_model=PersonalProfile)
def complete_personal_profile(payload: PersonalProfile, session: SessionRead = Depends(require_mfa_session)):
    with SessionLocal.begin() as db:
        user = db.scalar(select(UserEntity).filter_by(email=session.subject, is_active=True, email_verified=True, deleted_at=None).with_for_update())
        if user is None:
            raise HTTPException(status_code=403, detail="An active verified account is required")
        if payload.name and len((user.name or "").strip()) < 2:
            user.name = payload.name
        if payload.country_code and not user.country_code:
            user.country_code = payload.country_code
        return PersonalProfile(name=user.name if user.name and len(user.name.strip()) >= 2 else None, country_code=user.country_code)


@router.get("/me/identifiers", response_model=list[UserIdentifierRead])
async def list_my_identifiers(
    session: SessionRead = Depends(require_mfa_session),
) -> list[UserIdentifierRead]:
    with SessionLocal() as database:
        user = database.scalar(
            select(UserEntity).where(
                UserEntity.email == session.subject,
                UserEntity.deleted_at.is_(None),
            )
        )
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        identifiers = database.scalars(
            select(UserIdentifierEntity)
            .where(
                UserIdentifierEntity.user_id == user.id,
                UserIdentifierEntity.deleted_at.is_(None),
            )
            .order_by(UserIdentifierEntity.created_at)
        ).all()
        return [
            UserIdentifierRead.model_validate(item, from_attributes=True).model_copy(
                update={"is_preferred": item.id == user.preferred_identifier_id}
            )
            for item in identifiers
        ]


@router.put("/me/identifiers/{identifier_id}/preferred", status_code=204, response_class=Response)
async def prefer_my_identifier(
    identifier_id: UUID, session: SessionRead = Depends(require_mfa_session),
) -> Response:
    with SessionLocal.begin() as database:
        user = database.scalar(select(UserEntity).join(
            UserIdentifierEntity, UserIdentifierEntity.user_id == UserEntity.id,
        ).where(
            UserEntity.email == session.subject,
            UserEntity.is_active.is_(True),
            UserEntity.email_verified.is_(True),
            UserEntity.deleted_at.is_(None),
            UserIdentifierEntity.id == identifier_id,
            UserIdentifierEntity.deleted_at.is_(None),
            UserIdentifierEntity.verification_status.notin_(("legacy", "needs_review")),
        ).with_for_update(of=UserEntity))
        if user is None:
            raise HTTPException(status_code=404, detail="Identity document not found")
        user.preferred_identifier_id = identifier_id
    return Response(status_code=204)


class AddMyIdentifier(BaseModel):
    issuing_country: str
    identifier_type: IdentityDocumentType
    value: str = Field(min_length=4, max_length=80)


@router.post("/me/identifiers", response_model=UserIdentifierRead, status_code=201)
async def add_my_identifier(
    payload: AddMyIdentifier, session: SessionRead = Depends(require_mfa_session),
) -> UserIdentifierRead:
    country = payload.issuing_country.strip().upper()
    try:
        validate_personal_identifier(payload.identifier_type, payload.value, issuing_country=country)
        with SessionLocal.begin() as database:
            user = database.scalar(select(UserEntity).where(
                UserEntity.email == session.subject,
                UserEntity.deleted_at.is_(None),
                UserEntity.is_active.is_(True),
                UserEntity.email_verified.is_(True),
            ))
            if user is None:
                raise HTTPException(status_code=403, detail="An active verified account is required")
            identifier = add_identifier(
                database, user_id=user.id, issuing_country=country,
                identifier_type=payload.identifier_type, value=payload.value,
            )
            database.flush()
            return UserIdentifierRead.model_validate(identifier, from_attributes=True)
    except InvalidIdentifierError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Identity document is already registered") from exc


@router.post("", response_model=UserRead, status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreate, session: SessionRead = Depends(require_authenticated_session)
) -> UserRead:
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Direct global user creation was removed; invite a signer by e-mail",
    )

    # Kept temporarily for migration history; this branch is intentionally
    # unreachable until tenant-scoped member invitations are implemented.
    with SessionLocal.begin() as database:
        actor = database.scalar(
            select(UserEntity).where(UserEntity.email == session.subject).limit(1)
        )
        if actor is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        roles, _ = access_control_service.context_for_user(actor.id)
        if "signature_admin" not in roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Administrator role is required",
            )
        item = UserEntity(
            name=payload.name.strip(),
            email=payload.email.lower(),
            password_hash=hash_password(payload.password),
            preferred_locale=payload.preferred_locale,
            email_verified=True,
            is_active=True,
        )
        database.add(item)
        try:
            database.flush()
        except IntegrityError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A user with this email already exists",
            ) from exc
        database.add(UserRoleEntity(user_id=item.id, role=payload.role))
        if (
            payload.identity_document_type
            and payload.identity_document_country
            and payload.identity_document_value
        ):
            add_identifier(
                database,
                user_id=item.id,
                issuing_country=payload.identity_document_country,
                identifier_type=payload.identity_document_type,
                value=payload.identity_document_value,
            )
            try:
                database.flush()
            except IntegrityError as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Identity document is already registered",
                ) from exc
        return UserRead(
            id=item.id,
            name=item.name or item.email,
            email=item.email,
            role=payload.role,
            is_active=item.is_active,
            preferred_locale=item.preferred_locale,
        )
