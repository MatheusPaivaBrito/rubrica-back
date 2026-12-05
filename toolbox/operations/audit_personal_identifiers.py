"""Check historical identity records without printing any personal data."""

from base64 import urlsafe_b64encode
from collections import Counter
from hashlib import sha256
from hmac import compare_digest, new as hmac_new

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select

from auth_api.infrastructure.database.connection import SessionLocal
from auth_api.infrastructure.settings import settings
from auth_api.modules.users.user_identifier_entity import UserIdentifierEntity
from auth_api.modules.users.user_identifier_service import (
    InvalidIdentifierError,
    validate_personal_identifier,
)


def audit_identifiers() -> Counter[str]:
    key = urlsafe_b64encode(sha256(settings.AUTH_IDENTITY_ENCRYPTION_KEY.encode()).digest())
    cipher = Fernet(key)
    hmac_key = settings.AUTH_IDENTITY_HMAC_KEY.encode()
    counts: Counter[str] = Counter()
    with SessionLocal() as db:
        query = select(UserIdentifierEntity).where(UserIdentifierEntity.deleted_at.is_(None)).execution_options(yield_per=500)
        for item in db.scalars(query):
            if item.verification_status == "legacy":
                counts["legacy"] += 1
                continue
            if not item.normalized_value_encrypted or not item.lookup_hmac or item.key_version != 1:
                counts["unsupported_protection"] += 1
                continue
            try:
                normalized = cipher.decrypt(item.normalized_value_encrypted.encode()).decode()
            except (InvalidToken, UnicodeError):
                counts["unreadable_ciphertext"] += 1
                continue
            expected = hmac_new(hmac_key, normalized.encode(), sha256).hexdigest()
            if not compare_digest(item.lookup_hmac, expected):
                counts["lookup_mismatch"] += 1
                continue
            try:
                validated = validate_personal_identifier(item.identifier_type, normalized, issuing_country=item.issuing_country)
            except InvalidIdentifierError:
                counts["outside_current_catalog_or_format"] += 1
                continue
            if validated != normalized:
                counts["not_canonical"] += 1
                continue
            counts["catalog_and_protection_valid"] += 1
    return counts


def main() -> None:
    counts = audit_identifiers()
    print(f"Total de documentos ativos: {sum(counts.values())}")
    for label, count in sorted(counts.items()):
        print(f"{label}: {count}")


if __name__ == "__main__":
    main()
