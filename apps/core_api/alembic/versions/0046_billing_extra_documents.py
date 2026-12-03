"""Track purchased documents independently from contracted seats."""

import sqlalchemy as sa
from alembic import op

revision = "0046_billing_extra_documents"
down_revision = "0045_signer_workspace_choice"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("billing_accounts", sa.Column("extra_documents", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("billing_accounts", sa.Column("legacy_seat_documents", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("billing_accounts", sa.Column("pending_extra_documents", sa.Integer()))
    op.execute("""
        UPDATE billing_accounts
        SET legacy_seat_documents = 20 * GREATEST(contracted_seats -
            CASE current_product_code WHEN 'rubrica_team' THEN 10 ELSE 3 END, 0)
        WHERE current_product_code IN ('rubrica_intermediate', 'rubrica_team')
    """)


def downgrade() -> None:
    op.drop_column("billing_accounts", "pending_extra_documents")
    op.drop_column("billing_accounts", "legacy_seat_documents")
    op.drop_column("billing_accounts", "extra_documents")
