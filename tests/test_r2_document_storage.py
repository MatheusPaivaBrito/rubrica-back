from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from hashlib import sha256
import os
from threading import Barrier

import pytest
from botocore.exceptions import ClientError

from core_api.modules.document.storage import DocumentDecryptionError, R2DocumentStorage


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.metadata: dict[tuple[str, str], dict[str, str]] = {}
        self.lock_deletes = False

    def put_object(self, *, Bucket, Key, Body, ContentType, IfNoneMatch=None, IfMatch=None, Metadata=None):
        assert ContentType == "application/octet-stream"
        current = self.objects.get((Bucket, Key))
        current_etag = f'"{sha256(current).hexdigest()}"' if current is not None else None
        if (IfNoneMatch == "*" and current is not None) or (
            IfMatch is not None and IfMatch != current_etag
        ):
            raise ClientError(
                {
                    "Error": {"Code": "PreconditionFailed", "Message": "exists"},
                    "ResponseMetadata": {"HTTPStatusCode": 412},
                },
                "PutObject",
            )
        self.objects[(Bucket, Key)] = Body.read() if hasattr(Body, "read") else Body
        self.metadata[(Bucket, Key)] = Metadata or {}

    def get_object(self, *, Bucket, Key):
        try:
            content = self.objects[(Bucket, Key)]
        except KeyError as exc:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey", "Message": "missing"}},
                "GetObject",
            ) from exc
        return {
            "Body": BytesIO(content),
            "ETag": f'"{sha256(content).hexdigest()}"',
            "Metadata": dict(self.metadata.get((Bucket, Key), {})),
        }

    def delete_object(self, *, Bucket, Key):
        if self.lock_deletes:
            raise ClientError(
                {
                    "Error": {"Code": "AccessDenied", "Message": "retained"},
                    "ResponseMetadata": {"HTTPStatusCode": 403},
                },
                "DeleteObject",
            )
        self.objects.pop((Bucket, Key), None)


def storage(
    *,
    encryption_key: str = "test-document-encryption-key-with-32-bytes",
    client=None,
    chunk_size: int = 64 * 1024,
    prefix: str = "",
    allow_legacy_plaintext: bool = True,
) -> R2DocumentStorage:
    return R2DocumentStorage(
        endpoint="https://account.r2.cloudflarestorage.com",
        access_key_id="key-id",
        secret_access_key="secret",
        bucket="rubrica-documents",
        encryption_key=encryption_key,
        encryption_chunk_bytes=chunk_size,
        prefix=prefix,
        allow_legacy_plaintext=allow_legacy_plaintext,
        client=client or FakeS3Client(),
    )


def test_r2_storage_round_trip_and_discard_uncommitted() -> None:
    target = storage()
    digest = "a" * 64
    key, size = target.put(
        BytesIO(b"%PDF-content"), filename="contract.pdf", sha256=digest
    )

    assert size == 12
    assert target.get(key).read() == b"%PDF-content"
    assert target.client.metadata[(target.bucket, key)] == {
        "rubrica-encryption": "aes-256-gcm-chunked-v2",
        "rubrica-sha256": digest,
    }
    assert not target.client.objects[(target.bucket, key)].startswith(b"%PDF")

    target.discard_uncommitted(key)
    with pytest.raises(FileNotFoundError):
        target.get(key)


def test_r2_storage_uses_tenant_and_account_scope() -> None:
    target = storage()
    scope = "tenants/tenant123/accounts/account456/documents/document789/versions"

    key, _ = target.put(BytesIO(b"pdf"), filename="contract.pdf", scope=scope)

    assert key.startswith(f"{scope}/")
    assert target.get(key).read() == b"pdf"
    assert (target.bucket, key) in target.client.objects


def test_r2_storage_rejects_non_opaque_key() -> None:
    with pytest.raises(FileNotFoundError):
        storage().get("../document")

    with pytest.raises(FileNotFoundError):
        storage().get("tenants//accounts/account/files/file")


def test_r2_storage_can_preserve_key_during_migration() -> None:
    target = storage()
    assert target.put_existing("existing123", BytesIO(b"pdf")) == 3
    assert target.get("existing123").read() == b"pdf"


def test_r2_storage_never_overwrites_an_existing_key() -> None:
    target = storage()
    target.put_existing("existing123", BytesIO(b"original"))

    with pytest.raises(FileExistsError):
        target.put_existing("existing123", BytesIO(b"replacement"))

    assert target.get("existing123").read() == b"original"


def test_locked_orphan_cleanup_is_safe() -> None:
    target = storage()
    target.put_existing("orphan123", BytesIO(b"pdf"))
    target.client.lock_deletes = True

    target.discard_uncommitted("orphan123")

    assert target.get("orphan123").read() == b"pdf"


def test_r2_storage_rejects_tampered_ciphertext() -> None:
    target = storage()
    key, _ = target.put(BytesIO(b"%PDF-secret"), filename="secret.pdf")
    raw = target.client.objects[(target.bucket, key)]
    target.client.objects[(target.bucket, key)] = raw[:-1] + bytes([raw[-1] ^ 1])

    with pytest.raises(DocumentDecryptionError, match="authentication failed"):
        target.get(key).read()


