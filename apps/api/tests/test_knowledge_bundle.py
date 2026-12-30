from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
import threading
import uuid
import zipfile
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import UploadFile

from sag_api.core.paths import storage_id
from tests.test_image_vectors import _make_png

# A valid thumbnail keeps file-transfer tests offline even with image embedding enabled.
_PAGE_PNG = _make_png(1, 1)


class Queue:
    def __init__(self) -> None:
        self.ids: list[str] = []

    async def enqueue(self, job_id: str) -> None:
        self.ids.append(job_id)

    async def enqueue_durably(self, job_id: str) -> None:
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


def _bundle_client(monkeypatch, session, storage, *, user_id="owner", engine=None):
    from types import SimpleNamespace

    import httpx

    from sag_api.api.v1 import knowledge_bundle as routes
    from sag_api.core.db import get_session
    from sag_api.core.deps import get_current_user, get_current_user_or_connector, get_engine_manager, get_job_queue
    from sag_api.main import app

    monkeypatch.setattr(routes, "default_knowledge_bundle_storage", lambda: storage)
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    monkeypatch.setitem(app.dependency_overrides, get_job_queue, Queue)
    monkeypatch.setitem(app.dependency_overrides, get_engine_manager, lambda: engine)
    for dependency in (get_current_user, get_current_user_or_connector):
        monkeypatch.setitem(app.dependency_overrides, dependency, lambda: SimpleNamespace(id=user_id))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _source_with_documents(session, tmp_path: Path, *, filename="manual.pdf", managed=False):
    from sag_api.db.base import new_id
    from sag_api.db.models import Document, Job, Source
    from sag_api.enums import DocumentStatus, JobStatus, JobType
    from sag_api.parsing.document_paths import original_name, parser_cache_path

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
        filename=filename,
        content_type="application/pdf",
        size_bytes=4,
        storage_path=str(tmp_path / "uploads" / storage_id(source.id) / "placeholder"),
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
        storage_path=str(tmp_path / "uploads" / storage_id(source.id) / "pending.txt"),
        status=DocumentStatus.PENDING,
    )
    session.add_all([ready, pending])
    await session.flush()
    root = tmp_path / "uploads" / storage_id(source.id)
    original = root / storage_id(ready.id) / original_name(filename) if managed else root / f"{ready.id}_{filename}"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"PDF!")
    ready.storage_path = str(original)
    parsed = original if filename.endswith(".md") else Path(parser_cache_path(str(original), "test"))
    parsed.write_text(
        "# Manual\n\n![page](" + parsed.with_suffix(".assets").name + "/images/page.png)\n", encoding="utf-8"
    )
    assets = parsed.with_suffix(".assets")
    (assets / "images").mkdir(parents=True)
    (assets / "images" / "page.png").write_bytes(_PAGE_PNG)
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
        self.relational = SimpleNamespace(session_factory=object)
        self.embedding = object()

    @property
    def vector(self):
        self.vector_calls += 1
        return object()

    @asynccontextmanager
    async def maintenance(self, *_args, **_kwargs):
        yield SimpleNamespace(resources=self)


