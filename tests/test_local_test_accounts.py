"""Local fixtures must be isolated and safe to rerun during billing tests."""
import pytest
from sqlalchemy import MetaData, create_engine, func, select
from sqlalchemy.orm import sessionmaker

from toolbox.seeds import local_test_accounts as seed
from toolbox.seeds import lifetime_account as lifetime_module
from core_api.modules.tenant import tenant_service as tenant_module


@pytest.mark.parametrize("environment", [None, "production", "prod", "test"])
def test_seed_rejects_nonlocal_environment(monkeypatch, environment):
    monkeypatch.setenv("ALLOW_LOCAL_TEST_SEED", "1")
    if environment is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", environment)
    with pytest.raises(RuntimeError, match="ENVIRONMENT"):
        seed.main()


def test_seed_requires_explicit_opt_in(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("ALLOW_LOCAL_TEST_SEED", raising=False)
    with pytest.raises(RuntimeError, match="ALLOW_LOCAL_TEST_SEED"):
        seed.main()


def test_staging_seed_requires_staging_opt_in(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("ALLOW_LOCAL_TEST_SEED", "1")
    monkeypatch.delenv("ALLOW_STAGING_TEST_SEED", raising=False)
    with pytest.raises(RuntimeError, match="ALLOW_STAGING_TEST_SEED"):
        seed.main()


def test_seed_preserves_downgrade_and_membership_state(monkeypatch):
    auth_engine = create_engine("sqlite://")
    core_engine = create_engine("sqlite://")
    for entity in (seed.UserEntity, seed.UserRoleEntity):
        entity.__table__.create(auth_engine)
    for entity in (seed.TenantEntity, seed.TenantMemberEntity, seed.BillingAccountEntity, lifetime_module.BillingEventEntity):
        entity.__table__.create(core_engine)
    auth = sessionmaker(auth_engine, expire_on_commit=False)
    core = sessionmaker(core_engine, expire_on_commit=False)
    monkeypatch.setattr(seed, "AuthSessionLocal", auth)
    monkeypatch.setattr(seed, "CoreSessionLocal", core)
    monkeypatch.setattr(lifetime_module, "SessionLocal", core)
    monkeypatch.setattr(tenant_module, "SessionLocal", core)
    monkeypatch.setattr(seed, "_expired_signature_request_fixture", lambda: None)
    monkeypatch.setattr(seed, "_ensure_test_cpf", lambda *_args: None)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("ALLOW_LOCAL_TEST_SEED", "1")
    seed.main()
    with auth() as db:
        users = db.scalars(select(seed.UserEntity)).all()
        assert len(users) == 14
        assert all(u.email_verified and u.mfa_exempt and not u.mfa_enabled and u.is_active for u in users)
        ids = {u.id for u in users}
    with core.begin() as db:
        accounts = db.scalars(select(seed.BillingAccountEntity)).all()
        assert sum(a.current_product_code == "rubrica_base" for a in accounts) == 1
        for product, count in (("rubrica_intermediate", 3), ("rubrica_team", 6)):
            account = next(a for a in accounts if a.current_product_code == product)
            assert not account.complimentary_lifetime
            assert db.scalar(select(func.count()).select_from(seed.TenantMemberEntity).where(
                seed.TenantMemberEntity.tenant_id == account.tenant_id)) == count
        lifetime = next(a for a in accounts if a.complimentary_lifetime)
        assert lifetime.provider is None
        assert db.scalar(select(func.count()).select_from(seed.TenantMemberEntity).where(
            seed.TenantMemberEntity.tenant_id == lifetime.tenant_id)) == 3
        team_id = account.tenant_id
        account.current_product_code = "rubrica_intermediate"
        account.files_uploaded_in_period = 17
        member = db.scalar(select(seed.TenantMemberEntity).where(
            seed.TenantMemberEntity.tenant_id == team_id,
            seed.TenantMemberEntity.role == "member"))
        member.status = "suspended"
        member_id = member.id
    # Simulate an unused personal tenant left by the previous seed.
    with core.begin() as db:
        email, name = seed.TEAM[1]
        with auth() as auth_db:
            user_id = auth_db.scalar(select(seed.UserEntity.id).where(seed.UserEntity.email == email))
        legacy = seed.TenantEntity(name=name, slug="legacy-local-personal", kind="personal")
        db.add(legacy)
        db.flush()
        legacy_id = legacy.id
        db.add(seed.TenantMemberEntity(tenant_id=legacy_id, auth_user_id=email, auth_user_uuid=user_id, role="admin"))
        db.add(seed.BillingAccountEntity(tenant_id=legacy_id, status="not_configured"))
    seed.main()
    with auth() as db:
        assert set(db.scalars(select(seed.UserEntity.id))) == ids
    with core() as db:
        account = db.scalar(select(seed.BillingAccountEntity).where(seed.BillingAccountEntity.tenant_id == team_id))
        assert account.current_product_code == "rubrica_intermediate"
        assert account.files_uploaded_in_period == 17
        assert db.get(seed.TenantMemberEntity, member_id).status == "suspended"
        assert db.get(seed.TenantEntity, legacy_id).deleted_at is not None
        assert db.scalar(select(func.count()).select_from(seed.TenantEntity).where(seed.TenantEntity.deleted_at.is_(None))) == 5


def test_staging_checkout_accounts_have_distinct_markets_and_are_safe_to_reseed(monkeypatch):
    auth_engine = create_engine("sqlite://")
    core_engine = create_engine("sqlite://")
    for entity in (seed.UserEntity, seed.UserRoleEntity):
        entity.__table__.create(auth_engine)
    # The fixture exercises seeding logic, while PostgreSQL owns the regex constraint.
    metadata = MetaData()
    seed.UserEntity.__table__.to_metadata(metadata)
    identifiers = seed.UserIdentifierEntity.__table__.to_metadata(metadata)
    country_check = next(
        constraint for constraint in identifiers.constraints
        if constraint.name == "ck_user_identifier_country_code"
    )
    identifiers.constraints.remove(country_check)
    identifiers.create(auth_engine)
    for entity in (seed.TenantEntity, seed.TenantMemberEntity, seed.BillingAccountEntity):
        entity.__table__.create(core_engine)
    auth = sessionmaker(auth_engine, expire_on_commit=False)
    core = sessionmaker(core_engine, expire_on_commit=False)
    monkeypatch.setattr(seed, "AuthSessionLocal", auth)
    monkeypatch.setattr(tenant_module, "SessionLocal", core)
    monkeypatch.setattr(seed, "hash_password", lambda _: "synthetic-test-hash")

    accounts = seed.STAGING_CHECKOUT_ACCOUNTS
    users = seed._auth_users("fixture-password", accounts)
    seed._personal_tenants(users, accounts)
    assert seed._auth_users("fixture-password", accounts) == users
    seed._personal_tenants(users, accounts)

    with auth() as db:
        assert db.scalar(select(func.count()).select_from(seed.UserIdentifierEntity)) == 4
        for email, (country, _, locale) in seed.STAGING_CHECKOUT_MARKETS.items():
            user = db.get(seed.UserEntity, users[email])
            identifier = db.scalar(select(seed.UserIdentifierEntity).where(
                seed.UserIdentifierEntity.user_id == user.id,
            ))
            assert user.preferred_locale == locale
            assert identifier.issuing_country == country
            assert identifier.identifier_type == ("BR_CPF" if country == "BR" else "PASSPORT")
    with core() as db:
        markets = set(db.execute(select(seed.TenantEntity.country_code, seed.TenantEntity.currency)))
        assert markets == {("BR", "BRL"), ("US", "USD"), ("PT", "EUR"), ("JP", "JPY")}
        assert db.scalar(select(func.count()).select_from(seed.TenantEntity)) == 4


def test_staging_recreates_paid_workspace_ids_and_seeds_personal_signers(monkeypatch):
    from uuid import UUID, uuid4

    from auth_api.infrastructure.settings import settings as auth_settings
    from core_api.infrastructure.settings import settings

    engine = create_engine("sqlite://")
    session = sessionmaker(engine)
    entities = (seed.TenantEntity, seed.TenantMemberEntity, seed.BillingAccountEntity)
    for entity in entities:
        entity.__table__.create(engine)
    monkeypatch.setattr(seed, "CoreSessionLocal", session)
    monkeypatch.setattr(tenant_module, "SessionLocal", session)
    monkeypatch.setattr(auth_settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "ENVIRONMENT", "staging")
    monkeypatch.setattr(settings, "BILLING_PROVIDER", "stripe")
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_fixture")
    monkeypatch.setenv("ENVIRONMENT", "staging")
    monkeypatch.setenv("ALLOW_STAGING_TEST_SEED", "1")

    def provision(ids):
        users = {email: uuid4() for email, _ in seed.ACCOUNTS}
        seed._personal_tenants(users, seed.ACCOUNTS, workspace_ids=ids)
        essential = seed._essential_plan(users)
        businesses = [
            seed._business_tenant(users, accounts, cnpj, name, plan, workspace_id=ids.get(cnpj), staging=True)
            for accounts, cnpj, name, plan in seed.PAID_BUSINESSES
        ]
        return users, (essential, *businesses)

    from toolbox.seeds.staging_workspace_scenarios import _business

    users, original_ids = provision({})
    with session.begin() as db:
        scenario = _business(db, "sede", workspace_ids={})
        scenario_id = scenario.id
        scenario.registration_source = "stripe"
        scenario.registration_verification_status = "stripe_cnpj_required"
    with session.begin() as db:
        assert _business(db, "sede", workspace_ids={}).id == scenario_id
    team_id = original_ids[-1]
    with session.begin() as db:
        team = db.get(seed.TenantEntity, team_id)
        team.registration_source = "stripe"
        team.registration_verification_status = "stripe_cnpj_required"
        billing = db.scalar(select(seed.BillingAccountEntity).filter_by(tenant_id=team_id))
        billing.provider = "stripe"
        billing.provider_subscription_id = "sub_team_fixture"
    members, cnpj, name, plan = seed.PAID_BUSINESSES[-1]
    assert seed._business_tenant(users, members, cnpj, name, plan, staging=True) == team_id
    with session() as db:
        assert db.get(seed.TenantEntity, team_id).registration_verification_status == "stripe_cnpj_required"
        assert db.scalar(select(seed.BillingAccountEntity).filter_by(tenant_id=team_id)).provider_subscription_id == "sub_team_fixture"
    captured = seed._stripe_workspace_ids()
    assert set(captured.values()) == {str(value) for value in (*original_ids, scenario_id)}
    with pytest.raises(RuntimeError, match="not owned by the local seed"):
        seed._business_tenant(users | {members[0][0]: uuid4()}, members, cnpj, name, plan, staging=True)

    for entity in reversed(entities):
        entity.__table__.drop(engine)
    for entity in entities:
        entity.__table__.create(engine)

    users, rebuilt_ids = provision({key: UUID(value) for key, value in captured.items()})
    assert rebuilt_ids == original_ids
    with session.begin() as db:
        assert _business(db, "sede", workspace_ids={"staging-cenario-sede": scenario_id}).id == scenario_id
    with session.begin() as db:
        db.get(seed.TenantEntity, scenario_id).registration_lookup_hmac = "not-the-fixture"
    with pytest.raises(RuntimeError, match="outside the staging scenario seed"):
        seed._stripe_workspace_ids()
    with session.begin() as db:
        members = db.scalars(select(seed.TenantMemberEntity).where(
            seed.TenantMemberEntity.tenant_id == rebuilt_ids[-1],
        )).all()
        for member in members:
            member.sign_company_only = True
        suspended = users[seed.TEAM[-1][0]]
        next(member for member in members if member.auth_user_uuid == suspended).status = "suspended"

    for accounts, cnpj, name, plan in seed.PAID_BUSINESSES:
        seed._business_tenant(users, accounts, cnpj, name, plan, staging=True)

    with session() as db:
        for members, tenant_id in zip((seed.PROFESSIONAL, seed.TEAM), rebuilt_ids[1:], strict=True):
            for email, _ in members:
                member = db.scalar(select(seed.TenantMemberEntity).where(
                    seed.TenantMemberEntity.tenant_id == tenant_id,
                    seed.TenantMemberEntity.auth_user_uuid == users[email],
                ))
                assert member.sign_company_only == (users[email] == suspended)
                assert member.status == ("suspended" if users[email] == suspended else "active")
                assert db.scalar(select(seed.TenantEntity.id).join(seed.TenantMemberEntity).where(
                    seed.TenantEntity.kind == "personal", seed.TenantMemberEntity.auth_user_uuid == users[email],
                )) is not None
    engine.dispose()
