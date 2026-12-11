from __future__ import annotations

import errno
import hashlib
import json
import os
import uuid
import zipfile
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path, PurePosixPath

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import UploadFile


class Queue:
    def __init__(self) -> None:
        self.ids: list[str] = []

    async def enqueue(self, job_id: str) -> None:
        self.ids.append(job_id)


@pytest_asyncio.fixture
async def bundle_sessions(tmp_path):
    from sag_api.db import models  # noqa: F401
    from sag_api.db.base import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'meta.db'}")

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):  # noqa: ANN001
        dbapi_connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield sessions
    finally:
        await engine.dispose()


def _exchange_id() -> str:
    value = str(uuid.uuid4())
    return value[:14] + "7" + value[15:]


async def _source_with_documents(session, tmp_path: Path):
    from sag_api.db.base import new_id
    from sag_api.db.models import Document, Job, Source
    from sag_api.enums import DocumentStatus, JobStatus, JobType

    source = Source(
        id=new_id(),
        name="Flight Manual",
        description="Current snapshot",
        sag_source_config_id=f"src_{new_id()[:16]}",
        config={
            "language": "zh",
            "llm_api_key": "never-export",
            "nested": {"embedding_api_key": "never-export", "safe": "kept"},
            "authority": {"key": "never-export"},
            "octx_vector_identity": {
                "provider": "openai-compatible",
                "model": "embedding-v1",
                "dimensions": 3,
                "model_fingerprint": "bundle-config:sha256:" + "a" * 64,
                "dtype": "float32",
                "normalized": False,
            },
        },
    )
    session.add(source)
    await session.flush()
    article_id = str(uuid.uuid4())
    ready = Document(
        id=new_id(),
        source_id=source.id,
        filename="manual.pdf",
        content_type="application/pdf",
        size_bytes=4,
        storage_path=str(tmp_path / "uploads" / source.id / "placeholder"),
        status=DocumentStatus.READY,
        sag_source_id=article_id,
        published_operation_id=new_id(),
        chunk_count=1,
        event_count=1,
        progress=100,
        extraction_model={"provider": "openai", "model": "extract-v1", "api_key": "never-export"},
        vector_identity=dict(source.config["octx_vector_identity"]),
    )
    pending = Document(
        id=new_id(),
        source_id=source.id,
        filename="pending.txt",
        content_type="text/plain",
        size_bytes=7,
        storage_path=str(tmp_path / "uploads" / source.id / "pending.txt"),
        status=DocumentStatus.PENDING,
    )
    session.add_all([ready, pending])
    await session.flush()
    original = tmp_path / "uploads" / source.id / f"{ready.id}_manual.pdf"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"PDF!")
    ready.storage_path = str(original)
    parsed = original.with_name(original.name + ".parsed.test.md")
    parsed.write_text(
        "# Manual\n\n![page](" + parsed.with_suffix(".assets").name + "/images/page.png)\n", encoding="utf-8"
    )
    assets = parsed.with_suffix(".assets")
    (assets / "images").mkdir(parents=True)
    (assets / "images" / "page.png").write_bytes(b"PNG")
    session.add(
        Job(
            type=JobType.PROCESS_DOCUMENT,
            source_id=source.id,
            document_id=ready.id,
            status=JobStatus.SUCCEEDED,
            payload={
                "process_request": {"context": {"operation_id": ready.published_operation_id}},
                "parsed_artifact": {"path": str(parsed)},
            },
        )
    )
    await session.commit()
    return source, ready, pending


class SnapshotRunner:
    def __init__(self) -> None:
        self.build_calls = []

    async def build_package(self, request):
        from sag_api.octx.runner import BuiltPackage

        self.build_calls.append(request)
        request.output.parent.mkdir(parents=True, exist_ok=True)
        request.output.write_bytes(b"structured-knowledge")
        digest = "sha256:" + hashlib.sha256(request.output.read_bytes()).hexdigest()
        return BuiltPackage(
            output=request.output,
            workspace=request.workspace,
            asset_id=str(uuid.uuid4()),
            version="1.0.0",
            package_digest=digest,
            report={"valid": True, "fully_validated": True, "capabilities": {}},
        )

    async def validate_package(self, upload):
        from sag_api.octx.runner import ValidatedPackage

        return ValidatedPackage(
            manifest={
                "asset": {"id": str(uuid.uuid4()), "name": "Flight Manual"},
                "release": {"version": "1.0.0", "package_digest": "sha256:" + "b" * 64},
                "capabilities": {"sag-structured": {"version": "0.1"}},
            },
            report={
                "format": {"valid": True, "fully_validated": True},
                "capabilities": {"sag-structured": {"valid": True, "fully_validated": True}},
            },
            upload_sha256=upload.sha256,
            size_bytes=upload.size_bytes,
            input_signature=upload.signature.to_dict(),
            capabilities={"sag-structured": {"version": "0.1"}},
            record_counts={"documents": 1, "chunks": 1, "events": 1, "entities": 0, "event_entities": 0},
        )


class ExportEngine:
    def __init__(self) -> None:
        self.vector_calls = 0

    async def get_sag_session_factory(self, *_args):
        return object()

    async def _vector_store(self, *_args):
        self.vector_calls += 1
        return object()

    @asynccontextmanager
    async def maintenance(self, *_args, **_kwargs):
        yield