def test_r2_storage_streams_multiple_authenticated_chunks() -> None:
    target = storage()
    content = b"%PDF-" + os.urandom(180_000)
    key, size = target.put(BytesIO(content), filename="large.pdf")

    with target.get(key) as stream:
        pieces = []
        while piece := stream.read(8191):
            pieces.append(piece)

    assert size == len(content)
    assert b"".join(pieces) == content


def test_r2_storage_rejects_truncated_object_at_chunk_boundary() -> None:
    target = storage()
    key, _ = target.put(BytesIO(b"%PDF-secret"), filename="secret.pdf")
    raw = target.client.objects[(target.bucket, key)]
    # Remove the authenticated terminal record, not merely bytes inside a chunk.
    target.client.objects[(target.bucket, key)] = raw[:-32]

    with pytest.raises(DocumentDecryptionError, match="truncated|terminator|authentication"):
        target.get(key).read()


def test_r2_storage_binds_ciphertext_to_tenant_and_document_path() -> None:
    client = FakeS3Client()
    target = storage(client=client)
    original = (
        "tenants/tenant-a/accounts/account-a/documents/document-a/versions/object-a"
    )
    moved = "tenants/tenant-b/accounts/account-a/documents/document-a/versions/object-a"
    target.put_existing(original, BytesIO(b"%PDF-secret"))
    client.objects[(target.bucket, moved)] = client.objects[(target.bucket, original)]

    with pytest.raises(DocumentDecryptionError):
        target.get(moved)


def test_r2_storage_rejects_a_different_application_key() -> None:
    client = FakeS3Client()
    writer = R2DocumentStorage(
        endpoint="https://account.r2.cloudflarestorage.com",
        access_key_id="key-id",
        secret_access_key="secret",
        bucket="rubrica-documents",
        encryption_key="first-document-encryption-key-with-32-bytes",
        client=client,
    )
    reader = R2DocumentStorage(
        endpoint="https://account.r2.cloudflarestorage.com",
        access_key_id="key-id",
        secret_access_key="secret",
        bucket="rubrica-documents",
        encryption_key="second-document-encryption-key-with-32-bytes",
        client=client,
    )
    key, _ = writer.put(BytesIO(b"%PDF-secret"), filename="secret.pdf")

    with pytest.raises(DocumentDecryptionError):
        reader.get(key)


def test_legacy_plaintext_requires_explicit_migration_window() -> None:
    client = FakeS3Client()
    client.objects[("rubrica-documents", "legacy123")] = b"%PDF-legacy"
    compatible = R2DocumentStorage(
        endpoint="https://account.r2.cloudflarestorage.com",
        access_key_id="key-id",
        secret_access_key="secret",
        bucket="rubrica-documents",
        encryption_key="test-document-encryption-key-with-32-bytes",
        allow_legacy_plaintext=True,
        client=client,
    )
    strict = R2DocumentStorage(
        endpoint="https://account.r2.cloudflarestorage.com",
        access_key_id="key-id",
        secret_access_key="secret",
        bucket="rubrica-documents",
        encryption_key="test-document-encryption-key-with-32-bytes",
        allow_legacy_plaintext=False,
        client=client,
    )

    assert compatible.get("legacy123").read() == b"%PDF-legacy"
    with pytest.raises(DocumentDecryptionError, match="disabled"):
        strict.get("legacy123")


def test_v1_ciphertext_remains_readable_and_migrates_to_v2() -> None:
    target = storage()
    key = "legacy-v1"
    plaintext = b"%PDF-v1"
    digest = sha256(plaintext).hexdigest()
    target.client.objects[(target.bucket, key)] = target._encrypt_v1(key, plaintext)

    assert target.get(key).read() == plaintext
    assert target.migrate_legacy_object(
        key,
        expected_sha256=digest,
        apply=False,
    ) == "legacy"
    assert target.migrate_legacy_object(
        key,
        expected_sha256=digest,
        apply=True,
    ) == "migrated"
    assert target.client.objects[(target.bucket, key)].startswith(b"RUBRICA-DOC\x00\x02")
    assert target.get(key).read() == plaintext


def test_legacy_object_migration_is_verified_and_idempotent() -> None:
    target = storage()
    plaintext = b"%PDF-legacy"
    digest = sha256(plaintext).hexdigest()
    target.client.objects[(target.bucket, "legacy123")] = plaintext

    assert target.migrate_legacy_object(
        "legacy123", expected_sha256=digest, apply=False
    ) == "legacy"
    assert target.client.objects[(target.bucket, "legacy123")] == plaintext
    assert target.migrate_legacy_object(
        "legacy123", expected_sha256=digest, apply=True
    ) == "migrated"
    assert not target.client.objects[(target.bucket, "legacy123")].startswith(b"%PDF")
    assert target.get("legacy123").read() == plaintext
    assert target.migrate_legacy_object(
        "legacy123", expected_sha256=digest, apply=True
    ) == "encrypted"


