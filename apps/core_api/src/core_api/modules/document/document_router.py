from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Query, Request, Response, status
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from uuid import UUID

from core_api.modules.document.document_schema import DocumentCreate, DocumentRead
from core_api.modules.document.pdf_validation import validate_pdf_upload
from core_api.infrastructure.settings import settings
from core_api.infrastructure.auth_context import AuthContext, require_permission
from core_api.infrastructure.content_disposition import pdf_content_disposition
from core_api.infrastructure.pdf_response import PDFStreamingResponse
from core_api.modules.signature_request.database_workflow_service import database_workflow_service as workflow_service
from core_api.modules.signature_request.workflow_service import WorkflowError

from core_api.infrastructure.workspace_scope import bind_dashboard_workspace


router = APIRouter(prefix="/documents", dependencies=[Depends(bind_dashboard_workspace)])


@router.get("", response_model=list[DocumentRead], tags=["documents - query"])
async def list_documents(context: AuthContext = Depends(require_permission("documents:read"))) -> list[DocumentRead]:
    return workflow_service.list_documents(context.subject)


@router.get("/{document_id}", response_model=DocumentRead, tags=["documents - query"])
async def get_document(document_id: UUID, context: AuthContext = Depends(require_permission("documents:read"))) -> DocumentRead:
    return workflow_service.get_document(document_id, context.subject)

@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["documents - command"])
async def delete_document(document_id: UUID, force: bool = Query(False), context: AuthContext = Depends(require_permission("documents:write"))) -> Response:
    workflow_service.delete_document(document_id, context.subject, force=force)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{document_id}/download", tags=["documents - query"])
async def download_document(document_id: UUID, version: int | None = None, context: AuthContext = Depends(require_permission("documents:read"))) -> Response:
    metadata, content = await run_in_threadpool(workflow_service.get_content_stream, document_id, version, context.subject)
    return PDFStreamingResponse(content, media_type="application/pdf", headers={"Content-Disposition": pdf_content_disposition(metadata.original_filename, attachment=True), "X-Content-Type-Options": "nosniff", "X-Document-SHA256": metadata.sha256, "Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})


@router.get("/{document_id}/preview", tags=["documents - query"])
async def preview_document(document_id: UUID, version: int | None = None, context: AuthContext = Depends(require_permission("documents:read"))) -> Response:
    metadata, content = await run_in_threadpool(workflow_service.get_content_stream, document_id, version, context.subject)
    return PDFStreamingResponse(content, media_type="application/pdf", headers={"Content-Disposition": pdf_content_disposition(metadata.original_filename), "X-Content-Type-Options": "nosniff", "X-Document-SHA256": metadata.sha256, "Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})


@router.post("", response_model=DocumentRead, status_code=status.HTTP_201_CREATED, tags=["documents - command"])
async def upload_document(
    request: Request,
    organization_id: str = Query(min_length=1),
    title: str = Query(min_length=1),
    filename: str = Query(min_length=1, max_length=120),
    context: AuthContext = Depends(require_permission("documents:write")),
) -> DocumentRead:
    content = await _read_document_body(request)
    content_type = request.headers.get("content-type", "")
    await run_in_threadpool(validate_pdf_upload, content, filename=filename, content_type=content_type)
    payload = DocumentCreate(organization_id=organization_id, title=title, original_filename=filename, content_type="application/pdf", created_by=context.subject)
    return await _write_document(workflow_service.create_document, payload, content)


@router.post("/{document_id}/versions", response_model=DocumentRead, tags=["documents - command"])
async def create_version(
    document_id: UUID,
    request: Request,
    filename: str = Query(min_length=1, max_length=120),
    context: AuthContext = Depends(require_permission("documents:write")),
) -> DocumentRead:
    content = await _read_document_body(request)
    await run_in_threadpool(
        validate_pdf_upload, content, filename=filename, content_type=request.headers.get("content-type", ""),
    )
    return await _write_document(
        workflow_service.add_version, document_id, filename=filename,
        content_type="application/pdf", actor_id=context.subject, content=content,
    )


async def _write_document(operation, *args, **kwargs) -> DocumentRead:
    try:
        return await run_in_threadpool(operation, *args, **kwargs)
    except (OSError, BotoCoreError, ClientError):
        raise WorkflowError("Document storage is temporarily unavailable", 503) from None


async def _read_document_body(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    maximum = settings.DOCUMENT_MAX_SIZE_BYTES
    expected_size = None
    if content_length is not None:
        try:
            if not content_length.isascii() or not content_length.isdecimal():
                raise ValueError
            expected_size = int(content_length)
        except ValueError:
            raise WorkflowError("Invalid Content-Length header") from None
        if expected_size > maximum:
            raise WorkflowError("Document exceeds the allowed size", 413)
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(chunk) > maximum - len(body):
                raise WorkflowError("Document exceeds the allowed size", 413)
            body.extend(chunk)
    except ClientDisconnect:
        raise WorkflowError("Upload was interrupted") from None
    if expected_size is not None and len(body) != expected_size:
        raise WorkflowError("Content-Length does not match the request body")
    return bytes(body)
