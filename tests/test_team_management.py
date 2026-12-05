import httpx
import os
from contextlib import ExitStack
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from core_api.infrastructure.auth_context import AuthContext, _active_auth_context
from core_api.infrastructure.database.connection import engine as core_engine
from core_api.modules.billing.billing_entity import BillingAccountEntity
from core_api.modules.document.document_entity import DocumentEntity, DocumentVersionEntity
from core_api.modules.signature_request import identity_client
from core_api.modules.signature_request.database_workflow_service import DatabaseSignatureWorkflowService
from core_api.modules.signature_request.signature_request_entity import AuditEventEntity, SignatureRequestEntity, SignerEntity
from core_api.modules.signature_request.workflow_service import WorkflowError
from core_api.modules.tenant import tenant_service as module
from core_api.modules.tenant.tenant_identity import protect_cnpj
from core_api.modules.tenant.tenant_entity import (
    TenantEntity,
    TenantMemberEntity,
    TenantSeatRosterEntity,
)
from core_api.modules.tenant.tenant_schema import (
    TenantCreate,
    TenantMemberInvitation,
    TenantSeatRosterUpdate,
    TenantTeamUpdate,
)
from shared_kernel.time.datetime_service import DateTimeService
from toolbox.operations import staging_billing


def business_identity(cnpj, name):
    encrypted, lookup, masked = protect_cnpj(cnpj)
    return {
        "legal_name": name,
        "registration_country": "BR",
        "registration_type": "BR_CNPJ",
        "registration_value_encrypted": encrypted,
        "registration_lookup_hmac": lookup,
        "registration_masked": masked,
    }


@pytest.fixture
def team_db(monkeypatch):
    with ExitStack() as cleanup:
        cleanup.callback(_active_auth_context.reset, _active_auth_context.set(None))
        if os.getenv("RUBRICA_DATABASE_TESTS") == "1":
            connection = cleanup.enter_context(core_engine.connect())
            cleanup.callback(connection.begin().rollback)
            factory = sessionmaker(connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
        else:
            engine = create_engine("sqlite://")
            cleanup.callback(engine.dispose)
            for entity in (
                TenantEntity,
                TenantMemberEntity,
                TenantSeatRosterEntity,
                BillingAccountEntity,
                AuditEventEntity,
                DocumentEntity,
                DocumentVersionEntity,
                SignatureRequestEntity,
                SignerEntity,
            ):
                entity.__table__.create(engine)
            factory = sessionmaker(engine, expire_on_commit=False)

        monkeypatch.setattr(module, "SessionLocal", factory)
        with factory.begin() as db:
            tenant = TenantEntity(name="Team", slug="team-test", kind="business",
                                  **business_identity("11.222.333/0001-81", "QA Team"))
            db.add(tenant)
            db.flush()
            db.add(BillingAccountEntity(tenant_id=tenant.id, status="active", current_product_code="rubrica_team"))
            members = [TenantMemberEntity(tenant_id=tenant.id, auth_user_id=f"member{i}@example.local",
                       role="admin" if i == 0 else "member", status="active") for i in range(6)]
            db.add_all(members)
            db.flush()
            tenant_id, member_ids = tenant.id, [member.id for member in members]
        yield factory, tenant_id, member_ids


def test_downgrade_requires_selection_then_revokes_only_suspended_members(team_db):
    factory, tenant_id, ids = team_db
    service = module.tenant_service
    assert service.team(tenant_id, 'member0@example.local').member_limit == 10
    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).current_product_code = 'rubrica_intermediate'
    state = service.team(tenant_id, 'member0@example.local')
    assert state.member_limit == 3 and state.requires_selection
    with factory() as db, pytest.raises(WorkflowError):
        service.require_role(db, tenant_id, 'member1@example.local')
    result = service.update_team(tenant_id, TenantTeamUpdate(active_member_ids=ids[:3]), 'member0@example.local')
    assert result.active_count == 3 and not result.requires_selection
    assert [m.status for m in result.members].count('suspended') == 3
    assert service.list_for('member4@example.local') == []
    with factory() as db:
        service.require_role(db, tenant_id, 'member1@example.local')
        with pytest.raises(WorkflowError):
            service.require_role(db, tenant_id, 'member4@example.local')
        assert db.scalar(select(AuditEventEntity)).action == 'tenant.team_updated'
    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).current_product_code = 'rubrica_team'
    assert service.update_team(tenant_id, TenantTeamUpdate(active_member_ids=ids), 'member0@example.local').active_count == 6


def test_downgrade_to_essential_automatically_keeps_only_administrator(team_db):
    factory, tenant_id, _ = team_db
    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).current_product_code = 'rubrica_base'

    state = module.tenant_service.team(tenant_id, 'member0@example.local')

    assert state.member_limit == 1
    assert state.active_count == 1
    assert not state.requires_selection
    assert [member.auth_user_id for member in state.members if member.status == 'active'] == [
        'member0@example.local'
    ]
    with factory() as db:
        audit = db.scalar(
            select(AuditEventEntity).where(
                AuditEventEntity.action == 'tenant.team_reconciled_after_downgrade'
            )
        )
        assert audit is not None


def test_suspended_member_can_create_personal_workspace_without_restoring_business_access(team_db, monkeypatch):
    monkeypatch.setattr(identity_client, "identity_summary", lambda *_, **_options: identity_client.IdentitySummary(
        account_status="active", identifier_type="BR_CPF", issuing_country="BR", name="Member 1", country_code="BR",
    ))
    factory, tenant_id, _ = team_db
    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).current_product_code = 'rubrica_base'
    module.tenant_service.team(tenant_id, 'member0@example.local')

    state = module.tenant_service.access_state('member1@example.local')
    assert state.active_tenant_count == 0
    assert state.can_create_personal_tenant
    assert [item.tenant_id for item in state.suspended_tenants] == [tenant_id]

    personal = module.tenant_service.create_personal_after_suspension(
        TenantCreate(name='Member 1', default_locale='pt-BR', country_code='BR'),
        'member1@example.local',
        None,
    )

    assert personal.kind == 'personal'
    assert [tenant.id for tenant in module.tenant_service.list_for('member1@example.local')] == [personal.id]
    with factory() as db:
        old_membership = db.scalar(select(TenantMemberEntity).where(
            TenantMemberEntity.tenant_id == tenant_id,
            TenantMemberEntity.auth_user_id == 'member1@example.local',
        ))
        assert old_membership.status == 'suspended'


def test_personal_reactivation_recovers_account_with_no_workspace(team_db, monkeypatch):
    monkeypatch.setattr(identity_client, "identity_summary", lambda *_, **_options: identity_client.IdentitySummary(
        account_status="active", identifier_type="PASSPORT", issuing_country="US", name="Personal", country_code="JP",
    ))
    service = module.tenant_service
    business_member = "member0@example.local"
    assert service.access_state(business_member).can_create_personal_tenant
    personal = service.create_personal_after_suspension(
        TenantCreate(name="Personal", country_code="BR"), business_member, None
    )
    assert personal.kind == "personal"
    assert not service.access_state(business_member).can_create_personal_tenant
    assert {workspace.kind for workspace in service.list_for(business_member)} == {"business", "personal"}
    subject = "outsider@example.local"
    assert service.access_state(subject).can_create_personal_tenant
    payload = TenantCreate(name="Outsider", country_code="JP", currency="USD")
    personal = service.create_personal_after_suspension(payload, subject, None)
    assert personal.currency == "JPY"
    assert personal.name == "Personal"
    assert personal.country_code == "JP"
    assert service.create_personal_after_suspension(payload, subject, None).id == personal.id
    assert [tenant.id for tenant in service.list_for(subject)] == [personal.id]


@pytest.mark.parametrize("document", [
    identity_client.IdentitySummary(),
    identity_client.IdentitySummary(account_status="active"),
    identity_client.IdentitySummary(account_status="pending", identifier_type="BR_CPF"),
    identity_client.IdentitySummary(account_status="active", identifier_type="BR_CNPJ"),
])
def test_personal_workspace_refuses_an_unavailable_or_nonpersonal_document(team_db, monkeypatch, document):
    subject = "outsider@example.local"

    def lookup(email, *, personal_only):
        assert email == subject and personal_only
        return document

    monkeypatch.setattr(identity_client, "identity_summary", lookup)
    with pytest.raises(WorkflowError, match="personal identity document") as denied:
        module.tenant_service.create_personal_after_suspension(
            TenantCreate(name="Outsider", country_code="BR"), subject, None,
        )
    assert denied.value.status_code == 422
    assert not module.tenant_service.list_for(subject)


