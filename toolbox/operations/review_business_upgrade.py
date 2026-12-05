"""Review business identifier requests from a trusted operator shell."""

from argparse import ArgumentParser
from getpass import getpass
from hmac import compare_digest
from uuid import UUID

from sqlalchemy import select

from core_api.infrastructure.database.connection import SessionLocal
from core_api.modules.signature_request.workflow_service import WorkflowError
from core_api.modules.tenant.tenant_entity import TenantEntity
from core_api.modules.tenant.tenant_identity import InvalidBusinessIdentifierError, protect_company_identifier
from core_api.modules.tenant.business_upgrade_review import (
    BusinessUpgradeReviewEntity,
    record_decision,
)


def matches_registration(review_id: UUID, value: str) -> bool:
    with SessionLocal() as db:
        review = db.get(BusinessUpgradeReviewEntity, review_id)
        if review is None or review.deleted_at is not None or review.status != "pending":
            raise WorkflowError("Pending business review was not found", 404)
        if review.use_parent_registration:
            headquarters = db.get(TenantEntity, review.tenant_id)
            lookup = headquarters.registration_lookup_hmac if headquarters else None
        else:
            lookup = review.cnpj_lookup
        try:
            _, provided_lookup, _ = protect_company_identifier(review.registration_country, value)
        except InvalidBusinessIdentifierError:
            return False
        return bool(lookup and compare_digest(lookup, provided_lookup))


def main() -> None:
    parser = ArgumentParser()
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list-pending")
    match = actions.add_parser("match-registration")
    match.add_argument("review_id", type=UUID)
    decision = actions.add_parser("decide")
    decision.add_argument("review_id", type=UUID)
    decision.add_argument("decision", choices=("approved", "rejected"))
    decision.add_argument("--operator", required=True)
    args = parser.parse_args()
    if args.action == "list-pending":
        with SessionLocal() as db:
            rows = db.execute(
                select(
                    BusinessUpgradeReviewEntity.id,
                    BusinessUpgradeReviewEntity.legal_name,
                    BusinessUpgradeReviewEntity.cnpj_masked,
                    BusinessUpgradeReviewEntity.registration_country,
                    BusinessUpgradeReviewEntity.registration_type,
                ).where(
                    BusinessUpgradeReviewEntity.status == "pending",
                    BusinessUpgradeReviewEntity.deleted_at.is_(None),
                ).order_by(BusinessUpgradeReviewEntity.created_at)
            )
            for review_id, name, masked, country, kind in rows:
                print(f"{review_id}\t{name!r}\t{country}\t{kind}\t{masked}")
        return
    if args.action == "match-registration":
        try:
            matched = matches_registration(args.review_id, getpass("Número do registro no comprovante oficial: "))
        except WorkflowError as exc:
            raise SystemExit(str(exc)) from exc
        if not matched:
            raise SystemExit("O registro informado não corresponde à solicitação.")
        print("[ok] Número compatível com o registro da solicitação.")
        return
    operator = args.operator.strip()
    if not operator or len(operator) > 255:
        parser.error("Informe a identificação do operador.")
    try:
        record_decision(args.review_id, args.decision, operator)
    except WorkflowError as exc:
        raise SystemExit(str(exc)) from exc
    print("[ok] Decisão registrada.")


if __name__ == "__main__":
    main()