def test_staging_clone_dry_run_and_apply_recover_legacy_then_encrypt(monkeypatch, tmp_path, capsys):

    from toolbox.operations import clone_r2_documents_to_staging as clone
    from toolbox.operations import encrypt_r2_documents as encrypt

    class CloneS3(FakeS3Client):
        def head_object(self, *, Bucket, Key):
            if (Bucket, Key) not in self.objects:
                raise ClientError({"Error": {"Code": "404"}}, "HeadObject")
            return {"ContentLength": len(self.objects[Bucket, Key])}

        def put_object(self, *, Bucket, Key, Body, ContentType, ContentLength=None, **kwargs):
            if ContentType == "application/pdf":
                assert (Bucket, Key) not in self.objects
                content = Body.read()
                assert len(content) == ContentLength
                self.objects[Bucket, Key] = content
            else:
                super().put_object(Bucket=Bucket, Key=Key, Body=Body, ContentType=ContentType, **kwargs)

    source = CloneS3()
    destination = CloneS3()
    remote, legacy = b"%PDF-remote fixture", b"%PDF-legacy fixture"
    source.objects["prod", "original123"] = remote
    (tmp_path / "legacy123").write_bytes(legacy)
    references = {
        "original123": (sha256(remote).hexdigest(), frozenset({"document_version"})),
        "legacy123": (sha256(legacy).hexdigest(), frozenset({"signed_artifact"})),
    }
    arguments = ["clone", "--legacy-root", str(tmp_path)]
    for side, bucket in (("source", "prod"), ("destination", "rubrica-staging")):
        for option, value in (
            ("endpoint", f"https://{side}.test"), ("bucket", bucket),
            ("access-key-id", "fixture"), ("secret-access-key", "fixture"),
        ):
            secret = tmp_path / f"{side}-{option}"
            secret.write_text(value)
            arguments.extend([f"--{side}-{option}-file", str(secret)])

    monkeypatch.setattr(clone, "_client", lambda endpoint, *_: source if "source" in endpoint else destination)
    monkeypatch.setattr(clone, "_references", lambda: references)
    monkeypatch.setattr(clone, "_document_version_context", lambda: {})
    monkeypatch.setattr("sys.argv", arguments)
    clone.main()
    assert not destination.objects
    assert "recoverable_legacy=1" in capsys.readouterr().out

    monkeypatch.setattr("sys.argv", [*arguments, "--apply"])
    clone.main()
    assert "copied=2" in capsys.readouterr().out
    clone.main()
    assert "already_present=2" in capsys.readouterr().out
    assert source.objects == {("prod", "original123"): remote}

    target = storage(client=destination)
    target.bucket = "rubrica-staging"
    monkeypatch.setattr(encrypt, "configured_document_storage", lambda _: target)
    monkeypatch.setattr(encrypt, "_referenced_objects", lambda: {key: result[0] for key, result in references.items()})
    monkeypatch.setattr("sys.argv", ["encrypt"])
    encrypt.main()
    assert "2 legacy plaintext; 0 migrated" in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", ["encrypt", "--apply"])
    encrypt.main()
    assert "2 migrated; 0 missing; 0 invalid" in capsys.readouterr().out
    assert target.get("original123").read() == remote
    assert target.get("legacy123").read() == legacy
    assert all(not value.startswith(b"%PDF") for value in destination.objects.values())
    encrypt.main()
    assert "2 already encrypted; 0 legacy plaintext; 0 migrated" in capsys.readouterr().out


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("already_encrypted", [False, True])
def test_migration_rejects_checksum_mismatch_and_preserves_object(apply, already_encrypted):
    target = storage()
    key = "document123"
    original = b"%PDF-unexpected-document"
    if already_encrypted:
        target.put_existing(key, BytesIO(original))
    else:
        target.client.objects[target.bucket, key] = original

    before = dict(target.client.objects)
    before_metadata = dict(target.client.metadata)
    with pytest.raises(DocumentDecryptionError):
        target.migrate_legacy_object(
            key,
            expected_sha256=sha256(b"%PDF-expected-document").hexdigest(),
            apply=apply,
        )

    assert target.client.objects == before
    assert target.client.metadata == before_metadata


@pytest.mark.parametrize("replacement", [None, b"%PDF-newer"], ids=["deleted", "replaced"])
def test_migration_rejects_concurrent_object_change(monkeypatch, replacement):
    target = storage()
    object_id = (target.bucket, "legacy-key")
    original = b"%PDF-before-migration"
    target.client.objects[object_id] = original
    put_object = target.client.put_object

    def change_before_write(**request):
        if replacement is None:
            del target.client.objects[object_id]
        else:
            target.client.objects[object_id] = replacement
        return put_object(**request)

    monkeypatch.setattr(target.client, "put_object", change_before_write)
    with pytest.raises(DocumentDecryptionError, match="changed before migration"):
        target.migrate_legacy_object(
            object_id[1], expected_sha256=sha256(original).hexdigest(), apply=True
        )
    assert target.client.objects.get(object_id) == replacement


def test_r2_closes_body_when_encryption_header_is_invalid(monkeypatch):
    target = storage()
    body = BytesIO(b"RUBRICA-DOC\x00\x02")
    monkeypatch.setattr(target.client, "get_object", lambda **_request: {"Body": body})

    with pytest.raises(DocumentDecryptionError, match="truncated"):
        target.get("legacy-key")
    assert body.closed


def test_r2_repeated_filenames_do_not_alias_other_objects():
    target = storage()
    first_scope = "tenants/a/accounts/a/documents/a/versions"
    foreign_scope = "tenants/b/accounts/b/documents/b/versions"
    uploads = [
        target.put(BytesIO(content), filename="contrato-東京 %.pdf", scope=scope)[0]
        for content, scope in [(b"first", first_scope), (b"second", first_scope), (b"third", foreign_scope)]
    ]
    assert len(set(uploads)) == 3
    assert [key.rsplit("/", 1)[0] for key in uploads] == [first_scope, first_scope, foreign_scope]
    for key, content in zip(uploads, (b"first", b"second", b"third"), strict=True):
        with target.get(key) as downloaded:
            assert downloaded.read() == content


