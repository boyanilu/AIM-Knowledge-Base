"""Exercise image migration through actual ZIP/OCTX, SQLite and LanceDB, offline."""

from __future__ import annotations

import hashlib
import json
import zipfile
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pyarrow as pa
import pytest
from aimlab.sag.db.models import Article, ArticleParseStatus, SourceChunk
from sqlalchemy import select

from sag_api.core.config import Settings
from sag_api.core.errors import ValidationError
from sag_api.core.paths import storage_id
from sag_api.db.models import Document, Job, OctxTransfer
from sag_api.enums import JobType, OctxTransferStatus
from sag_api.jobs import octx_tasks
from sag_api.octx.runner import OctxRunner
from sag_api.parsing.document_paths import parser_cache_path
from sag_api.sag import EngineManager, bundle_image_vectors, image_vectors
from sag_api.sag.embedding_adapters import DashScopeEmbeddingAdapter
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.sag.octx_vector_rebuilder import rebuild_vectors
from sag_api.services import knowledge_bundle_export as exporter
from sag_api.services import knowledge_bundle_import as importer
from sag_api.services import octx_gc_service
from tests.test_image_vectors import _make_png
from tests.test_knowledge_bundle import _bundle_client, _source_with_documents
from tests.test_knowledge_bundle import bundle_sessions as bundle_sessions

_FIRST = [1.0, 0.0] * 8
_SECOND = [0.0, 1.0] * 8


@pytest.fixture
async def library(bundle_sessions, tmp_path, monkeypatch, request):
    from sag_api.core.config import settings

    config = Settings(
        _env_file=None, data_dir=str(tmp_path / "engine"), upload_dir=str(tmp_path / "uploads"),
        secret_key="test-only-offline-bundle-image-secret",
        llm_model="offline", llm_api_key="offline", llm_base_url="https://example.invalid/v1",
        embedding_model="qwen3-vl-embedding", embedding_schema_dimensions=len(_FIRST),
        embedding_base_url="https://example.invalid/compatible-mode/v1", embedding_api_key="offline",
        active_vector_generation=uuid4().hex, octx_worker_timeout_seconds=120,
    )
    storage = exporter.KnowledgeBundleStorage(tmp_path / "transfers", max_upload_bytes=50 * 1024 * 1024)
    monkeypatch.setattr(exporter, "settings", config)
    monkeypatch.setattr(importer, "settings", config)
    monkeypatch.setattr(octx_gc_service, "settings", config)
    monkeypatch.setattr(settings, "upload_dir", config.upload_dir)
    monkeypatch.setattr(octx_tasks, "SessionLocal", bundle_sessions)
    monkeypatch.setattr(exporter, "default_knowledge_bundle_storage", lambda: storage)
    calls = []

    async def encode(self, items):
        calls.extend(item["text"] for item in items if "image" in item)
        return [_SECOND if "Figure 2" in item.get("text", "") else _FIRST for item in items]

    monkeypatch.setattr(DashScopeEmbeddingAdapter, "batch_generate_multimodal", encode)
    engine = EngineManager(config)
    try:
        async with bundle_sessions() as session:
            # Preserve the original long-sidecar case and cover compact names
            # even when the display name alone would exceed a path component.
            layout = getattr(request, "param", "managed")
            native = layout in {"markdown", "legacy-markdown"}
            managed = layout != "long-sidecars"
            filename = "中文图册" * 75 + ".PDF" if managed else "a" * 144 + ".pdf"
            if native:
                filename = "guide.md"
            source, doc, _ = await _source_with_documents(session, tmp_path, filename=filename, managed=managed)
            source.config = {"octx_vector_identity": configured_embedding_identity(config)}
            doc.vector_identity = source.config["octx_vector_identity"]
            doc.event_count = 0
            await session.commit()
            parsed = Path(doc.storage_path) if native else Path(parser_cache_path(doc.storage_path, "test"))
            if layout == "legacy-markdown":
                restored = parsed.parent / "version" / f"{doc.id}_guide.md"
                restored.parent.mkdir()
                parsed.with_suffix(".assets").rename(restored.with_suffix(".assets"))
                doc.storage_path = str(restored)
                doc.snapshot_origin_id = doc.id
                job = await session.scalar(select(Job).where(Job.document_id == doc.id))
                job.payload = {**job.payload, "parsed_artifact": {"path": str(restored)}}
                parsed = restored
            assets = parsed.with_suffix(".assets")
            markdown = (
                f"# Manual\n![section]({assets.name}/images/page.png)\nFigure 1. Section\n\n"
                f"![detail]({assets.name}/images/detail.png)\nFigure 2. Detail\n"
            )
            if native:
                markdown += "\n![private](images/local.png)\n"
                (parsed.parent / "images").mkdir()
                (parsed.parent / "images/local.png").write_bytes(_make_png(212, 120))
                (parsed.parent / "images/unrelated.png").write_bytes(b"private")
                doc.parser_provider = "original"
                doc.content_type = "text/markdown"
            parsed.write_bytes(markdown.encode())
            if native:
                doc.size_bytes = parsed.stat().st_size
                await session.commit()
            (assets / "images/page.png").write_bytes(_make_png(180, 120))
            (assets / "images/detail.png").write_bytes(_make_png(200, 130))
            partition = source.sag_source_config_id
            sessions = await engine.get_sag_session_factory(partition, source)
            async with sessions.begin() as db:
                db.add(Article(
                    id=doc.sag_source_id, data_source_id=partition, title="Manual", content=markdown,
                    status="COMPLETED", parse_status=ArticleParseStatus.COMPLETED,
                ))
                await db.flush()
                db.add(SourceChunk(
                    id=str(uuid4()), data_source_id=partition, source_type="ARTICLE",
                    source_id=doc.sag_source_id, article_id=doc.sag_source_id,
                    heading="Manual", content=markdown, raw_content=markdown, rank=0, chunk_length=len(markdown),
                ))
            await rebuild_vectors(
                partition, {}, session_factory=sessions, vector_store=await engine.get_vector_store(partition, source),
                embedding_client=await engine.get_sag_embedding(partition, source),
            )
            adapter = image_vectors.build_multimodal_embedding_adapter(config)
            try:
                inputs = image_vectors.restored_image_inputs(
                    config, source.id, doc.id, doc.sag_source_id, parsed, adapter, original_path=doc.storage_path,
                )
                assert await image_vectors.index_document_images(**inputs) == 2
            finally:
                await adapter.close()
            assert len(calls) == 2
            calls.clear()
            async with _bundle_client(monkeypatch, session, storage, engine=engine) as client:
                yield session, engine, storage, client, doc, calls
    finally:
        await engine.aclose_all()


