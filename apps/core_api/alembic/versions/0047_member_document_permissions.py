"""Set business signing defaults and store member document permissions."""

import sqlalchemy as sa
from alembic import op

revision = "0047_member_document_permissions"
down_revision = "0046_billing_extra_documents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tenant_members", sa.Column("document_limit", sa.Integer()))
    op.add_column("tenant_members", sa.Column("show_workspace_quota", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_check_constraint("ck_tenant_member_document_limit", "tenant_members", "document_limit >= 0")
    op.create_index("ix_documents_workspace_uploader_period", "documents", ["tenant_id", sa.text("lower(created_by)"), "created_at"])
    op.alter_column("tenant_members", "sign_company_only", server_default=sa.true())
    op.execute("""
        UPDATE tenant_members AS member
        SET sign_company_only = true
        FROM tenants AS workspace
        WHERE member.tenant_id = workspace.id AND workspace.kind = 'business'
          AND (member.sign_company_only OR NOT EXISTS (
              SELECT 1 FROM audit_events AS event
              WHERE event.action = 'tenant.member_permissions_updated'
                AND event.entity_id = workspace.id
                AND event.metadata_sanitized ->> 'member_id' = member.id::text
                AND event.metadata_sanitized ->> 'previous_sign_company_only' = 'true'
                AND event.metadata_sanitized ->> 'sign_company_only' = 'false'
          ))
    """)


def downgrade() -> None:
    op.alter_column("tenant_members", "sign_company_only", server_default=sa.false())
    op.drop_index("ix_documents_workspace_uploader_period", table_name="documents")
    op.drop_constraint("ck_tenant_member_document_limit", "tenant_members", type_="check")
    op.drop_column("tenant_members", "show_workspace_quota")
    op.drop_column("tenant_members", "document_limit")