@pytest.mark.parametrize('selection', ['over_limit', 'without_admin', 'foreign'])
def test_rejected_selection_is_atomic(team_db, selection):
    factory, tenant_id, ids = team_db
    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).current_product_code = 'rubrica_intermediate'
    selected = {'over_limit': ids[:4], 'without_admin': ids[1:3], 'foreign': [ids[0], uuid4()]}[selection]
    with pytest.raises(WorkflowError):
        module.tenant_service.update_team(tenant_id, TenantTeamUpdate(active_member_ids=selected), 'member0@example.local')
    assert module.tenant_service.team(tenant_id, 'member0@example.local').active_count == 6


def test_member_cannot_manage_and_cross_tenant_access_is_denied(team_db):
    _, tenant_id, ids = team_db
    service = module.tenant_service
    with pytest.raises(WorkflowError):
        service.team(tenant_id, 'member1@example.local')
    with pytest.raises(WorkflowError):
        service.update_team(tenant_id, TenantTeamUpdate(active_member_ids=ids[:3]), 'member1@example.local')
    with pytest.raises(WorkflowError):
        service.team(tenant_id, 'outsider@example.local')
    with pytest.raises(WorkflowError):
        service.update_team(uuid4(), TenantTeamUpdate(active_member_ids=ids[:3]), 'member0@example.local')


def test_stable_auth_identity_survives_email_change(team_db):
    factory, tenant_id, ids = team_db
    user_id = uuid4()
    with factory.begin() as db:
        db.get(TenantMemberEntity, ids[0]).auth_user_uuid = user_id
    AuthContext(subject='new-email@example.local', user_id=str(user_id), roles=frozenset(), permission_keys=frozenset())
    state = module.tenant_service.team(tenant_id, 'new-email@example.local')
    assert state.can_manage and state.current_member_id == ids[0]


@pytest.mark.parametrize('product,status,expected', [('rubrica_base','active',1), ('rubrica_team','cancelled',1), ('rubrica_intermediate','active',3)])
def test_team_limit_uses_current_entitlement(team_db, product, status, expected):
    factory, tenant_id, _ = team_db
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity))
        account.current_product_code = product
        account.status = status
    assert module.tenant_service.team(tenant_id, 'member0@example.local').member_limit == expected


def test_complimentary_lifetime_tenant_has_ten_members(team_db):
    factory, tenant_id, ids = team_db
    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).complimentary_lifetime = True

    state = module.tenant_service.team(tenant_id, 'member0@example.local')

    assert state.member_limit == 10
    assert state.active_count == 6
    assert not state.requires_selection
    updated = module.tenant_service.update_team(
        tenant_id,
        TenantTeamUpdate(active_member_ids=ids),
        'member0@example.local',
    )
    assert updated.active_count == 6


def test_next_cycle_roster_does_not_change_current_occupants_until_cutover(team_db):
    factory, tenant_id, ids = team_db
    cycle_start = DateTimeService.utc_now() + timedelta(days=5)
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity))
        account.current_product_code = 'rubrica_intermediate'
        account.contracted_seats = 3
        account.current_period_ends_at = cycle_start

    scheduled = module.tenant_service.schedule_seat_roster(
        tenant_id,
        TenantSeatRosterUpdate(member_ids=[ids[0], ids[4], ids[5]]),
        'member0@example.local',
    )

    assert scheduled.active_count == 6
    assert set(scheduled.next_cycle_member_ids) == {ids[0], ids[4], ids[5]}
    with factory.begin() as db:
        roster = db.scalar(select(TenantSeatRosterEntity))
        roster.cycle_starts_at = DateTimeService.utc_now() - timedelta(seconds=1)
        module.tenant_service.apply_due_seat_roster(db, tenant_id)

    applied = module.tenant_service.team(tenant_id, 'member0@example.local')
    assert applied.active_count == 3
    assert set(applied.current_seat_member_ids) == {ids[0], ids[4], ids[5]}
    assert [member.status for member in applied.members].count('without_seat') == 3


def test_professional_personal_tenant_can_invite_member(team_db, monkeypatch):
    factory, tenant_id, _ = team_db
    invited_user_id = uuid4()
    with factory.begin() as db:
        tenant = db.get(TenantEntity, tenant_id)
        tenant.kind = 'personal'
        account = db.scalar(select(BillingAccountEntity))
        account.current_product_code = 'rubrica_intermediate'
        db.query(TenantMemberEntity).filter(
            TenantMemberEntity.role != 'admin'
        ).delete(synchronize_session=False)
    monkeypatch.setattr(module, 'invite_auth_user', lambda **_kwargs: invited_user_id)

    module.tenant_service.invite_member(
        tenant_id,
        TenantMemberInvitation(
            name='New Member',
            email='new.member@example.local',
            document='12345678909',
        ),
        'member0@example.local',
    )

    state = module.tenant_service.team(tenant_id, 'member0@example.local')
    assert state.member_limit == 3
    assert state.active_count == 2
    with factory() as db:
        invited = db.scalar(select(TenantMemberEntity).where(
            TenantMemberEntity.auth_user_id == 'new.member@example.local'
        ))
        assert invited is not None
        assert invited.auth_user_uuid == invited_user_id


def test_admin_can_change_member_role_and_change_is_audited(team_db):
    factory, tenant_id, ids = team_db

    state = module.tenant_service.update_member_role(
        tenant_id, ids[1], 'auditor', 'member0@example.local'
    )

    assert next(member for member in state.members if member.id == ids[1]).role == 'auditor'
    with factory() as db:
        audit = db.scalars(
            select(AuditEventEntity).where(
                AuditEventEntity.action == 'tenant.member_role_updated'
            )
        ).one()
        assert audit.metadata_sanitized['role'] == 'auditor'


def test_admin_cannot_change_own_role(team_db):
    _, tenant_id, ids = team_db
    with pytest.raises(WorkflowError):
        module.tenant_service.update_member_role(
            tenant_id, ids[0], 'member', 'member0@example.local'
        )

def test_staging_shortcut_applies_future_seats_without_moving_billing_cycle(team_db):
    factory, tenant_id, ids = team_db
    cycle_start = DateTimeService.utc_now() + timedelta(days=5)
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity))
        account.current_period_ends_at = cycle_start

    module.tenant_service.schedule_seat_roster(
        tenant_id, TenantSeatRosterUpdate(member_ids=ids[:5]), "member0@example.local"
    )
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity))
        staging_billing.apply_cycle(db, account)

    with factory() as db:
        account = db.scalar(select(BillingAccountEntity))
        roster = db.scalar(select(TenantSeatRosterEntity))
        assert DateTimeService.to_utc(account.current_period_ends_at) == cycle_start
        assert roster.status == "applied"
        assert roster.applied_at < roster.cycle_starts_at
        assert db.get(TenantMemberEntity, ids[-1]).status == "without_seat"


def test_staging_shortcut_sets_plan_without_stripe_and_rejects_linked_account(team_db):
    factory, tenant_id, ids = team_db
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity))
        staging_billing.set_test_plan(db, account, staging_billing.ESSENTIAL)
        assert account.provider == "fake"
        assert account.current_product_code == staging_billing.ESSENTIAL
        assert account.contracted_seats == 1
        assert db.get(TenantMemberEntity, ids[-1]).status == "suspended"
        account.provider_customer_id = "cus_test"

    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity))
        with pytest.raises(SystemExit, match="vínculo Stripe"):
            staging_billing.set_test_plan(db, account, staging_billing.TEAM)
        assert account.current_product_code == staging_billing.ESSENTIAL


def test_staging_billing_refuses_production_before_opening_database(monkeypatch):
    import sys

    def unexpected_database():
        pytest.fail("Must refuse production before opening a database session")

    monkeypatch.setattr(sys, "argv", ["staging_billing", "staging-set-test-plan"])
    monkeypatch.setattr(staging_billing.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(staging_billing, "SessionLocal", unexpected_database)
    with pytest.raises(SystemExit, match="exclusiva de staging"):
        staging_billing.main()


def test_only_active_plan_workspaces_are_selectable(team_db):
    factory, tenant_id, _ = team_db
    with factory.begin() as db:
        personal = TenantEntity(name="Personal", slug="me-test", kind="personal", status="active")
        db.add(personal)
        db.flush()
        db.add(TenantMemberEntity(
            tenant_id=personal.id, auth_user_id="member0@example.local",
            role="admin", status="active",
        ))
        db.get(TenantEntity, tenant_id).status = "active"

    workspaces = module.tenant_service.list_for("member0@example.local")
    assert {space.kind for space in workspaces if space.workspace_selectable} == {"personal", "business"}

    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).status = "cancelled"

    workspaces = module.tenant_service.list_for("member0@example.local")
    assert [space.kind for space in workspaces if space.workspace_selectable] == ["personal"]

