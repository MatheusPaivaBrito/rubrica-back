"""Allow workspace admins to delegate logo changes on individual requests."""

import sqlalchemy as sa
from alembic import op

revision = "0044_request_logo_permission"
down_revision = "0043_stamp_permissions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_members", sa.Column("edit_request_logo", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("tenant_members", "edit_request_logo")
