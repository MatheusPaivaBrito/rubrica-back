"""Enforce signature relationships and positive document sizes."""

from alembic import op

revision = "0042_signature_scope"
down_revision = "0041_workspace_closed_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_signature_requests_id_document", "signature_requests", ["id", "document_id"]
    )
    op.create_foreign_key(
        "fk_signature_requests_parent_document",
        "signature_requests", "signature_requests", ["parent_request_id", "document_id"], ["id", "document_id"],
    )
    op.create_unique_constraint("uq_signers_id_request", "signers", ["id", "signature_request_id"])
    op.create_foreign_key(
        "fk_signatures_signer_request",
        "signatures", "signers", ["signer_id", "signature_request_id"], ["id", "signature_request_id"],
    )
    op.create_foreign_key(
        "fk_signature_operations_signer_request",
        "signature_operations", "signers", ["signer_id", "signature_request_id"], ["id", "signature_request_id"],
    )
    op.create_check_constraint(
        "ck_document_versions_positive_size", "document_versions", "size_bytes > 0"
    )


def downgrade() -> None:
    op.drop_constraint("ck_document_versions_positive_size", "document_versions", type_="check")
    op.drop_constraint("fk_signature_operations_signer_request", "signature_operations", type_="foreignkey")
    op.drop_constraint("fk_signatures_signer_request", "signatures", type_="foreignkey")
    op.drop_constraint("uq_signers_id_request", "signers", type_="unique")
    op.drop_constraint("fk_signature_requests_parent_document", "signature_requests", type_="foreignkey")
    op.drop_constraint("uq_signature_requests_id_document", "signature_requests", type_="unique")