def test_document_scope_updates_listing_and_direct_access(team_db, monkeypatch):
    from core_api.modules.signature_request import database_workflow_service as workflow

    factory, tenant_id, ids = team_db
    monkeypatch.setattr(workflow, "SessionLocal", factory)
    service = DatabaseSignatureWorkflowService(None)
    now = DateTimeService.utc_now()
    member = "member1@example.local"
    admin = "member0@example.local"
    with factory.begin() as db:
        db.get(TenantMemberEntity, ids[1]).joined_at = now
        documents = []
        for title, author, created_at in (
            ("Own", member, now + timedelta(seconds=1)),
            ("Earlier", admin, now - timedelta(days=1)),
            ("Later", admin, now + timedelta(seconds=1)),
        ):
            record = DocumentEntity(
                tenant_id=tenant_id, organization_id="team-test", title=title,
                original_filename=f"{title}.pdf", content_type="application/pdf",
                storage_key=title, sha256="f" * 64, version=1, status="ready",
                created_by=author, created_at=created_at,
            )
            db.add(record)
            documents.append(record)
        db.flush()
        ids_by_title = {record.title: record.id for record in documents}

    assert {record.title for record in service.list_documents(member)} == {"Own"}
    for scope, expected in (
        ("all", {"Own", "Earlier", "Later"}),
        ("since_joined", {"Own", "Later"}),
        ("own", {"Own"}),
    ):
        module.tenant_service.update_document_scope(tenant_id, ids[1], scope, admin)
        assert {record.title for record in service.list_documents(member)} == expected
        assert {record.title for record in service.list_documents(admin)} == set(ids_by_title)
        for title, document_id in ids_by_title.items():
            if title in expected:
                assert service.get_document(str(document_id), member).title == title
            else:
                with pytest.raises(WorkflowError, match="Document access is not allowed"):
                    service.get_document(str(document_id), member)
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        module.tenant_service.update_document_scope(tenant_id, ids[1], "all", member)


def test_business_review_does_not_convert_or_activate_personal_workspace(team_db, monkeypatch):
    from core_api.modules.tenant import business_upgrade_review as review
    from core_api.modules.tenant.tenant_schema import TenantBusinessConversion

    factory, tenant_id, _ = team_db
    review.BusinessUpgradeReviewEntity.__table__.create(factory.kw["bind"], checkfirst=True)
    monkeypatch.setattr(review, "SessionLocal", factory)
    monkeypatch.setattr(review, "protect_cnpj", lambda _value: ("encrypted", "lookup", "**.***.***/****-81"))
    with factory.begin() as db:
        db.get(TenantEntity, tenant_id).kind = "personal"
    payload = TenantBusinessConversion(legal_name="Example company", cnpj="11.222.333/0001-81")
    subject = "member0@example.local"
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        review.request_review(tenant_id, payload, "member1@example.local")
    requested = review.request_review(tenant_id, payload, subject)
    assert requested.status == "pending"
    assert review.request_review(tenant_id, payload, subject) == requested
    assert "encrypted" not in requested.model_dump()
    review.record_decision(requested.id, "approved", "operator")
    assert review.request_review(tenant_id, payload, subject).status == "approved"
    with factory() as db:
        assert db.get(TenantEntity, tenant_id).kind == "personal"
        assert db.get(review.BusinessUpgradeReviewEntity, requested.id).reviewed_by == "operator"


@pytest.mark.parametrize("branch_plan", [None, "rubrica_team", "rubrica_intermediate"])
def test_approved_business_checkout_activates_separate_workspace_only_after_paid_invoice(team_db, monkeypatch, branch_plan):
    branch = branch_plan is not None
    product = branch_plan or "rubrica_team"
    from core_api.modules.billing import billing_service as billing
    from core_api.modules.billing.billing_entity import BillingPaymentEntity
    from core_api.modules.billing.billing_schema import BillingBranchPriceConfirmation
    from core_api.modules.billing.billing_service import BillingService
    from core_api.modules.billing.providers.fake_provider import FakeBillingProvider
    from core_api.modules.tenant import business_upgrade_review as review
    from core_api.infrastructure.settings import settings
    from core_api.modules.tenant.tenant_schema import TenantBusinessConversion

    factory, tenant_id, _ = team_db
    review.BusinessUpgradeReviewEntity.__table__.create(factory.kw["bind"], checkfirst=True)
    monkeypatch.setattr(review, "SessionLocal", factory)
    monkeypatch.setattr(billing, "SessionLocal", factory)
    monkeypatch.setattr(review, "protect_cnpj", lambda _value: ("encrypted", "lookup", "**.***.***/****-81"))
    monkeypatch.setattr(BillingService, "_price_for_currency", staticmethod(lambda *_args: "price_test"))
    monkeypatch.setattr(BillingService, "_record_payment", staticmethod(lambda *_args: True))
    monkeypatch.setattr(settings, "STRIPE_PRICE_TEAM_BRANCH_MONTHLY_BRL", "price_test_branch")
    monkeypatch.setattr(settings, "STRIPE_PRICE_PROFESSIONAL_BRANCH_MONTHLY_BRL", "price_professional_branch")
    with factory.begin() as db:
        source = db.get(TenantEntity, tenant_id)
        source.kind = "business" if branch else "personal"
        source.country_code = "BR"
        db.scalar(select(BillingAccountEntity)).current_product_code = "rubrica_base"

    subject = "member0@example.local"
    class RecordingProvider(FakeBillingProvider):
        def create_checkout_session(self, **kwargs):
            self.price_id = kwargs["price_id"]
            self.product_code = kwargs["product_code"]
            return super().create_checkout_session(**kwargs)

    provider = RecordingProvider()
    service = BillingService(provider)
    payload = TenantBusinessConversion(legal_name="Separate company", cnpj="11.222.333/0001-81")
    if branch:
        with pytest.raises(WorkflowError, match="active Professional or Team subscription"):
            review.request_review(tenant_id, payload, subject, branch=True)
        with factory.begin() as db:
            db.scalar(select(BillingAccountEntity)).current_product_code = branch_plan
    requested = review.request_review(
        tenant_id, payload, subject, branch=branch,
    )
    checkout_options = {"branch_review_id": requested.id} if branch else {}
    with pytest.raises(WorkflowError, match="approved before checkout"):
        service.create_checkout(tenant_id, subject, "rubrica_team", **checkout_options)
    review.record_decision(requested.id, "approved", "operator")
    if branch:
        amount = 9990 if branch_plan == "rubrica_team" else 4990
        catalog = {
            "active": True, "currency": "brl", "unit_amount": amount,
            "recurring": {"interval": "month", "interval_count": 1},
        }
        monkeypatch.setattr(billing, "StripeBillingProvider", lambda: type("Catalog", (), {
            "catalog_price": staticmethod(lambda price_id: catalog),
        })())
        stale_price = BillingBranchPriceConfirmation(currency="BRL", unit_amount=amount - 100)
        with pytest.raises(WorkflowError, match="monthly branch price changed"):
            service.create_checkout(tenant_id, subject, "rubrica_team", **checkout_options, branch_price=stale_price)
        assert not hasattr(provider, "price_id")
        checkout_options["branch_price"] = BillingBranchPriceConfirmation(currency="BRL", unit_amount=amount)
    checkout = service.create_checkout(tenant_id, subject, "rubrica_team", **checkout_options)
    service.create_checkout(tenant_id, subject, "rubrica_team", **checkout_options)
    assert provider.product_code == product
    assert provider.price_id == {
        None: "price_test", "rubrica_team": "price_test_branch", "rubrica_intermediate": "price_professional_branch",
    }[branch_plan]

    with factory.begin() as db:
        destination_id = db.get(review.BusinessUpgradeReviewEntity, requested.id).business_tenant_id
        assert checkout.checkout_url.endswith(f"/plan?tenant={destination_id}&checkout=success")
        destination = db.get(TenantEntity, destination_id)
        account = db.scalar(select(BillingAccountEntity).where(BillingAccountEntity.tenant_id == destination_id))
        BillingService._apply_event(db, "checkout.session.completed", {
            "id": "cs_test", "customer": account.provider_customer_id, "subscription": "sub_test",
            "metadata": {"product_code": product},
        }, destination_id)
        assert destination.status == "pending_billing"
        assert destination.parent_workspace_id == (tenant_id if branch else None)

    assert [item.id for item in module.tenant_service.list_for(subject)] == [tenant_id]
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity).where(BillingAccountEntity.tenant_id == destination_id))
        invoice = {"id": "in_test", "customer": account.provider_customer_id, "subscription": "sub_test", "status": "paid"}
        BillingService._apply_event(db, "invoice.payment_succeeded", invoice, destination_id)
        assert db.get(TenantEntity, destination_id).status == "pending_billing"
        BillingService._apply_event(
            db, "invoice.payment_succeeded", invoice | {"billing_reason": "subscription_create"}, destination_id
        )

    if branch:
        BillingPaymentEntity.__table__.create(factory.kw["bind"], checkfirst=True)
        with factory.begin() as db:
            db.add_all(BillingPaymentEntity(
                tenant_id=workspace_id, provider="stripe", provider_payment_id=invoice_id,
                provider_event_id=f"event_{invoice_id}", status="paid", currency="BRL", amount_paid_minor=amount,
            ) for workspace_id, invoice_id in ((tenant_id, "in_sede"), (destination_id, "in_filial")))
        assert [item.provider_payment_id for item in service.payments(tenant_id, subject)] == ["in_sede"]
        assert [item.provider_payment_id for item in service.payments(destination_id, subject)] == ["in_filial"]
        with pytest.raises(WorkflowError, match="Tenant access denied"):
            service.payments(destination_id, "member1@example.local")
        listed = review.list_branch_reviews(tenant_id, subject)[0]
        assert listed.workspace_active and listed.member_count == 0
        assert module.tenant_service.list_members(destination_id, subject) == []
        monkeypatch.setattr(module, "invite_auth_user", lambda **_kwargs: uuid4())
        invite = TenantMemberInvitation(name="Branch Member", email="branch@example.local", document="12345678909")
        module.tenant_service.invite_member(destination_id, invite, subject)
        assert review.list_branch_reviews(tenant_id, subject)[0].member_count == 1
        assert [member.auth_user_id for member in module.tenant_service.list_members(destination_id, subject)] == [invite.email]
        assert invite.email not in {member.auth_user_id for member in module.tenant_service.list_members(tenant_id, subject)}
        assert module.tenant_service.team(destination_id, subject).member_limit == (3 if product == "rubrica_intermediate" else 10)
        assert destination_id not in {item.id for item in module.tenant_service.list_for("member1@example.local")}
    workspaces = module.tenant_service.list_for(subject)
    assert {item.id for item in workspaces} == {tenant_id, destination_id}
    assert {item.id for item in workspaces if item.workspace_selectable} == {tenant_id, destination_id}
    with factory() as db:
        assert db.get(TenantEntity, tenant_id).kind == ("business" if branch else "personal")
        assert db.scalar(select(BillingAccountEntity).where(BillingAccountEntity.tenant_id == tenant_id)).current_product_code == (branch_plan or "rubrica_base")


