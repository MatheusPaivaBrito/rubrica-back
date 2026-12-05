from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import urlencode

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from auth_api.infrastructure.database.connection import SessionLocal
from auth_api.infrastructure.settings import settings
from auth_api.modules.access_control.access_control_entity import UserRoleEntity
from auth_api.modules.accounts.account_schema import InternalMemberInvitation, InternalMemberInvitationResult, PublicRegistration
from auth_api.modules.accounts.tenant_client import provision_account_tenant
from auth_api.modules.accounts.notification_client import request_account_email
from auth_api.modules.users.passwords import hash_password
from auth_api.modules.users.user_entity import AccountTokenEntity, UserEntity
from auth_api.modules.users.user_identifier_entity import UserIdentifierEntity
from auth_api.modules.users.user_identifier_service import add_identifier
from shared_kernel.email_templates import (
    account_activation_email,
    password_recovery_email,
)
from shared_kernel.time.datetime_service import DateTimeService


class AccountConflictError(Exception):
    pass


class InvalidAccountTokenError(Exception):
    pass


class AccountService:
    def invite_member(self, payload: InternalMemberInvitation) -> InternalMemberInvitationResult:
        activation_sent = False
        with SessionLocal.begin() as database:
            user = self._user_by_email(database, payload.email)
            if user is None:
                user = UserEntity(
                    name=payload.name.strip(), email=payload.email.strip().lower(),
                    password_hash=hash_password(token_urlsafe(48)),
                    preferred_locale=payload.preferred_locale,
                    email_verified=False, is_active=False,
                )
                database.add(user)
                database.flush()
                database.add(UserRoleEntity(user_id=user.id, role="signature_operator"))
            if not user.is_active and len((user.name or "").strip()) < 2:
                user.name = payload.name
            if not user.is_active and not database.scalar(select(UserIdentifierEntity.id).where(
                UserIdentifierEntity.user_id == user.id,
                UserIdentifierEntity.identifier_type != "BR_CNPJ",
                UserIdentifierEntity.verification_status.notin_(("legacy", "needs_review")),
                UserIdentifierEntity.deleted_at.is_(None),
            ).limit(1)):
                add_identifier(
                    database, user_id=user.id,
                    issuing_country=payload.identity_document_country,
                    identifier_type=payload.identity_document_type,
                    value=payload.identity_document_value,
                )
                database.flush()
            if not user.is_active:
                token = self._issue_token(database, user, "verify_member_email", settings.AUTH_EMAIL_VERIFICATION_TTL_SECONDS)
                activation_sent = True
            else:
                token = None
        if token:
            self._send_verification(user.email, token, name=user.name, locale=user.preferred_locale, country_required=not user.country_code)
        return InternalMemberInvitationResult(user_id=str(user.id), email=user.email, activation_sent=activation_sent)

    def register(self, payload: PublicRegistration) -> None:
        with SessionLocal.begin() as database:
            user = UserEntity(
                name=payload.name.strip(),
                email=payload.email.strip().lower(),
                country_code=payload.country_code,
                # A non-recoverable placeholder preserves the non-null database
                # invariant until the e-mail owner chooses the initial password.
                password_hash=hash_password(token_urlsafe(48)),
                preferred_locale=payload.preferred_locale,
                email_verified=False,
                is_active=False,
            )
            database.add(user)
            try:
                database.flush()
            except IntegrityError as exc:
                raise AccountConflictError from exc
            database.add(UserRoleEntity(user_id=user.id, role="signature_admin"))
            if (
                payload.identity_document_type
                and payload.identity_document_country
                and payload.identity_document_value
            ):
                add_identifier(
                    database,
                    user_id=user.id,
                    issuing_country=payload.identity_document_country,
                    identifier_type=payload.identity_document_type,
                    value=payload.identity_document_value,
                )
                try:
                    database.flush()
                except IntegrityError as exc:
                    raise AccountConflictError from exc
            token = self._issue_token(
                database,
                user,
                "verify_email",
                settings.AUTH_EMAIL_VERIFICATION_TTL_SECONDS,
            )
            provision_account_tenant(payload, user.id)
            self._send_verification(
                user.email,
                token,
                payload.return_url,
                name=user.name,
                locale=user.preferred_locale,
            )

    def request_email_verification(self, email: str) -> None:
        with SessionLocal.begin() as database:
            user = self._user_by_email(database, email)
            if user is None or user.email_verified:
                return
            prior_purpose = database.scalar(select(AccountTokenEntity.purpose).where(
                AccountTokenEntity.user_id == user.id,
                AccountTokenEntity.purpose.in_(("verify_email", "verify_member_email", "verify_signer_email")),
            ).order_by(AccountTokenEntity.created_at.desc()).limit(1)) or "verify_email"
            token = self._issue_token(database, user, prior_purpose, settings.AUTH_EMAIL_VERIFICATION_TTL_SECONDS)
        self._send_verification(
            user.email, token, name=user.name, locale=user.preferred_locale,
            country_required=prior_purpose in {"verify_member_email", "verify_signer_email"} and not user.country_code,
            identity_required=prior_purpose == "verify_signer_email",
        )

    def invite_signer(self, payload) -> InternalMemberInvitationResult:
        with SessionLocal.begin() as database:
            user = self._user_by_email(database, payload.email)
            if user is not None and user.is_active:
                return InternalMemberInvitationResult(user_id=str(user.id), email=user.email, activation_sent=False)
            if user is None:
                user = UserEntity(
                    name=payload.name.strip(), email=payload.email.strip().lower(),
                    password_hash=hash_password(token_urlsafe(48)),
                    preferred_locale=payload.preferred_locale,
                    email_verified=False, is_active=False,
                )
                database.add(user)
                database.flush()
                database.add(UserRoleEntity(user_id=user.id, role="signature_operator"))
            token = self._issue_token(database, user, "verify_signer_email", settings.AUTH_EMAIL_VERIFICATION_TTL_SECONDS)
        self._send_verification(user.email, token, name=user.name, locale=user.preferred_locale, identity_required=True, country_required=not user.country_code)
        return InternalMemberInvitationResult(user_id=str(user.id), email=user.email, activation_sent=True)

    def verify_email(self, raw_token: str, new_password: str, *, identity_document_type: str | None = None, identity_document_country: str | None = None, identity_document_value: str | None = None, country_code: str | None = None) -> None:
        with SessionLocal.begin() as database:
            token = self._consume_token(database, raw_token, ("verify_email", "verify_signer_email", "verify_member_email"))
            user = database.get(UserEntity, token.user_id)
            if user is None:
                raise InvalidAccountTokenError
            if token.purpose == "verify_signer_email":
                if not identity_document_type or not identity_document_country or not identity_document_value:
                    raise AccountConflictError("A personal identity document is required to activate a signer account")
                # Older activation links only supplied the issuing country.
                country_code = country_code or identity_document_country
                existing_document = database.scalar(select(UserIdentifierEntity.id).where(
                    UserIdentifierEntity.user_id == user.id,
                    UserIdentifierEntity.identifier_type != "BR_CNPJ",
                    UserIdentifierEntity.verification_status.notin_(("legacy", "needs_review")),
                    UserIdentifierEntity.deleted_at.is_(None),
                ).limit(1))
                if not existing_document:
                    add_identifier(database, user_id=user.id, issuing_country=identity_document_country, identifier_type=identity_document_type, value=identity_document_value)
            if token.purpose == "verify_member_email":
                if not (user.country_code or country_code):
                    raise AccountConflictError("Account country is required for activation")
                if not database.scalar(select(UserIdentifierEntity.id).where(
                    UserIdentifierEntity.user_id == user.id,
                    UserIdentifierEntity.identifier_type != "BR_CNPJ",
                    UserIdentifierEntity.verification_status.notin_(("legacy", "needs_review")),
                    UserIdentifierEntity.deleted_at.is_(None),
                ).limit(1)):
                    raise AccountConflictError("Personal identity document is required for activation")
            if country_code and not user.country_code:
                user.country_code = country_code
            user.password_hash = hash_password(new_password)
            user.email_verified = True
            user.is_active = True
            user.token_version += 1

    def request_password_recovery(self, email: str, return_url: str | None = None) -> None:
        with SessionLocal.begin() as database:
            user = self._user_by_email(database, email, lock=True)
            if user is None or not user.is_active:
                return
            token = self._issue_token(
                database,
                user,
                "reset_password",
                settings.AUTH_PASSWORD_RESET_TTL_SECONDS,
            )
        query = urlencode({"token": token, **({"returnUrl": return_url} if return_url else {})})
        url = f"{settings.AUTH_PUBLIC_WEB_URL.rstrip('/')}/reset-password?{query}"
        request_account_email(
            recipient=user.email,
            email=password_recovery_email(
                name=user.name,
                action_url=url,
                locale=user.preferred_locale,
                public_url=settings.AUTH_PUBLIC_WEB_URL,
            ),
            idempotency_key=f"password-reset:{self._digest(token)}",
        )

    def reset_password(self, raw_token: str, new_password: str) -> None:
        with SessionLocal.begin() as database:
            # Recovery issuance and consumption must acquire the user before touching its tokens.
            user = database.scalar(
                select(UserEntity)
                .join(AccountTokenEntity, AccountTokenEntity.user_id == UserEntity.id)
                .where(
                    AccountTokenEntity.token_hash == self._digest(raw_token),
                    AccountTokenEntity.purpose == "reset_password",
                    UserEntity.is_active.is_(True),
                    UserEntity.deleted_at.is_(None),
                )
                .with_for_update(of=UserEntity)
            )
            if user is None:
                raise InvalidAccountTokenError
            self._consume_token(database, raw_token, "reset_password")
            user.password_hash = hash_password(new_password)
            user.token_version += 1

    def _send_verification(
        self,
        email: str,
        token: str,
        return_url: str | None = None,
        *,
        name: str | None = None,
        locale: str = "en",
        identity_required: bool = False,
        country_required: bool = False,
    ) -> None:
        query = urlencode({"token": token, **({"returnUrl": return_url} if return_url else {}), **({"identity": "required"} if identity_required else {}), **({"country": "required"} if country_required else {})})
        url = f"{settings.AUTH_PUBLIC_WEB_URL.rstrip('/')}/verify-email?{query}"
        request_account_email(
            recipient=email,
            email=account_activation_email(
                name=name,
                action_url=url,
                locale=locale,
                public_url=settings.AUTH_PUBLIC_WEB_URL,
            ),
            idempotency_key=f"email-verification:{self._digest(token)}",
        )

    @staticmethod
    def _issue_token(database, user: UserEntity, purpose: str, ttl_seconds: int) -> str:
        database.execute(
            update(AccountTokenEntity)
            .where(
                AccountTokenEntity.user_id == user.id,
                AccountTokenEntity.purpose == purpose,
                AccountTokenEntity.consumed_at.is_(None),
            )
            .values(consumed_at=DateTimeService.utc_now())
        )
        raw_token = token_urlsafe(48)
        database.add(
            AccountTokenEntity(
                user_id=user.id,
                purpose=purpose,
                token_hash=AccountService._digest(raw_token),
                expires_at=DateTimeService.utc_now() + timedelta(seconds=ttl_seconds),
            )
        )
        return raw_token

    @staticmethod
    def _consume_token(database, raw_token: str, purpose: str | tuple[str, ...]) -> AccountTokenEntity:
        purposes = (purpose,) if isinstance(purpose, str) else purpose
        token = database.scalar(
            select(AccountTokenEntity)
            .where(
                AccountTokenEntity.token_hash == AccountService._digest(raw_token),
                AccountTokenEntity.purpose.in_(purposes),
                AccountTokenEntity.consumed_at.is_(None),
                AccountTokenEntity.expires_at > DateTimeService.utc_now(),
                AccountTokenEntity.deleted_at.is_(None),
            )
            .with_for_update()
        )
        if token is None:
            raise InvalidAccountTokenError
        token.consumed_at = DateTimeService.utc_now()
        return token

    @staticmethod
    def _user_by_email(database, email: str, *, lock: bool = False) -> UserEntity | None:
        statement = (
            select(UserEntity)
            .where(
                UserEntity.email == email.strip().lower(),
                UserEntity.deleted_at.is_(None),
            )
            .limit(1)
        )
        return database.scalar(statement.with_for_update() if lock else statement)

    @staticmethod
    def _digest(value: str) -> str:
        return sha256(value.encode("utf-8")).hexdigest()


account_service = AccountService()