async def _export(library, source_id, *, originals=True, vectors=True):
    session, engine, storage, client, _, calls = library
    response = await client.post("/api/v1/knowledge-bundle/exports", json={
        "source_ids": [source_id], "include_originals": originals, "include_vectors": vectors,
    })
    assert response.status_code == 202, response.text
    transfer = await session.get(OctxTransfer, response.json()["transfer_id"])
    await exporter.execute_export(
        session, transfer, storage=storage, runner=OctxRunner(engine.settings), engine_manager=engine,
    )
    download = await client.get(f"/api/v1/knowledge-bundle/exports/{transfer.id}/artifact")
    assert download.status_code == 200 and not calls
    return download.content


async def _preflight(library, artifact):
    session, engine, storage, client, _, _ = library
    response = await client.post(
        "/api/v1/knowledge-bundle/imports", files={"file": ("library.zip", artifact, "application/zip")},
    )
    assert response.status_code == 202
    transfer = await session.get(OctxTransfer, response.json()["transfer_id"])
    await importer.preflight_import(session, transfer, storage=storage, runner=OctxRunner(engine.settings))
    preview = (await client.get(f"/api/v1/knowledge-bundle/transfers/{transfer.id}")).json()
    return transfer, preview


async def _confirm(library, artifact, *, action="new", reset=False, resume=True):
    session, _, _, client, _, calls = library
    transfer, preview = await _preflight(library, artifact)
    decision = await client.post(f"/api/v1/knowledge-bundle/imports/{transfer.id}/decision", json={
        "action": action, "decision_token": preview["decision_token"], "reset_vectors": reset, "resume": resume,
    })
    assert decision.status_code == 200 and not calls, decision.text
    await session.refresh(transfer)
    return transfer, preview["sources"][0]["image_index"]


async def _run(library, transfer):
    session, engine, _, _, _, _ = library
    job = await session.scalar(select(Job).where(
        Job.type == JobType.OCTX_IMPORT, Job.payload["transfer_id"].as_string() == transfer.id,
    ))
    await octx_tasks.import_octx(session, job, engine_manager=engine)
    await session.refresh(transfer)
    assert transfer.status is OctxTransferStatus.READY
    return (await session.scalars(select(Document).where(
        Document.source_id == transfer.target_source_id, Document.is_active.is_(True),
    ))).one()


async def _hits(engine, doc, query=_FIRST):
    return await image_vectors.search_images(
        engine.settings.effective_data_dir, query,
        publications_by_source={doc.source_id: (doc.sag_source_id,)},
        generation=engine.settings.active_vector_generation,
    )