def test_offboarding_revokes_seat_links_and_readmission_can_reset_history(team_db, monkeypatch):
    from core_api.modules.signature_request import database_workflow_service as workflow

    factory, tenant_id, ids = team_db
    tenant_service = module.tenant_service
    monkeypatch.setattr(workflow, "SessionLocal", factory)
    documents = DatabaseSignatureWorkflowService(None)
    admin = "member0@example.local"
    member = "member1@example.local"
    now = DateTimeService.utc_now()
    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).current_period_ends_at = now + timedelta(days=1)
        document = DocumentEntity(
            tenant_id=tenant_id, organization_id="team-test", title="Old file",
            original_filename="test.pdf", content_type="application/pdf", storage_key="old",
            sha256="f" * 64, version=1, status="ready", created_by=member,
            created_at=now - timedelta(days=1),
        )
        db.add(document)
        db.flush()
        document_id = document.id
        request = SignatureRequestEntity(
            document_id=document.id, document_version=1, document_sha256="f" * 64,
            status="open", expires_at=now + timedelta(days=2), created_by=member,
        )
        db.add(request)
        db.flush()
        db.add(SignerEntity(
            signature_request_id=request.id, auth_user_id=member, name="Test member", email=member,
            signing_token_hash="s" * 64, token_expires_at=now + timedelta(days=2), status="pending",
        ))

    tenant_service.schedule_seat_roster(tenant_id, TenantSeatRosterUpdate(member_ids=ids), admin)
    tenant_service.update_member_access(tenant_id, ids[1], "offboard", admin)
    assert tenant_service.list_for(member) == []
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        documents.get_document(str(document_id), member)
    with factory.begin() as db:
        roster = db.scalar(select(TenantSeatRosterEntity))
        assert str(ids[1]) not in roster.member_ids
        assert db.scalar(select(SignerEntity)).link_revoked_at is not None
        tenant_service.apply_due_seat_roster(db, tenant_id, through=roster.cycle_starts_at)
        assert db.get(TenantMemberEntity, ids[1]).status == "offboarded"

    tenant_service.update_member_access(tenant_id, ids[1], "restore", admin)
    assert documents.get_document(str(document_id), member).title == "Old file"
    tenant_service.update_member_access(tenant_id, ids[1], "offboard", admin)
    tenant_service.update_member_access(tenant_id, ids[1], "fresh", admin)
    assert documents.list_documents(member) == []
    assert documents.list_requests(member) == []
    assert documents.get_document(str(document_id), admin).title == "Old file"


def test_company_only_signing_scopes_immediate_policy_to_issuing_workspace(team_db):
    from types import SimpleNamespace

    factory, tenant_id, ids = team_db
    admin = "member0@example.local"
    member = "member1@example.local"
    with factory.begin() as db:
        doc = DocumentEntity(
            tenant_id=tenant_id, organization_id="team-test", title="Business PDF",
            original_filename="test.pdf", content_type="application/pdf", storage_key="company",
            sha256="f" * 64, version=1, status="ready", created_by=admin,
        )
        db.add(doc)
        db.flush()
        request = SimpleNamespace(document_id=doc.id)
    signer = SimpleNamespace(
        link_revoked_at=None, participant_role="external_signer", represented_tenant_id=None,
    )
    check = DatabaseSignatureWorkflowService._resolve_representation
    module.tenant_service.update_document_scope(tenant_id, ids[1], None, admin, sign_company_only=False)
    with factory() as db:
        check(db, request, signer, member, None)
    module.tenant_service.update_document_scope(tenant_id, ids[1], None, admin, sign_company_only=True)
    with factory() as db:
        with pytest.raises(WorkflowError, match="can only sign as a representative"):
            check(db, request, signer, member, None)
        signer.participant_role = "company_representative"
        signer.represented_tenant_id = tenant_id
        check(db, request, signer, member, None)
        db.get(TenantEntity, tenant_id).kind = "personal"
        db.flush()
        signer.participant_role = "external_signer"
        signer.represented_tenant_id = None
        check(db, request, signer, member, None)


def test_workspace_admin_can_transfer_management_to_an_active_member(team_db):
    _, tenant_id, members = team_db
    owner = "member0@example.local"
    successor = "member1@example.local"
    service = module.tenant_service

    service.update_member_role(tenant_id, members[1], "admin", owner)
    assert service.team(tenant_id, successor).can_manage
    service.update_member_role(tenant_id, members[0], "member", successor)
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        service.team(tenant_id, owner)


def test_workspace_admin_transfer_preserves_the_scheduled_successor(team_db):
    factory, tenant_id, members = team_db
    owner = "member0@example.local"
    successor = "member1@example.local"
    service = module.tenant_service
    with factory.begin() as db:
        db.scalar(select(BillingAccountEntity)).current_period_ends_at = (
            DateTimeService.utc_now() + timedelta(days=1)
        )

    service.update_member_role(tenant_id, members[1], "admin", owner)
    service.schedule_seat_roster(tenant_id, TenantSeatRosterUpdate(member_ids=[members[0]]), owner)
    with pytest.raises(WorkflowError, match="Schedule a successor"):
        service.update_member_role(tenant_id, members[0], "member", successor)


