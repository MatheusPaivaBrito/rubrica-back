import asyncio
from io import BytesIO

import pytest
from pydantic import ValidationError
from pypdf import PdfWriter
from sqlalchemy import func, or_, select
from sqlalchemy.dialects import postgresql
from starlette.requests import Request

from core_api.infrastructure.settings import settings
from core_api.modules.document.document_entity import DocumentEntity
from core_api.modules.document.document_schema import DocumentCreate
from core_api.modules.document.document_router import _read_document_body
from core_api.modules.document.pdf_validation import validate_pdf_upload
from core_api.modules.document.storage import LocalDocumentStorage
from core_api.modules.signature_request.workflow_service import WorkflowError
from core_api.modules.tenant.tenant_entity import TenantEntity


def pdf_bytes(*, javascript: bool = False, encrypted: bool = False) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    if javascript:
        writer.add_js("app.alert('unsafe')")
    if encrypted:
        writer.encrypt("secret")
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_accepts_a_passive_pdf() -> None:
    validate_pdf_upload(pdf_bytes(), filename="contract.pdf", content_type="application/pdf")


def test_rejects_document_filenames_longer_than_120_characters() -> None:
    with pytest.raises(ValidationError):
        DocumentCreate(
            organization_id="acme",
            title="Agreement",
            original_filename=f"{'a' * 117}.pdf",
            content_type="application/pdf",
            created_by="operator",
        )


@pytest.mark.parametrize(
    ("content", "filename", "content_type"),
    [
        (b"#!/bin/sh\necho owned", "contract.pdf", "application/pdf"),
        (b"<script>alert(1)</script>", "contract.pdf", "application/pdf"),
        (pdf_bytes(), "contract.pdf.sh", "application/pdf"),
        (pdf_bytes(), "../contract.pdf", "application/pdf"),
        (pdf_bytes(), "contract.pdf", "text/html"),
    ],
)
def test_rejects_disguised_files(content: bytes, filename: str, content_type: str) -> None:
    with pytest.raises(WorkflowError):
        validate_pdf_upload(content, filename=filename, content_type=content_type)


@pytest.mark.parametrize("content", [pdf_bytes(javascript=True), pdf_bytes(encrypted=True)])
def test_rejects_active_or_encrypted_pdfs(content: bytes) -> None:
    with pytest.raises(WorkflowError) as error:
        validate_pdf_upload(content, filename="contract.pdf", content_type="application/pdf")
    assert error.value.code in {"pdf_requires_flattening", "pdf_encrypted"}


def test_streaming_reader_stops_above_the_limit(monkeypatch) -> None:
    monkeypatch.setattr(settings, "DOCUMENT_MAX_SIZE_BYTES", 8)
    chunks = iter([b"12345", b"67890", b""])

    async def receive():
        body = next(chunks)
        return {"type": "http.request", "body": body, "more_body": bool(body)}

    request = Request({"type": "http", "method": "POST", "path": "/documents", "headers": []}, receive)
    with pytest.raises(WorkflowError) as error:
        asyncio.run(_read_document_body(request))
    assert error.value.status_code == 413


def test_storage_uses_an_opaque_non_executable_file(tmp_path) -> None:
    storage = LocalDocumentStorage(tmp_path / "documents")
    key, size = storage.put(BytesIO(b"#!/bin/sh\necho owned"), filename="attack.sh")
    stored = storage.root / key
    assert size == stored.stat().st_size
    assert key.isalnum() and "." not in key
    assert stored.stat().st_mode & 0o777 == 0o400
    assert storage.root.stat().st_mode & 0o777 == 0o700


def test_user_input_is_bound_in_representative_database_queries() -> None:
    attack = "' OR 1=1; DROP TABLE documents; --"
    statements = [
        select(DocumentEntity).where(DocumentEntity.created_by == attack),
        select(TenantEntity).where(or_(TenantEntity.slug == attack, func.lower(TenantEntity.name) == attack.lower())),
    ]
    for statement in statements:
        compiled = statement.compile(dialect=postgresql.dialect())
        assert attack not in str(compiled)
        assert attack in compiled.params.values()


def _pdf_with_annotation(*, subtype: str = "/Link", action: str | None = None) -> bytes:
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    annotation = DictionaryObject({NameObject("/Subtype"): NameObject(subtype)})
    if action:
        annotation[NameObject("/A")] = DictionaryObject({
            NameObject("/S"): NameObject(action),
            NameObject("/URI" if action == "/URI" else "/F"): TextStringObject("http://127.0.0.1:1/inert"),
        })
    page[NameObject("/Annots")] = ArrayObject([annotation])
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize(("subtype", "action"), [
    ("/RichMedia", None), ("/Screen", "/Rendition"), ("/FileAttachment", None), ("/Link", "/GoToR"),
])
def test_pdf_rejects_active_annotation_and_remote_file_action(subtype, action):
    with pytest.raises(WorkflowError) as rejected:
        validate_pdf_upload(
            _pdf_with_annotation(subtype=subtype, action=action),
            filename="qa.pdf", content_type="application/pdf",
        )
    assert rejected.value.code == "pdf_requires_flattening"