def test_r2_metadata_cannot_override_authenticated_content():
    target = storage()
    key, _ = target.put(BytesIO(b"synthetic"), filename="test.pdf")
    target.client.metadata[(target.bucket, key)] = {
        "tenant": "other-tenant", "rubrica-sha256": "invalid"
    }
    with target.get(key) as downloaded:
        assert downloaded.read() == b"synthetic"


def test_r2_repeated_cleanup_preserves_other_workspaces():
    target = storage()
    orphan, _ = target.put(BytesIO(b"orphan"), filename="orphan.pdf", scope="tenants/a")
    protected, _ = target.put(BytesIO(b"protected"), filename="protected.pdf", scope="tenants/b")

    start = Barrier(2, timeout=5)

    def cleanup():
        start.wait()
        target.discard_uncommitted(orphan)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.submit(cleanup), workers.submit(cleanup)
        first.result(timeout=5)
        second.result(timeout=5)

    assert set(target.client.objects) == {(target.bucket, protected)}


def test_r2_retry_after_lost_put_response_preserves_the_committed_object(monkeypatch):
    target = storage()
    object_id = (target.bucket, "known-key")
    payload = b"synthetic content"
    put_object = target.client.put_object

    def lose_response(**request):
        put_object(**request)
        raise TimeoutError("synthetic lost response")

    monkeypatch.setattr(target.client, "put_object", lose_response)
    with pytest.raises(TimeoutError):
        target.put_existing(object_id[1], BytesIO(payload))
    committed = target.client.objects[object_id]

    monkeypatch.setattr(target.client, "put_object", put_object)
    with pytest.raises(FileExistsError):
        target.put_existing(object_id[1], BytesIO(payload))
    assert target.client.objects[object_id] == committed
    with target.get(object_id[1]) as retained:
        assert retained.read() == payload


def test_r2_new_client_accepts_rotated_storage_credentials_without_changing_content_key(monkeypatch):
    from core_api.modules.document import storage as storage_module

    fake = FakeS3Client()
    issued = []
    old_credential, new_credential = "old-synthetic", "new-synthetic"

    def make_client(_service, **config):
        issued.append(config["aws_secret_access_key"])
        return fake

    monkeypatch.setattr(storage_module.boto3, "client", make_client)

    def configured(credential):
        return R2DocumentStorage(
            endpoint="https://example.test", bucket="synthetic",
            access_key_id="synthetic", secret_access_key=credential,
            encryption_key="synthetic-application-key-for-test-only",
        )

    key, _ = configured(old_credential).put(BytesIO(b"content"), filename="qa.pdf")
    with configured(new_credential).get(key) as content:
        assert content.read() == b"content"
    assert issued == [old_credential, new_credential]


@pytest.mark.parametrize("prefix", ["", "/", "tenants", "tenants/synthetic"])
def test_reorganize_rejects_source_cleanup_in_destination_namespace(monkeypatch, prefix):
    import sys
    from toolbox.operations import reorganize_r2_documents as reorganize

    def unexpected_storage(_settings):
        pytest.fail("Cleanup in the destination namespace reached the storage client")

    monkeypatch.setattr(reorganize, "configured_document_storage", unexpected_storage)
    monkeypatch.setattr(sys, "argv", ["reorganize", "--apply", "--delete-source", "--source-prefix", prefix])
    with pytest.raises(SystemExit) as outcome:
        reorganize.main()
    assert outcome.value.code == 2


def test_r2_throttled_requests_stop_at_sdk_retry_budget(monkeypatch, tmp_path):
    from botocore.awsrequest import AWSResponse
    from urllib3.response import HTTPResponse

    for variable, filename in (("AWS_CONFIG_FILE", "config"), ("AWS_SHARED_CREDENTIALS_FILE", "credentials")):
        monkeypatch.setenv(variable, str(tmp_path / filename))
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("AWS_RETRY_MODE", "standard")
    from botocore import endpoint

    monkeypatch.setattr(endpoint.time, "sleep", lambda _delay: None)
    target = R2DocumentStorage(
        endpoint="https://example.test", bucket="synthetic",
        access_key_id="synthetic", secret_access_key="synthetic",
        encryption_key="synthetic-application-key-for-test-only",
    )
    requests = []

    def throttle(request):
        requests.append(request.method)
        payload = b"<Error><Code>SlowDown</Code><Message>synthetic</Message></Error>"
        response = HTTPResponse(body=BytesIO(payload), status=503, preload_content=False)
        return AWSResponse(request.url, 503, {"Content-Type": "application/xml"}, response)

    monkeypatch.setattr(target.client._endpoint.http_session, "send", throttle)
    with pytest.raises(ClientError) as error:
        target.get("synthetic-key")
    assert error.value.response["Error"]["Code"] == "SlowDown"
    assert requests == ["GET", "GET", "GET"]
    assert "IfMatch" in target.client.meta.service_model.operation_model("PutObject").input_shape.members