def test_organization_admin_branch_access_is_scoped_and_revocable(team_db, monkeypatch):
    from core_api.modules.signature_request import database_workflow_service as workflow

    factory, root_id, ids = team_db
    monkeypatch.setattr(workflow, "SessionLocal", factory)
    with factory.begin() as db:
        branch = TenantEntity(name="Branch", slug="branch", kind="business", parent_workspace_id=root_id,
                              **business_identity("11.444.777/0001-61", "QA Branch"))
        private = TenantEntity(name="Personal", slug="personal-scope", kind="personal")
        db.add_all([branch, private])
        db.flush()
        branch_id = branch.id
        db.add(BillingAccountEntity(tenant_id=branch_id, status="active", current_product_code="rubrica_team"))
        db.add(TenantMemberEntity(tenant_id=branch_id, auth_user_id="branch-manager@example.local", role="admin"))
        for tenant in [branch, private]:
            db.add(DocumentEntity(
                tenant_id=tenant.id, organization_id=tenant.slug, title=tenant.name,
                original_filename="test.pdf", content_type="application/pdf",
                storage_key=tenant.slug, sha256="f" * 64, version=1,
                status="ready", created_by="somebody@example.local",
            ))
        db.flush()
        doc = db.scalar(select(DocumentEntity).where(DocumentEntity.tenant_id == branch_id))
        document_id = doc.id
        request = SignatureRequestEntity(
            document_id=document_id, document_version=1, document_sha256="f" * 64,
            status="draft", expires_at=DateTimeService.utc_now() + timedelta(days=1),
            created_by="branch-manager@example.local",
        )
        db.add(request)
    service = module.tenant_service
    docs = DatabaseSignatureWorkflowService(None)
    owner = "member0@example.local"
    successor = "member1@example.local"
    manager = "branch-manager@example.local"

    assert {tenant.id for tenant in service.list_for(owner)} == {root_id, branch_id}
    assert {tenant.id for tenant in service.list_for(manager)} == {branch_id}
    assert [doc.title for doc in docs.list_documents(owner)] == ["Branch"]
    assert len(docs.list_requests(owner)) == 1
    assert docs.get_document(str(document_id), owner).title == "Branch"
    assert service.team(branch_id, owner).can_manage
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        service.team(root_id, manager)

    service.update_member_role(root_id, ids[1], "admin", owner)
    service.update_member_role(root_id, ids[0], "member", successor)
    assert docs.list_documents(owner) == []
    assert docs.list_requests(owner) == []
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        docs.get_document(str(document_id), owner)
    assert docs.get_document(str(document_id), successor).title == "Branch"


def test_closure_request_is_audited_reversible_and_leaves_workspace_active(team_db):
    factory, tenant_id, _ = team_db
    service = module.tenant_service
    admin = "member0@example.local"
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        service.update_closure_request(tenant_id, "member1@example.local", requested=True)

    first = service.update_closure_request(tenant_id, admin, requested=True)
    assert first.closure_requested_at is not None
    assert service.update_closure_request(tenant_id, admin, requested=True).closure_requested_at == first.closure_requested_at
    assert service.update_closure_request(tenant_id, admin, requested=False).closure_requested_at is None
    with factory() as db:
        assert db.get(TenantEntity, tenant_id).status == "active"
        assert set(db.scalars(select(AuditEventEntity.action))) == {
            "tenant.closure_requested", "tenant.closure_withdrawn",
        }


def test_closed_workspace_revokes_links_and_allows_only_temporary_admin_export(team_db, monkeypatch):
    from core_api.modules.signature_request import database_workflow_service as workflow

    factory, tenant_id, _ = team_db
    monkeypatch.setattr(workflow, "SessionLocal", factory)
    with factory.begin() as db:
        doc = DocumentEntity(
            tenant_id=tenant_id, organization_id="team-test", title="Archive",
            original_filename="archive.pdf", content_type="application/pdf",
            storage_key="archive", sha256="a" * 64, version=1, status="ready",
            created_by="member1@example.local",
        )
        db.add(doc)
        db.flush()
        doc_id = doc.id
        request = SignatureRequestEntity(
            document_id=doc.id, document_version=1, document_sha256="a" * 64,
            status="open", expires_at=DateTimeService.utc_now() + timedelta(days=1),
            created_by="member1@example.local",
        )
        db.add(request)
        db.flush()
        req_id = request.id

    admin, member = "member0@example.local", "member1@example.local"
    service = module.tenant_service
    docs = DatabaseSignatureWorkflowService(None)
    service.update_closure_request(tenant_id, admin, requested=True)
    closure = service.close_workspace(tenant_id, admin)
    assert closure.export_until is not None
    assert service.close_workspace(tenant_id, admin).export_until == closure.export_until
    assert docs.get_document(str(doc_id), admin).title == "Archive"
    assert docs.list_documents(member) == []
    with pytest.raises(WorkflowError, match="Workspace is closed"):
        docs.get_document(str(doc_id), member)
    with pytest.raises(WorkflowError, match="Workspace is closed"):
        docs.delete_document(str(doc_id), admin)

    with factory.begin() as db:
        assert db.get(SignatureRequestEntity, req_id).status == "cancelled"
        db.get(TenantEntity, tenant_id).workspace_closed_at = DateTimeService.utc_now() - timedelta(days=31)
    with pytest.raises(WorkflowError, match="Workspace is closed"):
        docs.get_document(str(doc_id), admin)
    assert service.list_for(admin) == []
    with factory() as db:
        assert db.get(DocumentEntity, doc_id).deleted_at is None


def test_member_permissions_are_saved_together_and_rolled_back_on_invalid_combination(team_db):
    factory, tenant_id, members = team_db
    service = module.tenant_service
    admin = "member0@example.local"
    result = service.update_member_role(
        tenant_id, members[1], "auditor", admin, scope="since_joined", sign_company_only=True,
    )
    updated = next(member for member in result.members if member.id == members[1])
    assert (updated.role, updated.document_scope, updated.sign_company_only) == ("auditor", "since_joined", True)

    with pytest.raises(WorkflowError, match="Administrators already have full workspace access"):
        service.update_member_role(tenant_id, members[1], "admin", admin, scope="all")
    with factory() as db:
        member = db.get(TenantMemberEntity, members[1])
        assert (member.role, member.document_scope, member.sign_company_only) == ("auditor", "since_joined", True)


def test_subscription_management_opens_only_the_customer_portal(team_db, monkeypatch):
    from types import SimpleNamespace

    from core_api.modules.billing import billing_service as billing

    factory, tenant_id, _ = team_db
    monkeypatch.setattr(billing, "SessionLocal", factory)
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity))
        account.provider_customer_id = "cus_test"
        account.provider_subscription_id = "sub_test"

    def open_portal(*, customer_id, return_url):
        assert customer_id == "cus_test"
        assert f"/plan?tenant={tenant_id}" in return_url
        return SimpleNamespace(url="https://billing.example.test/portal")

    service = billing.BillingService(SimpleNamespace(create_portal_session=open_portal))
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        service.open_subscription_management(tenant_id, "member1@example.local")
    result = service.open_subscription_management(tenant_id, "member0@example.local")
    assert result.portal_url == "https://billing.example.test/portal"


def test_plan_portal_accepts_a_new_interval_for_the_current_plan(team_db, monkeypatch):
    from types import SimpleNamespace

    from core_api.infrastructure.settings import settings
    from core_api.modules.billing import billing_service as billing

    factory, tenant_id, _ = team_db
    monkeypatch.setattr(billing, "SessionLocal", factory)
    monkeypatch.setattr(settings, "STRIPE_PRICE_TEAM_ANNUAL_BRL", "price_team_year_brl")
    with factory.begin() as db:
        db.get(TenantEntity, tenant_id).currency = "BRL"
        account = db.scalar(select(BillingAccountEntity))
        account.provider_customer_id = "cus_test"
        account.provider_subscription_id = "sub_test"
    arguments = {}

    def open_portal(**kwargs):
        arguments.update(kwargs)
        return SimpleNamespace(url="https://billing.example.test/confirm")

    service = billing.BillingService(SimpleNamespace(create_portal_session=open_portal))
    result = service.create_portal(tenant_id, "member0@example.local", "rubrica_team", "year")

    assert result.portal_url == "https://billing.example.test/confirm"
    assert arguments["price_id"] == "price_team_year_brl"
    assert arguments["return_url"].endswith(f"/plan?tenant={tenant_id}")
    assert f"tenant={tenant_id}&billing=updated" in arguments["completion_url"]


