"""Record business review jurisdiction and support branches sharing a registration."""
import sqlalchemy as sa
from alembic import op

revision = "0048_business_identity"
down_revision = "0047_member_document_permissions"
branch_labels = None
depends_on = None

name = "ck_tenants_business_identity"
legacy_required = "registration_value_encrypted IS NOT NULL AND registration_lookup_hmac IS NOT NULL"
base = "kind = 'personal' OR (kind = 'business' AND legal_name IS NOT NULL AND registration_country IS NOT NULL AND registration_type IS NOT NULL AND registration_masked IS NOT NULL AND ({}))"


def upgrade() -> None:
    op.add_column("business_upgrade_reviews", sa.Column("registration_country", sa.String(2), nullable=False, server_default="BR"))
    op.add_column("business_upgrade_reviews", sa.Column("registration_type", sa.String(32), nullable=False, server_default="BR_CNPJ"))
    op.add_column("business_upgrade_reviews", sa.Column("use_parent_registration", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.alter_column("business_upgrade_reviews", "cnpj_encrypted", existing_type=sa.String(512), nullable=True)
    op.create_check_constraint(
        "ck_business_review_identifier", "business_upgrade_reviews",
        "(use_parent_registration AND is_branch AND registration_country <> 'BR' AND cnpj_encrypted IS NULL) "
        "OR (NOT use_parent_registration AND cnpj_encrypted IS NOT NULL)",
    )
    op.drop_constraint(name, "tenants", type_="check")
    op.create_check_constraint(
        name, "tenants", base.format(
            f"({legacy_required}) OR (registration_source IS NOT NULL AND registration_source = 'parent_workspace' "
            "AND parent_workspace_id IS NOT NULL AND registration_value_encrypted IS NULL AND registration_lookup_hmac IS NULL)"
        ),
    )


def downgrade() -> None:
    op.drop_constraint("ck_business_review_identifier", "business_upgrade_reviews", type_="check")
    op.alter_column("business_upgrade_reviews", "cnpj_encrypted", existing_type=sa.String(512), nullable=False)
    op.drop_constraint(name, "tenants", type_="check")
    op.create_check_constraint(name, "tenants", base.format(legacy_required))
    op.drop_column("business_upgrade_reviews", "use_parent_registration")
    op.drop_column("business_upgrade_reviews", "registration_type")
    op.drop_column("business_upgrade_reviews", "registration_country")