async def test_rebuild_reacquires_resources_after_the_staged_partition_is_evicted(library, tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    session, manager, storage, _, doc, _ = library
    transfer, _ = await _confirm(library, await _export(library, doc.source_id))
    partition = transfer.checkpoint["restore_targets"][0]["source_config_id"]
    monkeypatch.setattr(manager, "_cache_size", 1)
    commit = session.commit
    evicted = False

    async def commit_and_evict():
        nonlocal evicted
        await commit()
        if transfer.status == OctxTransferStatus.INDEXING and not evicted:
            other = SimpleNamespace(config={"engine": {"data_dir": str(tmp_path / "other")}})
            await manager.provision("other", source=other)
            assert partition not in manager._slots
            evicted = True

    async def rebuild(partition_id, checkpoint, **kwargs):
        slot = manager._slots[partition_id]
        resources = slot.engine.resources
        assert evicted and kwargs["session_factory"] is resources.relational.session_factory()
        assert kwargs["embedding_client"] is resources.embedding and kwargs["vector_store"] is resources.vector
        assert slot.maintenance_requests
        return await rebuild_vectors(partition_id, checkpoint, **kwargs)

    monkeypatch.setattr(session, "commit", commit_and_evict)
    monkeypatch.setattr(importer, "rebuild_vectors", rebuild)
    async with asyncio.timeout(90):
        await importer.execute_import(session, transfer, storage=storage, engine_manager=manager)
    assert transfer.status == OctxTransferStatus.READY


@pytest.mark.parametrize("action", ["new", "update"])
async def test_worker_keeps_publication_after_transient_refresh_failure(
    library, bundle_sessions, monkeypatch, action,
):
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.ext.asyncio import AsyncSession

    from sag_api.enums import JobStatus
    from sag_api.jobs.inproc import InProcessAsyncQueue
    from sag_api.sag import image_index_store

    session, engine, _, _, original, _ = library
    transfer, _ = await _confirm(library, await _export(library, original.source_id), action=action)
    target = transfer.checkpoint["restore_targets"][0]
    partition = target["source_config_id"]
    job_id = await session.scalar(select(Job.id).where(
        Job.type == JobType.OCTX_IMPORT, Job.payload["transfer_id"].as_string() == transfer.id,
    ))
    await session.commit()
    refresh = AsyncSession.refresh
    injected = False

    async def fail_once(db, obj, *args, **kwargs):
        nonlocal injected
        if isinstance(obj, OctxTransfer) and obj.status == OctxTransferStatus.READY and not injected:
            injected = True
            raise OperationalError("SELECT", {}, Exception("temporarily busy"))
        return await refresh(db, obj, *args, **kwargs)

    worker = InProcessAsyncQueue(bundle_sessions, engine)
    monkeypatch.setattr(AsyncSession, "refresh", fail_once)
    monkeypatch.setattr(worker, "_schedule_retry", lambda *_: pytest.fail("retry after publication"))
    await worker._run_job(job_id)
    assert injected
    async with bundle_sessions() as fresh:
        saved = await fresh.get(OctxTransfer, transfer.id)
        assert saved.status == OctxTransferStatus.READY and saved.error is None
        assert (await fresh.get(Job, job_id)).status == JobStatus.SUCCEEDED
        doc = await fresh.get(Document, target["document_ids"][original.id])
        assert doc.is_active and Path(doc.storage_path).is_file() and len(await _hits(engine, doc)) == 2
        assert Path(original.storage_path).is_file() is (action == "new")
    factory = await engine.get_sag_session_factory(partition)
    async with factory() as graph:
        assert await graph.scalar(select(SourceChunk.id).where(SourceChunk.data_source_id == partition))
    db = image_index_store._open_lancedb(engine.settings.effective_data_dir, engine.settings.active_vector_generation)
    assert db.open_table("source_chunks").count_rows(f"data_source_id = '{partition}'") == 1


@pytest.mark.parametrize("partial", [False, True])
async def test_discard_failed_first_import_unlocks_empty_index(library, tmp_path, monkeypatch, partial):
    from unittest.mock import AsyncMock

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from sag_api.core.errors import ConfigurationError
    from sag_api.db.base import Base
    from sag_api.enums import JobStatus
    from sag_api.jobs.inproc import InProcessAsyncQueue
    from sag_api.services import vector_schema

    _, engine, storage, _, original, calls = library
    artifact = await _export(library, original.source_id)
    config = engine.settings.model_copy(update={
        "data_dir": str(tmp_path / "empty"), "upload_dir": str(tmp_path / "incoming"),
        "active_vector_generation": None,
    })
    manager = EngineManager(config)
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'empty.db'}")
    async with db.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db, expire_on_commit=False)
    monkeypatch.setattr(exporter, "settings", config)
    monkeypatch.setattr(importer, "settings", config)
    monkeypatch.setattr(octx_tasks, "SessionLocal", sessions)

    async def unavailable(self, items):
        raise ConfigurationError("offline")

    monkeypatch.setattr(DashScopeEmbeddingAdapter, "batch_generate_multimodal", unavailable)
    desired = config.model_copy(update={"embedding_schema_dimensions": 8})
    imports = "/api/v1/knowledge-bundle/imports"
    try:
        async with sessions() as session, _bundle_client(monkeypatch, session, storage, engine=manager) as client:
            target = session, manager, storage, client, None, calls
            transfer, _ = await _confirm(target, artifact, reset=True)
            job_id = await session.scalar(select(Job.id).where(Job.type == JobType.OCTX_IMPORT))
            await session.commit()
            await InProcessAsyncQueue(sessions, manager)._run_job(job_id)
            await session.refresh(transfer)
            assert (await session.get(Job, job_id)).status == JobStatus.FAILED
            assert transfer.error["code"] == "configuration_error" and not transfer.checkpoint["files_staged"]
            before, roots = await vector_schema.inspect(session, desired)
            assert before.status == "protected" and vector_schema.vector_schema.has_relational_content(roots)
            # Reload with a different model width. Discard must not try to
            # provision a new index before removing the old unpublished graph.
            await manager.apply_settings(desired, reset_engines=True)
            if partial:
                from sag_api.sag.image_index_store import _open_lancedb

                indexes = _open_lancedb(config.effective_data_dir, None)
                indexes.drop_table("source_chunks")
            path = f"{imports}/{transfer.id}"
            with monkeypatch.context() as other:
                async with _bundle_client(other, session, storage, user_id="other", engine=manager) as stranger:
                    assert (await stranger.get(f"{imports}/failed")).json() == []
                    assert (await stranger.delete(path)).status_code == 404
            assert (await client.get(f"{imports}/failed")).json()[0]["id"] == transfer.id
            assert storage.staging_dir(transfer.id).exists()
            with monkeypatch.context() as blocked:
                blocked.setattr(octx_gc_service, "remove_transfer_staging", AsyncMock(return_value=None))
                assert (await client.delete(path)).status_code == 503
            await session.refresh(transfer)
            assert transfer.cancellation_requested and transfer.staging_key and transfer.checkpoint["restore_targets"]
            assert not importer.has_saved_progress(transfer)
            response = await client.delete(path)
            assert response.status_code == 204, response.text
            assert not storage.staging_dir(transfer.id).exists()
            await session.refresh(transfer)
            assert transfer.staging_key is None and transfer.input_signature is None
            assert (await client.get(f"{imports}/failed")).json() == []
            assert not vector_schema.vector_schema.has_relational_content(roots)
            if partial:
                assert "source_chunks" not in indexes.list_tables().tables
            else:
                assert (await vector_schema.inspect(session, desired))[0].status == "repairable"
                await vector_schema.check_reset_scope(session, desired, "all")
    finally:
        await manager.aclose_all()
        await db.dispose()


