"""Persist the country of the account independently of its documents."""

import sqlalchemy as sa
from alembic import op

revision = "0014_account_country"
down_revision = "0013_preferred_identifier"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("country_code", sa.String(2)))


def downgrade() -> None:
    op.drop_column("users", "country_code")