@pytest.mark.parametrize("size", [0, 3, 1024 * 1024 + 17])
def test_bundle_file_sha256(tmp_path, size):
    from sag_api.services.knowledge_bundle_export import file_sha256

    content = (b"\x00\xffa" * ((size + 2) // 3))[:size]
    path = tmp_path / "payload.bin"
    path.write_bytes(content)
    assert file_sha256(path) == hashlib.sha256(content).hexdigest()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length path behavior")
def test_long_path_prefixes_local_and_unc_paths(tmp_path):
    from sag_api.services import knowledge_bundle_export as export_service

    long_path = getattr(export_service, "long_path", lambda path: path)
    local = tmp_path / "deep" / "bundle"
    absolute = os.path.abspath(local)
    assert str(long_path(local)) == "\\\\?\\" + absolute
    assert long_path(Path(absolute)) == long_path(local)
    assert str(long_path(Path("\\\\?\\" + absolute))) == "\\\\?\\" + absolute
    assert str(long_path(Path(r"\\server\share\bundle"))) == r"\\?\UNC\server\share\bundle"


def test_bundle_slug_limits_user_controlled_component():
    from sag_api.services.knowledge_bundle_export import _slug

    assert _slug("A" * 100, "source-id", set()) == "a" * 32


def test_copy_originals_uses_bounded_paths_and_preserves_restore_names(tmp_path):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from sag_api.parsing.mineru_artifacts import assets_dir_for
    from sag_api.services.knowledge_bundle_export import _copy_originals

    source_root = tmp_path / "uploads"
    source_root.mkdir()
    raw = source_root / ("n" * 80 + ".pdf")
    raw.write_bytes(b"PDF")
    parsed = raw.with_name(raw.name + ".parsed.test.md")
    parsed.write_text("# parsed", encoding="utf-8")
    assets = Path(assets_dir_for(str(parsed)))
    (assets / "images").mkdir(parents=True)
    (assets / "images" / "page.png").write_bytes(b"PNG")
    document_id = str(uuid.uuid4())
    document = SimpleNamespace(
        id=document_id,
        storage_path=str(raw),
        published_operation_id="operation-id",
    )
    job = SimpleNamespace(
        document_id=document_id,
        created_at=datetime.now(UTC),
        payload={
            "process_request": {"context": {"operation_id": "operation-id"}},
            "parsed_artifact": {"path": str(parsed)},
        },
    )

    originals, warnings = _copy_originals(
        [document],
        [job],
        source_root=source_root,
        destination=tmp_path / "bundle",
    )

    assert warnings == []
    record = originals[document_id]
    assert record["path"] == f"raw/{document_id}.pdf"
    assert record["parser_artifact"] == {
        "path": f"parsed/{document_id}.md",
        "filename": parsed.name,
        "assets_path": f"assets/{document_id}",
        "assets_filename": assets.name,
    }
    assert (tmp_path / "bundle" / record["path"]).read_bytes() == b"PDF"
    assert (tmp_path / "bundle" / f"assets/{document_id}/images/page.png").read_bytes() == b"PNG"


@pytest.mark.asyncio
async def test_export_freezes_ready_documents_and_writes_safe_portable_bundle(bundle_sessions, tmp_path, monkeypatch):
    from sag_api.enums import OctxTransferStatus
    from sag_api.sag.octx_snapshot import SnapshotStats
    from sag_api.services import knowledge_bundle_export as export_service

    snapshot_documents = []

    async def fake_snapshot(source, documents, workspace, **kwargs):
        from sag_api.enums import DocumentStatus

        snapshot_documents.extend(documents)
        assert all(document.status is DocumentStatus.READY for document in documents)
        root = Path(workspace)
        (root / "knowledge" / "documents").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "relations").mkdir()
        (root / "knowledge" / "index.md").write_text("# snapshot", encoding="utf-8")
        for name in ("chunks.jsonl", "events.jsonl", "entities.jsonl"):
            (root / "data" / name).write_text("", encoding="utf-8")
        for name in ("chunk-events.jsonl", "event-entities.jsonl"):
            (root / "relations" / name).write_text("", encoding="utf-8")
        if kwargs["vector_store"] is not None:
            (root / "vectors").mkdir()
            (root / "vectors" / "profiles.json").write_text('{"profiles": []}', encoding="utf-8")
        article_id = documents[0].sag_source_id
        Path(kwargs["producer_state_path"]).write_text(
            json.dumps({"version": 1, "mappings": {f"document:{article_id}": _exchange_id()}}),
            encoding="utf-8",
        )
        return SnapshotStats(
            counts={"documents": 1, "chunks": 1, "events": 1, "entities": 0, "chunk_events": 0, "event_entities": 0},
            vector_roles=frozenset({"chunk.content"} if kwargs["vector_store"] is not None else ()),
        )

    monkeypatch.setattr(export_service, "export_snapshot", fake_snapshot)
    storage = export_service.KnowledgeBundleStorage(tmp_path / "transfers", max_upload_bytes=1024 * 1024)
    queue = Queue()
    engine = ExportEngine()
    async with bundle_sessions() as session:
        source, ready, pending = await _source_with_documents(session, tmp_path)
        transfer = await export_service.create_export_transfer(
            session,
            source_ids=[source.id],
            all_sources=False,
            include_originals=True,
            include_vectors=True,
            job_queue=queue,
        )
        assert transfer.status is OctxTransferStatus.QUEUED
        assert transfer.checkpoint["sources"][0]["document_ids"] == [ready.id]
        assert pending.id not in transfer.checkpoint["sources"][0]["document_ids"]

        await export_service.execute_export(
            session,
            transfer,
            storage=storage,
            runner=SnapshotRunner(),
            engine_manager=engine,
            upload_dir=tmp_path / "uploads",
        )
        assert transfer.status is OctxTransferStatus.READY
        artifact = storage.resolve_key(transfer.artifact_key)
        assert artifact.name.startswith("knowledge-bundle-")
        assert artifact.suffix == ".zip"
        with zipfile.ZipFile(artifact) as archive:
            names = archive.namelist()
            assert {"bundle-manifest.json", "metadata.json", "model-profiles.json"} <= set(names)
            assert all("sag" not in PurePosixPath(name).name.casefold() for name in names if name.endswith(".json"))
            slug = transfer.checkpoint["sources"][0]["slug"]
            assert f"sources/{slug}/knowledge.octx" in names
            assert f"sources/{slug}/raw/{ready.id}.pdf" in names
            assert f"sources/{slug}/parsed/{ready.id}.md" in names
            assert f"sources/{slug}/assets/{ready.id}/images/page.png" in names
            assert not any("/originals/" in name for name in names)
            metadata = json.loads(archive.read("metadata.json"))
            profiles = json.loads(archive.read("model-profiles.json"))
            manifest = json.loads(archive.read("bundle-manifest.json"))

        serialized = json.dumps(metadata)
        assert "never-export" not in serialized
        assert "llm_api_key" not in serialized
        assert "embedding_api_key" not in serialized
        assert "authority" not in serialized
        assert metadata["sources"][0]["documents"][0]["id"] == ready.id
        assert metadata["sources"][0]["documents"][0]["status"] == "ready"
        assert profiles["sources"][0]["extraction_model"] == {"provider": "openai", "model": "extract-v1"}
        assert profiles["sources"][0]["embedding_model"]["dimensions"] == 3
        assert profiles["sources"][0]["embedding_model"]["model_fingerprint"].startswith("bundle-config:sha256:")
        assert manifest["include_vectors"] is True
        assert manifest["sources"][0]["counts"]["documents"] == 1
        assert snapshot_documents == [ready]
        assert engine.vector_calls == 1


@pytest.mark.asyncio
async def test_export_can_exclude_vectors_and_originals(bundle_sessions, tmp_path, monkeypatch):
    from sag_api.sag.octx_snapshot import SnapshotStats
    from sag_api.services import knowledge_bundle_export as export_service

    async def fake_snapshot(_source, documents, workspace, **kwargs):
        assert kwargs["vector_store"] is None
        root = Path(workspace)
        (root / "knowledge" / "documents").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "relations").mkdir()
        Path(kwargs["producer_state_path"]).write_text(
            json.dumps({"version": 1, "mappings": {f"document:{documents[0].sag_source_id}": _exchange_id()}}),
            encoding="utf-8",
        )
        return SnapshotStats(counts={"documents": 1}, vector_roles=frozenset())

    monkeypatch.setattr(export_service, "export_snapshot", fake_snapshot)
    async with bundle_sessions() as session:
        source, _ready, _pending = await _source_with_documents(session, tmp_path)
        engine = ExportEngine()
        transfer = await export_service.create_export_transfer(
            session,
            source_ids=[source.id],
            all_sources=False,
            include_originals=False,
            include_vectors=False,
            job_queue=Queue(),
        )
        storage = export_service.KnowledgeBundleStorage(tmp_path / "transfers", max_upload_bytes=1024)
        await export_service.execute_export(
            session,
            transfer,
            storage=storage,
            runner=SnapshotRunner(),
            engine_manager=engine,
            upload_dir=tmp_path / "uploads",
        )
        with zipfile.ZipFile(storage.resolve_key(transfer.artifact_key)) as archive:
            names = archive.namelist()
            assert not any("/originals/" in name for name in names)
            assert "model-profiles.json" in names
            manifest = json.loads(archive.read("bundle-manifest.json"))
            assert manifest["include_vectors"] is False
        assert engine.vector_calls == 0


@pytest.mark.parametrize(
    ("identity_override", "profile_override", "expected"),
    [
        ({"model": "another-model"}, {}, "incompatible"),
        ({"model": "Provider/EMBEDDING-CURRENT"}, {"fingerprint": "sha256:another-endpoint"}, "compatible"),
        ({}, {"dimensions": 2560}, "incompatible"),
        ({}, {"fingerprint": ""}, "incompatible"),
        ({}, {"reuse_policy": "rebuild_required"}, "incompatible"),
        ({}, {}, "compatible"),
    ],
)
def test_vector_reuse_status_uses_inner_profile_policy_and_fingerprint(
    identity_override, profile_override, expected
):
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity
    from sag_api.sag.octx_vector_reuse import assess_vector_profiles
    from sag_api.services.knowledge_bundle_import import _vector_reuse_summary

    local_identity = {
        "provider": "openai-compatible",
        "model": "embedding-current",
        "dimensions": 1024,
        "model_fingerprint": "sag-config:sha256:current",
        "dtype": "float32",
        "normalized": False,
    }
    profile = vector_profile_from_identity("chunk.content", {**local_identity, **identity_override}, 1024)
    profile.update(profile_override)
    compatibility = assess_vector_profiles([profile], local_identity=local_identity)

    summary = _vector_reuse_summary(
        vector_valid=True,
        vectors_included=True,
        compatibility=compatibility,
        reuse_enabled=True,
    )

    assert summary["vector_status"] == expected
    assert summary["vector_identity_status"] == expected
    assert summary["vector_reuse_roles"] == (["chunk.content"] if expected == "compatible" else [])
    assert summary["vector_rebuild_roles"] == ([] if expected == "compatible" else ["chunk.content"])


