from ipaddress import ip_address
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from starlette.concurrency import run_in_threadpool

from core_api.infrastructure.auth_context import AuthContext, authenticated_context, require_permission
from core_api.infrastructure.content_disposition import pdf_content_disposition
from core_api.infrastructure.pdf_response import PDFStreamingResponse
from core_api.modules.signature_request.workflow_schema import (
    AuditEventRead,
    OpenSignatureRequest,
    ReopenSignatureRequest,
    SignCommand,
    SignatureRequestCreate,
    SignatureRequestInput,
    SignatureRequestRead,
    SignatureEvidenceRead,
    SignerCreate,
    SelfSignerCreate,
    SignerContactRead,
    SigningLinkRead,
    SignerRead,
    SignerRepresentativeRead,
    SignerSignatureModeUpdate,
    SignerWorkspaceChoiceUpdate,
    SigningRead,
    StampCapabilitiesRead,
    StampConfiguration,
    StampCustomization,
    WorkspaceStampIdentityRead,
    WorkspaceStampIdentityUpdate,
    WorkspaceStampLogoUpdate,
)
from core_api.modules.signature_request.database_workflow_service import database_workflow_service as workflow_service
from core_api.modules.signature_request.notification_client import SignatureInvitationDeliveryError
from core_api.modules.signature_request.identity_client import identity_summary

from core_api.infrastructure.workspace_scope import bind_dashboard_workspace


router = APIRouter(dependencies=[Depends(bind_dashboard_workspace)])


@router.get("/tenants/{tenant_id}/signer-contacts", response_model=list[SignerContactRead], tags=["signature requests - query"])
def list_signer_contacts(tenant_id: UUID, q: str = Query(default="", max_length=254), context: AuthContext = Depends(require_permission("signature_requests:read"))) -> list[SignerContactRead]:
    return workflow_service.list_signer_contacts(tenant_id, context.subject, q)


async def administrator_context(context: AuthContext = Depends(authenticated_context)) -> AuthContext:
    if "signature_admin" not in context.roles and "*" not in context.permission_keys:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Administrator access required")
    return context


@router.get("/signature-requests", response_model=list[SignatureRequestRead], tags=["signature requests - query"])
async def list_requests(context: AuthContext = Depends(require_permission("signature_requests:read"))) -> list[SignatureRequestRead]:
    return workflow_service.list_requests(context.subject)


@router.get("/signature-requests/{request_id}", response_model=SignatureRequestRead, tags=["signature requests - query"])
async def get_request(request_id: UUID, context: AuthContext = Depends(require_permission("signature_requests:read"))) -> SignatureRequestRead:
    return workflow_service.get_request(request_id, context.subject)