@pytest.fixture
def export_worker(bundle_sessions, tmp_path, monkeypatch):
    from sag_api.jobs import octx_tasks
    from sag_api.sag.octx_snapshot import SnapshotStats
    from sag_api.services import knowledge_bundle_export as service

    async def snapshot(*_args, **_kwargs):
        return SnapshotStats(counts={"documents": 1}, vector_roles=frozenset())

    storage = service.KnowledgeBundleStorage(tmp_path / "octx", max_upload_bytes=1024)
    runner = SnapshotRunner()
    monkeypatch.setattr(service, "export_snapshot", snapshot)
    monkeypatch.setattr(service, "default_knowledge_bundle_storage", lambda: storage)
    monkeypatch.setattr(service.settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(octx_tasks, "SessionLocal", bundle_sessions)
    monkeypatch.setattr(octx_tasks, "OctxRunner", lambda _: runner)
    return storage, runner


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


def test_legacy_relative_root_preserves_the_source_boundary(tmp_path, monkeypatch):
    from sag_api.core.paths import source_location
    from sag_api.services.knowledge_bundle_export import _safe_source_file

    source = uuid.uuid4().hex
    uploads = tmp_path / "app" / "uploads"
    (uploads / source).mkdir(parents=True)
    raw = uploads / source / "old.pdf"
    raw.write_bytes(b"legacy")
    monkeypatch.chdir(uploads.parent)
    root = Path("../app/uploads")
    assert _safe_source_file(str(root / source / raw.name), uploads, source) == (raw.parent, raw)
    for prefix in (root / "another" / "..", root / source / ".."):
        with pytest.raises(ValueError):
            source_location(uploads, source, prefix / source / raw.name)


@pytest.mark.parametrize("redirected", [False, True])
async def test_replaced_legacy_candidate_directory_is_removed(tmp_path, monkeypatch, redirected, bundle_sessions):
    from sag_api.core.config import settings
    from sag_api.db.models import Document
    from sag_api.services import deletion_cleanup
    from sag_api.services.document_service import document_cleanup_targets
    from sag_api.services.knowledge_bundle_import import _collect_replaced_sources

    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    source, doc_id = uuid.uuid4().hex, uuid.uuid4().hex
    candidates = tmp_path / source / ".document-candidates"
    raw = candidates / doc_id / "version" / "old_guide.md"
    image = raw.with_suffix(".assets") / "images" / "page.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"retired")
    raw.write_bytes(b"old")
    (candidates / "other").mkdir()
    if redirected:
        # The same guard covers symlinks and Windows junctions.
        check = deletion_cleanup._is_reparse_or_symlink
        monkeypatch.setattr(
            deletion_cleanup, "_is_reparse_or_symlink", lambda path: path.name == candidates.name or check(path),
        )
    doc = Document(id=doc_id, source_id=source, storage_path=str(tmp_path / source / "manual.pdf"))
    targets = {"source_id": source, "document_id": doc_id, **document_cleanup_targets(doc, [])}
    await _collect_replaced_sources(
        [], [targets], sessions=bundle_sessions, retained_partition_ids=[], engine_manager=None,
    )
    assert raw.exists() is redirected and image.exists() is redirected and (candidates / "other").is_dir()


def test_copy_originals_uses_bounded_paths_and_preserves_restore_names(tmp_path):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from sag_api.parsing.mineru_artifacts import assets_dir_for
    from sag_api.services.knowledge_bundle_export import _copy_originals

    source_id = uuid.uuid4().hex
    source_root = tmp_path / source_id  # A library exported before the Base32 layout.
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
        upload_root=tmp_path,
        source_id=source_id,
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


def test_copy_originals_rejects_sibling_document_directory(tmp_path):
    from sag_api.db.models import Document, Job
    from sag_api.services.knowledge_bundle_export import _copy_originals

    root = tmp_path / "uploads"
    sibling = root / uuid.uuid4().hex / "manual.pdf.parsed.md"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("# Other document", encoding="utf-8")
    doc = Document(id=uuid.uuid4().hex, published_operation_id="published")
    raw = root / f"{doc.id}_manual.pdf"
    raw.write_bytes(b"PDF")
    doc.storage_path = str(raw)
    job = Job(document_id=doc.id, payload={
        "process_request": {"context": {"operation_id": doc.published_operation_id}},
        "parsed_artifact": {"path": str(sibling)},
    })

    originals, _ = _copy_originals(
        [doc], [job], upload_root=tmp_path, source_id="uploads", destination=tmp_path / "bundle",
    )
    assert "parser_artifact" not in originals[doc.id]


def test_bundle_private_images_must_belong_to_the_original_even_without_a_parser(tmp_path):
    from sag_api.core.errors import ValidationError
    from sag_api.db.models import Document
    from sag_api.services.knowledge_bundle_export import _copy_originals
    from sag_api.services.knowledge_bundle_import import _validate_document_files

    root, bundle = tmp_path / "uploads", tmp_path / "bundle"
    doc = Document(id=uuid.uuid4().hex, filename="guide.md")
    raw = root / storage_id(doc.id) / "version" / "original.md"
    raw.parent.mkdir(parents=True)
    raw.write_text('![](cover%20A.png)\n<img src="cover%20A.png">\n![](../other.png)')
    doc.storage_path = str(raw)
    for name in ("cover%20A.png", "cover A.png", "other.png"):
        (raw.parent / name).write_bytes(name.encode())
    originals, warnings = _copy_originals([doc], [], upload_root=tmp_path, source_id=root.name, destination=bundle)
    assert not warnings
    document = {"id": doc.id, "filename": doc.filename, "original": originals[doc.id]}
    _validate_document_files(bundle, document)
    folder = bundle / "attachments" / doc.id
    assert {file.name: file.read_bytes() for file in folder.iterdir()} == {
        "cover%20A.png": b"cover%20A.png", "cover A.png": b"cover A.png",
    }
    (folder / "other.png").write_bytes(b"not referenced")
    with pytest.raises(ValidationError, match="unreferenced"):
        _validate_document_files(bundle, document)


@pytest.mark.parametrize("bundle", [False, True])
async def test_snapshot_uses_the_post_reset_engine_when_maintenance_waits_for_a_document(
    bundle_sessions, document_engine_manager, tmp_path, monkeypatch, bundle,
):
    from aimlab.sag.storage import partition_exists

    from sag_api.octx.storage import OctxStorage
    from sag_api.services import knowledge_bundle_export, octx_export

    manager = document_engine_manager
    service = knowledge_bundle_export if bundle else octx_export
    storage_type = knowledge_bundle_export.KnowledgeBundleStorage if bundle else OctxStorage
    storage = storage_type(tmp_path / "transfers", max_upload_bytes=1024)
    observed = {}

    class SnapshotReached(Exception):
        pass

    async def snapshot(*_args, session_factory, vector_store, **_kwargs):
        observed["old_store"] = await partition_exists(session_factory, "old_only")
        observed["vector"] = vector_store
        raise SnapshotReached

    monkeypatch.setattr(service, "export_snapshot", snapshot)
    async with bundle_sessions() as session, asyncio.timeout(60):
        source, _, pending = await _source_with_documents(session, tmp_path)
        pending.is_active = False
        await session.commit()
        if bundle:
            transfer = await service.create_export_transfer(
                session, source_ids=[source.id], all_sources=False, include_vectors=True,
                include_originals=False, job_queue=Queue(),
            )
        else:
            transfer = await service.create_export_transfer(session, source.id, version=None, job_queue=Queue())
        partition = source.sag_source_config_id
        await manager.provision("old_only")
        settings = manager.settings.model_copy(update={"data_dir": str(tmp_path / "new-store")})
        async with manager.use_concurrently(partition, source):
            old = manager._slots[partition]
            export = asyncio.create_task(service.execute_export(
                session, transfer, storage=storage, runner=SnapshotRunner(), engine_manager=manager,
            ))
            while not old.maintenance_requests and not export.done():
                await asyncio.sleep(0)
            if export.done():
                await export
            reset = asyncio.create_task(manager.apply_settings(settings, reset_engines=True))
            while not manager._lifecycle_gate._waiting_writers:
                await asyncio.sleep(0)
        await reset
        with pytest.raises(SnapshotReached):
            await export
        current = manager._slots[partition]
        assert old.closing and current is not old
        assert not observed["old_store"]
        assert observed["vector"] is current.engine.resources.vector


def test_portable_source_config_keeps_plain_web_urls_and_metadata():
    from sag_api.services.knowledge_bundle_export import portable_source_config

    public = "https://docs.example/guide?lang=en"
    assert portable_source_config({
        "urls": [public, "https://user:pass@docs.example/", "https://docs.example/?access_token=private"],
        "url": f"{public}\nhttps://docs.example/?api-key=private",
        "nested": {"safe": "kept", "cookie": "private"},
    }) == {"urls": [public], "url": public, "nested": {"safe": "kept"}}


@pytest.mark.asyncio
async def test_export_freezes_ready_documents_and_writes_safe_portable_bundle(bundle_sessions, tmp_path, monkeypatch):
    from sag_api.db.models import Source
    from sag_api.enums import OctxTransferStatus
    from sag_api.sag.octx_snapshot import SnapshotStats
    from sag_api.services import knowledge_bundle_export as export_service

    snapshot_documents = []

    async def fake_snapshot(source, documents, workspace, **kwargs):
        from sag_api.enums import DocumentStatus

        assert source.config["engine"]["data_dir"] == "never-export"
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

        async with bundle_sessions.begin() as other:
            current = await other.get(Source, source.id)
            current.config = {**current.config, "engine": {"data_dir": "never-export", "language": "zh"}}
        await export_service.execute_export(
            session,
            transfer,
            storage=storage,
            runner=SnapshotRunner(),
            engine_manager=engine,
            upload_dir=tmp_path / "uploads",
        )
        assert transfer.status is OctxTransferStatus.READY
        assert not storage.staging_dir(transfer.id).exists()
        assert Path(ready.storage_path).read_bytes() == b"PDF!"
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
        assert metadata["sources"][0]["config"]["engine"] == {"language": "zh"}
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
async def test_export_progress_tracks_each_source_through_vectors_and_originals(
    bundle_sessions, export_worker, tmp_path, monkeypatch,
):
    from sag_api.sag.octx_snapshot import SnapshotStats
    from sag_api.services import knowledge_bundle_export as service

    async def snapshot(*_args, on_progress, **_kwargs):
        await on_progress({"phase": "snapshot", "kind": "entities", "completed": 9240, "total": 9240})
        await on_progress({"phase": "vectors", "kind": "entity.name", "completed": 9192, "total": 9240})
        await on_progress({"phase": "snapshot_complete", "kind": "complete"})
        return SnapshotStats(counts={"documents": 1}, vector_roles=frozenset({"entity.name"}))

    monkeypatch.setattr(service, "export_snapshot", snapshot)
    storage, runner = export_worker
    async with bundle_sessions() as session:
        first, *_ = await _source_with_documents(session, tmp_path)
        second, *_ = await _source_with_documents(session, tmp_path)
        transfer = await service.create_export_transfer(
            session, source_ids=[first.id, second.id], all_sources=False,
            include_originals=True, include_vectors=True, job_queue=Queue(),
        )
        updates = []

        @event.listens_for(session.sync_session, "after_commit")
        def record_progress(_session):
            updates.append((transfer.progress, transfer.checkpoint.get("progress_detail", {})))

        await service.execute_export(session, transfer, storage=storage, runner=runner, engine_manager=ExportEngine())

    assert [value for value, _ in updates] == sorted(value for value, _ in updates)
    for index, source in enumerate((first, second), 1):
        steps = [detail for _, detail in updates if detail.get("source_id") == source.id]
        assert [step["phase"] for step in steps] == [
            "snapshot", "vectors", "snapshot_complete", "originals", "image_vectors", "originals_complete",
        ]
        assert steps[1] == {
            "phase": "vectors", "kind": "entity.name", "completed": 9192, "total": 9240,
            "source_id": source.id, "source_index": index, "total_sources": 2,
        }


@pytest.mark.asyncio
async def test_export_lists_unfinished_images_and_rechecks_even_if_ready_ids_are_unchanged(
    bundle_sessions, export_worker, tmp_path, monkeypatch,
):
    from sag_api.core.errors import ConflictError
    from sag_api.db.models import Job, OctxTransfer
    from sag_api.enums import DocumentStatus, JobStatus, JobType, OctxTransferStatus
    from sag_api.jobs.octx_tasks import export_octx
    from sag_api.services import knowledge_bundle_export as service

    storage, runner = export_worker
    queue = Queue()
    async with bundle_sessions() as session:
        source, ready, pending = await _source_with_documents(session, tmp_path)
        other, failed, _ = await _source_with_documents(session, tmp_path)
        other.name = "Other"
        failed.status, failed.processing_stage = DocumentStatus.FAILED, "image_indexing"
        pending.sag_source_id, pending.published_operation_id = str(uuid.uuid4()), uuid.uuid4().hex
        pending.status, pending.processing_stage = DocumentStatus.PAUSED, "image_indexing"
        await session.commit()
        async with _bundle_client(monkeypatch, session, storage) as client:
            response = await client.post(
                "/api/v1/knowledge-bundle/exports",
                json={"all_sources": True, "include_originals": False, "include_vectors": False},
            )
        assert response.status_code == 409
        error = response.json()["error"]
        assert error["code"] == "image_index_incomplete" and "图片索引" in error["message"]
        assert set(error["incomplete_image_documents"].split("、")) == {
            "Flight Manual / pending.txt", "Other / manual.pdf",
        }
        assert not await session.scalar(select(OctxTransfer.id))

        # A paused text candidate keeps the existing export behavior.
        pending.processing_stage = "extracting"
        await session.commit()
        transfer = await service.create_export_transfer(
            session, source_ids=[source.id], all_sources=False, include_originals=True,
            include_vectors=True, job_queue=queue,
        )
        assert transfer.checkpoint["sources"][0]["document_ids"] == [ready.id]
        # A replacement owns the display stage, while the published images are still incomplete.
        previous = Job(
            source_id=source.id, document_id=pending.id, type=JobType.PROCESS_DOCUMENT,
            status=JobStatus.FAILED, payload={"replacement_job_id": uuid.uuid4().hex},
            image_checkpoint={
                "phase": "image_indexing", "operation_id": pending.published_operation_id,
                "publication_id": pending.sag_source_id, "control_revision": pending.control_revision,
            },
        )
        session.add(previous)
        pending.control_revision += 1
        pending.status, pending.processing_stage = DocumentStatus.PENDING, "queued"
        # Neither ID alone is enough to associate a past checkpoint with an unrelated candidate.
        checkpoint = previous.image_checkpoint
        for key in ("operation_id", "publication_id"):
            previous.image_checkpoint = {**checkpoint, key: uuid.uuid4().hex}
            await session.flush()
            assert await service._export_documents(session, source) == ([ready], [])
        previous.image_checkpoint = checkpoint
        await session.commit()
        with pytest.raises(ConflictError, match="pending.txt"):
            await service.create_export_transfer(
                session, source_ids=[source.id], all_sources=False, include_originals=False,
                include_vectors=False, job_queue=queue,
            )
        pending.status, pending.processing_stage = DocumentStatus.FAILED, "parsing"
        job = await session.get(Job, queue.ids[0])
        job.status = JobStatus.RUNNING
        await session.commit()
        with pytest.raises(ConflictError, match="pending.txt"):
            await export_octx(session, job, engine_manager=ExportEngine())
        assert transfer.status == OctxTransferStatus.FAILED and "图片索引" in transfer.error["message"]
        assert not runner.build_calls and not storage.staging_dir(transfer.id).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["snapshot", "build", "publish", "failure"])
