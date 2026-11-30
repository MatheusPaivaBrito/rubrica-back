from hashlib import sha256
from pathlib import Path
import subprocess
import tarfile

import pytest


@pytest.mark.parametrize("corrupt", [False, True])
def test_document_backup_verifier_rejects_objects_changed_after_manifest(tmp_path, corrupt):
    document = tmp_path / "fixture.pdf"
    document.write_bytes(b"%PDF-test")
    archive = tmp_path / "documents.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        output.add(document, arcname=document.name)
    digest = sha256(archive.read_bytes()).hexdigest()
    (tmp_path / "SHA256SUMS").write_text(f"{digest}  {archive.name}\n")
    if corrupt:
        archive.write_bytes(archive.read_bytes() + b"tampered")
    script = Path(__file__).resolve().parents[1] / "toolbox/operations/verify_backup.sh"
    result = subprocess.run(["bash", script, tmp_path], capture_output=True, text=True, timeout=10)
    assert result.returncode == int(corrupt)
    assert ("document archive readable" in result.stdout) is not corrupt


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param("empty backup", id="qa400-bk-01-no-backup-archives"),
        pytest.param("documents omitted", id="qa400-bk-02-documents-not-checksummed"),
        pytest.param("database omitted", id="qa400-bk-03-database-not-checksummed"),
        pytest.param("broken gzip", id="qa400-bk-04-invalid-gzip-with-valid-digest"),
        pytest.param("malformed checksum", id="qa400-bk-05-malformed-checksum-line"),
        pytest.param("metadata omitted", id="qa400-bk-06-metadata-not-checksummed"),
        pytest.param("missing documents", id="qa400-bk-07-declared-archive-missing"),
        pytest.param("offline documents", id="qa400-bk-08-offline-document-verification"),
    ],
)
def test_extended_verify_backup_checks_every_present_file_before_restore(tmp_path, monkeypatch, scenario):
    objects = tmp_path / "backup"
    objects.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker_calls = tmp_path / "docker.calls"
    docker = bin_dir / "docker"
    docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$QA_DOCKER_CALLS"\nexit 1\n')
    docker.chmod(0o700)
    monkeypatch.setenv("QA_DOCKER_CALLS", str(docker_calls))
    monkeypatch.setenv("PATH", str(bin_dir), prepend=":")

    fixture = tmp_path / "fixture.pdf"
    fixture.write_bytes(b"%PDF-test")
    archive = objects / "documents.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        output.add(fixture, arcname=fixture.name)
    metadata = objects / "manifest.txt"
    metadata.write_text("qa=test\n")

    if scenario == "broken gzip":
        archive.write_bytes(b"synthetic file containing no gzip data")
    tracked = [archive, metadata]
    if scenario in {"empty backup", "documents omitted"}:
        tracked.remove(archive)
    if scenario == "metadata omitted":
        tracked.remove(metadata)
    if scenario == "database omitted":
        with tarfile.open(objects / "databases.tar.gz", "w:gz") as output:
            output.add(fixture, arcname="rubrica_test.dump")

    entries = [f"{sha256(item.read_bytes()).hexdigest()}  {item.name}\n" for item in tracked]
    if scenario in {"empty backup", "missing documents"}:
        archive.unlink()
    if scenario == "malformed checksum":
        entries.append("unrecognized manifest entry\n")
    (objects / "SHA256SUMS").write_text("".join(entries))

    script = Path(__file__).resolve().parents[1] / "toolbox/operations/verify_backup.sh"
    result = subprocess.run(["bash", script, objects], capture_output=True, text=True, timeout=10)
    if scenario == "offline documents":
        assert result.returncode == 0
        assert "document archive readable" in result.stdout
        assert not docker_calls.exists()
    else:
        assert result.returncode != 0
        assert "[ok]" not in result.stdout
        assert not docker_calls.exists()


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param("healthy", id="qa400-bk-09-export-references-and-private-manifest"),
        pytest.param("different content", id="qa400-bk-10-export-hash-mismatch"),
        pytest.param("missing object", id="qa400-bk-11-export-missing-referenced-object"),
    ],
)
def test_extended_document_export_only_finalizes_a_verified_archive(tmp_path, monkeypatch, scenario):
    import io
    import json
    from types import SimpleNamespace

    from core_api.infrastructure import backup_export
    from core_api.modules.document.storage import LocalDocumentStorage

    storage = LocalDocumentStorage(tmp_path / "objects")
    documents = {
        "version": b"%PDF-original",
        "signed": b"%PDF-signed",
    }
    stored = {
        label: storage.put(io.BytesIO(content), filename=f"{label}.pdf", scope=f"qa/{position}")[0]
        for position, (label, content) in enumerate(documents.items())
    }
    references = {key: sha256(documents[label]).hexdigest() for label, key in stored.items()}
    if scenario == "different content":
        references[stored["signed"]] = sha256(b"another version").hexdigest()
    elif scenario == "missing object":
        storage.discard_uncommitted(stored["signed"])

    stream = io.BytesIO()
    monkeypatch.setattr(backup_export, "sys", SimpleNamespace(stdout=SimpleNamespace(buffer=stream)))
    monkeypatch.setattr(backup_export, "referenced_objects", lambda: references)
    monkeypatch.setattr(backup_export, "configured_document_storage", lambda _settings: storage)
    if scenario == "healthy":
        backup_export.main()
    else:
        error = RuntimeError if scenario == "different content" else FileNotFoundError
        with pytest.raises(error):
            backup_export.main()

    stream.seek(0)
    with tarfile.open(fileobj=stream, mode="r:gz") as result:
        if scenario != "healthy":
            assert "manifest.json" not in result.getnames()
            return
        assert result.getnames() == [*(f"objects/{key}" for key in sorted(references)), "manifest.json"]
        manifest = json.load(result.extractfile("manifest.json"))
        assert result.getmember("manifest.json").mode == 0o600
        for entry in manifest["objects"]:
            key = entry["storage_key"]
            name = f"objects/{key}"
            content = result.extractfile(name).read()
            assert result.getmember(name).mode == 0o600
            assert entry["size"] == len(content)
            assert entry["sha256"] == sha256(content).hexdigest() == references[key]


def test_qa400_bk_12_different_document_and_signature_hashes_for_one_key_are_rejected(monkeypatch):
    from contextlib import nullcontext

    from core_api.infrastructure import backup_export

    class References:
        def __init__(self):
            self.rows = iter([[("shared", "a" * 64)], [("shared", "b" * 64)]])

        def execute(self, _statement):
            return next(self.rows)

    monkeypatch.setattr(backup_export, "SessionLocal", lambda: nullcontext(References()))
    with pytest.raises(RuntimeError, match="conflicting hashes"):
        backup_export.referenced_objects()
