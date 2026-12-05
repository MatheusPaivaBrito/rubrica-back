"""Quarantine inconsistent historical issuers and redact short identifiers."""

from alembic import op

revision = "0015_identity_review"
down_revision = "0014_account_country"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        UPDATE user_identifiers
        SET verification_status = 'needs_review'
        WHERE deleted_at IS NULL AND verification_status = 'format_valid'
          AND (
              (identifier_type IN ('BR_CPF', 'BR_CNPJ') AND issuing_country <> 'BR')
              OR (identifier_type = 'PT_NIF' AND issuing_country <> 'PT')
              OR (identifier_type IN ('ES_DNI', 'ES_NIE') AND issuing_country <> 'ES')
              OR (identifier_type = 'JP_MY_NUMBER' AND issuing_country <> 'JP')
          )
    """)
    op.execute("""
        UPDATE user_identifiers
        SET masked_display = '••••' || right(masked_display, 3)
        WHERE masked_display LIKE '••••____' AND length(masked_display) = 8
          AND verification_status <> 'legacy'
    """)


def downgrade() -> None:
    # A downgrade must not restore an unmasked value or an invalid identity.
    pass