async def test_export_stops_and_removes_only_its_staging(bundle_sessions, tmp_path, monkeypatch, phase):
    from sag_api.core.errors import ConflictError, ForbiddenError
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferStatus
    from sag_api.sag.octx_snapshot import SnapshotStats
    from sag_api.services import knowledge_bundle_export as service

    storage = service.KnowledgeBundleStorage(tmp_path / "octx", max_upload_bytes=1024)
    sibling = storage.staging_dir("separate-import") / "input.zip"
    sibling.parent.mkdir(parents=True)
    sibling.write_bytes(b"keep")
    async with bundle_sessions() as session:
        source, ready, _ = await _source_with_documents(session, tmp_path)
        original = Path(ready.storage_path)
        transfer = await service.create_export_transfer(
            session, source_ids=[source.id], all_sources=False, include_originals=True,
            include_vectors=False, job_queue=Queue(), requested_by_user_id="owner",
        )
        transfer_id = transfer.id

        async def cancel():
            async with bundle_sessions() as client:
                current = await client.get(OctxTransfer, transfer_id)
                with pytest.raises(ForbiddenError):
                    await service.cancel_export_transfer(client, current, user_id="other")
                await service.cancel_export_transfer(client, current, user_id="owner")

        async def snapshot(_source, documents, workspace, **kwargs):
            workspace.mkdir()
            (workspace / "partial").write_bytes(b"partial")
            if phase == "failure":
                raise OSError("snapshot failed")
            if phase == "snapshot":
                await cancel()
                await kwargs["on_progress"]({"phase": "snapshot", "completed": 1, "total": 1})
                pytest.fail("snapshot did not stop at its progress checkpoint")
            kwargs["producer_state_path"].write_text(json.dumps({
                "mappings": {f"document:{documents[0].sag_source_id}": _exchange_id()},
            }))
            return SnapshotStats(counts={"documents": 1}, vector_roles=frozenset())

        async def blocked_build(request):
            await cancel()
            await asyncio.Event().wait()

        advance = service._advance_export

        async def cancel_before_publish(session, transfer, expected, target):
            if target is OctxTransferStatus.READY:
                await cancel()
            await advance(session, transfer, expected, target)

        runner = SnapshotRunner()
        monkeypatch.setattr(service, "export_snapshot", snapshot)
        if phase == "build":
            monkeypatch.setattr(runner, "build_package", blocked_build)
        if phase == "publish":
            monkeypatch.setattr(service, "_advance_export", cancel_before_publish)
        with pytest.raises(OSError if phase == "failure" else ConflictError, match="failed|cancelled"):
            await asyncio.wait_for(service.execute_export(
                session, transfer, storage=storage, runner=runner, engine_manager=ExportEngine(),
                upload_dir=tmp_path / "uploads",
            ), timeout=5)

        await session.refresh(transfer)
        if phase != "failure":
            assert transfer.status is OctxTransferStatus.CANCELLED
            assert transfer.cancellation_requested
        assert not storage.staging_dir(transfer_id).exists()
        assert not storage.resolve_key(service.artifact_key_for(transfer_id)).exists()
        assert original.read_bytes() == b"PDF!"
        assert sibling.read_bytes() == b"keep"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["commit", "crash", "corrupt", "lost_ack", "exhausted"])
async def test_export_recovers_move_before_commit(bundle_sessions, export_worker, tmp_path, monkeypatch, fault):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy.exc import OperationalError

    from sag_api.core.config import settings
    from sag_api.core.errors import ServiceUnavailableError
    from sag_api.db.models import Job, OctxOperationLease, OctxTransfer
    from sag_api.enums import JobStatus, OctxTransferStatus
    from sag_api.jobs.octx_tasks import export_octx
    from sag_api.services import knowledge_bundle_export as service
    from sag_api.services.octx_gc_service import gc_expired_transfers, schedule_transfer_gc
    from sag_api.services.octx_recovery_service import recover_octx_state

    storage, runner = export_worker
    async with bundle_sessions() as session:
        source, ready, _ = await _source_with_documents(session, tmp_path)
        original = Path(ready.storage_path)
        queue = Queue()
        transfer = await service.create_export_transfer(
            session, source_ids=[source.id], all_sources=False, include_originals=True,
            include_vectors=False, job_queue=queue,
        )
        transfer_id = transfer.id
        key = service.artifact_key_for(transfer_id)
        artifact = storage.resolve_key(key)
        job = await session.get(Job, queue.ids[0])
        job.status = JobStatus.RUNNING
        job.attempts = settings.job_max_attempts if fault == "exhausted" else 1
        await session.commit()
        commit = session.commit
        moved_digest = None

        async def fail_after_move():
            nonlocal moved_digest
            if moved_digest is None and artifact.is_file():
                moved_digest = "sha256:" + service.file_sha256(artifact)
                if fault == "crash":
                    raise asyncio.CancelledError
                if fault == "lost_ack":
                    await commit()
                raise OperationalError("commit", {}, OSError("connection lost"))
            await commit()

        monkeypatch.setattr(session, "commit", fail_after_move)
        if fault == "lost_ack":
            await export_octx(session, job, engine_manager=ExportEngine())
        else:
            with pytest.raises(asyncio.CancelledError if fault == "crash" else ServiceUnavailableError):
                await export_octx(session, job, engine_manager=ExportEngine())
        assert moved_digest is not None

    async with bundle_sessions() as session:
        transfer = await session.get(OctxTransfer, transfer_id)
        if fault == "exhausted":
            assert transfer.status is OctxTransferStatus.FAILED
            transfer.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            assert await schedule_transfer_gc(session) is not None
            result = await gc_expired_transfers(session, storage=storage)
            assert result["artifacts"] == 1 and not artifact.exists()
            assert transfer.artifact_key is None and transfer.staging_key is None
            return
        if fault == "crash":
            assert transfer.status is OctxTransferStatus.PACKAGING
            # A process exit skips the worker's lease cleanup. The recovered
            # ZIP must be usable even before that lease times out.
            now = datetime.now(UTC)
            session.add(OctxOperationLease(
                resource_key=f"source:{transfer.target_source_id}", owner_token=f"{transfer_id}:{queue.ids[0]}:old",
                heartbeat_at=now, expires_at=now + timedelta(minutes=1),
            ))
            await session.commit()
            assert (await recover_octx_state(session))["requeued"] == 1
        if fault != "lost_ack":
            assert transfer.status is OctxTransferStatus.QUEUED
            assert transfer.artifact_key is None
            if fault == "corrupt":
                artifact.chmod(0o600)
                artifact.write_bytes(b"wrong archive")
                artifact.chmod(0o400)
            job = await session.get(Job, queue.ids[0])
            job.attempts += 1
            await session.commit()
            await export_octx(session, job, engine_manager=ExportEngine())

        assert transfer.status is OctxTransferStatus.READY and transfer.error is None
        assert transfer.artifact_key == key
        assert transfer.package_digest == "sha256:" + service.file_sha256(artifact)
        assert transfer.validation_report["source_count"] == 1
        assert transfer.checkpoint["bundle_metadata"]["sources"][0]["name"] == "Flight Manual"
        assert len(runner.build_calls) == (2 if fault == "corrupt" else 1)
        if fault != "corrupt":
            assert transfer.package_digest == moved_digest
        assert zipfile.is_zipfile(artifact) and not storage.staging_dir(transfer_id).exists()
        assert original.read_bytes() == b"PDF!"


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["original", "parsed", "asset", "manifest", "zip"])
async def test_cancel_during_large_file_io_stops_after_current_block(
    bundle_sessions, export_worker, tmp_path, monkeypatch, stage,
):
    from sag_api.db.models import Job, OctxOperationLease, OctxTransfer
    from sag_api.enums import OctxTransferStatus
    from sag_api.jobs.octx_tasks import export_octx
    from sag_api.services import knowledge_bundle_export as service

    storage, _ = export_worker
    async with bundle_sessions() as session:
        source, ready, _ = await _source_with_documents(session, tmp_path)
        original = Path(ready.storage_path)
        large_file = original
        if stage == "parsed":
            large_file = next(original.parent.glob("*.parsed.*.md"))
        elif stage == "asset":
            large_file = next(original.parent.rglob("page.png"))
        contents = os.urandom(2 * 1024 * 1024 + 17)
        large_file.write_bytes(contents)
        queue = Queue()
        transfer = await service.create_export_transfer(
            session, source_ids=[source.id], all_sources=False, include_originals=True,
            include_vectors=False, job_queue=queue, requested_by_user_id="owner",
        )
        transfer_id, lease_key = transfer.id, f"source:{source.id}"
        job = await session.get(Job, queue.ids[0])
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        resume = threading.Event()
        reads = []
        open_path = Path.open
        run_step = service.run_bundle_step
        stop = None

        async def observe_step(*args, **kwargs):
            nonlocal stop
            stop = kwargs.get("stop")
            return await run_step(*args, **kwargs)

        def block_first_read(path, mode="r", *args, **kwargs):
            stream = open_path(path, mode, *args, **kwargs)
            if mode == "rb" and (
                (stage in {"original", "parsed", "asset"} and path.name == large_file.name)
                or (stage == "manifest" and path.parent.name == "raw")
                or (stage == "zip" and path.suffix == ".zip")
            ):
                read = stream.read

                def blocked(size=-1):
                    block = read(size)
                    reads.append(len(block))
                    if len(reads) == 1:
                        loop.call_soon_threadsafe(started.set)
                        assert resume.wait(timeout=5)
                    return block

                stream.read = blocked
            return stream

        with monkeypatch.context() as patch:
            patch.setattr(Path, "open", block_first_read)
            patch.setattr(service, "run_bundle_step", observe_step)
            task = asyncio.create_task(export_octx(session, job, engine_manager=ExportEngine()))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                async with bundle_sessions() as client:
                    current = await client.get(OctxTransfer, transfer_id)
                    await service.cancel_export_transfer(client, current, user_id="owner")
                    assert await client.get(OctxOperationLease, lease_key) is not None
                assert stop is not None and await asyncio.to_thread(stop.wait, 3)
            finally:
                resume.set()
                await asyncio.wait_for(task, timeout=5)

        await session.refresh(transfer)
        assert transfer.status is OctxTransferStatus.CANCELLED
        assert reads == [1024 * 1024]
        assert await session.get(OctxOperationLease, lease_key) is None
        assert not storage.staging_dir(transfer_id).exists()
        assert not storage.resolve_key(service.artifact_key_for(transfer_id)).exists()
        assert large_file.read_bytes() == contents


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
    profile = vector_profile_from_identity("entity.name", {**local_identity, **identity_override}, 1024)
    profile.update(profile_override)
    compatibility = assess_vector_profiles([profile], local_identity=local_identity)

    summary = _vector_reuse_summary(
        vector_valid=True,
        record_counts={"entities": 1},
        compatible_counts={role: 1 for role in compatibility.compatible_roles},
        reuse_enabled=True,
    )

    assert summary["vector_status"] == expected
    assert summary["vector_identity_status"] == expected
    assert summary["vector_reuse_roles"] == (["entity.name"] if expected == "compatible" else [])
    assert summary["vector_rebuild_roles"] == ([] if expected == "compatible" else ["entity.name"])