def test_vector_reuse_summary_distinguishes_disabled_and_partial_reuse():
    from sag_api.sag.octx_vector_protocol import vector_profile_from_identity
    from sag_api.sag.octx_vector_reuse import assess_vector_profiles
    from sag_api.services.knowledge_bundle_import import _vector_reuse_summary

    identity = {
        "provider": "openai-compatible",
        "model": "embedding-current",
        "dimensions": 1024,
        "model_fingerprint": "sag-config:sha256:current",
        "dtype": "float32",
        "normalized": False,
    }
    reusable = vector_profile_from_identity("chunk.content", identity, 1024)
    rebuild = vector_profile_from_identity("event.title", identity, 1024)
    rebuild["reuse_policy"] = "rebuild_required"
    compatibility = assess_vector_profiles([reusable, rebuild], local_identity=identity)

    partial = _vector_reuse_summary(
        vector_valid=True,
        vectors_included=True,
        compatibility=compatibility,
        reuse_enabled=True,
    )
    disabled = _vector_reuse_summary(
        vector_valid=True,
        vectors_included=True,
        compatibility=compatibility,
        reuse_enabled=False,
    )

    assert partial == {
        "vector_status": "partial",
        "vector_identity_status": "partial",
        "vector_reuse_roles": ["chunk.content"],
        "vector_rebuild_roles": ["event.title"],
    }
    assert disabled == {
        "vector_status": "disabled",
        "vector_identity_status": "partial",
        "vector_reuse_roles": [],
        "vector_rebuild_roles": ["chunk.content", "event.title"],
    }


@pytest.mark.asyncio
async def test_import_validates_conflicts_and_restores_new_source(bundle_sessions, tmp_path, monkeypatch):
    from sag_api.db.models import Document, Job, Source
    from sag_api.enums import DocumentStatus, JobStatus, OctxTransferStatus
    from sag_api.services import knowledge_bundle_export as export_service
    from sag_api.services import knowledge_bundle_import as import_service

    async def fake_snapshot(_source, documents, workspace, **kwargs):
        root = Path(workspace)
        (root / "knowledge" / "documents").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "relations").mkdir()
        Path(kwargs["producer_state_path"]).write_text(
            json.dumps({"version": 1, "mappings": {f"document:{documents[0].sag_source_id}": _exchange_id()}}),
            encoding="utf-8",
        )
        return SnapshotStatsForImport(
            counts={"documents": 1, "chunks": 1, "events": 1, "entities": 0, "chunk_events": 0, "event_entities": 0}
        )

    from sag_api.sag.octx_snapshot import SnapshotStats as SnapshotStatsForImport

    monkeypatch.setattr(export_service, "export_snapshot", fake_snapshot)
    storage = export_service.KnowledgeBundleStorage(tmp_path / "transfers", max_upload_bytes=10 * 1024 * 1024)
    runner = SnapshotRunner()
    async with bundle_sessions() as session:
        source, ready, _pending = await _source_with_documents(session, tmp_path)
        export = await export_service.create_export_transfer(
            session,
            source_ids=[source.id],
            all_sources=False,
            include_originals=True,
            include_vectors=True,
            job_queue=Queue(),
        )
        await export_service.execute_export(
            session,
            export,
            storage=storage,
            runner=runner,
            engine_manager=ExportEngine(),
            upload_dir=tmp_path / "uploads",
        )
        artifact_bytes = storage.resolve_key(export.artifact_key).read_bytes()
        await session.delete(source)
        await session.commit()

        queue = Queue()
        upload = UploadFile(filename="knowledge-bundle-test.zip", file=BytesIO(artifact_bytes))
        transfer = await import_service.create_import_transfer(
            session,
            upload,
            storage=storage,
            job_queue=queue,
        )
        assert transfer.status is OctxTransferStatus.VALIDATING
        extraction_destinations = []
        inspect_archive = import_service.inspect_bundle_archive

        def record_extraction(archive_path, destination):
            extraction_destinations.append(Path(destination))
            return inspect_archive(archive_path, destination)

        monkeypatch.setattr(import_service, "inspect_bundle_archive", record_extraction)
        await import_service.preflight_import(
            session,
            transfer,
            storage=storage,
            runner=runner,
        )
        assert extraction_destinations[0].relative_to(storage.staging_dir(transfer.id)) == Path("import-0/bundle")
        assert transfer.status is OctxTransferStatus.DECISION_REQUIRED
        assert transfer.checkpoint["allowed_actions"] == ["new", "cancel"]
        assert transfer.checkpoint["bundle_sources"][0]["vector_status"] == "missing"
        from sag_api.schemas.knowledge_bundle import KnowledgeBundleTransferOut

        serialized = KnowledgeBundleTransferOut.from_transfer(transfer)
        assert serialized.sources[0]["vector_status"] == "missing"
        assert serialized.sources[0]["vectors_included"] is False
        token = transfer.checkpoint["decision_token"]
        await import_service.submit_import_decision(
            session,
            transfer.id,
            action="new",
            decision_token=token,
            reset_vectors=True,
            job_queue=queue,
        )
        assert transfer.status is OctxTransferStatus.QUEUED
        assert transfer.target_source_id is None
        assert transfer.checkpoint["restore_targets"][0]["target_source_id"]
        import_job = await session.get(Job, queue.ids[-1])
        assert import_job is not None
        assert import_job.source_id is None

        def fake_plan(package_path, plan_path, id_namespace, **_kwargs):
            Path(plan_path).touch()
            return None

        async def fake_structured(*_args, **_kwargs):
            return ImportResultForTest(
                counts={"documents": 1, "chunks": 1, "events": 1, "entities": 0, "event_entities": 0}
            )

        vector_options = []

        async def fake_vectors(source_config_id, _checkpoint, **kwargs):
            vector_options.append(kwargs)
            return {"chunks": 1, "events": 1, "entities": 0, "event_entities": 0}

        async def fake_smoke(*_args, **_kwargs):
            return {"sample_chunk_id": "chunk", "search_stats": {}}

        class Plan:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def iter_records(self, kind):
                assert kind == "document"
                snapshot_id = transfer.checkpoint["bundle_metadata"]["sources"][0]["documents"][0][
                    "snapshot_document_id"
                ]
                yield {"id": snapshot_id, "body": "# Manual\n\nrestored"}

            def local_id(self, _kind, _record_id):
                return str(uuid.uuid4())

            def document_counts(self, _record_id):
                return 1, 1

        from dataclasses import dataclass

        @dataclass
        class ImportResultForTest:
            counts: dict

        class ImportEngine(ExportEngine):
            async def provision(self, *_args):
                return None

            async def get_sag_embedding(self, *_args):
                return object()

            async def release(self, *_args):
                return None

        monkeypatch.setattr(import_service, "build_structured_plan", fake_plan)
        monkeypatch.setattr(import_service, "import_structured_plan", fake_structured)
        monkeypatch.setattr(import_service, "rebuild_vectors", fake_vectors)
        monkeypatch.setattr(import_service, "smoke_test_installation", fake_smoke)
        monkeypatch.setattr(import_service, "OctxPlanStore", Plan)
        monkeypatch.setattr(import_service.settings, "upload_dir", str(tmp_path / "restored-uploads"))
        monkeypatch.setattr(import_service.settings, "secret_key", "test-secret")

        await import_service.execute_import(
            session,
            transfer,
            storage=storage,
            engine_manager=ImportEngine(),
        )
        assert transfer.status is OctxTransferStatus.READY
        assert transfer.checkpoint["reset_vectors"] is True
        assert vector_options[0]["enable_vector_reuse"] is False
        restored_source = await session.scalar(select(Source).where(Source.id != source.id))
        assert restored_source is not None
        assert transfer.target_source_id == restored_source.id
        assert restored_source.name == "Flight Manual"
        assert restored_source.document_count == 1
        documents = list(
            (await session.scalars(select(Document).where(Document.source_id == restored_source.id))).all()
        )
        assert len(documents) == 1
        restored = documents[0]
        assert restored.status is DocumentStatus.READY
        assert restored.filename == "manual.pdf"
        assert Path(restored.storage_path).is_file()
        assert Path(restored.storage_path).read_bytes() == b"PDF!"
        assert Path(restored.storage_path).parent == tmp_path / "restored-uploads" / restored_source.id
        image_job = await session.scalar(
            select(Job).where(Job.document_id == restored.id, Job.status == JobStatus.SUCCEEDED)
        )
        assert image_job is not None
        parsed_path = Path(image_job.payload["parsed_artifact"]["path"])
        assert parsed_path.is_file()
        from sag_api.parsing.mineru_artifacts import assets_dir_for

        assert Path(assets_dir_for(str(parsed_path))).joinpath("images/page.png").is_file()
        assert "never-export" not in json.dumps(restored_source.config)


def test_archive_validation_rejects_traversal(tmp_path):
    from sag_api.core.errors import ValidationError
    from sag_api.services.knowledge_bundle_import import inspect_bundle_archive

    archive_path = tmp_path / "traversal.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("../escape.txt", b"bad")
    with pytest.raises(ValidationError):
        inspect_bundle_archive(archive_path, tmp_path / "out")