async def test_discard_legacy_failed_files_without_staging_flag(library):
    from sag_api.enums import OctxImportAction, OctxTransferDirection

    session, engine, _, client, original, _ = library
    doc_id = uuid4().hex
    target = {
        "target_source_id": original.source_id, "source_config_id": "kb_" + uuid4().hex[:24],
        "document_ids": {uuid4().hex: doc_id},
    }
    legacy = Path(engine.settings.upload_dir) / original.source_id
    parsed = legacy / doc_id / "parsed.md"
    parsed.parent.mkdir(parents=True)
    parsed.write_bytes(b"content")
    raw = legacy / f"{doc_id}_manual.pdf"
    raw.write_bytes(b"original")
    transfer = OctxTransfer(
        direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.FAILED,
        selected_action=OctxImportAction.UPDATE,
        checkpoint={
            "transfer_kind": "knowledge_bundle", "requested_by_user_id": "owner", "restore_targets": [target],
            "bundle_metadata": {"sources": [{"name": 123}]},
        },
    )
    session.add(transfer)
    await session.commit()
    imports = "/api/v1/knowledge-bundle/imports"
    assert (await client.get(f"{imports}/failed")).json()[0]["source_name"] == "123"
    assert (await client.delete(f"{imports}/{transfer.id}")).status_code == 204
    assert not raw.exists() and not parsed.parent.exists() and Path(original.storage_path).is_file()


async def test_discard_checks_references_beyond_first_batch(bundle_sessions, tmp_path):
    from sqlalchemy import event

    async with bundle_sessions() as session:
        _, original, _ = await _source_with_documents(session, tmp_path)
        ids = [uuid4().hex for _ in range(1000)] + [original.id]

        @event.listens_for(session.bind.sync_engine, "before_cursor_execute")
        def check_bind_limit(_connection, _cursor, _statement, parameters, _context, _many):
            assert len(parameters) <= 999

        assert await octx_gc_service._referenced(session, Document.id, ids)


async def test_discard_refuses_live_or_claimed_data(bundle_sessions, monkeypatch):
    from sag_api.db.models import Source
    from sag_api.enums import JobStatus, OctxImportAction, OctxTransferDirection

    partition = "kb_" + uuid4().hex[:24]
    target = {"source_config_id": partition, "target_source_id": uuid4().hex, "document_ids": {}}
    transfer = OctxTransfer(
        direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.FAILED, selected_action=OctxImportAction.NEW,
        checkpoint={"transfer_kind": "knowledge_bundle", "requested_by_user_id": "owner", "restore_targets": [target]},
    )
    async with bundle_sessions() as session, _bundle_client(monkeypatch, session, None) as client:
        session.add(transfer)
        await session.flush()
        job = Job(type=JobType.OCTX_IMPORT, status=JobStatus.RUNNING, payload={"transfer_id": transfer.id})
        session.add(job)
        await session.commit()
        path = f"/api/v1/knowledge-bundle/imports/{transfer.id}"
        assert (await client.delete(path)).status_code == 409
        job.status = JobStatus.FAILED
        session.add(Source(name="Published", sag_source_config_id=partition))
        await session.commit()
        assert (await client.delete(path)).status_code == 409
        await session.refresh(transfer)
        assert not transfer.cancellation_requested
        transfer.checkpoint = {**transfer.checkpoint, "resumed_by": uuid4().hex}
        await session.commit()
        assert not (await client.get("/api/v1/knowledge-bundle/imports/failed")).json()
        assert (await client.delete(path)).status_code == 409


async def test_image_width_is_checked_at_preview_and_again_before_writes(library):
    from sag_api.core.errors import VectorSchemaConflict
    from sag_api.sag import image_index_store

    session, engine, _, _, original, _ = library
    artifact = await _export(library, original.source_id)
    engine.settings.active_vector_generation = uuid4().hex
    transfer, _ = await _confirm(library, artifact)
    db = image_index_store._open_lancedb(engine.settings.effective_data_dir, engine.settings.active_vector_generation)
    db.create_table("document_images", schema=image_index_store.image_table_schema(8))
    with pytest.raises(VectorSchemaConflict) as preview:
        await _preflight(library, artifact)
    assert preview.value.details == {"index_dimensions": 8, "expected_dimensions": len(_FIRST)}
    with pytest.raises(VectorSchemaConflict):
        await _run(library, transfer)
    await session.refresh(transfer)
    assert not transfer.checkpoint["restore_state"] and not transfer.checkpoint["files_staged"]


@pytest.mark.parametrize("library", ["managed", "long-sidecars"], indirect=True)
async def test_round_trip_reuses_image_vectors_on_new_publications_and_reexport(library):
    _, engine, _, client, original, calls = library
    current = original
    assert len(await _hits(engine, original)) == 2
    for url, limit in (
        ("https://dashscope.aliyuncs.com/compatible-mode/v1", 8192),
        ("http://private.invalid:8123/tenant/api/v1", 512),
    ):
        artifact = await _export(library, current.source_id)
        with zipfile.ZipFile(BytesIO(artifact)) as archive:
            manifest = json.loads(archive.read("bundle-manifest.json"))
            images = manifest["sources"][0]["image_vectors"]
            assert images["count"] == 2 and images["dimensions"] == len(_FIRST)
            assert images["path"] in {entry["path"] for entry in manifest["files"]}
            assert b"offline" not in archive.read(images["path"])
            assert images["portable"]["model"] == "qwen3-vl-embedding"
            assert engine.settings.embedding_base_url not in json.dumps(images)
            assert "max_tokens" not in images["portable"]
        engine.settings.embedding_base_url = url
        engine.settings.embedding_max_tokens = limit
        engine.settings.embedding_api_key = "another-test-key"
        transfer, preview = await _confirm(library, artifact)
        assert preview == {"status": "enabled", "total": 2, "reused": 2, "rebuilt": 0}
        restored = await _run(library, transfer)
        assert not calls
        assert restored.source_id != current.source_id and restored.id != current.id
        assert restored.filename == original.filename and Path(restored.storage_path).name == "original.pdf"
        assert restored.sag_source_id != current.sag_source_id
        assert restored.total_images == restored.reused_images == 2
        assert transfer.checkpoint["imported_sources"][0]["image_index"] == preview
        for query, name, size in ((_FIRST, "page.png", (180, 120)), (_SECOND, "detail.png", (200, 130))):
            best, other = await _hits(engine, restored, query)
            assert best.document_id == other.document_id == restored.id
            assert best.score == pytest.approx(1) and best.image_path == name
            assert best.image_url.endswith(f"?publication={restored.sag_source_id}")
            image = await client.get(best.image_url)
            assert image.status_code == 200 and image.content == _make_png(*size)
        current = restored


