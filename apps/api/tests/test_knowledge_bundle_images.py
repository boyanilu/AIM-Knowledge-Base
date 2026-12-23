"""Exercise image migration through actual ZIP/OCTX, SQLite and LanceDB, offline."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from zleap.sag.db.models import Article, ArticleParseStatus, SourceChunk

from sag_api.core.config import Settings
from sag_api.core.errors import ValidationError
from sag_api.db.models import Document, Job, OctxTransfer
from sag_api.enums import JobType, OctxTransferStatus
from sag_api.jobs import octx_tasks
from sag_api.octx.runner import OctxRunner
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
async def library(bundle_sessions, tmp_path, monkeypatch):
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
            # Both parser names exceed the generic 180-character shortening
            # threshold. Shortening their different suffixes breaks image links.
            source, doc, _ = await _source_with_documents(session, tmp_path, filename="a" * 144 + ".pdf")
            source.config = {"octx_vector_identity": configured_embedding_identity(config)}
            doc.vector_identity = source.config["octx_vector_identity"]
            doc.event_count = 0
            await session.commit()
            parsed = Path(f"{doc.storage_path}.parsed.test.md")
            assets = parsed.with_suffix(".assets")
            markdown = (
                f"# Manual\n![section]({assets.name}/images/page.png)\nFigure 1. Section\n\n"
                f"![detail]({assets.name}/images/detail.png)\nFigure 2. Detail\n"
            )
            parsed.write_text(markdown, encoding="utf-8")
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
                partition, {}, session_factory=sessions, vector_store=await engine._vector_store(partition, source),
                embedding_client=await engine.get_sag_embedding(partition, source),
            )
            assert await image_vectors.index_document_images_if_enabled(
                settings=config, source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
                markdown=markdown, published_parent=parsed.parent, expected_assets_dir=assets.name,
            ) == 2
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


async def test_round_trip_reuses_image_vectors_on_new_publications_and_reexport(library):
    _, engine, _, client, original, calls = library
    current = original
    assert len(await _hits(engine, original)) == 2
    for _ in range(2):
        artifact = await _export(library, current.source_id)
        with zipfile.ZipFile(BytesIO(artifact)) as archive:
            manifest = json.loads(archive.read("bundle-manifest.json"))
            images = manifest["sources"][0]["image_vectors"]
            assert images["count"] == 2 and images["dimensions"] == len(_FIRST)
            assert images["path"] in {entry["path"] for entry in manifest["files"]}
            assert b"offline" not in archive.read(images["path"])
        transfer, preview = await _confirm(library, artifact)
        assert preview == {"status": "enabled", "total": 2, "reused": 2, "rebuilt": 0}
        restored = await _run(library, transfer)
        assert not calls
        assert restored.source_id != current.source_id and restored.id != current.id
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


@pytest.mark.parametrize("case", ["reset", "legacy", "no_originals", "no_vectors", "model_input"])
async def test_bundle_image_options(library, case):
    _, engine, _, _, original, calls = library
    artifact = await _export(
        library, original.source_id, originals=case != "no_originals", vectors=case != "no_vectors",
    )
    if case == "model_input":
        engine.settings.embedding_max_tokens += 1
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
        assert transfer.checkpoint["imported_sources"][0]["image_index"]["rebuilt"] == 2


@pytest.mark.parametrize("resume", [True, False])
async def test_partial_image_update_preserves_live_rows_until_retry(library, monkeypatch, resume):
    session, engine, storage, _, original, calls = library
    source_id, doc_id, old_publication = original.source_id, original.id, original.sag_source_id
    parsed = Path(f"{original.storage_path}.parsed.test.md")
    parsed.write_text(parsed.read_text(encoding="utf-8").replace("Detail", "Revised detail"), encoding="utf-8")
    artifact = await _export(library, source_id)
    transfer, preview = await _confirm(library, artifact, action="update")
    assert preview == {"status": "enabled", "total": 2, "reused": 1, "rebuilt": 1}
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
    staged = Path(engine.settings.upload_dir) / source_id / staged_id
    assert staged.is_dir()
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
    # Legacy text uploads may name the raw file as their parser output.
    # Such a file has no bound image sidecar and need not be UTF-8.
    (cache.path.parent / "raw/notes.md").write_bytes("原始文稿".encode("gbk"))
    source["documents"].append({
        "snapshot_document_id": "notes", "parser_provider": "original",
        "original": {"parser_artifact": {"path": "raw/notes.md"}},
    })
    for changes, status, rebuilt in (
        ({"embedding_model": "text-only"}, "disabled", 0),
        ({"embedding_schema_dimensions": 32}, "enabled", 2),
        ({"octx_arrow_vector_reuse_enabled": False}, "enabled", 2),
    ):
        summary, _ = bundle_image_vectors.preview_images(
            cache.path.parent, original.source_id, source["documents"], cache,
            engine.settings.model_copy(update=changes), originals=True,
        )
        assert summary == {"status": status, "total": 2, "reused": 0, "rebuilt": rebuilt}

    transfer, preview = await _preflight(library, artifact)
    assert "image_digests" not in preview["sources"][0]
    engine.settings.embedding_max_tokens += 1
    decision = await client.post(f"/api/v1/knowledge-bundle/imports/{transfer.id}/decision", json={
        "action": "update", "decision_token": preview["decision_token"],
    })
    assert decision.status_code == 409 and not calls
    assert len(await _hits(engine, original)) == 2


async def test_rejects_corrupt_or_ambiguous_image_cache_before_publication(library, tmp_path):
    import hashlib

    import pyarrow as pa

    _, engine, _, _, original, calls = library
    archive = await _export(library, original.source_id)
    with zipfile.ZipFile(BytesIO(archive)) as src:
        manifest = json.loads(src.read("bundle-manifest.json"))
        name = manifest["sources"][0]["image_vectors"]["path"]
        table = pa.ipc.open_file(BytesIO(src.read(name))).read_all()
        entry = next(item for item in manifest["files"] if item["path"] == name)
        for i, change in enumerate((
            {"vector": [float("nan")] * len(_FIRST)},
            {"snapshot_document_id": "another-document"},
            {"image_path": table.column("image_path")[1].as_py()},
        )):
            rows = table.to_pylist()
            rows[0].update(change)
            stream = BytesIO()
            with pa.ipc.new_file(stream, table.schema) as writer:
                writer.write_table(pa.Table.from_pylist(rows, schema=table.schema))
            # A correct outer checksum does not make invalid Arrow content safe to reuse.
            payload = stream.getvalue()
            entry.update(sha256=hashlib.sha256(payload).hexdigest(), size_bytes=len(payload))
            path = tmp_path / f"bad-{i}.zip"
            with zipfile.ZipFile(path, "w") as dst:
                dst.writestr("bundle-manifest.json", json.dumps(manifest))
                for item in manifest["files"]:
                    key = item["path"]
                    dst.writestr(key, payload if key == name else src.read(key))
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
            patch.setattr(image_index_store, "reusable_fingerprints", wrong_width)
        else:
            patch.setattr(importer, "_restore_document_files", missing_image)
        with pytest.raises(VectorSchemaConflict if mismatch else BundleImagesIncomplete) as failure:
            await _run(library, transfer)

    await session.refresh(transfer)
    assert transfer.status is OctxTransferStatus.FAILED
    result = (await client.get(f"/api/v1/knowledge-bundle/transfers/{transfer.id}")).json()
    assert result["progress_detail"]["phase"] == "restoring_images"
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
        with monkeypatch.context() as patch:
            patch.setattr(importer.settings, "active_vector_generation", uuid4().hex)
            current = (await client.get(f"/api/v1/knowledge-bundle/transfers/{transfer.id}")).json()
            assert current["progress_detail"]["restore_config_changed"]
            assert not current["progress_detail"]["can_resume"]
    await session.refresh(original)
    assert original.is_active and not calls and len(await _hits(engine, original)) == 2