@pytest.mark.skipif(os.name != "nt", reason="Windows MAX_PATH regression")
def test_archive_validation_extracts_legacy_long_paths_beyond_max_path(tmp_path, monkeypatch):
    from sag_api.services.knowledge_bundle_import import inspect_bundle_archive

    mkdir = Path.mkdir

    def enforce_max_path_without_prefix(self, *args, **kwargs):
        if len(str(self)) > 260 and not str(self).startswith("\\\\?\\"):
            error = OSError(errno.ENAMETOOLONG, "path too long")
            error.winerror = 206
            raise error
        return mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", enforce_max_path_without_prefix)

    document_id = str(uuid.uuid4())
    long_original = f"sources/source/originals/files/{document_id}/{'n' * 200}.pdf"
    knowledge = b"structured-knowledge"
    payloads = {
        "metadata.json": json.dumps(
            {
                "sources": [
                    {
                        "id": "source-id",
                        "slug": "source",
                        "documents": [{"snapshot_document_id": "snapshot-document-id"}],
                    }
                ]
            }
        ).encode(),
        "model-profiles.json": json.dumps({"sources": [{"source_id": "source-id"}]}).encode(),
        "sources/source/knowledge.octx": knowledge,
        long_original: b"original",
    }
    manifest = {
        "format": "knowledge-bundle",
        "format_version": "1.0",
        "sources": [
            {
                "source_id": "source-id",
                "slug": "source",
                "knowledge_path": "sources/source/knowledge.octx",
                "knowledge_sha256": "sha256:" + hashlib.sha256(knowledge).hexdigest(),
            }
        ],
        "files": [
            {
                "path": name,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size_bytes": len(content),
            }
            for name, content in payloads.items()
        ],
    }
    archive_path = tmp_path / "legacy-long-paths.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for name, content in payloads.items():
            archive.writestr(name, content)
        archive.writestr("bundle-manifest.json", json.dumps(manifest))

    destination = tmp_path / ("d" * max(1, 270 - len(str(tmp_path)))) / "import-0" / "bundle"
    assert len(str(destination)) > 260
    inspected = inspect_bundle_archive(archive_path, destination)

    extracted = inspected["root"].joinpath(*PurePosixPath(long_original).parts)
    assert extracted.read_bytes() == b"original"