@pytest.mark.parametrize("library", ["markdown", "legacy-markdown"], indirect=True)
async def test_bundle_keeps_private_markdown_images_out_of_the_published_index(library):
    from sag_api.services.citation_preview import _original

    _, engine, _, _, original, calls = library
    excluded = await _export(library, original.source_id, originals=False)
    with zipfile.ZipFile(BytesIO(excluded)) as archive:
        assert not any(name.endswith(".png") for name in archive.namelist())
    current = original
    for vectors in (True, False):
        artifact = await _export(library, current.source_id, vectors=vectors)
        with zipfile.ZipFile(BytesIO(artifact)) as archive:
            names = [Path(name).name for name in archive.namelist() if name.endswith(".png")]
            assert sorted(names) == ["detail.png", "local.png", "page.png"]
        transfer, preview = await _confirm(library, artifact)
        assert preview["total"] == 2 and preview["reused"] == (2 if vectors else 0)
        current = await _run(library, transfer)
        raw = Path(current.storage_path)
        assert _original(current) == raw
        assert raw.read_bytes() == Path(original.storage_path).read_bytes()
        assert (raw.parent / "images/local.png").read_bytes() == _make_png(212, 120)
        assert {hit.image_path for hit in await _hits(engine, current)} == {"page.png", "detail.png"}
        assert len(calls) == (0 if vectors else 2)


@pytest.mark.parametrize("library", ["markdown"], indirect=True)
async def test_markdown_zip_preserves_reference_spelling_and_rejects_parser_collisions(library):
    session, _, _, _, original, _ = library
    raw = Path(original.storage_path)
    extra = {"Figures/a.png": b"first", "figures/part(a b).png": b"second"}
    for name, data in extra.items():
        (raw.parent / name).parent.mkdir(exist_ok=True)
        (raw.parent / name).write_bytes(data)
    with raw.open("a", encoding="utf-8") as stream:
        stream.write("\n![figure [part [a]]](Figures/a.png)\n![figure](figures/part(a b).png)\n")
    original.size_bytes = raw.stat().st_size
    await session.commit()
    artifact = await _export(library, original.source_id, vectors=False)
    changed = BytesIO()
    with zipfile.ZipFile(BytesIO(artifact)) as src, zipfile.ZipFile(changed, "w") as dst:
        assert all(any(member.endswith("/" + name) for member in src.namelist()) for name in extra)
        manifest = json.loads(src.read("bundle-manifest.json"))
        for item in manifest["files"]:
            name = item["path"]
            data = src.read(name)
            if "/parsed/" in name and name.endswith(".md"):
                data += b"\n"
                item.update(sha256=hashlib.sha256(data).hexdigest(), size_bytes=len(data))
            dst.writestr(name, data)
        dst.writestr("bundle-manifest.json", json.dumps(manifest))
    with pytest.raises(ValidationError, match="重名"):
        await _preflight(library, changed.getvalue())
    transfer, _ = await _confirm(library, artifact)
    copy = Path((await _run(library, transfer)).storage_path)
    for name, data in extra.items():
        assert (copy.parent / name).read_bytes() == data


@pytest.mark.parametrize("case", ["reset", "legacy", "no_originals", "no_vectors", "request_dimensions"])
async def test_bundle_image_options(library, case):
    _, engine, _, _, original, calls = library
    artifact = await _export(
        library, original.source_id, originals=case != "no_originals", vectors=case != "no_vectors",
    )
    if case == "request_dimensions":
        engine.settings.embedding_request_dimensions = 8
    if case == "no_vectors":
        with zipfile.ZipFile(BytesIO(artifact)) as archive:
            assert not any(name.endswith("image-vectors.arrow") for name in archive.namelist())
    if case == "legacy":
        # Keep the six-role OCTX and the actual parser sidecar, like pre-extension ZIPs.
        legacy = BytesIO()
        with zipfile.ZipFile(BytesIO(artifact)) as src, zipfile.ZipFile(legacy, "w") as dst:
            manifest = json.loads(src.read("bundle-manifest.json"))
            removed = manifest["sources"][0].pop("image_vectors")["path"]
            manifest["files"] = [entry for entry in manifest["files"] if entry["path"] != removed]
            for entry in manifest["files"]:
                dst.writestr(entry["path"], src.read(entry["path"]))
            dst.writestr("bundle-manifest.json", json.dumps(manifest))
        artifact = legacy.getvalue()
    transfer, preview = await _confirm(library, artifact, reset=case == "reset")
    doc = await _run(library, transfer)
    if case == "no_originals":
        assert preview["status"] == "no_originals" and not calls
        assert await _hits(engine, doc) == []
        with zipfile.ZipFile(BytesIO(artifact)) as archive:
            assert not any(name.endswith(("image-vectors.arrow", ".png")) for name in archive.namelist())
    else:
        assert preview["reused"] == (2 if case == "reset" else 0)
        assert doc.reused_images == 0 and len(calls) == len(await _hits(engine, doc)) == 2
        result = transfer.checkpoint["imported_sources"][0]["image_index"]
        assert result["rebuilt"] == 2
        reason = {"reset": "reset_requested", "request_dimensions": "request_dimension_mismatch"}
        assert result["rebuild_reasons"] == {reason.get(case, "vector_missing"): 2}


