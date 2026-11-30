from __future__ import annotations

from io import BytesIO
from math import isfinite
from pathlib import PurePath
from typing import Any
from unicodedata import category

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject

from core_api.infrastructure.settings import settings
from core_api.modules.signature_request.workflow_service import WorkflowError


_MAX_PDF_OBJECTS = 100_000

_ACTIVE_PDF_KEYS = {
    "/AA",
    "/AF",
    "/EF",
    "/EmbeddedFile",
    "/EmbeddedFiles",
    "/ImportData",
    "/JavaScript",
    "/JS",
    "/Launch",
    "/OpenAction",
    "/RichMedia",
    "/SubmitForm",
    "/XFA",
}


_ACTIVE_PDF_NAMES = {
    "/3D",
    "/FileAttachment",
    "/GoToE",
    "/GoToR",
    "/ImportData",
    "/JavaScript",
    "/Launch",
    "/Movie",
    "/Rendition",
    "/RichMedia",
    "/Screen",
    "/Sound",
    "/SubmitForm",
}


def validate_pdf_upload(content: bytes, *, filename: str, content_type: str) -> None:
    """Reject disguised, malformed, encrypted, or active PDFs before storage."""
    if not content:
        raise WorkflowError("Document content cannot be empty")
    if len(content) > settings.DOCUMENT_MAX_SIZE_BYTES:
        raise WorkflowError("Document exceeds the allowed size", 413)
    if content_type.split(";", 1)[0].strip().lower() != "application/pdf":
        raise WorkflowError("Only PDF documents are accepted", 415)
    if (
        PurePath(filename).name != filename
        or "\\" in filename
        or not filename.lower().endswith(".pdf")
        or any(category(char) == "Cc" for char in filename)
    ):
        raise WorkflowError("Invalid PDF filename")
    if not content.startswith(b"%PDF-") or not content[-2048:].rstrip(b"\x00\t\n\f\r ").endswith(b"%%EOF"):
        raise WorkflowError("File content is not a PDF", 415)

    try:
        reader = PdfReader(BytesIO(content), strict=False)
        if reader.is_encrypted:
            raise WorkflowError(
                "Encrypted PDFs are not supported", code="pdf_encrypted"
            )
        _validate_page_tree(reader.root_object["/Pages"], settings.DOCUMENT_MAX_PAGES)
        for page in reader.pages:
            dimensions = float(page.mediabox.width), float(page.mediabox.height)
            if not all(isfinite(value) and value > 0 for value in dimensions):
                raise WorkflowError("PDF contains an invalid page")
        _reject_active_content(reader.trailer)
    except WorkflowError:
        raise
    except (PyPdfError, ValueError, TypeError, OverflowError, RecursionError, KeyError, AssertionError):
        raise WorkflowError(
            "PDF is malformed or unsupported", code="pdf_requires_flattening"
        ) from None


def _validate_page_tree(root: Any, maximum_pages: int) -> None:
    """Bound the actual page tree before pypdf materializes page views."""
    pending = [root]
    visited = set()
    pages = 0
    while pending:
        node = pending.pop().get_object()
        if not isinstance(node, DictionaryObject) or id(node) in visited:
            raise WorkflowError("PDF contains an invalid page tree", code="pdf_requires_flattening")
        visited.add(id(node))
        node_type = node["/Type"] if "/Type" in node else "/Pages" if "/Kids" in node else "/Page"
        if node_type == "/Pages":
            children = node["/Kids"]
            if not isinstance(children, ArrayObject):
                raise WorkflowError("PDF contains an invalid page tree", code="pdf_requires_flattening")
            if len(visited) + len(pending) + len(children) > _MAX_PDF_OBJECTS:
                raise WorkflowError("PDF structure is too complex", code="pdf_requires_flattening")
            pending.extend(children)
        elif node_type == "/Page":
            pages += 1
            if pages > maximum_pages:
                raise WorkflowError("PDF page count is outside the allowed range")
        else:
            raise WorkflowError("PDF contains an invalid page tree", code="pdf_requires_flattening")
    if not pages:
        raise WorkflowError("PDF page count is outside the allowed range")


def _reject_active_content(root: Any) -> None:
    pending = [root]
    visited: set[tuple[int, int] | int] = set()
    inspected = 0
    while pending:
        value = pending.pop()
        inspected += 1
        if inspected > _MAX_PDF_OBJECTS:
            raise WorkflowError(
                "PDF structure is too complex", code="pdf_requires_flattening"
            )
        if isinstance(value, IndirectObject):
            identity: tuple[int, int] | int = (value.idnum, value.generation)
            if identity in visited:
                continue
            visited.add(identity)
            try:
                pending.append(value.get_object())
            except (PyPdfError, ValueError, TypeError, OverflowError, RecursionError, KeyError, AssertionError):
                raise WorkflowError(
                    "PDF contains an invalid object", code="pdf_requires_flattening"
                ) from None
        elif isinstance(value, DictionaryObject):
            for key, child in value.items():
                kind = child.get_object() if key in {"/S", "/Subtype", "/Type"} else None
                if key in _ACTIVE_PDF_KEYS or isinstance(kind, NameObject) and kind in _ACTIVE_PDF_NAMES:
                    raise WorkflowError(
                        "PDF contains active or embedded content",
                        code="pdf_requires_flattening",
                    )
                pending.append(child)
        elif isinstance(value, ArrayObject):
            pending.extend(value)
