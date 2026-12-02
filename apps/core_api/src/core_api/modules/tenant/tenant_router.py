from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from uuid import UUID

from core_api.infrastructure.auth_context import AuthContext, require_permission
from core_api.infrastructure.settings import settings
from core_api.modules.tenant.tenant_schema import (
    TenantBusinessConversion,
    TenantCreate,
    TenantDocumentScopeUpdate,
    TenantMemberCreate,
    TenantMemberAccessUpdate,
    TenantMemberInvitation,
    TenantMemberRoleUpdate,
    TenantMemberRead,
    TenantProvision,
    TenantPreferencesUpdate,
    TenantRead,
    TenantAccessState,
    TenantTeamRead,
    TenantTeamUpdate,
    TenantSeatRosterUpdate,
    WorkspaceClosureUpdate,
)
from core_api.modules.tenant.business_upgrade_review import BusinessUpgradeReviewRead, list_branch_reviews, read_review, request_review
from core_api.modules.tenant.tenant_service import tenant_service
from shared_kernel.security.service_tokens import verify_service_token


router = APIRouter(prefix="/tenants", tags=["tenants"])
internal_router = APIRouter(prefix="/internal/tenants", tags=["internal tenants"])


@internal_router.post("/provision", response_model=TenantRead, include_in_schema=False)
async def provision_tenant(
    payload: TenantProvision,
    x_rubrica_service: str | None = Header(default=None),
    x_rubrica_service_key: str | None = Header(default=None),
) -> TenantRead:
    if (
        x_rubrica_service != "auth_api"
        or not settings.CORE_INTERNAL_SERVICE_KEY
        or not verify_service_token(
            x_rubrica_service_key or "",
            settings.CORE_INTERNAL_SERVICE_KEY,
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Service authentication failed",
        )
    return tenant_service.provision_owner(payload)


@router.get("", response_model=list[TenantRead])
async def list_tenants(context: AuthContext = Depends(require_permission("documents:read"))) -> list[TenantRead]:
    return tenant_service.list_for(context.subject)


@router.get("/access-state", response_model=TenantAccessState)
async def tenant_access_state(
    context: AuthContext = Depends(require_permission("documents:read")),
) -> TenantAccessState:
    return tenant_service.access_state(context.subject)


@router.post(
    "/personal-after-suspension",
    response_model=TenantRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_personal_tenant_after_suspension(
    payload: TenantCreate,
    context: AuthContext = Depends(require_permission("documents:write")),
) -> TenantRead:
    return tenant_service.create_personal_after_suspension(
        payload, context.subject, context.user_id
    )


@router.post("", response_model=TenantRead, status_code=status.HTTP_201_CREATED)
async def create_tenant(payload: TenantCreate, context: AuthContext = Depends(require_permission("documents:write"))) -> TenantRead:
    return tenant_service.create(payload, context.subject)


@router.post("/{tenant_id}/members", status_code=status.HTTP_204_NO_CONTENT)
async def add_tenant_member(tenant_id: UUID, payload: TenantMemberCreate, context: AuthContext = Depends(require_permission("users:write"))) -> Response:
    tenant_service.add_member(tenant_id, payload, context.subject)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{tenant_id}/member-invitations", status_code=status.HTTP_204_NO_CONTENT)
async def invite_tenant_member(tenant_id: UUID, payload: TenantMemberInvitation, context: AuthContext = Depends(require_permission("users:write"))) -> Response:
    tenant_service.invite_member(tenant_id, payload, context.subject)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{tenant_id}/members", response_model=list[TenantMemberRead])
async def list_tenant_members(
    tenant_id: UUID,
    context: AuthContext = Depends(require_permission("users:read")),
) -> list[TenantMemberRead]:
    return tenant_service.list_members(tenant_id, context.subject)


@router.post("/{tenant_id}/business", response_model=TenantRead)
async def convert_tenant_to_business(
    tenant_id: UUID,
    payload: TenantBusinessConversion,
    context: AuthContext = Depends(require_permission("users:write")),
) -> TenantRead:
    return tenant_service.convert_to_business(tenant_id, payload, context.subject)


@router.patch("/{tenant_id}/preferences", response_model=TenantRead)
async def update_tenant_preferences(
    tenant_id: UUID,
    payload: TenantPreferencesUpdate,
    context: AuthContext = Depends(require_permission("users:write")),
) -> TenantRead:
    return tenant_service.update_preferences(tenant_id, payload, context.subject)


@router.get("/{tenant_id}/team", response_model=TenantTeamRead)
async def read_team(tenant_id: UUID, context: AuthContext = Depends(require_permission("documents:read"))) -> TenantTeamRead:
    return tenant_service.team(tenant_id, context.subject)


@router.patch("/{tenant_id}/team", response_model=TenantTeamRead)
async def update_team(tenant_id: UUID, payload: TenantTeamUpdate, context: AuthContext = Depends(require_permission("users:write"))) -> TenantTeamRead:
    return tenant_service.update_team(tenant_id, payload, context.subject)


@router.put("/{tenant_id}/team/next-cycle", response_model=TenantTeamRead)
async def schedule_next_cycle_seats(
    tenant_id: UUID,
    payload: TenantSeatRosterUpdate,
    context: AuthContext = Depends(require_permission("users:write")),
) -> TenantTeamRead:
    return tenant_service.schedule_seat_roster(
        tenant_id, payload, context.subject
    )


@router.patch("/{tenant_id}/team/{member_id}/role", response_model=TenantTeamRead)
async def update_team_member_role(
    tenant_id: UUID,
    member_id: UUID,
    payload: TenantMemberRoleUpdate,
    context: AuthContext = Depends(require_permission("users:write")),
) -> TenantTeamRead:
    return tenant_service.update_member_role(
        tenant_id, member_id, payload.role, context.subject,
        scope=payload.document_scope, sign_company_only=payload.sign_company_only,
        stamp_access=payload.stamp_access, edit_branch_logo=payload.edit_branch_logo, edit_request_logo=payload.edit_request_logo,
    )

@router.patch("/{tenant_id}/team/{member_id}/document-scope", response_model=TenantTeamRead)
async def update_member_document_scope(
    tenant_id: UUID,
    member_id: UUID,
    payload: TenantDocumentScopeUpdate,
    context: AuthContext = Depends(require_permission("users:write")),
) -> TenantTeamRead:
    return tenant_service.update_document_scope(
        tenant_id, member_id, payload.document_scope, context.subject,
        sign_company_only=payload.sign_company_only,
    )

@router.post("/{tenant_id}/business-upgrade-review", response_model=BusinessUpgradeReviewRead)
async def submit_business_upgrade_review(
    tenant_id: UUID,
    payload: TenantBusinessConversion,
    context: AuthContext = Depends(require_permission("users:write")),
) -> BusinessUpgradeReviewRead:
    return request_review(tenant_id, payload, context.subject)

@router.get("/{tenant_id}/business-upgrade-review", response_model=BusinessUpgradeReviewRead | None)
async def read_business_upgrade_review(
    tenant_id: UUID,
    context: AuthContext = Depends(require_permission("users:write")),
) -> BusinessUpgradeReviewRead | None:
    return read_review(tenant_id, context.subject)

@router.patch("/{tenant_id}/team/{member_id}/access", response_model=TenantTeamRead)
async def update_team_member_access(
    tenant_id: UUID,
    member_id: UUID,
    payload: TenantMemberAccessUpdate,
    context: AuthContext = Depends(require_permission("users:write")),
) -> TenantTeamRead:
    return tenant_service.update_member_access(tenant_id, member_id, payload.action, context.subject)


@router.get("/{tenant_id}/branches", response_model=list[BusinessUpgradeReviewRead])
async def list_branches(
    tenant_id: UUID,
    context: AuthContext = Depends(require_permission("users:write")),
) -> list[BusinessUpgradeReviewRead]:
    return list_branch_reviews(tenant_id, context.subject)


@router.post("/{tenant_id}/branches", response_model=BusinessUpgradeReviewRead)
async def request_branch(
    tenant_id: UUID,
    payload: TenantBusinessConversion,
    context: AuthContext = Depends(require_permission("users:write")),
) -> BusinessUpgradeReviewRead:
    return request_review(tenant_id, payload, context.subject, branch=True)


@router.put("/{tenant_id}/closure-request", response_model=TenantTeamRead)
async def update_closure_request(
    tenant_id: UUID,
    payload: WorkspaceClosureUpdate,
    context: AuthContext = Depends(require_permission("users:write")),
) -> TenantTeamRead:
    return tenant_service.update_closure_request(tenant_id, context.subject, requested=payload.requested)


@router.post("/{tenant_id}/close", response_model=TenantTeamRead)
async def close_workspace(
    tenant_id: UUID,
    context: AuthContext = Depends(require_permission("users:write")),
) -> TenantTeamRead:
    return tenant_service.close_workspace(tenant_id, context.subject)