@pytest.mark.parametrize("other", ["compatible", "mixed", "unknown", "unversioned", "budget", "formatter"])
def test_bundle_vector_identity_requires_every_selected_document(other):
    from sag_api.sag.octx_vector_protocol import embedding_identity
    from sag_api.services.knowledge_bundle_export import _embedding_profile
    from sag_api.services.knowledge_bundle_import import _document_vectors_compatible

    first = embedding_identity(SimpleNamespace(model="model-a", dimensions=2, max_tokens=512))
    second = {
        "compatible": first,
        "mixed": embedding_identity(SimpleNamespace(model="model-b", dimensions=2, max_tokens=512)),
        "unknown": None,
        "unversioned": {key: value for key, value in first.items() if not key.startswith("input_")},
        "budget": {**first, "input_max_tokens": 32},
        "formatter": {**first, "input_formatter": "older"},
    }[other]
    source = SimpleNamespace(config={"octx_vector_identity": first})
    documents = [SimpleNamespace(vector_identity=item) for item in [first, second]]
    for selected in (documents, documents[::-1]):
        preview = {"documents": [{"vector_identity": doc.vector_identity} for doc in selected]}
        assert _embedding_profile(source, selected) == (first if other == "compatible" else None)
        assert _document_vectors_compatible(preview, first) is (other == "compatible")
    assert _embedding_profile(source, documents[:1]) == first
    if other in {"unversioned", "formatter"}:
        assert not _document_vectors_compatible({"documents": [{"vector_identity": second}]}, first)


def test_vector_reuse_summary_distinguishes_disabled_and_partial_reuse():
    from sag_api.services.knowledge_bundle_import import _vector_reuse_summary

    # Older exports may omit a whole role when just one row is missing.
    inputs = dict(vector_valid=True, record_counts={"chunks": 456}, compatible_counts={"chunk.content": 456})
    partial = _vector_reuse_summary(**inputs, reuse_enabled=True)
    disabled = _vector_reuse_summary(**inputs, reuse_enabled=False)

    assert partial == {
        "vector_status": "partial",
        "vector_identity_status": "partial",
        "vector_reuse_roles": ["chunk.content"],
        "vector_rebuild_roles": ["chunk.heading"],
        "vector_counts": {"total": 912, "reused": 456, "rebuilt": 456},
    }
    assert disabled == {
        "vector_status": "disabled",
        "vector_identity_status": "partial",
        "vector_reuse_roles": [],
        "vector_rebuild_roles": ["chunk.content", "chunk.heading"],
        "vector_counts": {"total": 912, "reused": 0, "rebuilt": 912},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("include_originals", [True, False])
async def test_import_validates_conflicts_and_restores_new_source(
    bundle_sessions, tmp_path, monkeypatch, include_originals,
):
    from sag_api.api.v1 import documents as routes
    from sag_api.core.errors import NotFoundError
    from sag_api.db.models import Document, Job, Source
    from sag_api.enums import DocumentStatus, JobStatus, OctxTransferStatus
    from sag_api.schemas.document import DocumentOut
    from sag_api.services import citation_preview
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
            include_originals=include_originals,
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
            requested_by_user_id="owner",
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
            requested_by_user_id="owner",
        )
        assert transfer.status is OctxTransferStatus.QUEUED
        assert transfer.target_source_id is None
        assert transfer.checkpoint["restore_targets"][0]["target_source_id"]
        import_job = await session.get(Job, queue.ids[-1])
        assert import_job is not None
        assert import_job.source_id is None
        # A worker may still receive a checkpoint confirmed by a pre-upgrade API.
        saved = json.loads(json.dumps(transfer.checkpoint))
        saved["bundle_metadata"]["sources"][0]["config"]["engine"] = {"language": "en", "data_dir": "never-export"}
        transfer.checkpoint = saved
        await session.commit()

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
        payload = DocumentOut.model_validate(restored).model_dump()
        assert payload["original_file_available"] is include_originals
        assert "storage_path" not in payload
        assert "octx_document_id" not in payload
        reexport = await export_service.create_export_transfer(
            session, source_ids=[restored_source.id], all_sources=False, include_originals=True,
            include_vectors=False, job_queue=queue,
        )
        await export_service.execute_export(
            session, reexport, storage=storage, runner=runner, engine_manager=ExportEngine(),
        )
        for route in (routes.get_preview, routes.get_file):
            if include_originals:
                response = await route(restored_source.id, restored.id, session=session)
                assert Path(response.path).read_bytes() == b"PDF!"
            else:
                with pytest.raises(NotFoundError, match="知识包未包含原始文件"):
                    await route(restored_source.id, restored.id, session=session)
        if not include_originals:
            assert citation_preview._original(restored) is None
            assert Path(restored.storage_path).read_text(encoding="utf-8") == "# Manual\n\nrestored"
            assert {"document_id": restored.id, "code": "original_missing"} in reexport.warnings
            with zipfile.ZipFile(storage.resolve_key(reexport.artifact_key)) as archive:
                metadata = json.loads(archive.read("metadata.json"))["sources"][0]
                assert not metadata["documents"][0].get("original")
                assert not any("/raw/" in member for member in archive.namelist())
            return
        assert Path(restored.storage_path).read_bytes() == b"PDF!"
        directory = tmp_path / "restored-uploads" / storage_id(restored_source.id) / storage_id(restored.id)
        assert Path(restored.storage_path) == directory / "original.pdf"
        image_job = await session.scalar(
            select(Job).where(Job.document_id == restored.id, Job.status == JobStatus.SUCCEEDED)
        )
        assert image_job is not None
        parsed_path = Path(image_job.payload["parsed_artifact"]["path"])
        assert parsed_path.is_file()
        from sag_api.parsing.mineru_artifacts import assets_dir_for

        assets = Path(assets_dir_for(str(parsed_path)))
        assert parsed_path.parent == directory
        assert f"({assets.name}/images/page.png)" in parsed_path.read_text(encoding="utf-8")
        assert (assets / "images/page.png").is_file()
        assert "never-export" not in json.dumps(restored_source.config)
        assert restored_source.config["engine"] == {"language": "en"}

        with zipfile.ZipFile(storage.resolve_key(reexport.artifact_key)) as archive:
            metadata = json.loads(archive.read("metadata.json"))["sources"][0]
            root = f"sources/{metadata['slug']}"
            original = metadata["documents"][0]["original"]
            assert archive.read(f"{root}/{original['path']}") == b"PDF!"
            parser = original["parser_artifact"]
            assert parser["filename"] == parsed_path.name
            assert parser["assets_filename"] == assets.name
            assert archive.read(f"{root}/{parser['path']}") == parsed_path.read_bytes()
            assert archive.read(f"{root}/{parser['assets_path']}/images/page.png") == _PAGE_PNG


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