@router.post("/signature-requests", response_model=SignatureRequestRead, status_code=status.HTTP_201_CREATED, tags=["signature requests - command"])
async def create_request(payload: SignatureRequestInput, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> SignatureRequestRead:
    return workflow_service.create_request(SignatureRequestCreate(**payload.model_dump(), created_by=context.subject))


@router.get("/signature-requests/{request_id}/signers", response_model=list[SignerRead], tags=["signature requests - query"])
async def list_signers(request_id: UUID, context: AuthContext = Depends(require_permission("signature_requests:read"))) -> list[SignerRead]:
    signers = workflow_service.list_signers(request_id, context.subject)
    return [
        signer.model_copy(
            update={
                "identity_account_status": summary.account_status,
                "identity_document_type": summary.identifier_type,
                "identity_document_country": summary.issuing_country,
                "identity_document_masked": summary.masked_display,
            }
        )
        for signer in signers
        for summary in [identity_summary(signer.email)]
    ]


@router.get("/signature-requests/{request_id}/representatives", response_model=list[SignerRepresentativeRead], tags=["signature requests - query"])
def list_signer_representatives(
    request_id: UUID,
    context: AuthContext = Depends(require_permission("signature_requests:write")),
) -> list[SignerRepresentativeRead]:
    return workflow_service.list_signer_representatives(str(request_id), context.subject)


@router.post("/signature-requests/{request_id}/signers", response_model=SignerRead, status_code=status.HTTP_201_CREATED, tags=["signature requests - command"])
def add_signer(request_id: UUID, payload: SignerCreate, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> SignerRead:
    return _signer_with_identity(workflow_service.add_signer(request_id, payload, context.subject))


@router.post("/signature-requests/{request_id}/signers/self", response_model=SignerRead, status_code=status.HTTP_201_CREATED)
def add_self_signer(
    request_id: UUID,
    payload: SelfSignerCreate,
    context: AuthContext = Depends(require_permission("signature_requests:write")),
) -> SignerRead:
    return _signer_with_identity(workflow_service.add_self_signer(request_id, context.subject, payload.preferred_locale))


def _signer_with_identity(signer: SignerRead) -> SignerRead:
    summary = identity_summary(signer.email)
    return signer.model_copy(update={
        "identity_account_status": summary.account_status,
        "identity_document_type": summary.identifier_type,
        "identity_document_country": summary.issuing_country,
        "identity_document_masked": summary.masked_display,
    })


@router.post("/signature-requests/{request_id}/signers/{signer_id}/account-invitation", status_code=status.HTTP_204_NO_CONTENT, tags=["signature requests - command"])
async def invite_signer_account(request_id: UUID, signer_id: UUID, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> Response:
    workflow_service.invite_signer_account(str(request_id), str(signer_id), context.subject)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/signature-requests/{request_id}/signers/{signer_id}/workspace-choice", response_model=SignerRead)
def update_signer_workspace_choice(
    request_id: UUID, signer_id: UUID, payload: SignerWorkspaceChoiceUpdate,
    context: AuthContext = Depends(require_permission("signature_requests:write")),
) -> SignerRead:
    return workflow_service.update_signer_workspace_choice(
        request_id, signer_id, context.subject, payload.allow_workspace_choice,
    )


@router.delete("/signature-requests/{request_id}/signers/{signer_id}", response_model=SignatureRequestRead, tags=["signature requests - command"])
def remove_draft_signer(
    request_id: UUID, signer_id: UUID,
    context: AuthContext = Depends(require_permission("signature_requests:write")),
) -> SignatureRequestRead:
    return workflow_service.remove_draft_signer(str(request_id), str(signer_id), context.subject)


@router.put("/signature-requests/{request_id}/signers/{signer_id}/signature-mode", response_model=SignerRead, tags=["signature requests - command"])
async def update_signer_signature_mode(request_id: UUID, signer_id: UUID, payload: SignerSignatureModeUpdate, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> SignerRead:
    return workflow_service.update_signer_signature_mode(str(request_id), str(signer_id), context.subject, payload.signature_mode)


@router.get("/signature-requests/{request_id}/stamp-capabilities", response_model=StampCapabilitiesRead, tags=["signature requests - query"])
def stamp_capabilities(
    request_id: UUID,
    context: AuthContext = Depends(require_permission("signature_requests:write")),
) -> StampCapabilitiesRead:
    return workflow_service.stamp_capabilities(str(request_id), context.subject)


@router.get("/signature-requests/{request_id}/stamp-configuration", response_model=StampConfiguration, tags=["signature requests - query"])
async def stamp_configuration(request_id: UUID, context: AuthContext = Depends(require_permission("signature_requests:read"))) -> StampConfiguration:
    return workflow_service.stamp_configuration(request_id, context.subject)


@router.put("/signature-requests/{request_id}/stamp-configuration", response_model=StampConfiguration, tags=["signature requests - command"])
async def save_stamp_configuration(request_id: UUID, payload: StampConfiguration, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> StampConfiguration:
    return workflow_service.save_stamp_configuration(request_id, context.subject, payload)


@router.get("/tenants/{tenant_id}/stamp-identity", response_model=WorkspaceStampIdentityRead)
def workspace_stamp_identity(
    tenant_id: UUID, context: AuthContext = Depends(require_permission("documents:read")),
) -> WorkspaceStampIdentityRead:
    return workflow_service.workspace_stamp_identity(tenant_id, context.subject)


@router.put("/tenants/{tenant_id}/stamp-identity", response_model=WorkspaceStampIdentityRead)
def update_workspace_stamp_identity(
    tenant_id: UUID, payload: WorkspaceStampIdentityUpdate,
    context: AuthContext = Depends(require_permission("documents:read")),
) -> WorkspaceStampIdentityRead:
    return workflow_service.update_workspace_stamp_identity(
        tenant_id, context.subject, payload.customization, payload.expected_revision,
    )


@router.put("/tenants/{tenant_id}/stamp-identity/logo", response_model=WorkspaceStampIdentityRead)
def update_workspace_stamp_logo(
    tenant_id: UUID, payload: WorkspaceStampLogoUpdate,
    context: AuthContext = Depends(require_permission("documents:read")),
) -> WorkspaceStampIdentityRead:
    return workflow_service.update_workspace_stamp_logo(tenant_id, context.subject, payload.logo_png_data_url, payload.expected_revision)


@router.delete("/tenants/{tenant_id}/stamp-identity/logo", response_model=WorkspaceStampIdentityRead)
def restore_workspace_stamp_identity(
    tenant_id: UUID,
    expected_revision: str = Query(pattern=r"^[0-9a-f]{64}$"),
    context: AuthContext = Depends(require_permission("documents:read")),
) -> WorkspaceStampIdentityRead:
    return workflow_service.update_workspace_stamp_logo(tenant_id, context.subject, None, expected_revision)


@router.get("/tenants/{tenant_id}/stamp-customization", response_model=StampCustomization | None, tags=["signature requests - query"])
async def tenant_stamp_customization(tenant_id: UUID, context: AuthContext = Depends(require_permission("signature_requests:read"))) -> StampCustomization | None:
    return workflow_service.tenant_stamp_customization(tenant_id, context.subject)


@router.put("/tenants/{tenant_id}/stamp-customization", response_model=StampCustomization, tags=["signature requests - command"])
async def save_tenant_stamp_customization(tenant_id: UUID, payload: StampCustomization, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> StampCustomization:
    return workflow_service.save_tenant_stamp_customization(tenant_id, context.subject, payload)

@router.post("/signature-requests/{request_id}/signing-link", response_model=SigningLinkRead, tags=["signature requests - command"])
async def create_signing_link(request_id: UUID, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> SigningLinkRead:
    try:
        return workflow_service.create_signing_link(request_id, context.subject)
    except SignatureInvitationDeliveryError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.get("/signature-requests/{request_id}/signing-link", response_model=SigningLinkRead, tags=["signature requests - query"])
async def get_signing_link(request_id: UUID, context: AuthContext = Depends(administrator_context)) -> SigningLinkRead:
    return workflow_service.get_signing_link(request_id, context.subject)


@router.get("/signature-requests/{request_id}/evidence", response_model=list[SignatureEvidenceRead], tags=["audit - query"])
async def signature_evidence(request_id: UUID, context: AuthContext = Depends(administrator_context)) -> list[SignatureEvidenceRead]:
    return workflow_service.signature_evidence(request_id, context.subject)


@router.get("/signature-requests/{request_id}/signed-document", tags=["signature requests - query"])
async def signed_document(request_id: UUID, context: AuthContext = Depends(administrator_context)) -> Response:
    filename, digest, content = await run_in_threadpool(workflow_service.signed_document_stream, request_id, context.subject)
    return PDFStreamingResponse(content, media_type="application/pdf", headers={"Content-Disposition": pdf_content_disposition(filename), "X-Signed-Document-SHA256": digest, "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff", "X-Accel-Buffering": "no"})


@router.post("/signature-requests/{request_id}/signers/{signer_id}/revoke", response_model=SignerRead, tags=["signature requests - command"])
async def revoke_signer_link(request_id: UUID, signer_id: UUID, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> SignerRead:
    return workflow_service.revoke_signer_link(request_id, signer_id, context.subject)


@router.post("/signature-requests/{request_id}/open", response_model=SignatureRequestRead, tags=["signature requests - command"])
async def open_request(request_id: UUID, payload: OpenSignatureRequest, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> SignatureRequestRead:
    return workflow_service.open_request(request_id, context.subject, payload.signature_mode)


@router.post("/signature-requests/{request_id}/cancel", response_model=SignatureRequestRead, tags=["signature requests - command"])
async def cancel_request(request_id: UUID, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> SignatureRequestRead:
    return workflow_service.cancel_request(request_id, context.subject)


@router.post("/signature-requests/{request_id}/reopen", response_model=SignatureRequestRead, status_code=status.HTTP_201_CREATED, tags=["signature requests - command"])
async def reopen_request(request_id: UUID, payload: ReopenSignatureRequest, context: AuthContext = Depends(require_permission("signature_requests:write"))) -> SignatureRequestRead:
    return workflow_service.reopen_request(request_id, context.subject, payload)


@router.get("/signature-requests/{request_id}/audit", response_model=list[AuditEventRead], tags=["audit - query"])
async def request_audit(request_id: UUID, context: AuthContext = Depends(require_permission("audit:read"))) -> list[AuditEventRead]:
    return workflow_service.audit_events(request_id, context.subject)


@router.get("/signing/links/{token}", response_model=SigningRead, tags=["signing - query"])
async def signing_context(token: str, context: AuthContext = Depends(authenticated_context)) -> SigningRead:
    signing = workflow_service.signing_context(token, context.subject, administrator=_is_administrator(context))
    summary = identity_summary(signing.signer.email)
    return signing.model_copy(
        update={
            "signer": signing.signer.model_copy(
                update={
                    "identity_account_status": summary.account_status,
                    "identity_document_type": summary.identifier_type,
                    "identity_document_country": summary.issuing_country,
                    "identity_document_masked": summary.masked_display,
                }
            )
        }
    )

@router.get("/signing/links/{token}/document", tags=["signing - query"])
async def signing_document(token: str, context: AuthContext = Depends(authenticated_context)) -> Response:
    metadata, content = await run_in_threadpool(workflow_service.signing_document_stream, token, context.subject, administrator=_is_administrator(context))
    return PDFStreamingResponse(content, media_type="application/pdf", headers={"Content-Disposition": pdf_content_disposition(metadata.original_filename), "X-Content-Type-Options": "nosniff", "X-Document-SHA256": metadata.sha256, "Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})


@router.get("/signing/links/{token}/download", tags=["signing - query"])
async def download_signing_document(token: str, context: AuthContext = Depends(authenticated_context)) -> Response:
    metadata, content = await run_in_threadpool(workflow_service.signing_document_stream, token, context.subject, administrator=_is_administrator(context))
    return PDFStreamingResponse(content, media_type="application/pdf", headers={"Content-Disposition": pdf_content_disposition(metadata.original_filename, attachment=True), "X-Content-Type-Options": "nosniff", "X-Document-SHA256": metadata.sha256, "Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})


@router.get("/signing/links/{token}/signed-document", tags=["signing - query"])
async def signing_signed_document(token: str, context: AuthContext = Depends(authenticated_context)) -> Response:
    filename, digest, content = await run_in_threadpool(workflow_service.signing_signed_document_stream, token, context.subject, administrator=_is_administrator(context))
    return PDFStreamingResponse(content, media_type="application/pdf", headers={"Content-Disposition": pdf_content_disposition(filename), "X-Signed-Document-SHA256": digest, "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff", "X-Accel-Buffering": "no"})


@router.post("/signing/links/{token}/view", response_model=SignerRead, tags=["signing - command"])
async def view_document(token: str, context: AuthContext = Depends(authenticated_context)) -> SignerRead:
    signer = workflow_service.view(token, context.subject)
    summary = identity_summary(signer.email)
    return signer.model_copy(
        update={
            "identity_account_status": summary.account_status,
            "identity_document_type": summary.identifier_type,
            "identity_document_country": summary.issuing_country,
            "identity_document_masked": summary.masked_display,
        }
    )


@router.post("/signing/links/{token}/sign", response_model=SignerRead, tags=["signing - command"])
async def sign_document(token: str, payload: SignCommand, request: Request, context: AuthContext = Depends(authenticated_context)) -> SignerRead:
    return await run_in_threadpool(
        workflow_service.sign,
        token,
        context.subject,
        payload.consent,
        payload.stamp,
        consent_version=payload.consent_version,
        client=payload.client,
        geolocation=payload.geolocation,
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent", "unknown"),
        drawn_signature_png_data_url=payload.drawn_signature_png_data_url,
        **({"identifier_id": payload.identifier_id} if payload.identifier_id else {}),
        **({"represented_tenant_id": payload.represented_tenant_id} if payload.represented_tenant_id else {}),
    )


def _client_ip(request: Request) -> str:
    # Nginx sets X-Real-IP after validating CF-Connecting-IP from its trusted
    # Cloudflare Tunnel hop. Never parse a client-supplied X-Forwarded-For chain.
    for value in (request.headers.get("x-real-ip"), request.client.host if request.client else None):
        if value:
            try:
                address = ip_address(value)
                if value == (request.client.host if request.client else None) and (address.is_private or address.is_loopback):
                    continue
                return str(address)
            except ValueError:
                continue
    return "unknown"


@router.post("/signing/links/{token}/decline", response_model=SignerRead, tags=["signing - command"])
async def decline_document(token: str, context: AuthContext = Depends(authenticated_context)) -> SignerRead:
    return workflow_service.decline(token, context.subject)


def _is_administrator(context: AuthContext) -> bool:
    return "signature_admin" in context.roles or "*" in context.permission_keys