def test_upload_r2_spool_rollover_remains_ciphertext_and_closes_on_backend_error(monkeypatch, tmp_path):
    from tempfile import SpooledTemporaryFile
    from core_api.modules.document import storage as storage_module

    target = storage()
    payload = b"%PDF-synthetic-private-body"
    spool_files = []

    def open_temp(**_kwargs):
        spool = SpooledTemporaryFile(max_size=1, mode="w+b", dir=tmp_path)
        spool_files.append(spool)
        return spool

    def fail_upload(**request):
        body = request["Body"]
        assert body._rolled
        stored_bytes = body.read()
        assert stored_bytes.startswith(b"RUBRICA-DOC\x00\x02")
        assert payload not in stored_bytes
        raise OSError("synthetic upload failure")

    monkeypatch.setattr(storage_module, "SpooledTemporaryFile", open_temp)
    monkeypatch.setattr(target.client, "put_object", fail_upload)
    with pytest.raises(OSError, match="synthetic upload failure"):
        target.put(BytesIO(payload), filename="qa.pdf")
    assert len(spool_files) == 1 and spool_files[0].closed
    assert not list(tmp_path.iterdir())
    assert not target.client.objects


def test_qa_r2_01_fragmented_envelope_marker_remains_recognizable(monkeypatch):
    class FragmentedBody(BytesIO):
        def read(self, size=-1):
            return super().read(min(size, 3) if size >= 0 else size)

    target = storage(allow_legacy_plaintext=False)
    original = b"%PDF-synthetic-content"
    key, _ = target.put(BytesIO(original), filename="qa.pdf")
    body = FragmentedBody(target.client.objects[target.bucket, key])
    monkeypatch.setattr(target.client, "get_object", lambda **_params: {"Body": body})
    with target.get(key) as result:
        assert result.read() == original
    assert body.closed


def test_qa_r2_02_fragmented_chunk_length_is_read_completely(monkeypatch):
    from core_api.modules.document import storage as storage_module

    class FragmentedLength(BytesIO):
        split = False

        def read(self, size=-1):
            if not self.split and self.tell() == first_record and size == storage_module._LENGTH.size:
                self.split = True
                size = 2
            return super().read(size)

    target = storage()
    original = b"inert chunk"
    key, _ = target.put(BytesIO(original), filename="qa.pdf")
    encrypted = target.client.objects[target.bucket, key]
    offset = len(storage_module._ENCRYPTED_DOCUMENT_MAGIC_V2)
    length, = storage_module._LENGTH.unpack_from(encrypted, offset)
    first_record = offset + storage_module._LENGTH.size + length
    body = FragmentedLength(encrypted)
    monkeypatch.setattr(target.client, "get_object", lambda **_params: {"Body": body})
    with target.get(key) as result:
        assert result.read() == original
    assert body.split and body.closed


def test_qa_r2_03_legacy_object_shorter_than_marker_remains_readable(monkeypatch):
    class FragmentedBody(BytesIO):
        def read(self, size=-1):
            return super().read(min(size, 2) if size >= 0 else size)

    target = storage()
    body = FragmentedBody(b"legacy")
    monkeypatch.setattr(target.client, "get_object", lambda **_params: {"Body": body})
    with target.get("shortlegacy") as result:
        assert result.read() == b"legacy"
    assert body.closed


def test_qa_r2_04_bytes_after_authenticated_terminator_are_rejected():
    target = storage()
    key, _ = target.put(BytesIO(b"inert"), filename="qa.pdf")
    target.client.objects[target.bucket, key] += b"extra"
    with target.get(key) as result, pytest.raises(DocumentDecryptionError, match="trailing"):
        result.read()


def test_qa_r2_05_header_values_are_bound_to_chunk_authentication():
    target = storage()
    key, _ = target.put(BytesIO(b"inert"), filename="qa.pdf")
    index = target.bucket, key
    original = target.client.objects[index]
    replaced = original.replace(b'"chunk_size":65536', b'"chunk_size":65537', 1)
    assert replaced != original and len(replaced) == len(original)
    target.client.objects[index] = replaced
    with target.get(key) as result, pytest.raises(DocumentDecryptionError, match="authentication"):
        result.read()


def test_qa_r2_06_legacy_audit_does_not_create_plaintext_spool(monkeypatch):
    from core_api.modules.document import storage as storage_module

    target = storage()
    body = b"%PDF-" + b"a" * 65_536
    target.client.objects[target.bucket, "legacy"] = body

    def unexpected_spool(**_kwargs):
        pytest.fail("The audit only needs the digest")

    monkeypatch.setattr(storage_module, "SpooledTemporaryFile", unexpected_spool)
    assert target.migrate_legacy_object("legacy", expected_sha256=sha256(body).hexdigest()) == "legacy"
    assert target.client.objects[target.bucket, "legacy"] == body


def test_qa_r2_07_applied_migration_spools_only_ciphertext(monkeypatch, tmp_path):
    from tempfile import SpooledTemporaryFile
    from core_api.modules.document import storage as storage_module

    target = storage()
    payload = b"%PDF-synthetic-migration"
    target.client.objects[target.bucket, "legacy"] = payload
    spools = []
    get_object = target.client.get_object
    reads = []

    def incoming(**request):
        reads.append(request["Key"])
        return get_object(**request)

    def spool(**_kwargs):
        file = SpooledTemporaryFile(max_size=1, mode="w+b", dir=tmp_path)
        spools.append(file)
        return file

    monkeypatch.setattr(target.client, "get_object", incoming)
    monkeypatch.setattr(storage_module, "SpooledTemporaryFile", spool)
    assert target.migrate_legacy_object("legacy", expected_sha256=sha256(payload).hexdigest(), apply=True) == "migrated"
    assert reads == ["legacy", "legacy"]  # read original once and verify the committed result
    assert len(spools) == 1 and spools[0]._rolled and spools[0].closed
    assert payload not in target.client.objects[target.bucket, "legacy"]
    assert not list(tmp_path.iterdir())