async def test_only_changed_wire_text_needs_a_new_vector(library, monkeypatch):
    _, engine, _, _, original, calls = library
    # A deterministic tokenizer boundary, independent of the machine's offline BPE cache.
    monkeypatch.setattr("aimlab.sag.multimodal.embedding.truncate_for_embedding", lambda text, limit: text[:limit])
    artifact = await _export(library, original.source_id)
    engine.settings.embedding_max_tokens = len("Manual Figure 2. Detail")
    transfer, preview = await _confirm(library, artifact)
    assert preview["reused"] == 1 and preview["rebuild_reasons"] == {"input_changed": 1}
    restored = await _run(library, transfer)
    assert restored.reused_images == 1 and calls == ["Manual Figure 1. Section"]


@pytest.mark.parametrize("next_action", ["resume", "restart", "discard"])
async def test_partial_image_update_preserves_live_rows_until_retry(library, bundle_sessions, monkeypatch, next_action):
    from sag_api.enums import JobStatus

    session, engine, storage, client, original, calls = library
    source_id, doc_id, old_publication = original.source_id, original.id, original.sag_source_id
    parsed = Path(parser_cache_path(original.storage_path, "test"))
    parsed.write_text(parsed.read_text(encoding="utf-8").replace("Detail", "Revised detail"), encoding="utf-8")
    artifact = await _export(library, source_id)
    engine.settings.embedding_base_url = "https://another.invalid/api/v1"
    transfer, preview = await _confirm(library, artifact, action="update")
    assert preview == {
        "status": "enabled", "total": 2, "reused": 1, "rebuilt": 1, "rebuild_reasons": {"vector_missing": 1},
    }
    previous_id = transfer.id
    encode = DashScopeEmbeddingAdapter.batch_generate_multimodal

    async def interrupt(self, items):
        if any("image" in item for item in items):
            raise ConnectionError("interrupted after cached image")
        return await encode(self, items)

    with monkeypatch.context() as patch:
        patch.setattr(DashScopeEmbeddingAdapter, "batch_generate_multimodal", interrupt)
        with pytest.raises(ConnectionError, match="interrupted after cached image"):
            await _run(library, transfer)
    await session.refresh(transfer)
    assert transfer.status is OctxTransferStatus.FAILED
    assert transfer.checkpoint["restore_state"]["0"]["restoring_images"]["completed"] == 1
    await session.refresh(original)
    assert original.is_active and len(await _hits(engine, original)) == 2
    staged_id = transfer.checkpoint["restore_targets"][0]["document_ids"][doc_id]
    staged = Path(engine.settings.upload_dir) / storage_id(source_id) / storage_id(staged_id)
    assert staged.is_dir()
    if next_action == "discard":
        # _run invokes the handler directly. Mark the owning queue job terminal.
        job = await session.scalar(select(Job).where(
            Job.type == JobType.OCTX_IMPORT, Job.payload["transfer_id"].as_string() == previous_id,
        ))
        job.status = JobStatus.FAILED
        transfer.cancellation_requested = True
        await session.commit()
        async with bundle_sessions() as sweep:
            # An expired-transfer sweep has read the receipt just before
            # explicit cleanup finishes. Its late write must not restore it.
            stale = await sweep.get(OctxTransfer, previous_id)
            await sweep.commit()
            assert (await client.delete(f"/api/v1/knowledge-bundle/imports/{previous_id}")).status_code == 204
            await octx_gc_service.collect_bundle_documents(sweep, stale, engine.settings)
            await sweep.commit()
        await session.refresh(transfer)
        assert not transfer.checkpoint["restore_targets"] and not transfer.checkpoint["restore_state"]
        assert not staged.exists() and Path(original.storage_path).is_file()
        hits = await image_vectors.search_images(
            engine.settings.effective_data_dir, _FIRST, source_ids=[source_id],
            generation=engine.settings.active_vector_generation, top_k=10,
        )
        assert len(hits) == 2 and all(hit.document_id == doc_id for hit in hits)
        return
    resume = next_action == "resume"
    # Even after the original upload expires, the last failed attempt can be resumed.
    transfer.expires_at = datetime.now(UTC) - timedelta(hours=1)
    await session.commit()
    await octx_gc_service.gc_expired_transfers(session, storage=storage)
    assert staged.is_dir()
    retry, _ = await _confirm(library, artifact, action="update", resume=resume)
    assert retry.checkpoint["resumed_from"] == (previous_id if resume else None)
    if not resume:
        assert await octx_gc_service.schedule_transfer_gc(session)
    await octx_gc_service.gc_expired_transfers(session, storage=storage)
    assert staged.is_dir() is resume
    assert len(await _hits(engine, original)) == 2
    restored = await _run(library, retry)
    assert restored.id != doc_id and restored.source_id == source_id and restored.sag_source_id != old_publication
    assert len(calls) == 1 and "Revised detail" in calls[0]
    assert restored.reused_images == 1 and len(await _hits(engine, restored)) == 2
    all_hits = await image_vectors.search_images(
        engine.settings.effective_data_dir, _FIRST, source_ids=[source_id],
        generation=engine.settings.active_vector_generation, top_k=10,
    )
    assert len(all_hits) == 2 and {hit.document_id for hit in all_hits} == {restored.id}