def test_native_markdown_can_be_its_own_parser_output_but_cannot_be_overwritten(tmp_path):
    from sag_api.core.errors import ValidationError
    from sag_api.sag.octx_plan_store import OctxPlanStore
    from sag_api.services.knowledge_bundle_import import _restore_document_files

    source_id, old_id, new_id = (uuid.uuid4().hex for _ in range(3))
    snapshot, namespace = _exchange_id(), str(uuid.uuid4())
    plan = tmp_path / "plan.sqlite"
    with OctxPlanStore(plan, namespace) as store:
        store.add_record("document", {"id": snapshot})
    original = b"# Native\r\n![](original.assets/images/page.png)\r\n"
    (tmp_path / "raw.md").write_bytes(original)
    parsed = tmp_path / "parsed.md"
    parsed.write_bytes(original)
    (tmp_path / "attachments/images").mkdir(parents=True)
    (tmp_path / "attachments/images/page.png").write_bytes(b"page")
    document = {
        "id": old_id, "snapshot_document_id": snapshot, "filename": "手册.md",
        "original": {"path": "raw.md", "parser_artifact": {
            "path": "parsed.md", "filename": "original.md",
            "assets_path": "attachments", "assets_filename": "original.assets",
        }},
    }
    target = {"target_source_id": source_id, "id_namespace": namespace, "document_ids": {old_id: new_id}}

    def restore():
        return _restore_document_files(
            {"documents": [document]}, target, plan, bundle_source_root=tmp_path,
            upload_root=tmp_path / "uploads", stop=threading.Event(),
        )[old_id]

    restored = restore()
    raw = Path(restored["storage_path"])
    assert raw == Path(restored["parsed_path"]) and raw.read_bytes() == original
    assert (raw.parent / "original.assets/images/page.png").read_bytes() == b"page"
    parsed.write_bytes(b"conflicting contents")
    with pytest.raises(ValidationError, match="重名"):
        restore()
    assert raw.read_bytes() == original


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
async def test_bundle_resume_is_private_and_exclusive_and_supports_start_over(bundle_sessions, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from sag_api.api.v1.knowledge_bundle import get_transfer
    from sag_api.core.errors import ConflictError, NotFoundError
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxImportAction, OctxTransferDirection, OctxTransferStatus
    from sag_api.octx.decision_token import DecisionTokenClaims, issue_decision_token
    from sag_api.services import knowledge_bundle_import as service

    monkeypatch.setattr(service.settings, "secret_key", "test-secret-0123456789abcdef0123456789")
    profile = service.restore_profile(service.settings)
    digest = "a" * 64
    base = {"transfer_kind": "knowledge_bundle", "requested_by_user_id": "owner"}
    previous = OctxTransfer(
        direction=OctxTransferDirection.IMPORT, upload_sha256=digest, status=OctxTransferStatus.FAILED,
        selected_action=OctxImportAction.NEW,
        checkpoint={
            **base, "restore_profile": profile, "restore_targets": [{"source_config_id": "saved-partition"}],
            "restore_state": {"0": {"restoring_structure": {"completed": 1}}},
            "progress_detail": {"phase": "restoring_structure"},
        },
    )
    async with bundle_sessions() as session:
        session.add(previous)
        await session.commit()
        with pytest.raises(NotFoundError):
            await get_transfer(previous.id, SimpleNamespace(id="other"), session)

        uploads = []
        for _ in range(2):
            current = OctxTransfer(
                direction=OctxTransferDirection.IMPORT, upload_sha256=digest,
                status=OctxTransferStatus.DECISION_REQUIRED,
                checkpoint={
                    **base, "bundle_metadata": {"sources": [{"id": "original", "documents": []}]},
                    "resume_candidate_id": previous.id, "progress_detail": {"resume": service.resume_offer(previous)},
                },
            )
            session.add(current)
            await session.commit()
            token = issue_decision_token(
                DecisionTokenClaims(
                    current.id, digest, {}, service.BUNDLE_VERSION, datetime.now(UTC) + timedelta(minutes=5),
                ),
                secret=service.settings.secret_key,
            )
            uploads.append((current.id, token))

        assert await service.resume_candidate(session, current, {}, {}, profile) is previous
        assert await service.resume_candidate(session, current, {}, {}, "changed") is None
        for owner, sha in (("other", digest), ("owner", "b" * 64)):
            probe = OctxTransfer(upload_sha256=sha, checkpoint={**base, "requested_by_user_id": owner})
            assert await service.resume_candidate(session, probe, {}, {}, profile) is None

        async def decide(index, **kwargs):
            transfer_id, token = uploads[index]
            return await service.submit_import_decision(
                session, transfer_id, action="new", decision_token=token, job_queue=Queue(), **kwargs,
            )

        with pytest.raises(NotFoundError):
            await decide(0, requested_by_user_id="other")
        accepted = await decide(0, requested_by_user_id="owner")
        assert accepted.checkpoint["restore_targets"][0]["source_config_id"] == "saved-partition"
        with pytest.raises(ConflictError):
            await decide(1, requested_by_user_id="owner")
        await session.rollback()
        fresh = await decide(1, requested_by_user_id="owner", resume=False)
        assert fresh.checkpoint["restore_targets"][0]["source_config_id"] != "saved-partition"
        assert fresh.checkpoint["restore_state"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("owner,expected", [(None, 409), ("another-user", 404)])
async def test_bundle_decision_requires_the_recorded_uploader(bundle_sessions, monkeypatch, owner, expected):
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus

    checkpoint = {"transfer_kind": "knowledge_bundle", "decision_token": "private-token"}
    if owner:
        checkpoint["requested_by_user_id"] = owner
    async with bundle_sessions() as session, _bundle_client(monkeypatch, session, None) as client:
        pending = OctxTransfer(
            direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.DECISION_REQUIRED,
            checkpoint=checkpoint,
        )
        session.add(pending)
        await session.commit()
        body = {"action": "new", "decision_token": "private-token"}

        def assert_denied(response):
            assert response.status_code == expected
            assert "private-token" not in response.text
            if not owner:
                assert response.json()["error"]["code"] == "knowledge_bundle_reupload_required"

        assert_denied(await client.get(f"/api/v1/knowledge-bundle/transfers/{pending.id}"))
        assert_denied(await client.post(f"/api/v1/knowledge-bundle/imports/{pending.id}/decision", json=body))
        assert_denied(await client.get(f"/api/v1/octx/transfers/{pending.id}"))
        assert_denied(await client.delete(f"/api/v1/octx/transfers/{pending.id}"))
        assert (await client.post(f"/api/v1/octx/imports/{pending.id}/decision", json=body)).status_code == 404
        await session.refresh(pending)
        assert pending.status is OctxTransferStatus.DECISION_REQUIRED
        assert not pending.cancellation_requested
        if owner:
            async with _bundle_client(monkeypatch, session, None, user_id=owner) as uploader:
                cancelled = await uploader.delete(f"/api/v1/octx/transfers/{pending.id}")
                assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"


async def _check_restored_image(session, source, storage, engine, upload_dir, monkeypatch):
    from sag_api.core.config import settings
    from sag_api.db.models import Document, Job

    monkeypatch.setattr(settings, "upload_dir", upload_dir)
    doc = await session.scalar(select(Document).where(Document.source_id == source.id))
    base = f"/api/v1/sources/{source.id}"
    async with _bundle_client(monkeypatch, session, storage, engine=engine) as client:
        parsed = await client.get(f"{base}/documents/{doc.id}/parsed")
        assert parsed.status_code == 200
        link = parsed.text.split("![page](", 1)[1].split(")", 1)[0]
        assert link.startswith(f"{base}/assets/") and link.endswith(f"?publication={doc.sag_source_id}")
        image = await client.get(link)
        assert image.status_code == 200 and image.content == _PAGE_PNG
        assert (await client.get(link.partition("?")[0])).status_code == 404

        # A sibling directory with an identically named sidecar is not this document's publication.
        job = await session.scalar(select(Job).where(Job.document_id == doc.id))
        cache = Path(job.payload["parsed_artifact"]["path"])
        assert cache.parent == Path(doc.storage_path).parent
        assert cache.parent.name == storage_id(doc.id)
        sibling = cache.parent.parent / storage_id(uuid.uuid4().hex) / cache.name
        other = sibling.with_suffix(".assets") / "images" / "page.png"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"unrelated")
        job.payload = {**job.payload, "parsed_artifact": {"path": str(sibling)}}
        await session.commit()
        assert (await client.get(link)).status_code == 404


async def _upload_and_confirm_bundle(
    session, storage, runner, artifact, monkeypatch, *, user_id="owner", filename="upload.zip",
):
    from sag_api.db.models import OctxTransfer
    from sag_api.services.knowledge_bundle_import import preflight_import

    async with _bundle_client(monkeypatch, session, storage, user_id=user_id) as client:
        response = await client.post(
            "/api/v1/knowledge-bundle/imports", files={"file": (filename, artifact, "application/zip")},
        )
        assert response.status_code == 202
        transfer = await session.get(OctxTransfer, response.json()["transfer_id"])
        assert transfer.checkpoint["requested_by_user_id"] == user_id
        await preflight_import(session, transfer, storage=storage, runner=runner)
        pending = await client.get(f"/api/v1/knowledge-bundle/transfers/{transfer.id}")
        assert pending.status_code == 200
        accepted = await client.post(
            f"/api/v1/knowledge-bundle/imports/{transfer.id}/decision",
            json={"action": "new", "decision_token": pending.json()["decision_token"]},
        )
        assert accepted.status_code == 200 and accepted.json()["status"] == "queued"
        await session.refresh(transfer)
        return transfer, pending.json()["progress_detail"].get("resume")


async def _retry_bundle_after_expired_staging(session, transfer, storage, runner, engine, artifact, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from sag_api.core.errors import ServiceUnavailableError
    from sag_api.db.models import Job, Source
    from sag_api.enums import JobType, OctxTransferStatus
    from sag_api.jobs import octx_tasks
    from sag_api.schemas.knowledge_bundle import KnowledgeBundleTransferOut
    from sag_api.services import knowledge_bundle_export
    from sag_api.services.octx_gc_service import gc_expired_transfers
    from sag_api.services.octx_recovery_service import recover_octx_state

    async def interrupt(_collections):
        raise ServiceUnavailableError("vector publication interrupted")

    previous_id = transfer.id
    targets = transfer.checkpoint["restore_targets"]
    job = await session.scalar(select(Job).where(
        Job.type == JobType.OCTX_IMPORT, Job.payload["transfer_id"].as_string() == previous_id,
    ))
    vectors = await engine.get_vector_store(targets[0]["source_config_id"])
    with monkeypatch.context() as patch:
        patch.setattr(knowledge_bundle_export, "default_knowledge_bundle_storage", lambda: storage)
        patch.setattr(octx_tasks.settings, "job_max_attempts", 2)
        patch.setattr(vectors, "publish", interrupt)
        for attempt, expected in enumerate((OctxTransferStatus.QUEUED, OctxTransferStatus.FAILED), start=1):
            job.attempts = attempt
            await session.commit()
            with pytest.raises(ServiceUnavailableError, match="vector publication interrupted"):
                await octx_tasks.import_octx(session, job, engine_manager=engine)
            await session.refresh(job)
            await session.refresh(transfer)
            assert transfer.status is expected
    assert await session.get(Source, targets[0]["target_source_id"]) is None
    assert KnowledgeBundleTransferOut.from_transfer(transfer).progress_detail["can_resume"]
    transfer.expires_at = datetime.now(UTC) - timedelta(days=4)
    await session.commit()
    await recover_octx_state(session)
    await gc_expired_transfers(session, storage=storage)
    await session.refresh(transfer)
    assert transfer.staging_key is None
    assert not storage.staging_dir(previous_id).exists()

    other, offer = await _upload_and_confirm_bundle(
        session, storage, runner, artifact, monkeypatch, user_id="other",
    )
    assert offer is None and other.checkpoint["resumed_from"] is None
    assert other.checkpoint["restore_targets"] != targets
    retry, offer = await _upload_and_confirm_bundle(
        session, storage, runner, artifact, monkeypatch, filename="renamed.zip",
    )
    assert offer["phase"] == "restoring_vectors"
    assert offer["completed_records"] == offer["total_records"] == 4
    assert offer["completed_segments"] == offer["total_segments"] == 1
    assert "cursor" not in offer and "key" not in offer
    assert retry.checkpoint["restore_targets"] == targets
    assert retry.checkpoint["resumed_from"] == previous_id
    await session.refresh(transfer)
    assert transfer.checkpoint["resumed_by"] == retry.id
    assert not KnowledgeBundleTransferOut.from_transfer(transfer).progress_detail["can_resume"]
    return retry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "vector_scenario",
    ["compatible", "partial", "disabled", "missing_identity"],
    ids=["compatible", "one-missing-heading", "reuse-disabled", "missing-historical-identity"],
)
async def test_real_octx_bundle_round_trip_preflight_matches_vector_execution(
    bundle_sessions, tmp_path, monkeypatch, vector_scenario
):
    from decimal import Decimal

    from aimlab.sag.db.models import (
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
    from aimlab.sag.db.schema import create_missing_relation_tables
    from aimlab.sag.storage import BulkResult
    from octx import open_octx

    from sag_api.core.config import Settings
    from sag_api.db.models import Source
    from sag_api.enums import OctxTransferStatus
    from sag_api.jobs import octx_tasks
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

        async def get_many(self, collection, ids):
            return [row for row in self.records.get(collection, []) if row.id in ids]

        async def publish(self, _collections):
            return None

    embedding = OfflineEmbedding()
    producer_vectors = VectorStore()
    restored_vectors = VectorStore()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'real-engine.db'}")
    engine_sessions = async_sessionmaker(engine, expire_on_commit=False)
    await create_missing_relation_tables(engine, "normal")

    class RealEngine:
        async def get_document_markdown(self, source_config_id, article_id, *, source):
            async with engine_sessions() as reader:
                return await reader.scalar(select(Article.content).where(
                    Article.data_source_id == source_config_id, Article.id == article_id,
                ))

        async def get_vector_store(self, source_config_id, *_args):
            return producer_vectors if source_config_id == producer_id else restored_vectors

        async def release(self, *_args):
            return None

        @asynccontextmanager
        async def maintenance(self, source_config_id, **_kwargs):
            yield SimpleNamespace(resources=SimpleNamespace(
                relational=SimpleNamespace(session_factory=lambda: engine_sessions),
                embedding=embedding, vector=await self.get_vector_store(source_config_id),
            ))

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
    monkeypatch.setattr(octx_tasks, "SessionLocal", bundle_sessions)

    async def fake_smoke(*_args, **_kwargs):
        return {"sample_chunk_id": None, "search_stats": {}}

    monkeypatch.setattr(import_service, "smoke_test_installation", fake_smoke)
    runner = OctxRunner(custom_settings)
    storage = export_service.KnowledgeBundleStorage(tmp_path / "real-transfers", max_upload_bytes=50 * 1024 * 1024)
    try:
        async with bundle_sessions() as session:
            source, ready, _pending = await _source_with_documents(session, tmp_path)
            producer_id = source.sag_source_config_id
            identity = embedding_identity(embedding)
            if vector_scenario == "missing_identity":
                source.config = {key: value for key, value in source.config.items() if key != "octx_vector_identity"}
                ready.vector_identity = None
            else:
                source.config = {**source.config, "octx_vector_identity": identity}
                ready.vector_identity = identity
            article_id = str(ready.sag_source_id)
            chunk_id = str(uuid.uuid4())
            partial = vector_scenario == "partial"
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
                        content=Path(f"{ready.storage_path}.parsed.test.md").read_text(encoding="utf-8")
                        + "\nA real structured snapshot.",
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
                if partial:
                    second_id = str(uuid.uuid4())
                    engine_session.add(SourceChunk(
                        id=second_id, data_source_id=producer_id, source_type="ARTICLE", source_id=article_id,
                        article_id=article_id, heading=None, content="Untitled", raw_content="Untitled",
                        rank=1, chunk_length=8,
                    ))
                    producer_vectors.seed("source_chunks", second_id, heading_vector=None, content_vector=[0.7] * 3)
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
                        keywords=["report", "cloud"],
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
                        description="mentions",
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
                assert next(package.iter_events())["keywords"] == ["report", "cloud"]
                assert "data/entities.jsonl" in package.available_paths
                assert "relations/chunk-events.jsonl" in package.available_paths
                assert "relations/event-entities.jsonl" in package.available_paths
                assert "vectors/profiles.json" in package.available_paths

            artifact = storage.resolve_key(export.artifact_key).read_bytes()
            transfer, offer = await _upload_and_confirm_bundle(session, storage, runner, artifact, monkeypatch)
            assert offer is None
            assert transfer.checkpoint["conflicts"][0]["target_source_id"] == source.id
            bundle_source = transfer.checkpoint["bundle_sources"][0]
            from sag_api.sag.octx_vector_protocol import ROLE_TARGETS
            from sag_api.schemas.knowledge_bundle import KnowledgeBundleTransferOut

            expected_status = {
                "compatible": "compatible",
                "partial": "partial",
                "disabled": "disabled",
                "missing_identity": "incompatible",
            }[vector_scenario]
            expected_identity_status = "compatible" if vector_scenario == "disabled" else expected_status
            expected_reuse_roles = set(ROLE_TARGETS) if vector_scenario in {"compatible", "partial"} else set()
            rebuild_roles = {"chunk.heading"} if partial else set(ROLE_TARGETS) - expected_reuse_roles
            total = 8 if partial else 6
            reused = 7 if partial else len(expected_reuse_roles)
            vector_counts = {"total": total, "reused": reused, "rebuilt": total - reused}
            assert bundle_source["vector_status"] == expected_status
            assert bundle_source["vector_identity_status"] == expected_identity_status
            assert set(bundle_source["vector_reuse_roles"]) == expected_reuse_roles
            assert set(bundle_source["vector_rebuild_roles"]) == rebuild_roles
            serialized_source = KnowledgeBundleTransferOut.from_transfer(transfer).sources[0]
            assert serialized_source["vector_status"] == expected_status
            assert serialized_source["vector_identity_status"] == expected_identity_status
            assert set(serialized_source["vector_reuse_roles"]) == expected_reuse_roles
            assert set(serialized_source["vector_rebuild_roles"]) == rebuild_roles
            assert serialized_source["vector_counts"] == vector_counts
            if vector_scenario == "missing_identity":
                outer_profile = transfer.checkpoint["model_profiles"]["sources"][0]
                assert outer_profile["embedding_model"] == configured_embedding_identity(custom_settings)
            if vector_scenario == "compatible":
                transfer = await _retry_bundle_after_expired_staging(
                    session, transfer, storage, runner, RealEngine(), artifact, monkeypatch,
                )
                # One collection was lost while offline. Only this collection needs to be written again.
                del restored_vectors.records["entity_vectors"]
                await session.refresh(source)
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
                    expected_rows = 2 if partial and model in (ArticleSection, SourceChunk) else 1
                    restored_rows = list((await engine_session.scalars(query)).all())
                    assert len(restored_rows) == expected_rows
                    if model is SourceEvent:
                        assert restored_rows[0].keywords == ["report", "cloud"]
            assert set(restored_vectors.records) == {
                "source_chunks",
                "event_vectors_wide",
                "entity_vectors",
                "event_entity_vectors",
            }
            if vector_scenario == "compatible":
                assert embedding.calls == []
                assert all(len(records) == 1 for records in restored_vectors.records.values())
                await _check_restored_image(
                    session, restored_source, storage, RealEngine(), custom_settings.upload_dir, monkeypatch,
                )
                expected_vector_mode = "reused"
            elif partial:
                assert embedding.calls == [["Untitled"]]
                expected_vector_mode = "mixed"
            else:
                assert len(embedding.calls) == len(ROLE_TARGETS)
                expected_vector_mode = "rebuilt"
            assert transfer.checkpoint["imported_sources"][0]["vector_mode"] == expected_vector_mode
            assert transfer.checkpoint["imported_sources"][0]["vector_counts"] == vector_counts
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("expired_by_gc", [False, True])
async def test_update_import_binds_existing_source_to_job(bundle_sessions, monkeypatch, expired_by_gc):
    from datetime import UTC, datetime, timedelta

    from sag_api.core.errors import ConflictError
    from sag_api.db.base import new_id
    from sag_api.db.models import Job, OctxTransfer, Source
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.octx.decision_token import DecisionTokenClaims, issue_decision_token
    from sag_api.services import knowledge_bundle_import as import_service
    from sag_api.services.octx_gc_service import schedule_transfer_gc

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
                "requested_by_user_id": "owner",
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
        if expired_by_gc:
            # This client still has DECISION_REQUIRED cached when another writer expires the upload.
            async with bundle_sessions() as sweeper:
                current = await sweeper.get(OctxTransfer, transfer.id)
                current.decision_expires_at = datetime.now(UTC) - timedelta(seconds=1)
                await schedule_transfer_gc(sweeper)
                await sweeper.commit()
            with pytest.raises(ConflictError):
                await import_service.submit_import_decision(
                    session, transfer.id, action="update", decision_token=token, job_queue=queue,
                    requested_by_user_id="owner",
                )
            assert queue.ids == []
            await session.refresh(transfer)
            assert transfer.status is OctxTransferStatus.EXPIRED
            return

        await import_service.submit_import_decision(
            session,
            transfer.id,
            action="update",
            decision_token=token,
            job_queue=queue,
            requested_by_user_id="owner",
        )

        assert transfer.target_source_id == source.id
        assert transfer.checkpoint["restore_targets"][0]["target_source_id"] == source.id
        import_job = await session.get(Job, queue.ids[-1])
        assert import_job is not None
        assert import_job.source_id == source.id


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_store", [False, True])
async def test_update_import_rejects_target_changed_after_decision(bundle_sessions, tmp_path, separate_store):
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
        if separate_store:
            source.config["engine"] = {"data_dir": str(tmp_path / "another-store")}
        await session.commit()
        await session.refresh(source)
        old_revision = import_service._source_revision(source)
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
        if not separate_store:
            source.name = "Changed locally after confirmation"
        await session.commit()
        await session.refresh(source)

        with pytest.raises(ConflictError, match="独立存储" if separate_store else "changed after"):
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

                for _ in range(2):
                    cancelled = await client.delete(f"/api/v1/knowledge-bundle/exports/{export_id}")
                    assert cancelled.status_code == 200
                    assert cancelled.json()["status"] == "cancelled"
                assert (await session.get(OctxTransfer, export_id)).cancellation_requested

                imported = await client.post(
                    "/api/v1/knowledge-bundle/imports",
                    files={"file": ("knowledge-bundle-api.zip", b"staged-zip", "application/zip")},
                )
                assert imported.status_code == 202
                assert imported.json()["status"] == "validating"
                assert imported.json()["direction"] == "import"
                wrong_direction = await client.delete(
                    f"/api/v1/knowledge-bundle/exports/{imported.json()['transfer_id']}"
                )
                assert wrong_direction.status_code == 404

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

                finished = await client.delete(f"/api/v1/knowledge-bundle/exports/{artifact_transfer.id}")
                assert finished.status_code == 409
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
async def test_bundle_update_compares_resolved_local_directories(bundle_sessions, tmp_path, monkeypatch):
    from sag_api.core.errors import ConflictError
    from sag_api.db.models import Source
    from sag_api.services.knowledge_bundle_import import _analyze_conflicts

    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "engine"
    directory.mkdir()
    async with bundle_sessions() as session:
        existing = Source(name="Local", sag_source_config_id="src")
        session.add(existing)
        await session.commit()
        metadata = {"sources": [{"id": existing.id, "name": existing.name}]}
        for local in (str(directory), f"{directory}/", "engine", "./engine/"):
            existing.config = {"engine": {"data_dir": local}}
            await session.commit()
            _, targets, _ = await _analyze_conflicts(session, metadata, update_data_dir=str(directory))
            assert targets == {existing.id: existing.id}
        existing.config = {"engine": {"data_dir": "another-engine"}}
        await session.commit()
        with pytest.raises(ConflictError, match="独立存储"):
            await _analyze_conflicts(session, metadata, update_data_dir=str(directory))


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [False, True])
async def test_bundle_reserves_stable_matches_in_either_order(bundle_sessions, direct):
    from sag_api.db.models import Source
    from sag_api.services.knowledge_bundle_import import _analyze_conflicts

    async with bundle_sessions() as session:
        source = Source(
            id="B" if direct else "local", name="Guide", sag_source_config_id="guide",
            config={"knowledge_bundle": {"origin_source_id": "A" if direct else "B"}},
        )
        session.add(source)
        await session.commit()
        for order in ("AB", "BA"):
            metadata = {"sources": [{"id": key, "name": "Guide"} for key in order]}
            _, targets, _ = await _analyze_conflicts(session, metadata)
            assert targets == {"B": source.id}