def test_qa_r2_08_missing_etag_blocks_only_the_write(monkeypatch):
    target = storage()
    payload = b"%PDF-legacy"
    original = target.bucket, "legacy"
    target.client.objects[original] = payload
    monkeypatch.setattr(target.client, "get_object", lambda **_params: {"Body": BytesIO(payload)})
    digest = sha256(payload).hexdigest()
    assert target.migrate_legacy_object("legacy", expected_sha256=digest) == "legacy"
    with pytest.raises(DocumentDecryptionError, match="ETag"):
        target.migrate_legacy_object("legacy", expected_sha256=digest, apply=True)
    assert target.client.objects == {original: payload}


def test_qa_r2_09_storage_prefixes_keep_equal_logical_keys_separate():
    client = FakeS3Client()
    left = storage(client=client, prefix="/fixture-first/")
    right = storage(client=client, prefix="fixture-second")
    left.put_existing("shared", BytesIO(b"first"))
    right.put_existing("shared", BytesIO(b"second"))
    with left.get("shared") as one, right.get("shared") as two:
        assert one.read() == b"first" and two.read() == b"second"
    left.discard_uncommitted("shared")
    assert set(client.objects) == {(right.bucket, "fixture-second/shared")}
    with right.get("shared") as retained:
        assert retained.read() == b"second"


def test_qa_r2_10_sibling_versions_do_not_accept_each_others_ciphertext():
    target = storage()
    scope = "tenants/tenant/accounts/account/documents/doc/versions"
    left, right = f"{scope}/one", f"{scope}/two"
    target.put_existing(left, BytesIO(b"first"))
    target.put_existing(right, BytesIO(b"second"))
    assert target._document_kek(left) == target._document_kek(right)
    target.client.objects[target.bucket, right] = target.client.objects[target.bucket, left]
    with pytest.raises(DocumentDecryptionError):
        target.get(right)
    with target.get(left) as original:
        assert original.read() == b"first"


def test_qa_r2_11_transient_delete_failure_is_reported_and_retry_is_scoped(monkeypatch):
    target = storage()
    target.put_existing("attempt", BytesIO(b"inert"))
    target.put_existing("unrelated", BytesIO(b"preserve"))
    snapshot = dict(target.client.objects)
    delete = target.client.delete_object

    def unavailable(**_request):
        raise ClientError({"Error": {"Code": "SlowDown"}, "ResponseMetadata": {"HTTPStatusCode": 503}}, "DeleteObject")

    with monkeypatch.context() as changes:
        changes.setattr(target.client, "delete_object", unavailable)
        with pytest.raises(ClientError):
            target.discard_uncommitted("attempt")
    assert target.client.objects == snapshot
    assert target.client.delete_object == delete
    target.discard_uncommitted("attempt")
    assert set(target.client.objects) == {(target.bucket, "unrelated")}


def test_qa_r2_12_closing_partial_download_releases_the_transport_body(monkeypatch):
    target = storage()
    content = b"q" * 200_000
    key, _ = target.put(BytesIO(content), filename="qa.pdf")
    encrypted = target.client.objects[target.bucket, key]
    body = BytesIO(encrypted)
    monkeypatch.setattr(target.client, "get_object", lambda **_params: {"Body": body})
    with target.get(key) as stream:
        assert stream.read(32) == content[:32]
        assert body.tell() < len(encrypted)
    assert body.closed


def test_qa_r2_13_migration_detects_a_readback_mismatch(monkeypatch):
    target = storage()
    legacy = b"%PDF-old-content"
    key = "legacy"
    target.client.objects[target.bucket, key] = legacy
    put = target.client.put_object

    def replace_after_write(**request):
        put(**request)
        replacement = BytesIO()
        target._encrypt_stream(key, BytesIO(b"correctly encrypted wrong content"), replacement)
        target.client.objects[target.bucket, key] = replacement.getvalue()

    monkeypatch.setattr(target.client, "put_object", replace_after_write)
    with pytest.raises(DocumentDecryptionError, match="verification failed"):
        target.migrate_legacy_object(key, expected_sha256=sha256(legacy).hexdigest(), apply=True)


def test_qa_r2_14_encrypted_empty_object_still_requires_authenticated_terminator():
    from core_api.modules.document import storage as storage_module

    target = storage(allow_legacy_plaintext=False)
    key, size = target.put(BytesIO(b""), filename="empty.pdf")
    assert size == 0
    with target.get(key) as content:
        assert content.read() == b""

    terminal_size = sum((
        storage_module._LENGTH.size, storage_module._AES_GCM_NONCE_BYTES,
        storage_module._AES_GCM_TAG_BYTES,
    ))
    index = target.bucket, key
    target.client.objects[index] = target.client.objects[index][:-terminal_size]
    with target.get(key) as truncated, pytest.raises(DocumentDecryptionError, match="terminator"):
        truncated.read()