async def test_preview_binds_model_and_never_calls_provider(library, tmp_path):
    _, engine, _, client, original, calls = library
    artifact = await _export(library, original.source_id)
    path = tmp_path / "archive.zip"
    path.write_bytes(artifact)
    inspected = importer.inspect_bundle_archive(path, tmp_path / "inspected")
    source = inspected["metadata"]["sources"][0]
    cache = inspected["image_caches"][original.source_id]
    assert importer.restore_profile(engine.settings) == importer.restore_profile(engine.settings, [{}])
    assert importer.restore_profile(engine.settings) != importer.restore_profile(
        engine.settings, inspected["manifest"]["sources"],
    )
    # Legacy text uploads may name the raw file as their parser output.
    # Such a file has no bound image sidecar and need not be UTF-8.
    (cache.path.parent / "raw/notes.md").write_bytes("原始文稿".encode("gbk"))
    source["documents"].append({
        "snapshot_document_id": "notes", "parser_provider": "original",
        "original": {"parser_artifact": {"path": "raw/notes.md"}},
    })
    for changes, reason in (
        ({"embedding_model": "text-only"}, None),
        ({"embedding_schema_dimensions": 32}, "schema_dimension_mismatch"),
        ({"embedding_model": "qwen3-vl-embedding:v2"}, "model_version_mismatch"),
        ({"octx_arrow_vector_reuse_enabled": False}, "reuse_disabled"),
    ):
        summary, _, _ = bundle_image_vectors.preview_images(
            cache.path.parent, original.source_id, source["documents"], cache,
            engine.settings.model_copy(update=changes), originals=True,
        )
        if reason:
            assert summary == {
                "status": "enabled", "total": 2, "reused": 0, "rebuilt": 2, "rebuild_reasons": {reason: 2},
            }
        else:
            assert summary == {"status": "disabled", "total": 2, "reused": 0, "rebuilt": 0}

    transfer, preview = await _preflight(library, artifact)
    assert "image_digests" not in preview["sources"][0]
    assert "image_reuse_digests" not in preview["sources"][0]
    engine.settings.embedding_max_tokens += 1
    decision = await client.post(f"/api/v1/knowledge-bundle/imports/{transfer.id}/decision", json={
        "action": "update", "decision_token": preview["decision_token"],
    })
    assert decision.status_code == 409 and not calls
    assert len(await _hits(engine, original)) == 2


async def test_endpoint_change_is_allowed_between_machines_but_not_after_preview(library):
    _, engine, _, client, original, calls = library
    artifact = await _export(library, original.source_id)
    engine.settings.embedding_base_url = "https://proxy.invalid/gateway/api/v1"
    transfer, preview = await _preflight(library, artifact)
    assert preview["sources"][0]["image_index"]["reused"] == 2
    engine.settings.embedding_base_url = "https://other.invalid/api/v1"
    response = await client.post(f"/api/v1/knowledge-bundle/imports/{transfer.id}/decision", json={
        "action": "new", "decision_token": preview["decision_token"],
    })
    assert response.status_code == 409 and not calls
    assert response.json()["error"]["code"] == "knowledge_bundle_restore_config_changed"


async def test_confirmed_reuse_cannot_fall_back_to_provider_when_cache_load_is_incomplete(library, monkeypatch):
    _, _, _, _, original, calls = library
    transfer, preview = await _confirm(library, await _export(library, original.source_id))
    assert preview["reused"] == 2
    monkeypatch.setattr(bundle_image_vectors.ImageCache, "load", lambda self, snapshot_id: {})
    with pytest.raises(ValidationError, match="图片向量文件"):
        await _run(library, transfer)
    assert not calls


def _replace_image_batch(src, manifest, batch, metadata):
    name = manifest["sources"][0]["image_vectors"]["path"]
    stream = BytesIO()
    with pa.ipc.new_file(stream, batch.schema) as writer:
        writer.write_batch(batch, custom_metadata=metadata)
    payload = stream.getvalue()
    entry = next(item for item in manifest["files"] if item["path"] == name)
    entry.update(sha256=hashlib.sha256(payload).hexdigest(), size_bytes=len(payload))
    archive = BytesIO()
    with zipfile.ZipFile(archive, "w") as dst:
        dst.writestr("bundle-manifest.json", json.dumps(manifest))
        for item in manifest["files"]:
            key = item["path"]
            dst.writestr(key, payload if key == name else src.read(key))
    return archive.getvalue()


async def test_legacy_image_rows_still_require_strict_fingerprints(library):
    _, engine, _, _, original, calls = library
    with zipfile.ZipFile(BytesIO(await _export(library, original.source_id))) as src:
        manifest = json.loads(src.read("bundle-manifest.json"))
        info = manifest["sources"][0]["image_vectors"]
        info.pop("portable")
        batch = pa.ipc.open_file(BytesIO(src.read(info["path"]))).get_batch(0)
        legacy = _replace_image_batch(src, manifest, batch, None)
    transfer, preview = await _confirm(library, legacy)
    assert preview["reused"] == 2
    assert (await _run(library, transfer)).reused_images == 2
    engine.settings.embedding_base_url = "https://changed.invalid/api/v1"
    _, preview = await _preflight(library, legacy)
    images = preview["sources"][0]["image_index"]
    assert images["reused"] == 0 and images["rebuild_reasons"] == {"legacy_fingerprint_mismatch": 2}
    assert not calls