def test_pdf_validation_does_not_follow_passive_links_or_accept_embedded_files(monkeypatch):
    import socket

    def unexpected_connect(*_args, **_kwargs):
        pytest.fail("PDF validation attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", unexpected_connect)
    validate_pdf_upload(
        _pdf_with_annotation(action="/URI"), filename="qa.pdf", content_type="application/pdf",
    )

    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.add_attachment("fictional-format.bin", b"plain inert text")
    output = BytesIO()
    writer.write(output)
    with pytest.raises(WorkflowError) as rejected:
        validate_pdf_upload(output.getvalue(), filename="qa.pdf", content_type="application/pdf")
    assert rejected.value.code == "pdf_requires_flattening"


def test_pdf_requires_eof_at_end_and_accepts_pdf_whitespace():
    payload = pdf_bytes()
    validate_pdf_upload(payload + b" \r\n\t", filename="qa.pdf", content_type="application/pdf")
    with pytest.raises(WorkflowError) as rejected:
        validate_pdf_upload(
            payload + b"<html>inert text</html>", filename="qa.pdf", content_type="application/pdf",
        )
    assert rejected.value.status_code == 415


@pytest.mark.parametrize("filename", ["/tmp/qa.pdf", "C:\\temp\\qa.pdf", "..\\qa.pdf", "qa\n.pdf", "qa\x7f.pdf", "qa\x85.pdf"])
def test_pdf_rejects_paths_and_control_characters_in_names(filename):
    with pytest.raises(WorkflowError, match="Invalid PDF filename"):
        validate_pdf_upload(pdf_bytes(), filename=filename, content_type="application/pdf")


def test_legacy_filenames_cannot_change_content_disposition_headers():
    from core_api.infrastructure.content_disposition import pdf_content_disposition

    value = pdf_content_disposition('synthetic"\r\nX-QA: value.pdf', attachment=True)
    assert value.startswith('attachment; filename="documento.pdf";')
    assert "\r" not in value and "\n" not in value
    assert "%0D%0A" in value


def _request_with_body_events(events, *, content_length=None):
    messages = iter(events)

    async def receive():
        return next(messages)

    headers = [] if content_length is None else [(b"content-length", content_length.encode())]
    return Request({"type": "http", "method": "POST", "path": "/documents", "headers": headers}, receive)


@pytest.mark.parametrize(("declared", "body", "status"), [
    ("2", b"abc", 400),
    ("4", b"abc", 400),
    ("-1", b"abc", 400),
    ("2", b"abcdefghi", 413),
])
def test_upload_checks_declared_and_observed_length(monkeypatch, declared, body, status):
    monkeypatch.setattr(settings, "DOCUMENT_MAX_SIZE_BYTES", 8)
    request = _request_with_body_events(
        [{"type": "http.request", "body": body, "more_body": False}], content_length=declared,
    )
    with pytest.raises(WorkflowError) as rejected:
        asyncio.run(_read_document_body(request))
    assert rejected.value.status_code == status


def test_interrupted_body_stops_before_pdf_validation():
    request = _request_with_body_events([
        {"type": "http.request", "body": b"%PDF", "more_body": True},
        {"type": "http.disconnect"},
    ])
    with pytest.raises(WorkflowError) as rejected:
        asyncio.run(_read_document_body(request))
    assert rejected.value.status_code == 400


def test_pdf_page_count_checks_multiple_real_pages_with_a_reduced_limit(monkeypatch):
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(width=595, height=842)
    output = BytesIO()
    writer.write(output)
    monkeypatch.setattr(settings, "DOCUMENT_MAX_PAGES", 2)
    validate_pdf_upload(output.getvalue(), filename="qa.pdf", content_type="application/pdf")
    monkeypatch.setattr(settings, "DOCUMENT_MAX_PAGES", 1)
    with pytest.raises(WorkflowError, match="page count"):
        validate_pdf_upload(output.getvalue(), filename="qa.pdf", content_type="application/pdf")