def test_qa_r2_15_swapping_whole_encrypted_chunks_is_detected():
    from core_api.modules.document import storage as storage_module

    chunk_size = 64 * 1024
    target = storage(chunk_size=chunk_size)
    expected = b"a" * chunk_size + b"b" * chunk_size
    key, _ = target.put(BytesIO(expected), filename="two-chunks.pdf")
    index = target.bucket, key
    encrypted = target.client.objects[index]
    marker_size = len(storage_module._ENCRYPTED_DOCUMENT_MAGIC_V2)
    length_field = storage_module._LENGTH.size
    header_size, = storage_module._LENGTH.unpack_from(encrypted, marker_size)
    first = marker_size + length_field + header_size
    record_size = chunk_size + length_field + storage_module._AES_GCM_NONCE_BYTES + storage_module._AES_GCM_TAG_BYTES
    second = first + record_size
    terminal = second + record_size
    target.client.objects[index] = (
        encrypted[:first] + encrypted[second:terminal] + encrypted[first:second] + encrypted[terminal:]
    )
    with target.get(key) as content, pytest.raises(DocumentDecryptionError, match="authentication"):
        content.read(1)


def test_qa_r2_16_encrypted_object_migration_rejects_digest_mismatch_without_rewrite():
    target = storage()
    key, _ = target.put(BytesIO(b"existing synthetic content"), filename="qa.pdf")
    index = target.bucket, key
    original = target.client.objects[index]

    with pytest.raises(DocumentDecryptionError, match="digest does not match"):
        target.migrate_legacy_object(key, expected_sha256=sha256(b"different").hexdigest(), apply=True)
    assert target.client.objects[index] == original