@pytest.mark.asyncio
async def test_retiring_bundle_source_cannot_redirect_an_update_to_a_namesake(bundle_sessions):
    from sag_api.db.models import Source
    from sag_api.enums import SourceStatus
    from sag_api.services.knowledge_bundle_import import _analyze_conflicts

    async with bundle_sessions() as session:
        session.add_all([
            Source(id="A", name="Guide", sag_source_config_id="a", status=SourceStatus.DELETING),
            Source(
                id="local", name="Guide", sag_source_config_id="b", status=SourceStatus.DELETE_FAILED,
                config={"knowledge_bundle": {"origin_source_id": "B"}},
            ),
            Source(id="other", name="Guide", sag_source_config_id="other"),
        ])
        await session.commit()
        for origin in "AB":
            metadata = {"sources": [{"id": origin, "name": "Guide"}]}
            assert await _analyze_conflicts(session, metadata) == ([], {}, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("by_origin", [False, True])
async def test_bundle_ambiguous_updates_require_unique_explicit_targets(bundle_sessions, by_origin):
    from datetime import UTC, datetime, timedelta

    from sag_api.core.errors import ConflictError, ValidationError
    from sag_api.db.models import OctxTransfer, Source
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.octx.decision_token import DecisionTokenClaims, issue_decision_token
    from sag_api.services import knowledge_bundle_import as service

    async with bundle_sessions() as session:
        sources = [
            Source(
                name="Guide", sag_source_config_id=f"local{i}",
                config={"knowledge_bundle": {"origin_source_id": "A"}} if by_origin else {},
            ) for i in range(2 if by_origin else 1)
        ]
        session.add_all(sources)
        await session.commit()
        local_id = sources[-1].id
        metadata = {"sources": [{"id": key, "name": "guide", "documents": []} for key in "AB"]}
        conflicts, targets, revisions = await service._analyze_conflicts(session, metadata)
        assert not targets
        assert len(conflicts) == (1 if by_origin else 2)
        assert {entry["id"] for entry in conflicts[0]["target_candidates"]} == {source.id for source in sources}
        assert not any(conflict.get("target_source_id") for conflict in conflicts)
        transfer = OctxTransfer(
            direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.DECISION_REQUIRED,
            upload_sha256="a" * 64, checkpoint={
                "transfer_kind": "knowledge_bundle", "requested_by_user_id": "owner",
                "bundle_metadata": metadata, "conflicts": conflicts, "conflict_targets": targets,
            },
        )
        session.add(transfer)
        await session.commit()
        token = issue_decision_token(
            DecisionTokenClaims(
                transfer_id=transfer.id, asset_id=transfer.upload_sha256, source_revisions=revisions,
                highest_version=service.BUNDLE_VERSION, expires_at=datetime.now(UTC) + timedelta(minutes=15),
            ), secret=service.settings.secret_key,
        )
        queue = Queue()

        async def decide(mapping):
            return await service.submit_import_decision(
                session, transfer.id, action="update", decision_token=token, job_queue=queue,
                requested_by_user_id="owner", target_source_ids=mapping,
            )

        with pytest.raises(ConflictError):
            await decide(None)
        with pytest.raises(ConflictError):
            await decide({"A": "unlisted"})
        if not by_origin:
            with pytest.raises(ValidationError, match="只能被覆盖一次"):
                await decide({"A": local_id, "B": local_id})
        assert queue.ids == []
        confirmed = await decide({"A": local_id} if by_origin else {"A": local_id, "B": None})
        assert confirmed.checkpoint["conflict_targets"] == {"A": local_id}
        assert confirmed.checkpoint["restore_targets"][0]["target_source_id"] == local_id
        assert confirmed.checkpoint["restore_targets"][1]["target_source_id"] not in revisions
        # A failed update can be resumed only after an explicit, identical decision.
        confirmed.status = OctxTransferStatus.FAILED
        confirmed.checkpoint = {
            **confirmed.checkpoint, "restore_state": {"0": {"restoring_structure": {"completed": 1}}},
        }
        await session.commit()
        retry = OctxTransfer(
            upload_sha256=confirmed.upload_sha256, checkpoint={"requested_by_user_id": "owner"},
        )
        profile = confirmed.checkpoint["restore_profile"]
        assert await service.resume_candidate(session, retry, {}, revisions, profile, preview=True) is confirmed
        assert service.resume_offer(confirmed)["target_source_ids"] == confirmed.checkpoint["target_source_ids"]
        assert await service.resume_candidate(session, retry, {}, revisions, profile) is None
        assert await service.resume_candidate(session, retry, {"A": local_id}, revisions, profile) is confirmed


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
    mismatched = OctxTransfer(
        id=new_id(),
        direction=OctxTransferDirection.EXPORT,
        status=OctxTransferStatus.FAILED,
        expires_at=expired.expires_at,
        artifact_key=active.artifact_key,
    )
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
        session.add_all([expired, active, release, mismatched])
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
async def test_universe_rechecks_both_name_and_binding_when_a_refresh_marker_is_absent(
    bundle_sessions, monkeypatch,
):
    from sag_api.db.models import Source, User
    from sag_api.services import universe_service as universe

    class Overview:
        async def universe_overview_stats(self, *_args, **_kwargs):
            return {"event_count": 2}

    monkeypatch.setattr("sag_api.core.db.SessionLocal", bundle_sessions)
    async with bundle_sessions() as session:
        source = Source(name="Guide", sag_source_config_id="before", event_count=2)
        user = User(email="reader@test.local", password_hash="test-only")
        session.add_all([source, user])
        await session.commit()
        await universe.rebuild_universe_overview(session, engine_manager=Overview(), user_id=user.id)
        assert not (await universe.universe_manifest(session, user_id=user.id))["stale"]
        for name, version in (("Guide v2", "before"), ("Guide", "after")):
            source.name = name
            source.sag_source_config_id = version
            await session.commit()
            pending = await universe.universe_manifest(session, user_id=user.id)
            assert pending["stale"] and pending["version"] is None
            assert pending["partitions"][0]["label"] == name


@pytest.mark.asyncio
async def test_bundle_rolls_back_all_universe_changes_on_publication_failure(bundle_sessions, monkeypatch):
    from sag_api.db.models import Job, Source, UniverseDirtySource, User
    from sag_api.services import universe_service as universe

    async with bundle_sessions() as session:
        source = Source(name="Guide", sag_source_config_id="before")
        user = User(email="reader@test.local", password_hash="test-only")
        session.add_all([source, user])
        await session.commit()
        source_id = source.id
        new_id = "second"
        mark = universe._mark_universe_dirty

        async def fail_last_marker(session, user_id, target, reason):
            await mark(session, user_id, target, reason)
            if target == new_id:
                raise RuntimeError("abort publication")

        monkeypatch.setattr(universe, "_mark_universe_dirty", fail_last_marker)
        with pytest.raises(RuntimeError, match="abort publication"):
            async with universe.universe_refresh_transaction(
                session, published_source_ids=(source_id, new_id), reason="knowledge_bundle_imported",
            ):
                source.name = "Guide v2"
                source.sag_source_config_id = "after"
                session.add(Source(id=new_id, name="Guide 2", sag_source_config_id="new"))
        unchanged = await session.get(Source, source_id)
        assert (unchanged.name, unchanged.sag_source_config_id) == ("Guide", "before")
        assert await session.get(Source, new_id) is None
        assert await session.scalar(select(UniverseDirtySource)) is None
        assert await session.scalar(select(Job)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["immediate", "restart", "delete-source"])
async def test_update_import_collects_replaced_partition_documents_and_files(
    bundle_sessions, tmp_path, monkeypatch, document_engine_manager, recovery,
):
    from dataclasses import dataclass

    from aimlab.sag.storage import VectorRecord, partition_exists
    from lancedb.table import AsyncTable

    from sag_api.db.models import Document, Job, SnapshotResource, UniverseDirtySource, User
    from sag_api.enums import DocumentStatus, JobType, OctxTransferStatus
    from sag_api.sag.octx_snapshot import SnapshotStats as SnapshotStatsForImport
    from sag_api.services import knowledge_bundle_export as export_service
    from sag_api.services import knowledge_bundle_import as import_service
    from sag_api.services import source_version_cleanup as cleanup
    from sag_api.services import universe_service as universe

    manager = document_engine_manager
    # A prior app lifespan may have activated a different directory on the
    # process-wide settings. Bind both services to this test's isolated runtime.
    monkeypatch.setattr(import_service, "settings", manager.settings)
    monkeypatch.setattr(export_service, "settings", manager.settings)
    monkeypatch.setattr(manager.settings, "sag_language", "en")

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
        local_dir = import_service.settings.effective_data_dir
        source.config = {**source.config, "engine": {"data_dir": local_dir}}
        await session.commit()
        # Old ZIPs included the exporting machine's storage root.
        monkeypatch.setattr(export_service, "portable_source_config", lambda _: {
            "engine": {"language": "zh", "data_dir": str(tmp_path / "producer")},
        })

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

        class Overview:
            async def universe_overview_stats(self, *_args, **_kwargs):
                return {"event_count": 1}

        if recovery == "immediate":
            monkeypatch.setattr("sag_api.core.db.SessionLocal", bundle_sessions)
            source.name = "Previous Manual"
            user = User(email="reader@test.local", password_hash="test-only")
            session.add(user)
            await session.commit()
            await universe.rebuild_universe_overview(session, engine_manager=Overview(), user_id=user.id)
            before = await universe.universe_manifest(session, user_id=user.id)
            assert before["partitions"][0].label == "Previous Manual"
            assert not before["stale"]

        queue = Queue()
        upload = UploadFile(filename="knowledge-bundle-test.zip", file=BytesIO(artifact_bytes))
        transfer = await import_service.create_import_transfer(
            session,
            upload,
            storage=storage,
            job_queue=queue,
            requested_by_user_id="owner",
        )
        await import_service.preflight_import(
            session,
            transfer,
            storage=storage,
            runner=runner,
        )
        assert "update" in transfer.checkpoint["allowed_actions"]
        assert transfer.checkpoint["bundle_metadata"]["sources"][0]["config"]["engine"] == {"language": "zh"}
        await import_service.submit_import_decision(
            session,
            transfer.id,
            action="update",
            decision_token=transfer.checkpoint["decision_token"],
            job_queue=queue,
            requested_by_user_id="owner",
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

        new_partition = transfer.checkpoint["restore_targets"][0]["source_config_id"]
        sessions = await manager.get_sag_session_factory(old_source_config_id, source)
        vector = await manager.get_vector_store(old_source_config_id, source)
        inserted = await vector.upsert("source_chunks", [
            VectorRecord(key, {"data_source_id": owner}, {"content_vector": [0.25, 0.75]})
            for key, owner in (("old", old_source_config_id), ("current", new_partition), ("other", "other"))
        ])
        assert inserted.success_count == 3

        async def interrupt(*_args):
            raise OSError("temporary vector outage")

        monkeypatch.setattr(import_service, "build_structured_plan", fake_plan)
        monkeypatch.setattr(import_service, "import_structured_plan", fake_structured)
        monkeypatch.setattr(import_service, "rebuild_vectors", fake_vectors)
        monkeypatch.setattr(import_service, "smoke_test_installation", fake_smoke)
        monkeypatch.setattr(import_service, "OctxPlanStore", Plan)
        monkeypatch.setattr(import_service.settings, "upload_dir", str(tmp_path / "restored-uploads"))
        monkeypatch.setattr(import_service.settings, "secret_key", "test-secret")

        with monkeypatch.context() as patch:
            if recovery != "immediate":
                patch.setattr(AsyncTable, "delete", interrupt)
            await import_service.execute_import(
                session, transfer, storage=storage, engine_manager=manager, job_queue=queue,
            )

        assert transfer.status is OctxTransferStatus.READY
        await session.refresh(source)
        assert source.sag_source_config_id != old_source_config_id
        assert source.config["engine"] == {"language": "zh", "data_dir": local_dir}
        if recovery == "immediate":
            refresh = await session.get(Job, queue.ids[-1])
            assert refresh.type == JobType.INDEX_UNIVERSE
            assert await session.scalar(select(UniverseDirtySource.source_id)) == source.id
            pending_manifest = await universe.universe_manifest(session, user_id=user.id)
            assert pending_manifest["status"] == "building"
            assert pending_manifest["partitions"][0]["label"] == "Flight Manual"
            await universe.rebuild_universe_overview(session, engine_manager=Overview(), user_id=user.id)
            current = await universe.universe_manifest(session, user_id=user.id)
            assert not current["stale"]
            assert current["partitions"][0].label == "Flight Manual"
            assert current["partitions"][0].sag_source_config_id == new_partition
            assert await session.scalar(select(UniverseDirtySource)) is None
            # A newly uploaded document must use the same language before and after eviction.
            async with manager.use_concurrently(new_partition, source) as live:
                assert live.resources.prompts.language == "zh"
            await manager.release(new_partition)
            async with manager.use_concurrently(new_partition, source) as reopened:
                assert reopened.resources.prompts.language == "zh"
        documents = list((await session.scalars(select(Document).where(Document.source_id == source.id))).all())
        assert {document.id for document in documents}.isdisjoint({ready.id, pending.id})
        assert [document.status for document in documents] == [DocumentStatus.READY]
        old_jobs = await session.scalar(select(Job).where(Job.document_id == ready.id))
        assert old_jobs is None
        assert not old_storage_path.exists()
        assert not old_parsed_path.exists()
        assert not old_assets_dir.exists()
        source_id = source.id

    if recovery != "immediate":
        assert await partition_exists(sessions, old_source_config_id)
        assert await vector.get_many("source_chunks", ["old"])
        await manager.release(old_source_config_id)
    async with bundle_sessions() as session:
        if recovery == "restart":
            scheduled = await cleanup.schedule_snapshot_cleanup(session)
            await session.commit()
            assert len(scheduled) == 1
            await cleanup.run_snapshot_cleanup(session, await session.get(Job, scheduled[0]), engine_manager=manager)
        elif recovery == "delete-source":
            from sag_api.jobs.tasks import _delete_source_task_unlocked
            from sag_api.services.source_service import delete_source

            job = await delete_source(
                session, source_id, upload_dir=import_service.settings.upload_dir, job_queue=Queue(),
            )
            assert set(job.payload["delete_requests"]) == {old_source_config_id, new_partition}
            await _delete_source_task_unlocked(session, job, engine_manager=manager)
        assert not await session.scalar(select(SnapshotResource))
        assert not await partition_exists(sessions, old_source_config_id)
        remaining = await vector.get_many("source_chunks", ["old", "current", "other"])
        assert {row.id for row in remaining} == ({"other"} if recovery == "delete-source" else {"current", "other"})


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


async def test_import_preflight_retries_then_fails_without_persisting_private_errors(
    bundle_sessions, monkeypatch, caplog,
):
    from sag_api.core.config import settings
    from sag_api.core.error_log import ErrorLog
    from sag_api.core.errors import ServiceUnavailableError
    from sag_api.db.models import Job, OctxTransfer
    from sag_api.enums import JobStatus, JobType, OctxTransferDirection, OctxTransferStatus
    from sag_api.jobs.inproc import InProcessAsyncQueue
    from sag_api.schemas.knowledge_bundle import KnowledgeBundleTransferOut
    from sag_api.services import knowledge_bundle_import

    private = "SELECT private_key FROM local_secrets"

    async def unavailable(*args, **kwargs):
        wrapped = ServiceUnavailableError(private)
        wrapped.details = {"sql": private, "path": "C:/private"}
        raise wrapped

    monkeypatch.setattr(knowledge_bundle_import, "preflight_import", unavailable)
    monkeypatch.setattr(settings, "job_max_attempts", 2)
    async with bundle_sessions.begin() as session:
        transfer = OctxTransfer(
            direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.VALIDATING,
            progress=0.02, checkpoint={"transfer_kind": "knowledge_bundle"},
        )
        session.add(transfer)
        await session.flush()
        job = Job(type=JobType.OCTX_PREFLIGHT, status=JobStatus.QUEUED, payload={"transfer_id": transfer.id})
        session.add(job)
    scheduled = []
    queue = InProcessAsyncQueue(bundle_sessions, engine_manager=None, concurrency=1)
    monkeypatch.setattr(queue, "_schedule_retry", lambda job_id, delay: scheduled.append(job_id))
    try:
        for retrying in (True, False):
            await queue._run_job(job.id)
            async with bundle_sessions() as session:
                current = await session.get(OctxTransfer, transfer.id)
                worker = await session.get(Job, job.id)
                assert worker.status == (JobStatus.QUEUED if retrying else JobStatus.FAILED)
                assert current.status == (OctxTransferStatus.VALIDATING if retrying else OctxTransferStatus.FAILED)
                assert current.error["retryable"] is retrying and current.progress == 0.02
                assert current.error["code"] == "service_unavailable" and current.error["stage"] == "octx_validate"
                assert current.error["job_id"] == job.id != transfer.id
                assert "details" not in current.error and current.error["message"] in worker.error
                assert private not in str((worker.error, current.error, current.checkpoint))
                assert KnowledgeBundleTransferOut.from_transfer(current).error == current.error
        assert scheduled == [job.id] and private not in caplog.text
        events = [
            json.loads(ErrorLog.format(None, record))
            for record in caplog.records if getattr(record, "job_id", None) == job.id
            and getattr(record, "error_code", None) in {"job_retry", "job_failed"}
        ]
        assert [event["code"] for event in events] == ["job_retry", "job_failed"]
        assert all(e["cause"] == "service_unavailable" and e["stage"] == "octx_validate" for e in events)
        assert private not in str(events)
    finally:
        await queue.stop()


def test_public_import_error_filters_history_and_requires_system_evidence_for_path_length():
    from datetime import UTC, datetime

    from sag_api.core.errors import BundleImagesIncomplete
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.schemas.knowledge_bundle import KnowledgeBundleTransferOut
    from sag_api.services.knowledge_bundle_errors import import_failure, public_import_error

    private = "C:/private/secret-token"
    raw = {
        "code": "vector_schema_dimension_mismatch", "message": private, "stage": private,
        "layer": private, "job_id": private,
        "details": {"index_dimensions": "1024", "expected_dimensions": 2560, "path": private},
    }
    row = OctxTransfer(
        id="legacy", direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.FAILED,
        error=raw, progress=0.1, checkpoint={"progress_detail": {"can_resume": True}},
    )
    row.created_at = row.updated_at = datetime.now(UTC)
    output = KnowledgeBundleTransferOut.from_transfer(row)
    assert private not in output.model_dump_json() and "details" not in output.error
    assert not output.progress_detail.get("can_resume")
    for code in (
        "octx_invalid_package", "octx_resource_limit", "octx_recovery_attempts_exhausted", "octx_recovery_job_missing",
    ):
        safe = public_import_error({"code": code, "message": private})
        assert safe["code"] == code and private not in str(safe)
    row.direction = OctxTransferDirection.EXPORT
    assert KnowledgeBundleTransferOut.from_transfer(row).error == raw
    for value in ({"code": private, "message": private}, {"code": [private]}, private):
        cleaned = public_import_error(value)
        assert cleaned["code"] == "internal_error" and private not in str(cleaned)

    def classify(exc):
        return import_failure(exc, validating=False, retryable=False)["code"]

    assert classify(BundleImagesIncomplete(2, 0)) == "knowledge_bundle_images_incomplete"
    assert classify(OSError(errno.ENAMETOOLONG, private)) == "knowledge_bundle_path_too_long"
    assert classify(ValueError("WinError 206 " + private)) == "internal_error"