async def test_rejects_corrupt_or_ambiguous_image_cache_before_publication(library, tmp_path):
    _, engine, _, _, original, calls = library
    archive = await _export(library, original.source_id)
    with zipfile.ZipFile(BytesIO(archive)) as src:
        manifest = json.loads(src.read("bundle-manifest.json"))
        info = manifest["sources"][0]["image_vectors"]
        batch, metadata = pa.ipc.open_file(BytesIO(src.read(info["path"]))).get_batch_with_custom_metadata(0)
        inputs = metadata[b"aim.image.inputs.v1"]
        assert len(inputs) == 64 and inputs[:32] != inputs[32:]
        for i, bad in enumerate((None, inputs[:-1], inputs[32:] + inputs[:32])):
            changed = None if bad is None else {**dict(metadata), b"aim.image.inputs.v1": bad}
            path = tmp_path / f"metadata-{i}.zip"
            path.write_bytes(_replace_image_batch(src, manifest, batch, changed))
            with pytest.raises(ValidationError, match="图片向量文件"):
                importer.inspect_bundle_archive(path, tmp_path / f"metadata-{i}")
        # Exercise legacy row validation independently of the new batch binding.
        info.pop("portable")
        mixed = tmp_path / "mixed.zip"
        mixed.write_bytes(_replace_image_batch(src, manifest, batch, dict(metadata)))
        with pytest.raises(ValidationError, match="图片向量文件"):
            importer.inspect_bundle_archive(mixed, tmp_path / "mixed")
        for i, change in enumerate((
            {"vector": [float("nan")] * len(_FIRST)},
            {"snapshot_document_id": "another-document"},
            {"image_path": batch.column("image_path")[1].as_py()},
        )):
            rows = batch.to_pylist()
            rows[0].update(change)
            changed = pa.RecordBatch.from_pylist(rows, schema=batch.schema)
            path = tmp_path / f"bad-{i}.zip"
            path.write_bytes(_replace_image_batch(src, manifest, changed, None))
            with pytest.raises(ValidationError, match="图片向量文件"):
                importer.inspect_bundle_archive(path, tmp_path / f"bad-{i}")
    assert not calls and len(await _hits(engine, original)) == 2


async def test_changed_parser_after_preview_cannot_trigger_unconfirmed_rebuild(library, monkeypatch):
    session, engine, _, _, original, calls = library
    artifact = await _export(library, original.source_id)
    transfer, preview = await _confirm(library, artifact, action="update")
    assert preview["rebuilt"] == 0
    copy_files = importer._restore_document_files

    def change_caption(*args, **kwargs):
        restored = copy_files(*args, **kwargs)
        parsed = Path(next(iter(restored.values()))["parsed_path"])
        parsed.write_text(parsed.read_text(encoding="utf-8").replace("Section", "New caption"), encoding="utf-8")
        return restored

    monkeypatch.setattr(importer, "_restore_document_files", change_caption)
    with pytest.raises(ValidationError, match="预检后发生变化"):
        await _run(library, transfer)
    await session.refresh(original)
    assert original.is_active and not calls and len(await _hits(engine, original)) == 2


@pytest.mark.parametrize("mismatch", [False, True])
async def test_failed_image_restore_diagnostics_preserve_live_publication(library, monkeypatch, mismatch):
    from sag_api.core.errors import BundleImagesIncomplete, VectorSchemaConflict
    from sag_api.sag import image_index_store

    session, engine, _, client, original, calls = library
    artifact = await _export(library, original.source_id)
    transfer, _ = await _confirm(library, artifact, action="update")
    copy_files = importer._restore_document_files

    def missing_image(*args, **kwargs):
        restored = copy_files(*args, **kwargs)
        parsed = Path(next(iter(restored.values()))["parsed_path"])
        parsed.write_text(parsed.read_text(encoding="utf-8").replace("page.png", "gone.png"), encoding="utf-8")
        return restored

    def wrong_width(*args, **kwargs):
        raise image_index_store.ImageIndexDimensionMismatch("private storage path", 1024, 2560)

    with monkeypatch.context() as patch:
        if mismatch:
            patch.setattr(image_index_store.ImageIndex, "reusable_fingerprints", wrong_width)
        else:
            patch.setattr(importer, "_restore_document_files", missing_image)
        with pytest.raises(VectorSchemaConflict if mismatch else BundleImagesIncomplete) as failure:
            await _run(library, transfer)

    await session.refresh(transfer)
    assert transfer.status is OctxTransferStatus.FAILED
    result = (await client.get(f"/api/v1/knowledge-bundle/transfers/{transfer.id}")).json()
    assert result["progress_detail"]["phase"] == "restoring_images"
    assert not result["progress_detail"].get("restore_config_changed")
    assert result["error"] == transfer.error
    assert "private storage path" not in str(transfer.error)
    assert result["error"]["details"] == failure.value.to_envelope()["error"]["details"]
    if mismatch:
        assert result["error"]["code"] == "vector_schema_dimension_mismatch"
        assert result["error"]["details"] == {"index_dimensions": 1024, "expected_dimensions": 2560}
        assert not result["progress_detail"]["can_resume"]
    else:
        assert result["error"]["code"] == "knowledge_bundle_images_incomplete"
        assert result["error"]["details"] == {"missing_files": 1, "invalid_paths": 0}
        assert result["progress_detail"]["can_resume"]
        # A v0.0.6 checkpoint distinguished this error only by its phase and message.
        transfer.error = {"code": "knowledge_bundle_invalid", "message": "导入的解析图片不完整，无法恢复图片索引。"}
        await session.commit()
        await session.refresh(transfer)
        legacy = (await client.get(f"/api/v1/knowledge-bundle/transfers/{transfer.id}")).json()
        assert legacy["error"]["code"] == "knowledge_bundle_images_incomplete"
        assert legacy["progress_detail"]["can_resume"]
        _, preview = await _preflight(library, artifact)
        assert preview["progress_detail"]["resume"]["phase"] == "restoring_images"
        transfer.error = {
            "code": "knowledge_bundle_invalid", "message": "图片或图注在预检后发生变化，请重新上传知识包。",
        }
        assert not importer.failed_restore_detail(transfer)["can_resume"]
        transfer.error = result["error"]
        for key, value in (("active_vector_generation", uuid4().hex), ("embedding_base_url", "http://localhost:abc/v1")):
            with monkeypatch.context() as patch:
                patch.setattr(importer.settings, key, value)
                current = (await client.get(f"/api/v1/knowledge-bundle/transfers/{transfer.id}")).json()
                assert current["progress_detail"]["restore_config_changed"]
                assert not current["progress_detail"]["can_resume"]
                assert current["error"] == result["error"]
    await session.refresh(original)
    assert original.is_active and not calls and len(await _hits(engine, original)) == 2
