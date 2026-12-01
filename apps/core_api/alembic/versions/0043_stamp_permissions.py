"""Add workspace member permissions for stamps and branch logos."""

import sqlalchemy as sa
from alembic import op

revision = "0043_stamp_permissions"
down_revision = "0042_signature_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_members", sa.Column("stamp_access", sa.String(16), nullable=False, server_default="placement"))
    op.add_column("tenant_members", sa.Column("edit_branch_logo", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_check_constraint("ck_tenant_members_stamp_access", "tenant_members", "stamp_access IN ('default', 'placement', 'configure')")


def downgrade() -> None:
    op.drop_constraint("ck_tenant_members_stamp_access", "tenant_members", type_="check")
    op.drop_column("tenant_members", "edit_branch_logo")
    op.drop_column("tenant_members", "stamp_access")