@pytest.mark.parametrize("subscription_status", ["active", "pending", "past_due", "unpaid", "paused"])
def test_workspace_closure_preserves_data_while_stripe_subscription_can_still_bill(
    team_db, subscription_status,
):
    factory, tenant_id, _ = team_db
    admin = "member0@example.local"
    service = module.tenant_service
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity))
        account.status = subscription_status
        account.provider_subscription_id = "sub_test_pending_cancellation"
        account.cancel_at_period_end = True

    service.update_closure_request(tenant_id, admin, requested=True)
    with pytest.raises(WorkflowError, match="Cancel the Stripe subscription"):
        service.close_workspace(tenant_id, admin)

    with factory() as db:
        tenant = db.get(TenantEntity, tenant_id)
        assert tenant.workspace_closed_at is None
        assert tenant.closure_requested_at is not None
        assert db.scalar(select(AuditEventEntity.id).where(AuditEventEntity.action == "tenant.closed")) is None


@pytest.mark.parametrize("seconds_before_deadline, expected", [(1, True), (0, False), (-1, False)])
def test_workspace_export_access_ends_at_the_exact_deadline(team_db, monkeypatch, seconds_before_deadline, expected):
    factory, tenant_id, _ = team_db
    service = module.tenant_service
    admin = "member0@example.local"
    service.update_closure_request(tenant_id, admin, requested=True)
    deadline = service.close_workspace(tenant_id, admin).export_until
    instant = deadline - timedelta(seconds=seconds_before_deadline)
    monkeypatch.setattr(DateTimeService, "utc_now", staticmethod(lambda: instant))

    with factory() as db:
        if expected:
            assert service.require_role(db, tenant_id, admin, {"admin"}, allow_export=True).role == "admin"
        else:
            with pytest.raises(WorkflowError) as failure:
                service.require_role(db, tenant_id, admin, {"admin"}, allow_export=True)
            assert failure.value.status_code == 410
    assert bool(service.list_for(admin)) is expected


@pytest.mark.parametrize(("name", "country"), [(None, "BR"), ("Member", None), ("  ", None)])
def test_incomplete_account_profile_cannot_create_personal_workspace(team_db, monkeypatch, name, country):
    monkeypatch.setattr(identity_client, "identity_summary", lambda *_, **_options: identity_client.IdentitySummary(
        account_status="active", identifier_type="BR_CPF", name=name, country_code=country,
    ))
    subject = "legacy-member@example.local"
    with pytest.raises(WorkflowError) as denied:
        module.tenant_service.create_personal_after_suspension(
            TenantCreate(name="Untrusted name", country_code="BR"), subject, None,
        )
    assert denied.value.code == "personal_profile_required"
    assert module.tenant_service.list_for(subject) == []


def test_identity_provider_failure_creates_no_personal_workspace(team_db, monkeypatch):
    def unavailable(*_args, **_options):
        raise httpx.ConnectError("synthetic Auth outage")

    monkeypatch.setattr(identity_client, "identity_summary", unavailable)
    subject = "legacy-member@example.local"
    with pytest.raises(WorkflowError) as denied:
        module.tenant_service.create_personal_after_suspension(TenantCreate(name="Legacy"), subject, None)
    assert denied.value.status_code == 503
    assert module.tenant_service.list_for(subject) == []


@pytest.mark.parametrize(
    ("seats", "documents", "upgrade", "expected"),
    [(7, 0, False, (10, 80, "rubrica_intermediate")),
     (0, 20, False, (3, 100, "rubrica_intermediate")),
     (1, 20, False, (4, 100, "rubrica_intermediate")),
     (0, 0, True, (17, 220, "rubrica_team"))],
)
def test_capacity_changes_apply_once_after_matching_paid_invoice(
    team_db, monkeypatch, seats, documents, upgrade, expected,
):
    import stripe

    from core_api.infrastructure.settings import settings
    from core_api.modules.billing import billing_service as billing_module
    from core_api.modules.billing import capacity_service as capacity
    from core_api.modules.billing.billing_entity import BillingPaymentEntity
    from core_api.modules.billing.billing_schema import BillingCapacityQuoteCreate
    from core_api.modules.billing.billing_service import BillingService

    factory, tenant_id, _ = team_db
    BillingPaymentEntity.__table__.create(factory.kw["bind"], checkfirst=True)
    monkeypatch.setattr(capacity, "SessionLocal", factory)
    monkeypatch.setattr(billing_module, "SessionLocal", factory)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    prices = {"price_professional": 6990, "price_team": 14990, "price_seat": 1490, "price_document": 30}
    for key, price_id in (
        ("PROFESSIONAL", "price_professional"), ("TEAM", "price_team"),
        ("SEAT", "price_seat"), ("DOCUMENT_PACK", "price_document"),
    ):
        monkeypatch.setattr(settings, f"STRIPE_PRICE_{key}_MONTHLY_BRL", price_id)

    def price(price_id):
        return {
            "id": price_id, "currency": "brl", "unit_amount": prices[price_id], "active": True,
            "recurring": {"interval": "month", "interval_count": 1},
        }

    def item(identifier, price_id, quantity):
        return {"id": identifier, "price": price(price_id), "quantity": quantity}

    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        account.provider = "stripe"
        account.provider_subscription_id = "sub_capacity"
        account.provider_customer_id = "cus_capacity"
        account.current_product_code = "rubrica_intermediate"
        account.contracted_seats = 10 if upgrade else 3

    starting_items = [item("si_base", "price_professional", 1)]
    if upgrade:
        starting_items.append(item("si_seats", "price_seat", 7))
    snapshot = {
        "id": "sub_capacity", "currency": "brl", "status": "active", "collection_method": "charge_automatically",
        "items": {"data": starting_items}, "latest_invoice": {"id": "in_base", "status": "paid"}, "customer": "cus_capacity",
    }
    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda *args, **kwargs: stripe.StripeObject.construct_from(snapshot, "fixture"))
    monkeypatch.setattr(capacity.StripeBillingProvider, "catalog_price", lambda self, price_id: price(price_id))
    monkeypatch.setattr(stripe.Invoice, "create_preview", lambda **kwargs: {"lines": {"data": [
        {"amount": 500, "parent": {"subscription_item_details": {"proration": True}}},
        {"amount": 6990, "parent": {"subscription_item_details": {"proration": False}}},
    ]}})
    changes = []

    def modify(subscription_id, **kwargs):
        changes.append((subscription_id, kwargs))
        assert kwargs["payment_behavior"] == "pending_if_incomplete"
        assert kwargs["proration_behavior"] == "always_invoice"
        target = {entry["id"]: entry for entry in starting_items}
        for change in kwargs["items"]:
            key = change.get("id") or "si_" + change["price"]
            existing = target.get(key)
            price_id = change.get("price") or existing["price"]["id"]
            target[key] = item(key, price_id, change["quantity"])
        snapshot["pending_update"] = {"subscription_items": list(target.values())}
        snapshot["latest_invoice"] = {
            "id": "in_capacity", "status": "open", "billing_reason": "subscription_update",
            "subscription": "sub_capacity", "customer": "cus_capacity", "currency": "brl",
            "hosted_invoice_url": "https://invoice.stripe.com/example",
        }
        return stripe.StripeObject.construct_from(snapshot, "fixture")

    monkeypatch.setattr(stripe.Subscription, "modify", modify)
    subject = "member0@example.local"
    request = BillingCapacityQuoteCreate(seats=seats, documents=documents, upgrade_to_team=upgrade)
    quote = capacity.quote_capacity(tenant_id, subject, request)
    assert (quote.contracted_seats, quote.documents_limit, quote.estimated_proration_minor) == (*expected[:2], 500)
    if seats == 7:
        assert quote.team_alternative_subtotal_minor == 14990
    assert not changes
    with pytest.raises(WorkflowError, match="Invalid capacity quote"):
        capacity.confirm_capacity(uuid4(), subject, quote.token)
    assert not changes
    result = capacity.confirm_capacity(tenant_id, subject, quote.token)
    assert result.status == "pending_payment" and result.invoice_url
    assert capacity.confirm_capacity(tenant_id, subject, quote.token).status == "pending_payment"
    assert len(changes) == 1
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        assert account.contracted_seats == (10 if upgrade else 3)
        assert account.extra_documents == 0
        invoice = {
            "id": "in_capacity", "customer": "cus_capacity", "subscription": "sub_capacity",
            "status": "paid", "billing_reason": "subscription_update", "amount_paid": 500, "currency": "brl",
        }
        service = BillingService()
        assert service._apply_event(db, "invoice.payment_succeeded", invoice | {"id": "in_unrelated"}, tenant_id) is False
        assert account.extra_documents == 0 and account.pending_provider_invoice_id == "in_capacity"
        assert service._apply_event(db, "invoice.payment_succeeded", invoice, tenant_id) is True
        assert (account.contracted_seats, service._active_plan_file_limit(account), account.current_product_code) == expected
        assert service._apply_event(db, "invoice.payment_succeeded", invoice, tenant_id) is False