@pytest.mark.parametrize("variant", ["non_finite_dimensions", "pdf_limit", "overflow"])
def test_pdf_parser_anomalies_are_rejected_without_leaking_diagnostics(monkeypatch, variant):
    from types import SimpleNamespace
    from pypdf.errors import LimitReachedError
    from core_api.modules.document import pdf_validation

    real_reader = pdf_validation.PdfReader

    def parse(*_args, **_kwargs):
        if variant == "pdf_limit":
            raise LimitReachedError("synthetic parser diagnostic")
        if variant == "overflow":
            raise OverflowError("synthetic parser diagnostic")
        reader = real_reader(BytesIO(pdf_bytes()))
        return SimpleNamespace(
            is_encrypted=False, trailer=reader.trailer, root_object=reader.root_object,
            pages=[SimpleNamespace(mediabox=SimpleNamespace(width=float("inf"), height=10))],
        )

    with monkeypatch.context() as override:
        override.setattr(pdf_validation, "PdfReader", parse)
        with pytest.raises(WorkflowError) as rejected:
            validate_pdf_upload(pdf_bytes(), filename="qa.pdf", content_type="application/pdf")
        expected = "PDF contains an invalid page" if variant == "non_finite_dimensions" else "PDF is malformed or unsupported"
        assert str(rejected.value) == expected
    assert pdf_validation.PdfReader is real_reader
    validate_pdf_upload(pdf_bytes(), filename="qa.pdf", content_type="application/pdf")


def test_local_storage_removes_only_its_partial_file_on_write_failure(tmp_path):
    import errno

    class InterruptedSource(BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise OSError(errno.ENOSPC, "synthetic full disk")
            return super().read(4)

    storage = LocalDocumentStorage(tmp_path / "documents")
    original, _ = storage.put(BytesIO(b"existing"), filename="qa.pdf")
    with pytest.raises(OSError) as rejected:
        storage.put(InterruptedSource(b"%PDF synthetic"), filename="partial.pdf")
    assert rejected.value.errno == errno.ENOSPC
    assert [entry.name for entry in storage.root.iterdir()] == [original]
    assert (storage.root / original).read_bytes() == b"existing"


def test_pdf_rejects_invalid_page_tree_entry_without_logging_its_value(caplog):
    from pypdf.generic import TextStringObject

    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.root_object["/Pages"]["/Kids"].append(TextStringObject("synthetic private PDF marker"))
    output = BytesIO()
    writer.write(output)

    with pytest.raises(WorkflowError) as rejected:
        validate_pdf_upload(output.getvalue(), filename="qa.pdf", content_type="application/pdf")
    assert rejected.value.code == "pdf_requires_flattening"
    assert "synthetic private PDF marker" not in caplog.text


def test_qa_upl_07_underreported_page_count_is_limited_before_page_iteration(monkeypatch):
    from pypdf import PdfReader
    from pypdf.generic import NameObject, NumberObject

    from core_api.modules.document import pdf_validation

    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.add_blank_page(width=595, height=842)
    writer.root_object["/Pages"][NameObject("/Count")] = NumberObject(1)
    output = BytesIO()
    writer.write(output)

    class GuardedReader(PdfReader):
        @property
        def pages(self):
            pytest.fail("Page iteration started before the tree limit was enforced")

    monkeypatch.setattr(pdf_validation, "PdfReader", GuardedReader)
    monkeypatch.setattr(settings, "DOCUMENT_MAX_PAGES", 1)
    with pytest.raises(WorkflowError, match="page count"):
        validate_pdf_upload(output.getvalue(), filename="qa.pdf", content_type="application/pdf")


def test_qa_upl_08_page_tree_rejects_a_duplicate_leaf():
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    children = writer.root_object["/Pages"]["/Kids"]
    children.append(children[0])
    output = BytesIO()
    writer.write(output)

    with pytest.raises(WorkflowError, match="invalid page tree"):
        validate_pdf_upload(output.getvalue(), filename="qa.pdf", content_type="application/pdf")


def test_qa_upl_09_passive_object_graph_obeys_its_independent_inspection_budget(monkeypatch):
    from pypdf.generic import ArrayObject, NameObject, TextStringObject

    from core_api.modules.document import pdf_validation

    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    writer.root_object[NameObject("/QAMetadata")] = ArrayObject(
        [TextStringObject(f"synthetic field {i}") for i in range(48)]
    )
    output = BytesIO()
    writer.write(output)
    content = output.getvalue()
    validate_pdf_upload(content, filename="qa.pdf", content_type="application/pdf")

    monkeypatch.setattr(pdf_validation, "_MAX_PDF_OBJECTS", 40)
    with pytest.raises(WorkflowError, match="structure is too complex") as rejected:
        validate_pdf_upload(content, filename="qa.pdf", content_type="application/pdf")
    assert rejected.value.code == "pdf_requires_flattening"


def test_qa_upl_12_declared_body_over_limit_is_rejected_without_reading_stream(monkeypatch):
    monkeypatch.setattr(settings, "DOCUMENT_MAX_SIZE_BYTES", 8)
    request = _request_with_body_events([], content_length="9")
    with pytest.raises(WorkflowError) as rejected:
        asyncio.run(_read_document_body(request))
    assert rejected.value.status_code == 413