def test_qa_r2_17_oversized_header_is_rejected_before_reading_body(monkeypatch):
    from core_api.modules.document import storage as storage_module

    prelude = storage_module._ENCRYPTED_DOCUMENT_MAGIC_V2 + storage_module._LENGTH.pack(
        storage_module._MAX_ENCRYPTION_HEADER_BYTES + 1,
    )

    class BoundedBody(BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= len(prelude) - self.tell()
            return super().read(size)

    target = storage()
    body = BoundedBody(prelude)
    monkeypatch.setattr(target.client, "get_object", lambda **_request: {"Body": body})
    with pytest.raises(DocumentDecryptionError, match="header"):
        target.get("synthetic")
    assert body.closed


@pytest.fixture
def qa1000_reorganize(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from uuid import uuid4

    from core_api.modules.document.document_entity import DocumentEntity, DocumentVersionEntity
    from core_api.modules.signature_request.signature_request_entity import SignatureEntity, SignatureRequestEntity
    from core_api.modules.tenant.tenant_entity import TenantMemberEntity
    from toolbox.operations import reorganize_r2_documents as migration

    client = FakeS3Client()
    intent = SimpleNamespace(
        R2_DOCUMENTS_ENDPOINT="https://synthetic.example.test",
        R2_DOCUMENTS_ACCESS_KEY_ID="synthetic-key",
        R2_DOCUMENTS_SECRET_ACCESS_KEY="synthetic-secret",
        R2_DOCUMENTS_BUCKET="rubrica-documents",
        DOCUMENT_STORAGE_ENCRYPTION_KEY="synthetic-r2-qa-encryption-key",
        DOCUMENT_STORAGE_ALLOW_LEGACY_PLAINTEXT=True,
    )

    class LocalR2(R2DocumentStorage):
        def __init__(self, **kwargs):
            super().__init__(client=client, **kwargs)

    def local_storage(prefix):
        return LocalR2(
            endpoint=intent.R2_DOCUMENTS_ENDPOINT, access_key_id=intent.R2_DOCUMENTS_ACCESS_KEY_ID,
            secret_access_key=intent.R2_DOCUMENTS_SECRET_ACCESS_KEY, bucket=intent.R2_DOCUMENTS_BUCKET,
            prefix=prefix, encryption_key=intent.DOCUMENT_STORAGE_ENCRYPTION_KEY,
        )

    content = b"%PDF synthetic document"
    key = "oldkey"
    digest = sha256(content).hexdigest()
    email = "migration@example.test"
    tenant_id, document_id, account_id = uuid4(), uuid4(), uuid4()
    document = DocumentEntity(id=document_id, tenant_id=tenant_id, created_by=email, storage_key=key)
    version = DocumentVersionEntity(document_id=document_id, storage_key=key, created_by=email, sha256=digest)
    member = TenantMemberEntity(tenant_id=tenant_id, auth_user_id=email, auth_user_uuid=account_id)
    rows = {
        DocumentEntity: [document], DocumentVersionEntity: [version], TenantMemberEntity: [member],
        SignatureRequestEntity: [], SignatureEntity: [],
    }
    destination_key = f"tenants/{tenant_id}/accounts/{account_id}/documents/{document_id}/versions/{key}"
    source, target = local_storage("documents"), local_storage("")

    class Database:
        def __init__(self):
            self.statements = []
            self.flushed = False
            self.rolled_back = False

        def scalars(self, statement):
            return rows[statement.column_descriptions[0]["entity"]]

        def execute(self, statement):
            self.statements.append(str(statement))

        def flush(self):
            self.flushed = True

        def rollback(self):
            self.rolled_back = True

    db = Database()
    monkeypatch.setattr(migration, "R2DocumentStorage", LocalR2)
    monkeypatch.setattr(migration, "configured_document_storage", lambda _settings: target)
    monkeypatch.setattr(migration, "SessionLocal", SimpleNamespace(begin=lambda: nullcontext(db)))
    monkeypatch.setattr(migration, "settings", intent)
    source.put_existing(key, BytesIO(content))
    source.put_existing("unrelated", BytesIO(b"synthetic neighbor"))

    def run(*args):
        with monkeypatch.context() as changes:
            changes.setattr("sys.argv", ["synthetic-r2-reorganization", *args])
            migration.main()

    return SimpleNamespace(
        run=run, source=source, target=target, client=client, db=db, document=document, version=version,
        key=key, destination=destination_key, content=content, digest=digest, rows=rows,
    )


def test_qa1000_r2_01_dry_run_keeps_references_and_storage_unchanged(qa1000_reorganize, capsys):
    fixture = qa1000_reorganize
    original = dict(fixture.client.objects)
    fixture.run()
    assert fixture.db.rolled_back and not fixture.db.flushed
    assert fixture.document.storage_key == fixture.version.storage_key == fixture.key
    assert fixture.client.objects == original
    assert "objects=1 apply=False" in capsys.readouterr().out


def test_qa1000_r2_02_existing_valid_destination_is_reused_and_sources_are_kept(qa1000_reorganize):
    fixture = qa1000_reorganize
    fixture.target.put_existing(fixture.destination, BytesIO(fixture.content))
    archive_bytes = dict(fixture.client.objects)
    fixture.run("--apply")
    assert fixture.db.flushed
    assert fixture.document.storage_key == fixture.version.storage_key == fixture.destination
    assert fixture.client.objects == archive_bytes
    assert len(fixture.db.statements) == 2
    assert "DISABLE TRIGGER document_versions_append_only" in fixture.db.statements[0]
    assert "ENABLE TRIGGER document_versions_append_only" in fixture.db.statements[1]


def test_qa1000_r2_03_wrong_source_hash_prevents_copy_or_reference_update(qa1000_reorganize):
    fixture = qa1000_reorganize
    fixture.version.sha256 = sha256(b"different synthetic file").hexdigest()
    existing = dict(fixture.client.objects)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch at source"):
        fixture.run("--apply")
    assert fixture.client.objects == existing
    assert fixture.version.storage_key == fixture.key
    assert not fixture.db.flushed


def test_qa1000_r2_04_existing_destination_with_incorrect_content_is_not_overwritten(qa1000_reorganize):
    fixture = qa1000_reorganize
    fixture.target.put_existing(fixture.destination, BytesIO(b"other synthetic content"))
    existing = dict(fixture.client.objects)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch at destination"):
        fixture.run("--apply")
    assert fixture.client.objects == existing
    assert fixture.version.storage_key == fixture.key
    assert not fixture.db.flushed


def test_qa1000_r2_05_lost_readback_response_leaves_a_reusable_copy_and_safe_source(qa1000_reorganize, monkeypatch):
    fixture = qa1000_reorganize
    read = fixture.client.get_object

    def fail_readback(**kwargs):
        if kwargs["Key"] == fixture.destination:
            raise OSError("synthetic readback interruption")
        return read(**kwargs)

    with monkeypatch.context() as changes:
        changes.setattr(fixture.client, "get_object", fail_readback)
        with pytest.raises(OSError, match="synthetic readback interruption"):
            fixture.run("--apply")
    assert fixture.version.storage_key == fixture.key
    assert not fixture.db.flushed
    original = dict(fixture.client.objects)
    fixture.run("--apply")
    assert fixture.version.storage_key == fixture.destination
    assert fixture.client.objects == original


def test_qa1000_r2_06_cleanup_removes_only_sources_of_a_verified_destination(qa1000_reorganize):
    fixture = qa1000_reorganize
    fixture.run("--apply")
    fixture.source.put_existing(fixture.destination, BytesIO(fixture.content))
    fixture.run("--apply", "--delete-source")
    with fixture.source.get("unrelated") as unrelated, fixture.target.get(fixture.destination) as retained:
        assert unrelated.read() == b"synthetic neighbor"
        assert retained.read() == fixture.content
    for previous in (fixture.key, fixture.destination):
        with pytest.raises(FileNotFoundError):
            fixture.source.get(previous)


def test_qa1000_r2_07_cleanup_preserves_source_when_destination_digest_differs(qa1000_reorganize):
    fixture = qa1000_reorganize
    fixture.document.storage_key = fixture.version.storage_key = fixture.destination
    fixture.target.put_existing(fixture.destination, BytesIO(b"wrong destination content"))
    existing = dict(fixture.client.objects)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch before source cleanup"):
        fixture.run("--apply", "--delete-source")
    assert fixture.client.objects == existing


def test_qa1000_r2_08_conflicting_references_stop_reorganization_before_copy(qa1000_reorganize):
    from uuid import uuid4

    from core_api.modules.signature_request.signature_request_entity import SignatureEntity, SignatureRequestEntity

    fixture = qa1000_reorganize
    request = SignatureRequestEntity(id=uuid4(), document_id=fixture.document.id)
    fixture.rows[SignatureRequestEntity].append(request)
    fixture.rows[SignatureEntity].append(SignatureEntity(
        signature_request_id=request.id, artifact_storage_key=fixture.key, artifact_sha256=fixture.digest,
    ))
    existing = dict(fixture.client.objects)
    with pytest.raises(RuntimeError, match="Conflicting destination"):
        fixture.run("--apply")
    assert fixture.client.objects == existing
    assert not fixture.db.flushed
