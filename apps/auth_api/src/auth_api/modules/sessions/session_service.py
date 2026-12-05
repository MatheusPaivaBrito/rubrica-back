from __future__ import annotations

import json
from hashlib import sha256
from secrets import token_urlsafe
from uuid import UUID

from redis import Redis
from sqlalchemy import select

from auth_api.infrastructure.database.connection import SessionLocal
from auth_api.infrastructure.settings import settings
from auth_api.modules.sessions.session_schema import (
    AccountProfileDisplay,
    LoginRequest,
    LoginResponse,
    MfaChallengeResponse,
    SessionRead,
    UiContextResponse,
)
from auth_api.modules.access_control.access_control_service import access_control_service
from auth_api.modules.mfa.mfa_service import mfa_service
from auth_api.modules.users.passwords import hash_password, verify_password
from auth_api.modules.users.user_entity import UserEntity
from auth_api.modules.users.user_identifier_entity import UserIdentifierEntity


_ROTATE_REFRESH_SCRIPT = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
local raw = redis.call('GET', KEYS[2])
if not raw then return 0 end
local current = cjson.decode(raw)
if current.refresh_key ~= KEYS[1] then return 0 end
redis.call('DEL', current.access_key, KEYS[1])
redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
redis.call('SET', KEYS[3], ARGV[1], 'EX', ARGV[4])
redis.call('SET', KEYS[4], ARGV[1], 'EX', ARGV[3])
redis.call('SET', KEYS[5], ARGV[1], 'EX', ARGV[3])
redis.call('SADD', KEYS[6], ARGV[1])
redis.call('EXPIRE', KEYS[6], ARGV[3])
return 1
"""

_INCREMENT_ATTEMPT_SCRIPT = """
if KEYS[2] and redis.call('EXISTS', KEYS[2]) == 0 then return 0 end
local attempts = redis.call('INCR', KEYS[1])
if redis.call('TTL', KEYS[1]) < 0 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
return attempts
"""
_DUMMY_PASSWORD_HASH = hash_password("rubrica-login-timing-placeholder")


class SessionService:
    def __init__(self) -> None:
        self._redis = Redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=1.0,
            socket_timeout=1.0,
        )

    def login(self, payload: LoginRequest) -> LoginResponse | MfaChallengeResponse | None:
        normalized_email = payload.email.strip().lower()
        rate_key = self._token_key("login-attempts", normalized_email)
        attempts = self._redis.eval(_INCREMENT_ATTEMPT_SCRIPT, 1, rate_key, 300)
        if attempts > 10:
            return None
        with SessionLocal() as database:
            user = database.scalar(
                select(UserEntity)
                .where(UserEntity.email == normalized_email, UserEntity.deleted_at.is_(None))
                .limit(1)
            )
            password_matches = verify_password(payload.password, user.password_hash if user else _DUMMY_PASSWORD_HASH)
            if not password_matches or not self._can_authenticate(user):
                return None
            self._redis.delete(rate_key)
            if settings.AUTH_MFA_REQUIRED and user.mfa_enabled:
                return self._create_mfa_challenge(user)
            return self._create_session(user)

    def complete_mfa_challenge(self, ticket: str, code: str) -> LoginResponse | None:
        challenge_key = self._token_key("mfa", ticket)
        attempt_key = self._token_key("mfa-attempts", ticket)
        raw_user_id = self._redis.get(challenge_key)
        if not raw_user_id:
            return None
        attempts = self._redis.eval(
            _INCREMENT_ATTEMPT_SCRIPT, 2, attempt_key, challenge_key,
            settings.AUTH_MFA_CHALLENGE_TTL_SECONDS,
        )
        if attempts == 0:
            return None
        if attempts > 5:
            self._redis.delete(challenge_key, attempt_key)
            return None
        with SessionLocal.begin() as database:
            user = database.scalar(
                select(UserEntity)
                .where(UserEntity.id == self._user_identifier(raw_user_id))
                .with_for_update()
            )
            if not self._can_authenticate(user) or not user.mfa_enabled:
                return None
            if self._redis.get(challenge_key) != raw_user_id:
                return None
            if not mfa_service.verify_user_code(database, user, code):
                mfa_service.audit(database, user, "mfa.challenge_failed")
                if attempts >= 5:
                    self._redis.delete(challenge_key, attempt_key)
                return None
            if self._redis.getdel(challenge_key) != raw_user_id:
                database.rollback()
                return None
            self._redis.delete(attempt_key)
            mfa_service.audit(database, user, "mfa.challenge_succeeded")
        return self._create_session(user)

    def refresh(self, refresh_token: str) -> LoginResponse | None:
        state = self._state_for_token("refresh", refresh_token)
        if state is None:
            used_session = self._redis.get(self._token_key("used-refresh", refresh_token))
            if used_session:
                reused_state = self._load_state(used_session)
                if reused_state is not None:
                    self._revoke_state(reused_state)
            return None
        if not self._user_is_active(state):
            self._revoke_state(state)
            return None
        access_token = self._new_token("access")
        next_refresh_token = self._new_token("refresh")
        next_state = {
            **state,
            "access_key": self._token_key("access", access_token),
            "refresh_key": self._token_key("refresh", next_refresh_token),
        }
        rotated = self._redis.eval(
            _ROTATE_REFRESH_SCRIPT,
            6,
            str(state["refresh_key"]),
            self._session_key(str(state["session_id"])),
            next_state["access_key"],
            next_state["refresh_key"],
            self._token_key("used-refresh", refresh_token),
            self._user_sessions_key(self._user_identifier(state["user_id"])),
            str(state["session_id"]),
            json.dumps(next_state),
            settings.AUTH_SESSION_TTL_SECONDS,
            settings.AUTH_ACCESS_TTL_SECONDS,
        )
        if rotated != 1:
            return None
        return LoginResponse(access_token=access_token, refresh_token=next_refresh_token, session_id=str(state["session_id"]))

    def current_session(self, access_token: str) -> SessionRead | None:
        state = self._state_for_token("access", access_token)
        if state is None or not self._user_is_active(state):
            return None
        return SessionRead(session_id=state["session_id"], subject=state["subject"])

    def logout(self, access_token: str) -> bool:
        state = self._state_for_token("access", access_token)
        if state is None:
            return False
        self._revoke_state(state)
        return True

    def logout_all(self, access_token: str) -> bool:
        state = self._state_for_token("access", access_token)
        if state is None:
            return False
        session_keys = {self._user_sessions_key(self._user_identifier(state["user_id"]))}
        if str(state["user_id"]).isdigit():
            session_keys.add(self._user_sessions_key(str(state["user_id"])))
        session_ids = set().union(*(self._redis.smembers(key) for key in session_keys))
        for session_id in session_ids:
            stored = self._load_state(session_id)
            if stored is not None:
                self._revoke_state(stored)
        self._redis.delete(*session_keys)
        return True

    def allow_mfa_operation(
        self,
        subject: str,
        operation: str,
        *,
        limit: int = 10,
        ttl_seconds: int = 300,
    ) -> bool:
        digest = sha256(subject.lower().encode("utf-8")).hexdigest()
        key = f"{settings.AUTH_REDIS_KEY_PREFIX}:mfa-rate:{operation}:{digest}"
        attempts = self._redis.eval(_INCREMENT_ATTEMPT_SCRIPT, 1, key, ttl_seconds)
        return attempts <= limit

    def ui_context(self, token: str, *, include_account: bool = False) -> UiContextResponse | None:
        session = self.current_session(token)
        if session is None:
            return None
        state = self._state_for_token("access", token)
        if state is None:
            return None
        roles, permission_keys = access_control_service.context_for_user(self._user_identifier(state["user_id"]))
        account_profile = None
        with SessionLocal() as database:
            user = database.get(UserEntity, self._user_identifier(state["user_id"]))
            setup_required = settings.AUTH_MFA_REQUIRED and not bool(user and (user.mfa_enabled or user.mfa_exempt))
            if include_account and user is not None and not setup_required:
                identifier = database.execute(select(
                    UserIdentifierEntity.identifier_type, UserIdentifierEntity.masked_display,
                ).where(
                    UserIdentifierEntity.user_id == user.id,
                    UserIdentifierEntity.deleted_at.is_(None),
                    UserIdentifierEntity.verification_status.notin_(("legacy", "needs_review")),
                    UserIdentifierEntity.identifier_type != "BR_CNPJ",
                ).order_by(
                    (UserIdentifierEntity.id == user.preferred_identifier_id).desc(),
                    UserIdentifierEntity.created_at, UserIdentifierEntity.id,
                ).limit(1)).one_or_none()
                account_profile = AccountProfileDisplay(
                    name=user.name,
                    document_type=identifier.identifier_type if identifier else None,
                    document_masked=identifier.masked_display if identifier else None,
                )
            preferred_locale = user.preferred_locale if user is not None else "en"
        fingerprint = sha256(f"{session.subject}:{session.session_id}".encode("utf-8")).hexdigest()
        return UiContextResponse(
            subject=session.subject,
            user_id=str(user.id),
            email=getattr(user, "email", session.subject),
            account_public_slug=user.public_slug,
            preferred_locale=preferred_locale,
            mfa_enabled=bool(user and user.mfa_enabled),
            mfa_setup_required=setup_required,
            roles=roles if not setup_required else [],
            permission_keys=permission_keys if not setup_required else [],
            capability_hash=fingerprint,
            account_profile=account_profile,
        )

    def _create_session(self, user: UserEntity) -> LoginResponse:
        return self._store_session(
            session_id=token_urlsafe(18),
            user_id=user.id,
            subject=user.email,
            token_version=user.token_version,
        )

    def _create_mfa_challenge(self, user: UserEntity) -> MfaChallengeResponse:
        ticket = token_urlsafe(48)
        self._redis.set(
            self._token_key("mfa", ticket),
            str(user.id),
            ex=settings.AUTH_MFA_CHALLENGE_TTL_SECONDS,
        )
        return MfaChallengeResponse(
            mfa_ticket=ticket,
            expires_in=settings.AUTH_MFA_CHALLENGE_TTL_SECONDS,
        )

    def _store_session(self, *, session_id: str, user_id: UUID, subject: str, token_version: int) -> LoginResponse:
        access_token = self._new_token("access")
        refresh_token = self._new_token("refresh")
        state = {
            "session_id": session_id,
            "user_id": str(user_id),
            "subject": subject,
            "token_version": token_version,
            "access_key": self._token_key("access", access_token),
            "refresh_key": self._token_key("refresh", refresh_token),
        }
        payload = json.dumps(state)
        user_key = self._user_sessions_key(user_id)
        with self._redis.pipeline(transaction=True) as transaction:
            transaction.set(self._session_key(session_id), payload, ex=settings.AUTH_SESSION_TTL_SECONDS)
            transaction.set(state["access_key"], session_id, ex=settings.AUTH_ACCESS_TTL_SECONDS)
            transaction.set(state["refresh_key"], session_id, ex=settings.AUTH_SESSION_TTL_SECONDS)
            transaction.sadd(user_key, session_id)
            transaction.expire(user_key, settings.AUTH_SESSION_TTL_SECONDS)
            transaction.execute()
        return LoginResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            session_id=session_id,
        )

    def _state_for_token(self, kind: str, token: str) -> dict[str, object] | None:
        token_key = self._token_key(kind, token)
        session_id = self._redis.get(token_key)
        state = self._load_state(session_id) if session_id else None
        return state if state is not None and state.get(f"{kind}_key") == token_key else None

    def _load_state(self, session_id: str | None) -> dict[str, object] | None:
        if not session_id:
            return None
        value = self._redis.get(self._session_key(session_id))
        return json.loads(value) if value else None

    def _revoke_state(self, state: dict[str, object]) -> None:
        self._redis.delete(
            str(state["access_key"]),
            str(state["refresh_key"]),
            self._session_key(str(state["session_id"])),
        )
        session_keys = [self._user_sessions_key(self._user_identifier(state["user_id"]))]
        if str(state["user_id"]).isdigit():
            session_keys.append(self._user_sessions_key(str(state["user_id"])))
        for key in session_keys:
            self._redis.srem(key, str(state["session_id"]))

    @staticmethod
    def _new_token(kind: str) -> str:
        return f"{kind}_{token_urlsafe(32)}"

    @staticmethod
    def _session_key(session_id: str) -> str:
        return f"{settings.AUTH_REDIS_KEY_PREFIX}:session:{session_id}"

    @staticmethod
    def _user_sessions_key(user_id: UUID | str) -> str:
        return f"{settings.AUTH_REDIS_KEY_PREFIX}:user:{user_id}:sessions"

    @staticmethod
    def _user_identifier(value: object) -> UUID:
        serialized = str(value)
        try:
            return UUID(serialized)
        except ValueError:
            return UUID(int=int(serialized))

    @staticmethod
    def _token_key(kind: str, token: str) -> str:
        digest = sha256(token.encode("utf-8")).hexdigest()
        return f"{settings.AUTH_REDIS_KEY_PREFIX}:{kind}:{digest}"

    @staticmethod
    def _user_is_active(state: dict[str, object]) -> bool:
        with SessionLocal() as database:
            user = database.get(UserEntity, SessionService._user_identifier(state["user_id"]))
            return SessionService._can_authenticate(user) and user.token_version == state.get("token_version")

    @staticmethod
    def _can_authenticate(user: UserEntity | None) -> bool:
        return user is not None and user.is_active and user.email_verified and user.deleted_at is None


session_service = SessionService()
