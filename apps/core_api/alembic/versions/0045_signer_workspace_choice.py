"""Allow invitees to choose an authorized workspace when the issuer opts in."""

import sqlalchemy as sa
from alembic import op

revision = "0045_signer_workspace_choice"
down_revision = "0044_request_logo_permission"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("signers", sa.Column("allow_workspace_choice", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("signers", "allow_workspace_choice")