@pytest.mark.skipif(os.name != "nt", reason="Windows MAX_PATH regression")
@pytest.mark.asyncio
async def test_preflight_removes_previous_long_extraction_before_retry(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.services import knowledge_bundle_import as import_service
    from sag_api.services.knowledge_bundle_export import long_path

    transfer = OctxTransfer(
        id=str(uuid.uuid4()),
        direction=OctxTransferDirection.IMPORT,
        status=OctxTransferStatus.VALIDATING,
        checkpoint={"transfer_kind": "knowledge_bundle"},
    )
    staging = tmp_path / ("d" * max(1, 250 - len(str(tmp_path)))) / "staging"
    extraction = staging / "import-0" / "bundle"
    assert len(str(extraction)) > 260
    long_path(extraction).mkdir(parents=True)
    storage = SimpleNamespace(staging_dir=lambda _transfer_id: staging)
    upload = SimpleNamespace(path=tmp_path / "upload.zip", unchanged=lambda: True)
    monkeypatch.setattr(import_service, "stored_upload", lambda _transfer, _storage: upload)
    path_exists = Path.exists

    def enforce_max_path_without_prefix(self):
        if len(str(self)) > 260 and not str(self).startswith("\\\\?\\"):
            return False
        return path_exists(self)

    def stop_after_cleanup(_archive_path, destination):
        assert not long_path(Path(destination)).exists()
        raise RuntimeError("stop after cleanup")

    monkeypatch.setattr(Path, "exists", enforce_max_path_without_prefix)
    monkeypatch.setattr(import_service, "inspect_bundle_archive", stop_after_cleanup)

    with pytest.raises(RuntimeError, match="stop after cleanup"):
        await import_service.preflight_import(object(), transfer, storage=storage, runner=object())


@pytest.mark.parametrize("error_kind", ["errno", "winerror"])
def test_archive_validation_distinguishes_path_limit_errors(tmp_path, monkeypatch, error_kind):
    from sag_api.core.errors import ValidationError
    from sag_api.services.knowledge_bundle_import import inspect_bundle_archive

    archive_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(archive_path, "w"):
        pass
    error = OSError(errno.ENAMETOOLONG, "path too long") if error_kind == "errno" else OSError("path too long")
    if error_kind == "winerror":
        error.winerror = 206
    mkdir = Path.mkdir

    def fail_destination_mkdir(self, *args, **kwargs):
        if self.name == "out":
            raise error
        return mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_destination_mkdir)
    with pytest.raises(ValidationError, match="knowledge bundle path exceeds the filesystem limit"):
        inspect_bundle_archive(archive_path, tmp_path / "out")


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length path behavior")
@pytest.mark.asyncio
async def test_preflight_reads_extracted_bundle_through_extended_length_root(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.services import knowledge_bundle_import as import_service
    from sag_api.services.knowledge_bundle_export import long_path

    transfer = OctxTransfer(
        id=str(uuid.uuid4()),
        direction=OctxTransferDirection.IMPORT,
        status=OctxTransferStatus.VALIDATING,
        checkpoint={"transfer_kind": "knowledge_bundle"},
    )
    staging = tmp_path / "staging"
    storage = SimpleNamespace(staging_dir=lambda _transfer_id: staging)
    upload = SimpleNamespace(path=tmp_path / "upload.zip", unchanged=lambda: True)
    monkeypatch.setattr(import_service, "stored_upload", lambda _transfer, _storage: upload)
    bundle_root = long_path(staging / "import-0" / "bundle")
    monkeypatch.setattr(
        import_service,
        "inspect_bundle_archive",
        lambda _archive, _destination: {
            "root": bundle_root,
            "manifest": {"sources": [{"knowledge_path": "sources/source/knowledge.octx"}]},
            "metadata": {"sources": [{"id": "source-id"}]},
            "model_profiles": {"sources": [{"source_id": "source-id"}]},
        },
    )
    seen: list[Path] = []

    class StopPreflight(Exception):
        pass

    class Signature:
        @classmethod
        def from_path(cls, path):
            seen.append(path)
            raise StopPreflight

    monkeypatch.setattr(import_service, "FileSignature", Signature)

    with pytest.raises(StopPreflight):
        await import_service.preflight_import(object(), transfer, storage=storage, runner=object())

    assert seen == [bundle_root / "sources" / "source" / "knowledge.octx"]
    assert str(seen[0]).startswith("\\\\?\\")


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length path behavior")
def test_bundle_files_walks_through_extended_length_root(tmp_path):
    from sag_api.services.knowledge_bundle_export import bundle_files, long_path

    bundle_root = tmp_path / ("d" * max(1, 300 - len(str(tmp_path)))) / "bundle"
    long_path(bundle_root).mkdir(parents=True)
    long_path(bundle_root / "top.txt").write_text("x", encoding="utf-8")
    nested = bundle_root / "sources" / "source" / "raw"
    long_path(nested).mkdir(parents=True)
    long_path(nested / "doc.pdf").write_bytes(b"PDF")

    listed = bundle_files(bundle_root)

    assert [relative for _path, relative in listed] == ["sources/source/raw/doc.pdf", "top.txt"]
    assert all(str(path).startswith("\\\\?\\") for path, _relative in listed)
    assert listed[0][0].read_bytes() == b"PDF"


def test_restore_filename_bounds_manifest_supplied_names():
    from sag_api.core.errors import ValidationError
    from sag_api.services.knowledge_bundle_import import _restore_filename

    assert _restore_filename(None, "fallback.md") == "fallback.md"
    assert _restore_filename("", "fallback.md") == "fallback.md"
    assert _restore_filename(".", "fallback.md") == "fallback.md"
    assert _restore_filename("nested/report.md", "fallback.md") == "report.md"
    bounded = _restore_filename("n" * 400 + ".md", "fallback.md")
    assert len(bounded) == 180
    assert bounded.endswith(".md")
    for unsafe in ("..", "../escape.md", "a\\b.md", "/abs.md"):
        with pytest.raises(ValidationError):
            _restore_filename(unsafe, "fallback.md")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "vector_scenario",
    ["compatible", "disabled", "missing_identity"],
    ids=["compatible", "reuse-disabled", "missing-historical-identity"],
)
async def test_real_octx_bundle_round_trip_preflight_matches_vector_execution(
    bundle_sessions, tmp_path, monkeypatch, vector_scenario
):
    from decimal import Decimal

    from octx import open_octx
    from zleap.sag.core.adapters.models import BulkResult
    from zleap.sag.db.models import (
        Article,
        ArticleParseStatus,
        ArticleSection,
        DataSource,
        Entity,
        EntityType,
        EventEntity,
        SourceChunk,
        SourceEvent,
    )
    from zleap.sag.db.schema import create_missing_relation_tables

    from sag_api.core.config import Settings
    from sag_api.db.models import Source
    from sag_api.enums import OctxTransferStatus
    from sag_api.octx.runner import OctxRunner
    from sag_api.sag.octx_vector_protocol import configured_embedding_identity, embedding_identity
    from sag_api.services import knowledge_bundle_export as export_service
    from sag_api.services import knowledge_bundle_import as import_service

    class OfflineEmbedding:
        model = "embedding-v1"
        base_url = "https://embedding.invalid/v1"
        dimensions = 3

        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        async def batch_generate(self, texts):
            self.calls.append(list(texts))
            return [[0.1, 0.2, 0.3] for _ in texts]

    class VectorStore:
        def __init__(self) -> None:
            self.rows: dict[str, dict[str, dict]] = {}
            self.records: dict[str, list] = {}

        def seed(self, collection: str, record_id: str, **vectors) -> None:
            self.rows.setdefault(collection, {})[record_id] = vectors

        async def fetch_vector_fields(self, collection, record_ids, _fields):
            return {
                record_id: self.rows.get(collection, {})[record_id]
                for record_id in record_ids
                if record_id in self.rows.get(collection, {})
            }

        async def upsert(self, collection, records):
            self.records.setdefault(collection, []).extend(records)
            return BulkResult(succeeded_ids=tuple(record.id for record in records))

        async def publish(self, _collections):
            return None

    embedding = OfflineEmbedding()
    producer_vectors = VectorStore()
    restored_vectors = VectorStore()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'real-engine.db'}")
    engine_sessions = async_sessionmaker(engine, expire_on_commit=False)
    await create_missing_relation_tables(engine, "normal")

    class RealEngine:
        async def get_sag_session_factory(self, *_args):
            return engine_sessions

        async def _vector_store(self, source_config_id, *_args):
            return producer_vectors if source_config_id == source.sag_source_config_id else restored_vectors

        async def get_sag_embedding(self, *_args):
            return embedding

        async def provision(self, *_args):
            return None

        async def release(self, *_args):
            return None

        @asynccontextmanager
        async def maintenance(self, *_args, **_kwargs):
            yield

    monkeypatch.setenv("OPENBLAS_NUM_THREADS", "1")
    monkeypatch.setenv("ARROW_DEFAULT_MEMORY_POOL", "system")
    custom_settings = Settings(
        _env_file=None,
        data_dir=str(tmp_path / "engine-data"),
        upload_dir=str(tmp_path / "real-restored-uploads"),
        secret_key="real-bundle-test-secret-at-least-32-bytes",
        embedding_model="embedding-v1",
        embedding_base_url="https://embedding.invalid/v1",
        embedding_schema_dimensions=3,
        octx_worker_timeout_seconds=120,
        octx_arrow_vector_reuse_enabled=vector_scenario != "disabled",
    )
    monkeypatch.setattr(import_service, "settings", custom_settings)
    monkeypatch.setattr(export_service, "settings", custom_settings)

    async def fake_smoke(*_args, **_kwargs):
        return {"sample_chunk_id": None, "search_stats": {}}

    monkeypatch.setattr(import_service, "smoke_test_installation", fake_smoke)
    runner = OctxRunner(custom_settings)
    storage = export_service.KnowledgeBundleStorage(tmp_path / "real-transfers", max_upload_bytes=50 * 1024 * 1024)
    try:
        async with bundle_sessions() as session:
            source, ready, _pending = await _source_with_documents(session, tmp_path)
            identity = embedding_identity(embedding)
            if vector_scenario == "missing_identity":
                source.config = {key: value for key, value in source.config.items() if key != "octx_vector_identity"}
                ready.vector_identity = None
            else:
                source.config = {**source.config, "octx_vector_identity": identity}
                ready.vector_identity = identity
            article_id = str(ready.sag_source_id)
            chunk_id = str(uuid.uuid4())
            event_id = str(uuid.uuid4())
            entity_id = str(uuid.uuid4())
            entity_type_id = str(uuid.uuid4())
            relation_id = str(uuid.uuid4())
            async with engine_sessions() as engine_session:
                engine_session.add(DataSource(id=source.sag_source_config_id, name=source.name))
                engine_session.add(
                    Article(
                        id=article_id,
                        data_source_id=source.sag_source_config_id,
                        title="Manual",
                        content="# Manual\n\nA real structured snapshot.",
                        status="COMPLETED",
                        parse_status=ArticleParseStatus.COMPLETED,
                    )
                )
                engine_session.add(
                    EntityType(
                        id=entity_type_id,
                        scope="source",
                        data_source_id=source.sag_source_config_id,
                        type="topic",
                        name="Topic",
                        weight=Decimal("1.00"),
                        similarity_threshold=Decimal("0.800"),
                    )
                )
                await engine_session.flush()
                engine_session.add(
                    SourceChunk(
                        id=chunk_id,
                        data_source_id=source.sag_source_config_id,
                        source_type="ARTICLE",
                        source_id=article_id,
                        article_id=article_id,
                        heading="Intro",
                        content="A real structured snapshot.",
                        raw_content="A real structured snapshot.",
                        rank=0,
                        chunk_length=27,
                    )
                )
                engine_session.add(
                    Entity(
                        id=entity_id,
                        data_source_id=source.sag_source_config_id,
                        entity_type_id=entity_type_id,
                        type="topic",
                        name="Knowledge",
                        normalized_name="knowledge",
                    )
                )
                engine_session.add(
                    SourceEvent(
                        id=event_id,
                        data_source_id=source.sag_source_config_id,
                        source_type="ARTICLE",
                        source_id=article_id,
                        article_id=article_id,
                        title="Snapshot created",
                        summary="Snapshot created",
                        content="A real structured snapshot.",
                        rank=0,
                        level=0,
                        chunk_id=chunk_id,
                    )
                )
                await engine_session.flush()
                engine_session.add(
                    EventEntity(
                        id=relation_id,
                        event_id=event_id,
                        entity_id=entity_id,
                        weight=Decimal("1.00"),
                    )
                )
                await engine_session.commit()
            producer_vectors.seed("source_chunks", chunk_id, heading_vector=[0.1] * 3, content_vector=[0.2] * 3)
            producer_vectors.seed("event_vectors_wide", event_id, title_vector=[0.3] * 3, content_vector=[0.4] * 3)
            producer_vectors.seed("entity_vectors", entity_id, vector=[0.5] * 3)
            producer_vectors.seed("event_entity_vectors", relation_id, vector=[0.6] * 3)
            await session.commit()

            export = await export_service.create_export_transfer(
                session,
                source_ids=[source.id],
                all_sources=False,
                include_originals=True,
                include_vectors=True,
                job_queue=Queue(),
            )
            await export_service.execute_export(
                session,
                export,
                storage=storage,
                runner=runner,
                engine_manager=RealEngine(),
                upload_dir=tmp_path / "uploads",
            )
            assert export.status is OctxTransferStatus.READY
            with zipfile.ZipFile(storage.resolve_key(export.artifact_key)) as outer:
                knowledge = tmp_path / "real-knowledge.octx"
                slug = export.checkpoint["sources"][0]["slug"]
                knowledge.write_bytes(outer.read(f"sources/{slug}/knowledge.octx"))
            with open_octx(knowledge, validate=True) as package:
                assert "data/chunks.jsonl" in package.available_paths
                assert "data/events.jsonl" in package.available_paths
                assert "data/entities.jsonl" in package.available_paths
                assert "relations/chunk-events.jsonl" in package.available_paths
                assert "relations/event-entities.jsonl" in package.available_paths
                assert "vectors/profiles.json" in package.available_paths

            artifact = storage.resolve_key(export.artifact_key).read_bytes()
            transfer = await import_service.create_import_transfer(
                session,
                UploadFile(filename="knowledge-bundle-real.zip", file=BytesIO(artifact)),
                storage=storage,
                job_queue=Queue(),
            )
            await import_service.preflight_import(session, transfer, storage=storage, runner=runner)
            assert transfer.checkpoint["conflicts"][0]["target_source_id"] == source.id
            bundle_source = transfer.checkpoint["bundle_sources"][0]
            from sag_api.sag.octx_vector_protocol import ROLE_TARGETS
            from sag_api.schemas.knowledge_bundle import KnowledgeBundleTransferOut

            expected_identity_status = "incompatible" if vector_scenario == "missing_identity" else "compatible"
            expected_status = {
                "compatible": "compatible",
                "disabled": "disabled",
                "missing_identity": "incompatible",
            }[vector_scenario]
            expected_reuse_roles = set(ROLE_TARGETS) if vector_scenario == "compatible" else set()
            assert bundle_source["vector_status"] == expected_status
            assert bundle_source["vector_identity_status"] == expected_identity_status
            assert set(bundle_source["vector_reuse_roles"]) == expected_reuse_roles
            assert set(bundle_source["vector_rebuild_roles"]) == set(ROLE_TARGETS) - expected_reuse_roles
            serialized_source = KnowledgeBundleTransferOut.from_transfer(transfer).sources[0]
            assert serialized_source["vector_status"] == expected_status
            assert serialized_source["vector_identity_status"] == expected_identity_status
            assert set(serialized_source["vector_reuse_roles"]) == expected_reuse_roles
            assert set(serialized_source["vector_rebuild_roles"]) == set(ROLE_TARGETS) - expected_reuse_roles
            if vector_scenario == "missing_identity":
                outer_profile = transfer.checkpoint["model_profiles"]["sources"][0]
                assert outer_profile["embedding_model"] == configured_embedding_identity(custom_settings)
            await import_service.submit_import_decision(
                session,
                transfer.id,
                action="new",
                decision_token=transfer.checkpoint["decision_token"],
                job_queue=Queue(),
            )
            await import_service.execute_import(
                session,
                transfer,
                storage=storage,
                engine_manager=RealEngine(),
            )
            assert transfer.status is OctxTransferStatus.READY
            restored_source = await session.get(Source, transfer.target_source_id)
            assert restored_source.id != source.id
            new_partition = restored_source.sag_source_config_id
            async with engine_sessions() as engine_session:
                articles = list(
                    (await engine_session.scalars(select(Article).where(Article.data_source_id == new_partition))).all()
                )
                assert len(articles) == 1
                assert "real structured snapshot" in articles[0].content
                for model in (ArticleSection, SourceChunk, SourceEvent, Entity, EventEntity):
                    query = select(model)
                    if model is ArticleSection:
                        query = query.where(ArticleSection.article_id == articles[0].id)
                    elif model is EventEntity:
                        query = query.join(SourceEvent, SourceEvent.id == EventEntity.event_id).where(
                            SourceEvent.data_source_id == new_partition
                        )
                    else:
                        query = query.where(model.data_source_id == new_partition)
                    assert len(list((await engine_session.scalars(query)).all())) == 1
            assert set(restored_vectors.records) == {
                "source_chunks",
                "event_vectors_wide",
                "entity_vectors",
                "event_entity_vectors",
            }
            if vector_scenario == "compatible":
                assert embedding.calls == []
                expected_vector_mode = "reused"
            else:
                assert len(embedding.calls) == len(ROLE_TARGETS)
                expected_vector_mode = "rebuilt"
            assert transfer.checkpoint["imported_sources"][0]["vector_mode"] == expected_vector_mode
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_update_import_binds_existing_source_to_job(bundle_sessions, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from sag_api.db.base import new_id
    from sag_api.db.models import Job, OctxTransfer, Source
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.octx.decision_token import DecisionTokenClaims, issue_decision_token
    from sag_api.services import knowledge_bundle_import as import_service

    monkeypatch.setattr(import_service.settings, "secret_key", "test-secret-0123456789abcdef0123456789")
    async with bundle_sessions() as session:
        source = Source(
            id=new_id(),
            name="Existing source",
            sag_source_config_id=f"src_{new_id()[:16]}",
        )
        session.add(source)
        await session.commit()
        transfer = OctxTransfer(
            direction=OctxTransferDirection.IMPORT,
            status=OctxTransferStatus.DECISION_REQUIRED,
            upload_sha256="a" * 64,
            checkpoint={
                "transfer_kind": "knowledge_bundle",
                "bundle_metadata": {
                    "sources": [{"id": source.id, "name": source.name, "documents": []}],
                },
            },
        )
        session.add(transfer)
        await session.commit()
        token = issue_decision_token(
            DecisionTokenClaims(
                transfer_id=transfer.id,
                asset_id=transfer.upload_sha256,
                source_revisions={source.id: import_service._source_revision(source)},
                highest_version=import_service.BUNDLE_VERSION,
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            ),
            secret=import_service.settings.secret_key,
        )
        queue = Queue()

        await import_service.submit_import_decision(
            session,
            transfer.id,
            action="update",
            decision_token=token,
            job_queue=queue,
        )

        assert transfer.target_source_id == source.id
        assert transfer.checkpoint["restore_targets"][0]["target_source_id"] == source.id
        import_job = await session.get(Job, queue.ids[-1])
        assert import_job is not None
        assert import_job.source_id == source.id


@pytest.mark.asyncio
async def test_update_import_rejects_target_changed_after_decision(bundle_sessions, tmp_path):
    from sag_api.core.errors import ConflictError
    from sag_api.db.base import new_id
    from sag_api.db.models import OctxTransfer, Source
    from sag_api.enums import OctxImportAction, OctxTransferDirection, OctxTransferStatus
    from sag_api.services import knowledge_bundle_import as import_service
    from sag_api.services.knowledge_bundle_export import KnowledgeBundleStorage

    async with bundle_sessions() as session:
        source = Source(
            id=new_id(),
            name="Local changes",
            sag_source_config_id=f"src_{new_id()[:16]}",
            config={},
        )
        session.add(source)
        await session.commit()
        await session.refresh(source)
        origin_id = new_id()
        source.config = {"knowledge_bundle": {"origin_source_id": origin_id}}
        await session.commit()
        await session.refresh(source)
        old_revision = int(source.updated_at.timestamp() * 1_000_000)
        transfer = OctxTransfer(
            direction=OctxTransferDirection.IMPORT,
            status=OctxTransferStatus.QUEUED,
            selected_action=OctxImportAction.UPDATE,
            checkpoint={
                "transfer_kind": "knowledge_bundle",
                "bundle_metadata": {
                    "sources": [
                        {
                            "id": origin_id,
                            "name": "Imported",
                            "documents": [{"id": "old-doc", "snapshot_document_id": str(uuid.uuid4())}],
                        }
                    ]
                },
                "restore_targets": [
                    {
                        "source_id": origin_id,
                        "target_source_id": source.id,
                        "source_config_id": "kb_stale",
                        "id_namespace": str(uuid.uuid4()),
                        "document_ids": {"old-doc": new_id()},
                    }
                ],
                "confirmed_target_revisions": {source.id: old_revision},
            },
        )
        session.add(transfer)
        source.name = "Changed locally after confirmation"
        await session.commit()
        await session.refresh(source)

        with pytest.raises(ConflictError, match="changed after"):
            await import_service.execute_import(
                session,
                transfer,
                storage=KnowledgeBundleStorage(tmp_path / "transfers", max_upload_bytes=1024),
                engine_manager=object(),
            )


@pytest.mark.asyncio
async def test_knowledge_bundle_rest_endpoints(bundle_sessions, tmp_path, monkeypatch):
    from types import SimpleNamespace

    import httpx

    from sag_api.api.v1 import knowledge_bundle as bundle_routes
    from sag_api.core.db import get_session
    from sag_api.core.deps import get_current_user, get_job_queue
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.main import app
    from sag_api.services.knowledge_bundle_export import KnowledgeBundleStorage

    storage = KnowledgeBundleStorage(tmp_path / "rest-transfers", max_upload_bytes=1024 * 1024)
    monkeypatch.setattr(bundle_routes, "default_knowledge_bundle_storage", lambda: storage)
    queue = Queue()
    async with bundle_sessions() as session:
        source, _ready, _pending = await _source_with_documents(session, tmp_path)

        async def override_session():
            yield session

        async def override_user():
            return SimpleNamespace(id="bundle-api-user")

        app.dependency_overrides[get_session] = override_session
        app.dependency_overrides[get_current_user] = override_user
        app.dependency_overrides[get_job_queue] = lambda: queue
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                exported = await client.post(
                    "/api/v1/knowledge-bundle/exports",
                    json={
                        "source_ids": [source.id],
                        "all_sources": False,
                        "include_originals": False,
                        "include_vectors": False,
                    },
                )
                assert exported.status_code == 202
                export_id = exported.json()["transfer_id"]
                assert exported.json()["status"] == "queued"
                assert exported.json()["include_vectors"] is False

                status = await client.get(f"/api/v1/knowledge-bundle/transfers/{export_id}")
                assert status.status_code == 200
                assert status.json()["transfer_id"] == export_id
                assert status.json()["source_ids"] == [source.id]

                imported = await client.post(
                    "/api/v1/knowledge-bundle/imports",
                    files={"file": ("knowledge-bundle-api.zip", b"staged-zip", "application/zip")},
                )
                assert imported.status_code == 202
                assert imported.json()["status"] == "validating"
                assert imported.json()["direction"] == "import"

                artifact_transfer = OctxTransfer(
                    direction=OctxTransferDirection.EXPORT,
                    status=OctxTransferStatus.READY,
                    checkpoint={"transfer_kind": "knowledge_bundle"},
                )
                session.add(artifact_transfer)
                await session.flush()
                temporary = tmp_path / "download.zip"
                with zipfile.ZipFile(temporary, "w") as archive:
                    archive.writestr("bundle-manifest.json", "{}")
                artifact_transfer.artifact_key = storage.publish_artifact(temporary, artifact_transfer.id)
                artifact_transfer.package_digest = "sha256:" + "d" * 64
                await session.commit()

                downloaded = await client.get(
                    f"/api/v1/knowledge-bundle/exports/{artifact_transfer.id}/artifact"
                )
                assert downloaded.status_code == 200
                assert downloaded.headers["content-type"] == "application/zip"
                assert f"knowledge-bundle-{artifact_transfer.id}.zip" in downloaded.headers["content-disposition"]
                with zipfile.ZipFile(BytesIO(downloaded.content)) as archive:
                    assert archive.namelist() == ["bundle-manifest.json"]

                decision = OctxTransfer(
                    direction=OctxTransferDirection.IMPORT,
                    status=OctxTransferStatus.DECISION_REQUIRED,
                    checkpoint={"transfer_kind": "knowledge_bundle"},
                )
                session.add(decision)
                await session.commit()
                decision_options = {}

                async def fake_decision(_session, transfer_id, **kwargs):
                    decision_options.update(kwargs)
                    assert transfer_id == decision.id
                    return decision

                monkeypatch.setattr(bundle_routes, "submit_import_decision", fake_decision)
                accepted = await client.post(
                    f"/api/v1/knowledge-bundle/imports/{decision.id}/decision",
                    json={"action": "new", "decision_token": "signed", "reset_vectors": True},
                )
                assert accepted.status_code == 200
                assert decision_options["reset_vectors"] is True
        finally:
            app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_conflict_analysis_matches_one_same_name_source(bundle_sessions):
    from sag_api.db.base import new_id
    from sag_api.db.models import Source
    from sag_api.services.knowledge_bundle_import import _analyze_conflicts

    async with bundle_sessions() as session:
        existing = Source(
            id=new_id(),
            name="Flight Manual",
            sag_source_config_id=f"src_{new_id()[:16]}",
            config={},
        )
        session.add(existing)
        await session.commit()

        conflicts, targets, revisions = await _analyze_conflicts(
            session,
            {"sources": [{"id": new_id(), "name": "flight manual", "documents": []}]},
        )

        assert conflicts[0]["bundle_source_id"] != existing.id
        assert targets == {conflicts[0]["bundle_source_id"]: existing.id}
        assert revisions == {existing.id: conflicts[0]["target_revision"]}


@pytest.mark.asyncio
async def test_gc_expired_transfers_removes_knowledge_bundle_artifact(bundle_sessions, tmp_path):
    from datetime import UTC, datetime, timedelta

    from sag_api.db.base import new_id
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.services.knowledge_bundle_export import KnowledgeBundleStorage
    from sag_api.services.octx_gc_service import gc_expired_transfers

    storage = KnowledgeBundleStorage(tmp_path / "octx", max_upload_bytes=1024)
    expired = OctxTransfer(
        id=new_id(),
        direction=OctxTransferDirection.EXPORT,
        status=OctxTransferStatus.READY,
        expires_at=datetime.now(UTC) - timedelta(minutes=5),
    )
    expired.artifact_key = f"knowledge-bundles/artifacts/{expired.id}/knowledge-bundle-{expired.id}.zip"
    active = OctxTransfer(
        id=new_id(),
        direction=OctxTransferDirection.EXPORT,
        status=OctxTransferStatus.READY,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    active.artifact_key = f"knowledge-bundles/artifacts/{active.id}/knowledge-bundle-{active.id}.zip"
    release = OctxTransfer(
        id=new_id(),
        direction=OctxTransferDirection.EXPORT,
        status=OctxTransferStatus.READY,
        expires_at=datetime.now(UTC) - timedelta(minutes=5),
        artifact_key="releases/asset-1/1.0.0/package.octx",
    )
    for key in (expired.artifact_key, active.artifact_key, release.artifact_key):
        target = storage.resolve_key(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"zip")

    async with bundle_sessions() as session:
        session.add_all([expired, active, release])
        await session.commit()

        await gc_expired_transfers(session, storage=storage)

        await session.refresh(expired)
        await session.refresh(active)
        await session.refresh(release)
        assert expired.artifact_key is None
        assert not storage.resolve_key(f"knowledge-bundles/artifacts/{expired.id}").exists()
        assert active.artifact_key is not None
        assert storage.resolve_key(active.artifact_key).is_file()
        assert release.artifact_key == "releases/asset-1/1.0.0/package.octx"
        assert storage.resolve_key(release.artifact_key).is_file()


@pytest.mark.asyncio
async def test_recovery_schedules_gc_for_expired_export_artifact(bundle_sessions):
    from datetime import UTC, datetime, timedelta

    from sag_api.db.base import new_id
    from sag_api.db.models import Job, OctxTransfer
    from sag_api.enums import JobType, OctxTransferDirection, OctxTransferStatus
    from sag_api.services.octx_recovery_service import recover_octx_state

    async with bundle_sessions() as session:
        transfer = OctxTransfer(
            id=new_id(),
            direction=OctxTransferDirection.EXPORT,
            status=OctxTransferStatus.READY,
            artifact_key=f"knowledge-bundles/artifacts/{new_id()}/knowledge-bundle.zip",
            expires_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        session.add(transfer)
        await session.commit()

        await recover_octx_state(session)

        job = await session.scalar(select(Job).where(Job.type == JobType.OCTX_GC_TRANSFER))
        assert job is not None


@pytest.mark.asyncio
async def test_expired_export_artifact_cannot_be_downloaded(bundle_sessions, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from sag_api.api.v1 import knowledge_bundle as bundle_api
    from sag_api.core.errors import NotFoundError
    from sag_api.db.base import new_id
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.services.knowledge_bundle_export import KnowledgeBundleStorage

    storage = KnowledgeBundleStorage(tmp_path / "octx", max_upload_bytes=1024)
    monkeypatch.setattr(bundle_api, "default_knowledge_bundle_storage", lambda: storage)

    async with bundle_sessions() as session:
        transfer = OctxTransfer(
            id=new_id(),
            direction=OctxTransferDirection.EXPORT,
            status=OctxTransferStatus.READY,
            checkpoint={"transfer_kind": "knowledge_bundle"},
            expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
        transfer.artifact_key = f"knowledge-bundles/artifacts/{transfer.id}/knowledge-bundle-{transfer.id}.zip"
        target = storage.resolve_key(transfer.artifact_key)
        target.parent.mkdir(parents=True)
        target.write_bytes(b"zip")
        session.add(transfer)
        await session.commit()

        with pytest.raises(NotFoundError):
            await bundle_api.download_artifact(transfer.id, _user=None, session=session)


@pytest.mark.asyncio
async def test_update_import_collects_replaced_partition_documents_and_files(bundle_sessions, tmp_path, monkeypatch):
    from dataclasses import dataclass

    from sag_api.db.models import Document, Job
    from sag_api.enums import DocumentStatus, OctxTransferStatus
    from sag_api.sag.octx_snapshot import SnapshotStats as SnapshotStatsForImport
    from sag_api.services import knowledge_bundle_export as export_service
    from sag_api.services import knowledge_bundle_import as import_service

    async def fake_snapshot(_source, documents, workspace, **kwargs):
        root = Path(workspace)
        (root / "knowledge" / "documents").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "relations").mkdir()
        Path(kwargs["producer_state_path"]).write_text(
            json.dumps({"version": 1, "mappings": {f"document:{documents[0].sag_source_id}": _exchange_id()}}),
            encoding="utf-8",
        )
        return SnapshotStatsForImport(
            counts={"documents": 1, "chunks": 1, "events": 1, "entities": 0, "chunk_events": 0, "event_entities": 0}
        )

    monkeypatch.setattr(export_service, "export_snapshot", fake_snapshot)
    storage = export_service.KnowledgeBundleStorage(tmp_path / "transfers", max_upload_bytes=10 * 1024 * 1024)
    runner = SnapshotRunner()
    async with bundle_sessions() as session:
        source, ready, pending = await _source_with_documents(session, tmp_path)
        old_source_config_id = source.sag_source_config_id
        old_storage_path = Path(ready.storage_path)
        old_parsed_path = next(old_storage_path.parent.glob(old_storage_path.name + ".parsed.*"))
        old_assets_dir = old_parsed_path.with_suffix(".assets")
        assert old_storage_path.is_file() and old_parsed_path.exists() and old_assets_dir.is_dir()

        export = await export_service.create_export_transfer(
            session,
            source_ids=[source.id],
            all_sources=False,
            include_originals=True,
            include_vectors=True,
            job_queue=Queue(),
        )
        await export_service.execute_export(
            session,
            export,
            storage=storage,
            runner=runner,
            engine_manager=ExportEngine(),
            upload_dir=tmp_path / "uploads",
        )
        artifact_bytes = storage.resolve_key(export.artifact_key).read_bytes()

        queue = Queue()
        upload = UploadFile(filename="knowledge-bundle-test.zip", file=BytesIO(artifact_bytes))
        transfer = await import_service.create_import_transfer(
            session,
            upload,
            storage=storage,
            job_queue=queue,
        )
        await import_service.preflight_import(
            session,
            transfer,
            storage=storage,
            runner=runner,
        )
        assert "update" in transfer.checkpoint["allowed_actions"]
        await import_service.submit_import_decision(
            session,
            transfer.id,
            action="update",
            decision_token=transfer.checkpoint["decision_token"],
            job_queue=queue,
        )
        assert transfer.status is OctxTransferStatus.QUEUED

        def fake_plan(_package_path, plan_path, _id_namespace, **_kwargs):
            Path(plan_path).touch()
            return None

        async def fake_structured(*_args, **_kwargs):
            return ImportResultForTest(
                counts={"documents": 1, "chunks": 1, "events": 1, "entities": 0, "event_entities": 0}
            )

        async def fake_vectors(*_args, **_kwargs):
            return {"chunks": 1, "events": 1, "entities": 0, "event_entities": 0}

        async def fake_smoke(*_args, **_kwargs):
            return {"sample_chunk_id": "chunk", "search_stats": {}}

        class Plan:
            def __init__(self, *_args, **_kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def iter_records(self, kind):
                assert kind == "document"
                snapshot_id = transfer.checkpoint["bundle_metadata"]["sources"][0]["documents"][0][
                    "snapshot_document_id"
                ]
                yield {"id": snapshot_id, "body": "# Manual\n\nrestored"}

            def local_id(self, _kind, _record_id):
                return str(uuid.uuid4())

            def document_counts(self, _record_id):
                return 1, 1

        @dataclass
        class ImportResultForTest:
            counts: dict

        released = []
        deleted_partitions = []

        class UpdateEngine(ExportEngine):
            async def provision(self, *_args):
                return None

            async def get_sag_embedding(self, *_args):
                return object()

            async def release(self, partition_id):
                released.append(partition_id)

        async def fake_delete_partition(source_config_id, **kwargs):
            deleted_partitions.append((source_config_id, kwargs))

        monkeypatch.setattr(import_service, "build_structured_plan", fake_plan)
        monkeypatch.setattr(import_service, "import_structured_plan", fake_structured)
        monkeypatch.setattr(import_service, "rebuild_vectors", fake_vectors)
        monkeypatch.setattr(import_service, "smoke_test_installation", fake_smoke)
        monkeypatch.setattr(import_service, "OctxPlanStore", Plan)
        monkeypatch.setattr(import_service, "delete_source_partition", fake_delete_partition)
        monkeypatch.setattr(import_service.settings, "upload_dir", str(tmp_path / "restored-uploads"))
        monkeypatch.setattr(import_service.settings, "secret_key", "test-secret")

        await import_service.execute_import(
            session,
            transfer,
            storage=storage,
            engine_manager=UpdateEngine(),
        )

        assert transfer.status is OctxTransferStatus.READY
        await session.refresh(source)
        assert source.sag_source_config_id != old_source_config_id
        documents = list((await session.scalars(select(Document).where(Document.source_id == source.id))).all())
        assert {document.id for document in documents}.isdisjoint({ready.id, pending.id})
        assert [document.status for document in documents] == [DocumentStatus.READY]
        old_jobs = await session.scalar(select(Job).where(Job.document_id == ready.id))
        assert old_jobs is None
        assert not old_storage_path.exists()
        assert not old_parsed_path.exists()
        assert not old_assets_dir.exists()
        assert [partition for partition, _kwargs in deleted_partitions] == [old_source_config_id]
        assert deleted_partitions[0][1]["sag_session_factory"] is not None
        assert deleted_partitions[0][1]["vector_client"] is not None
        assert released == [old_source_config_id]


@pytest.mark.asyncio
async def test_bundle_import_rejects_oversized_body_before_parsing(monkeypatch):
    import httpx

    from sag_api.core.config import settings
    from sag_api.main import app

    monkeypatch.setattr(settings, "octx_max_upload_mb", 1)
    payload = b"x" * (1024 * 1024 + 1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/v1/knowledge-bundle/imports",
            files={"file": ("big.zip", payload, "application/zip")},
        )

    assert response.status_code == 413
    error = response.json()["error"]
    assert error["code"] == "request_too_large"
    assert error["stage"] == "octx_upload"
    assert error["layer"] == "api"


@pytest.mark.asyncio
async def test_body_limit_middleware_rejects_declared_length_without_reading():
    from sag_api.core.body_limit import RequestBodyLimitMiddleware

    async def downstream(_scope, _receive, _send):
        raise AssertionError("downstream app must not be reached")

    async def receive():
        raise AssertionError("body must not be read")

    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/knowledge-bundle/imports",
        "headers": [(b"content-length", b"100")],
        "query_string": b"",
    }
    middleware = RequestBodyLimitMiddleware(downstream, path=scope["path"], max_bytes=10)
    await middleware(scope, receive, send)

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    assert b"request_too_large" in sent[1]["body"]


@pytest.mark.asyncio
async def test_body_limit_middleware_stops_chunked_upload_midway():
    from sag_api.core.body_limit import RequestBodyLimitMiddleware

    async def downstream(_scope, receive, send):
        while True:
            message = await receive()
            if message["type"] != "http.request" or not message.get("more_body"):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    chunks = [b"x" * 8, b"y" * 8]

    async def receive():
        return {"type": "http.request", "body": chunks.pop(0), "more_body": bool(chunks)}

    sent = []

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/knowledge-bundle/imports",
        "headers": [],
        "query_string": b"",
    }
    middleware = RequestBodyLimitMiddleware(downstream, path=scope["path"], max_bytes=10)
    await middleware(scope, receive, send)

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 413
    assert b"request_too_large" in sent[1]["body"]


def test_transfer_payload_hides_document_detail_until_decision():
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.schemas.knowledge_bundle import KnowledgeBundleTransferOut

    checkpoint = {
        "bundle_metadata": {
            "sources": [
                {
                    "source_id": "bundle-source",
                    "name": "Alpha",
                    "documents": [{"document_id": "doc-1", "filename": "a.md"}],
                }
            ]
        },
        "bundle_sources": [{"source_id": "bundle-source", "counts": {"documents": 1}}],
        "skipped_sources": [
            {"source_id": "empty-source", "name": "Empty", "reason": "no_ready_documents"}
        ],
    }

    from datetime import UTC, datetime

    now = datetime.now(UTC)

    def transfer_at(status: OctxTransferStatus) -> OctxTransfer:
        return OctxTransfer(
            id=str(uuid.uuid4()),
            direction=OctxTransferDirection.IMPORT,
            status=status,
            progress=0.0,
            checkpoint=checkpoint,
            created_at=now,
            updated_at=now,
        )

    pending = KnowledgeBundleTransferOut.from_transfer(transfer_at(OctxTransferStatus.IMPORTING))
    assert pending.sources[0]["document_count"] == 1
    assert "documents" not in pending.sources[0]
    assert pending.skipped_sources == [
        {"source_id": "empty-source", "name": "Empty", "reason": "no_ready_documents"}
    ]

    for status in (OctxTransferStatus.DECISION_REQUIRED, OctxTransferStatus.READY):
        detailed = KnowledgeBundleTransferOut.from_transfer(transfer_at(status))
        assert detailed.sources[0]["documents"] == [{"document_id": "doc-1", "filename": "a.md"}]

    finished = KnowledgeBundleTransferOut.from_transfer(transfer_at(OctxTransferStatus.FAILED))
    assert "documents" not in finished.sources[0]