def test_staging_seed_can_subscribe_to_its_current_business_plan_without_losing_test_access(team_db, monkeypatch):
    from core_api.infrastructure.settings import settings
    from core_api.modules.billing import billing_service as billing
    from core_api.modules.billing.providers.fake_provider import FakeBillingProvider
    from core_api.modules.billing.providers.protocol import ProviderCustomer
    from core_api.modules.tenant import business_upgrade_review as review

    factory, tenant_id, _ = team_db
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "BILLING_PROVIDER", "stripe")
    monkeypatch.setattr(settings, "STRIPE_PRICE_TEAM_MONTHLY_BRL", "price_test_team")
    monkeypatch.setattr(review, "SessionLocal", factory)
    monkeypatch.setattr(billing, "SessionLocal", factory)
    with factory.begin() as db:
        tenant = db.get(TenantEntity, tenant_id)
        tenant.country_code = "BR"
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        account.provider = "fake"

    class TestStripeProvider(FakeBillingProvider):
        customer_count = 0

        def create_customer(self, **_kwargs):
            self.customer_count += 1
            return ProviderCustomer("cus_seed_checkout")

    provider = TestStripeProvider()
    service = billing.BillingService(provider)
    admin = "member0@example.local"
    assert service.account(tenant_id, admin).can_activate_test_subscription
    for _ in range(2):
        checkout = service.create_checkout(tenant_id, admin, "rubrica_team")
        assert f"tenant={tenant_id}&checkout=success" in checkout.checkout_url
    assert provider.customer_count == 1
    after = service.account(tenant_id, admin)
    assert after.status == "active" and after.provider == "fake"
    assert after.provider_subscription_id is None and after.can_activate_test_subscription

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    assert not service.account(tenant_id, admin).can_activate_test_subscription
    with pytest.raises(WorkflowError, match="already active"):
        service.create_checkout(tenant_id, admin, "rubrica_team")


@pytest.mark.parametrize(("remove_seats", "remove_docs"), [(2, 0), (0, 20), (1, 15)])
def test_reduce_paid_addons_at_renewal(team_db, monkeypatch, remove_seats, remove_docs):
    import stripe

    from core_api.infrastructure.settings import settings
    from core_api.modules.billing import capacity_service as capacity
    from core_api.modules.billing.billing_schema import BillingCapacityQuoteCreate
    from core_api.modules.billing.billing_service import BillingService

    factory, tenant_id, _ = team_db
    monkeypatch.setattr(capacity, "SessionLocal", factory)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    prices = {"price_professional": 6990, "price_seat": 1490, "price_document": 30}
    for key, price_id in (
        ("PROFESSIONAL", "price_professional"), ("SEAT", "price_seat"), ("DOCUMENT_PACK", "price_document"),
    ):
        monkeypatch.setattr(settings, f"STRIPE_PRICE_{key}_MONTHLY_BRL", price_id)

    quantities = {"price_professional": 1, "price_seat": 2, "price_document": 20}

    def item(price_id, quantity):
        return {"id": f"si_{price_id}", "quantity": quantity, "price": {
            "id": price_id, "currency": "brl", "unit_amount": prices[price_id], "recurring": {"interval": "month"},
        }}

    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        account.provider = "stripe"
        account.provider_subscription_id = "sub_capacity"
        account.provider_customer_id = "cus_capacity"
        account.current_product_code = "rubrica_intermediate"
        account.contracted_seats = 5
        account.extra_documents = 20

    renewal = int((DateTimeService.utc_now() + timedelta(days=2)).timestamp())
    start = renewal - 30 * 24 * 60 * 60
    sub = {
        "id": "sub_capacity", "currency": "brl", "status": "active", "collection_method": "charge_automatically",
        "customer": "cus_capacity", "current_period_end": renewal,
        "items": {"data": [item(price_id, count) for price_id, count in quantities.items()]},
        "latest_invoice": {"id": "in_base", "status": "paid"},
    }
    phase = {
        "start_date": start, "end_date": renewal,
        "items": [{"price": price_id, "quantity": count} for price_id, count in quantities.items()],
    }
    schedule = {"id": "sub_sched_capacity", "subscription": "sub_capacity", "status": "active",
                "phases": [phase], "current_phase": {"start_date": start, "end_date": renewal}}
    modifications = []

    def create(*, from_subscription, idempotency_key):
        assert from_subscription == sub["id"] and idempotency_key.endswith("-create")
        sub["schedule"] = schedule["id"]
        return stripe.StripeObject.construct_from(schedule, "fixture")

    def modify(schedule_id, **kwargs):
        assert schedule_id == schedule["id"]
        modifications.append(kwargs)
        schedule.update(phases=kwargs["phases"], metadata=kwargs["metadata"])

    def release(schedule_id, **kwargs):
        assert schedule_id == schedule["id"]
        sub.pop("schedule")

    monkeypatch.setattr(stripe.Subscription, "retrieve", lambda *a, **k: stripe.StripeObject.construct_from(sub, "fixture"))
    monkeypatch.setattr(stripe.SubscriptionSchedule, "retrieve", lambda *a, **k: stripe.StripeObject.construct_from(schedule, "fixture"))
    monkeypatch.setattr(stripe.SubscriptionSchedule, "create", create)
    monkeypatch.setattr(stripe.SubscriptionSchedule, "modify", modify)
    monkeypatch.setattr(stripe.SubscriptionSchedule, "release", release)
    monkeypatch.setattr(stripe.Invoice, "create_preview", lambda **kwargs: pytest.fail("Reduction charged today"))
    monkeypatch.setattr(stripe.Subscription, "modify", lambda **kwargs: pytest.fail("Current capacity changed"))

    subject = "member0@example.local"
    with pytest.raises(WorkflowError, match="only remove purchased"):
        capacity.quote_capacity(tenant_id, subject, BillingCapacityQuoteCreate(reduce=True, seats=3))
    request = BillingCapacityQuoteCreate(reduce=True, seats=remove_seats, documents=remove_docs)
    quote = capacity.quote_capacity(tenant_id, subject, request)
    assert int(quote.effective_at.timestamp()) == renewal
    assert (quote.estimated_proration_minor, quote.contracted_seats, quote.documents_limit) == (0, 5 - remove_seats, 100 - remove_docs)
    assert capacity.confirm_capacity(tenant_id, subject, quote.token).status == "scheduled"
    assert capacity.confirm_capacity(tenant_id, subject, quote.token).status == "scheduled"
    assert len(modifications) == 1
    change = modifications[0]
    assert change["end_behavior"] == "release" and change["proration_behavior"] == "none"
    current, future = change["phases"]
    assert current["end_date"] == future["start_date"] == renewal
    assert {row["price"]: row["quantity"] for row in current["items"]} == quantities
    expected = quantities | {"price_seat": 2 - remove_seats, "price_document": 20 - remove_docs}
    assert {row["price"]: row["quantity"] for row in future["items"]} == {key: value for key, value in expected.items() if value}
    summary = capacity.current_capacity(tenant_id, subject)
    assert (summary.scheduled_seat_reduction, summary.scheduled_document_reduction) == (remove_seats, remove_docs)
    assert summary.can_reduce and not summary.can_purchase
    with factory() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        assert (account.contracted_seats, account.extra_documents) == (5, 20)

    if remove_seats == 1:
        undo = capacity.quote_capacity(tenant_id, subject, BillingCapacityQuoteCreate(reduce=True))
        assert capacity.confirm_capacity(tenant_id, subject, undo.token).status == "applied"
        assert capacity.current_capacity(tenant_id, subject).scheduled_reduction_at is None
        return

    with factory.begin() as db:
        updated = sub | {"items": {"data": [item(key, count) for key, count in expected.items() if count]}}
        assert BillingService._apply_event(db, "customer.subscription.updated", updated, tenant_id)
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        assert (account.contracted_seats, account.extra_documents) == (5 - remove_seats, 20 - remove_docs)
    sub.update(updated)
    schedule["current_phase"] = {"start_date": renewal}
    summary = capacity.current_capacity(tenant_id, subject)
    assert summary.scheduled_reduction_at is None and summary.can_purchase and summary.can_reduce


def test_member_document_allowance_is_private_and_enforced_per_workspace(team_db, monkeypatch):
    from core_api.modules.billing import billing_service as billing
    from core_api.modules.tenant.tenant_schema import MemberDocumentQuotaUpdate

    factory, tenant_id, ids = team_db
    monkeypatch.setattr(billing, "SessionLocal", factory)
    subject = "member1@example.local"
    service = billing.BillingService()
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        account.usage_period_starts_at = DateTimeService.utc_now() - timedelta(days=2)
        account.files_uploaded_in_period = 8
        db.add(DocumentEntity(
            tenant_id=tenant_id, organization_id="team-test", title="Synthetic upload",
            original_filename="test.pdf", content_type="application/pdf", storage_key="test.pdf",
            sha256="0" * 64, version=1, status="ready", created_by=subject,
            deleted_at=DateTimeService.utc_now(),
        ))

    admin = "member0@example.local"
    change = module.tenant_service.update_member_role
    change(tenant_id, ids[1], "member", admin, document_quota=MemberDocumentQuotaUpdate(limit=1, show_workspace_quota=False))
    summary = service.member_document_allowance(tenant_id, subject)
    assert (summary.used, summary.limit, summary.workspace_used, summary.workspace_limit) == (1, 1, None, None)
    with factory.begin() as db, pytest.raises(WorkflowError) as denied:
        service.consume_document(db, tenant_id, subject)
    assert denied.value.code == "member_document_limit"

    change(tenant_id, ids[1], "member", admin, document_quota=MemberDocumentQuotaUpdate(limit=10, show_workspace_quota=True))
    summary = service.member_document_allowance(tenant_id, subject)
    assert (summary.used, summary.limit, summary.workspace_used, summary.workspace_limit) == (1, 10, 8, 220)
    assert service.member_document_allowance(tenant_id, "member2@example.local").used == 0
    with factory.begin() as db:
        account = db.scalar(select(BillingAccountEntity).filter_by(tenant_id=tenant_id))
        account.files_uploaded_in_period = 220
        with pytest.raises(WorkflowError, match="Monthly file allowance"):
            service.consume_document(db, tenant_id, subject)
        assert account.files_uploaded_in_period == 220
        account.usage_period_starts_at = DateTimeService.utc_now() + timedelta(seconds=1)
        account.files_uploaded_in_period = 0
    assert service.member_document_allowance(tenant_id, subject).used == 0


@pytest.mark.parametrize(("country", "value", "kind", "currency"), [
    ("US", "12-3456789", "US_EIN", "USD"),
    ("PT", "501964843", "PT_NIPC", "EUR"),
    ("ES", "B12345674", "ES_NIF_ENTITY", "EUR"),
    ("JP", "8700110005901", "JP_CORPORATE_NUMBER", "JPY"),
])
def test_foreign_registration_prepares_separate_workspace_in_company_currency(team_db, monkeypatch, country, value, kind, currency):
    from core_api.modules.tenant import business_upgrade_review as review
    from core_api.modules.tenant.tenant_schema import TenantBusinessConversion

    factory, source_id, _ = team_db
    review.BusinessUpgradeReviewEntity.__table__.create(factory.kw["bind"], checkfirst=True)
    monkeypatch.setattr(review, "SessionLocal", factory)
    with factory.begin() as db:
        source = db.get(TenantEntity, source_id)
        source.kind, source.country_code, source.currency = "personal", "BR", "BRL"
    subject = "member0@example.local"
    payload = TenantBusinessConversion(legal_name="Foreign example", registration_country=country, registration_value=value)
    request = review.request_review(source_id, payload, subject)
    assert request.registration_type == kind and request.registration_country == country
    assert value not in request.model_dump_json()
    review.record_decision(request.id, "approved", "operator")
    business_id = review.prepare_business_checkout(source_id, subject)
    assert business_id != source_id
    with factory() as db:
        business = db.get(TenantEntity, business_id)
        assert (business.kind, business.country_code, business.registration_country, business.currency) == ("business", country, country, currency)
        assert (business.registration_type, business.registration_source) == (kind, "manual_review")
        assert business.registration_value_encrypted and business.registration_lookup_hmac
        assert value not in module.tenant_service._read(business, "admin").model_dump_json()
        source = db.get(TenantEntity, source_id)
        assert (source.kind, source.country_code, source.currency) == ("personal", "BR", "BRL")


def test_japanese_branch_inherits_registration_without_duplicate_ciphertext_or_ownership(team_db, monkeypatch):
    from core_api.modules.tenant import business_upgrade_review as review
    from core_api.modules.tenant.tenant_identity import protect_company_identifier
    from core_api.modules.tenant.tenant_schema import TenantBusinessConversion

    factory, headquarters_id, _ = team_db
    review.BusinessUpgradeReviewEntity.__table__.create(factory.kw["bind"], checkfirst=True)
    monkeypatch.setattr(review, "SessionLocal", factory)
    with factory.begin() as db:
        headquarters = db.get(TenantEntity, headquarters_id)
        headquarters.legal_name = "Synthetic Japanese Company"
        headquarters.registration_country, headquarters.registration_type = "JP", "JP_CORPORATE_NUMBER"
        headquarters.country_code, headquarters.currency = "JP", "JPY"
        headquarters.registration_value_encrypted, headquarters.registration_lookup_hmac, headquarters.registration_masked = protect_company_identifier("JP", "8700110005901")
    subject = "member0@example.local"
    payload = TenantBusinessConversion(legal_name="Osaka Unit", registration_country="JP", use_parent_registration=True)
    with pytest.raises(WorkflowError, match="Tenant access denied"):
        review.request_review(headquarters_id, payload, "member1@example.local", branch=True)
    with pytest.raises(WorkflowError, match="headquarters country"):
        review.request_review(headquarters_id, payload.model_copy(update={"registration_country": "US"}), subject, branch=True)
    request = review.request_review(headquarters_id, payload, subject, branch=True)
    assert request.use_parent_registration and request.registration_type == "JP_CORPORATE_NUMBER"
    assert review.request_review(headquarters_id, payload, subject, branch=True) == request
    review.record_decision(request.id, "approved", "operator")
    branch_id = review.prepare_business_checkout(headquarters_id, subject, branch_review_id=request.id)
    with factory() as db:
        branch, headquarters = db.get(TenantEntity, branch_id), db.get(TenantEntity, headquarters_id)
        assert (branch.name, branch.legal_name, branch.parent_workspace_id) == ("Osaka Unit", headquarters.legal_name, headquarters_id)
        assert (branch.registration_source, branch.registration_masked) == ("parent_workspace", headquarters.registration_masked)
        assert branch.registration_value_encrypted is None and branch.registration_lookup_hmac is None
        assert db.get(review.BusinessUpgradeReviewEntity, request.id).cnpj_encrypted is None


def test_brazilian_branch_requires_its_own_registration(team_db, monkeypatch):
    from core_api.modules.tenant import business_upgrade_review as review
    from core_api.modules.tenant.tenant_schema import TenantBusinessConversion

    factory, headquarters_id, _ = team_db
    monkeypatch.setattr(review, "SessionLocal", factory)
    payload = TenantBusinessConversion(legal_name="Unidade", registration_country="BR", use_parent_registration=True)
    with pytest.raises(WorkflowError, match="Brazilian branch CNPJ"):
        review.request_review(headquarters_id, payload, "member0@example.local", branch=True)


def test_business_price_preview_uses_registration_country_without_changing_personal_price(team_db, monkeypatch):
    from core_api.modules.billing import billing_service as billing
    from core_api.modules.billing.billing_service import BillingService
    from core_api.modules.billing.providers.fake_provider import FakeBillingProvider
    from core_api.infrastructure.settings import settings

    factory, source_id, _ = team_db
    monkeypatch.setattr(billing, "SessionLocal", factory)
    monkeypatch.setattr(settings, "BILLING_PROVIDER", "stripe")
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_synthetic")
    monkeypatch.setattr(BillingService, "_price_for_currency", staticmethod(
        lambda currency, product, interval: f"{currency}:{product}:{interval}"
    ))

    class Catalog:
        def catalog_price(self, price_id):
            currency, _, interval = price_id.split(":")
            return {"active": True, "currency": currency.lower(), "unit_amount": 1234,
                    "recurring": {"interval": interval, "interval_count": 1}}

    monkeypatch.setattr(billing, "StripeBillingProvider", Catalog)
    with factory.begin() as db:
        source = db.get(TenantEntity, source_id)
        source.kind, source.country_code = "personal", "BR"
    service = BillingService(FakeBillingProvider())
    prices = service.plan_prices(source_id, "member0@example.local", business_country="JP")
    assert {(item.product_code, item.currency) for item in prices} == {
        ("rubrica_base", "BRL"), ("rubrica_intermediate", "JPY"), ("rubrica_team", "JPY"),
    }
