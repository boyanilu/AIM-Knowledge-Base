"""Historical citation IDs must resolve only through a verified, current cold restore."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from aimlab.sag.db.models import SourceChunk
from sqlalchemy import select, update

from sag_api.api.v1.sources import get_chunk
from sag_api.core.config import settings
from sag_api.core.db import SessionLocal
from sag_api.core.errors import ConflictError, NotFoundError
from sag_api.db.models import Document, Job, Source
from sag_api.enums import DocumentStatus, JobStatus, SourceStatus
from sag_api.jobs import source_versions, tasks
from sag_api.parsing.mineru_artifacts import source_asset_url
from sag_api.sag import source_version
from sag_api.schemas.source_snapshot import SnapshotCreate, SnapshotRestore
from sag_api.services import snapshot_citations, source_snapshots, source_version_files
from sag_api.services.citation_preview import citation_chunk, citation_preview, image_chunk_content
from sag_api.services.document_image_artifacts import published_asset_image
from tests.test_document_durable_processing import admitted_document_task as admitted_document_task
from tests.test_image_vectors import _make_png


@pytest.fixture
async def restored(admitted_document_task, tmp_path, monkeypatch, request):
    session, manager, _, _, source, doc, job, raw = admitted_document_task
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    directory = source_version_files.source_upload_dir(source.id)
    directory.mkdir(parents=True)
    doc.storage_path = str(raw.rename(directory / f"{doc.id}_{raw.name}"))
    if getattr(request, "param", None) == "image":
        raw = Path(doc.storage_path)
        assets = raw.with_suffix(".assets")
        (assets / "images").mkdir(parents=True)
        for name in ("plot.png", "other.png"):
            (assets / "images" / name).write_bytes(_make_png(200, 200))
        raw.write_text(raw.read_text() + f"\n\n![Report]({assets.name}/images/plot.png)")
    await session.commit()
    await tasks.process_document(session, job, engine_manager=manager)
    await session.refresh(doc)
    assert doc.has_publication
    result = await manager.search(
        source.sag_source_config_id, "Acme", source=source, source_ids=(doc.sag_source_id,), strategy="vector",
    )
    original, before = await citation_chunk(session, source, result.sections[0].chunk_id, manager)
    revision = before.descriptor().revision
    queue = AsyncMock()

    async def run(snapshot_id=None):
        history = await source_snapshots.list_snapshots(session, source.id)
        request = SnapshotRestore if snapshot_id else SnapshotCreate
        operation = await source_snapshots.queue_snapshot(
            session, source.id, request(expected_revision=history.revision), queue, snapshot_id=snapshot_id,
        )
        task = await session.get(Job, operation.id)
        task.status = JobStatus.RUNNING
        task.started_at = datetime.now(UTC)
        await session.commit()
        await source_versions.run_snapshot(session, task, engine_manager=manager, job_queue=queue)
        await session.refresh(task)
        assert task.status == JobStatus.SUCCEEDED, task.error
        return operation.snapshot_id

    saved = await run()
    await run()  # Park the second version on switch, forcing a cold restore of the first.
    await run(saved)
    await session.refresh(source)
    live = await session.scalar(select(Document).where(Document.source_id == source.id, Document.is_active))
    assert source.active_snapshot_id == saved and live.sag_source_id != original.publication_id
    return session, manager, source, live, original, revision


async def test_old_id_opens_only_the_restored_publication(restored):
    session, manager, source, live, original, revision = restored
    payload = await get_chunk(source.id, original.chunk_id, session=session, engine_manager=manager)
    assert payload["chunk_id"] == original.chunk_id
    assert payload["content"] == original.content
    _, plain = await citation_chunk(session, source, original.chunk_id, manager, citation_for_formulas_only=True)
    assert plain is None
    chunk, target = await citation_chunk(session, source, original.chunk_id, manager)
    assert chunk.publication_id == live.sag_source_id and target.document.id == live.id
    preview = await citation_preview(
        session, source, manager, revision=target.descriptor().revision, view="markdown", chunk_id=original.chunk_id,
    )
    assert preview.document_id == live.id and "database migration" in preview.markdown
    with pytest.raises(ConflictError):
        await citation_preview(session, source, manager, revision=revision, view="markdown", chunk_id=original.chunk_id)


async def _unavailable(restored):
    session, manager, source, _, original, _ = restored
    with pytest.raises(NotFoundError):
        await get_chunk(source.id, original.chunk_id, session=session, engine_manager=manager)


@pytest.mark.parametrize("restored", ["image"], indirect=True)
async def test_old_image_link_is_rebound_only_after_archive_and_chunk_checks(restored):
    session, manager, source, live, original, _ = restored
    assets = Path(live.storage_path).with_suffix(".assets").name
    old = source_asset_url(source.id, original.publication_id, assets, "plot.png")
    current = source_asset_url(source.id, live.sag_source_id, assets, "plot.png")

    async def read(url):
        return await get_chunk(source.id, original.chunk_id, session=session, engine_manager=manager, image_url=url)

    payload = await read(old)
    assert current in payload["content"] and old not in payload["content"]
    assert payload["image_url"] == current
    assert payload == await read(current)
    assert "archived_publication_id" not in payload
    file = Path(await published_asset_image(
        session, source, live.sag_source_id, assets, "plot.png", upload_dir=settings.upload_dir, engine_manager=manager,
    ))
    assert file.read_bytes() == _make_png(200, 200)
    for url in (
        source_asset_url(source.id, "unrelated", assets, "plot.png"),
        source_asset_url(source.id, original.publication_id, assets, "other.png"),
        source_asset_url(source.id, original.publication_id, "other.assets", "plot.png"),
        source_asset_url("other", original.publication_id, assets, "plot.png"),
    ):
        with pytest.raises(NotFoundError):
            await read(url)
    file.write_bytes(_make_png(200, 199))
    with pytest.raises(NotFoundError):
        await read(old)
    file.write_bytes(_make_png(200, 200))
    chunk, target = await citation_chunk(session, source, original.chunk_id, manager)
    async with SessionLocal.begin() as other:
        await other.execute(update(Source).where(Source.id == source.id).values(active_snapshot_id=None))
    with pytest.raises(NotFoundError):
        await image_chunk_content(session, source, manager, chunk, target, old)


async def test_pending_create_keeps_references_until_active_snapshot_changes(restored):
    session, manager, source, _, original, _ = restored
    revision, active = source.snapshot_revision, source.active_snapshot_id
    pending = await source_snapshots.queue_snapshot(
        session, source.id, SnapshotCreate(expected_revision=revision), AsyncMock(),
    )
    task = await session.get(Job, pending.id)
    for status in (JobStatus.QUEUED, JobStatus.RUNNING):
        task.status = status
        await session.commit()
        payload = await get_chunk(source.id, original.chunk_id, session=session, engine_manager=manager)
        assert payload["content"] == original.content
        assert source.active_snapshot_id == active and source.snapshot_revision == revision
    task.started_at = datetime.now(UTC)
    await session.commit()
    await source_versions.run_snapshot(session, task, engine_manager=manager, job_queue=AsyncMock())
    await session.refresh(source)
    assert source.active_snapshot_id == pending.snapshot_id
    await _unavailable(restored)


async def test_current_hits_skip_archive_and_unknown_ids_skip_seal_and_graph_scan(restored, monkeypatch):
    session, manager, source, live, _, _ = restored
    sessions = await manager.get_sag_session_factory(source.sag_source_config_id, source)
    async with sessions() as store:
        current = await store.scalar(select(SourceChunk.id).where(SourceChunk.source_id == live.sag_source_id))

    def unexpected(*args, **kwargs):
        pytest.fail("unexpected archive or graph read")

    with monkeypatch.context() as patch:
        patch.setattr(source_version_files, "snapshot_graph", unexpected)
        chunk, _ = await citation_chunk(session, source, current, manager)
        assert chunk.chunk_id == current
    monkeypatch.setattr(source_version_files, "seal", unexpected)
    monkeypatch.setattr(source_version, "restored_chunk_id", unexpected)
    with pytest.raises(NotFoundError):
        await citation_chunk(session, source, "missing", manager)


async def test_changed_ambiguous_or_unpublished_document_is_not_rebound(restored):
    session, _, source, live, _, _ = restored
    operation = await session.get(Job, source.snapshot_job_id)
    for row, field, changed in (
        (live, "snapshot_origin_id", "other"), (live, "published_operation_id", "other"),
        (live, "is_active", False), (live, "status", DocumentStatus.DELETING),
        (source, "active_snapshot_id", None), (source, "hidden", True),
        (source, "status", SourceStatus.DELETING), (operation, "status", JobStatus.RUNNING),
    ):
        value = getattr(row, field)
        setattr(row, field, changed)
        await session.commit()
        await _unavailable(restored)
        setattr(row, field, value)
        await session.commit()
    duplicate = Document(
        source_id=source.id, filename=live.filename, storage_path=live.storage_path,
        status=live.status, sag_source_id="duplicate", snapshot_origin_id=live.snapshot_origin_id,
        published_operation_id=live.published_operation_id,
    )
    session.add(duplicate)
    await session.commit()
    await _unavailable(restored)
    duplicate.sag_source_id = live.sag_source_id
    duplicate.snapshot_origin_id = None
    duplicate.published_operation_id = "other"
    await session.commit()
    await _unavailable(restored)


async def test_corrupt_or_missing_archive_and_changed_live_file_fail_closed(restored, monkeypatch):
    _, _, source, live, _, _ = restored
    raw = Path(live.storage_path)
    original = raw.read_bytes()
    raw.write_bytes(original + b"changed")
    await _unavailable(restored)
    raw.write_bytes(original)
    graph = source_version_files.snapshot_dir(source.id, source.active_snapshot_id) / "engine" / "graph.sqlite3"
    lookup = source_version.archived_chunk

    async def replace_after_lookup(*args):
        result = await lookup(*args)
        copy = graph.with_suffix(".copy")
        copy.write_bytes(graph.read_bytes())
        copy.replace(graph)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(source_version, "archived_chunk", replace_after_lookup)
        await _unavailable(restored)
    extra = graph.with_suffix(".extra")
    extra.write_bytes(b"unsealed")
    await _unavailable(restored)
    extra.unlink()
    graph.unlink()
    await _unavailable(restored)
    assert not graph.exists()
    with sqlite3.connect(graph) as db:
        db.execute("CREATE TABLE graph(id TEXT PRIMARY KEY)")
    db.close()
    await _unavailable(restored)


async def test_changed_metadata_same_prefix_and_duplicate_current_chunks_are_rejected(restored):
    _, manager, source, live, _, _ = restored
    sessions = await manager.get_sag_session_factory(source.sag_source_config_id, source)
    async with sessions() as store:
        row, = (await store.scalars(select(SourceChunk).where(SourceChunk.source_id == live.sag_source_id))).all()
        content, metadata = row.content, row.extra_data
        row.content += " different ending"
        await store.commit()
        await _unavailable(restored)
        row.content, row.extra_data = content, {**metadata, "client_key": "other"}
        await store.commit()
        await _unavailable(restored)
        row.extra_data = metadata
        store.add(SourceChunk(**{
            field: getattr(row, field) for field in (
                "data_source_id", "source_id", "article_id", "source_type", "rank", "content",
                "raw_content", "heading", "extra_data", "references", "chunk_length",
            )
        }))
        await store.commit()
        await _unavailable(restored)


async def test_snapshot_switch_during_final_read_rejects_the_result(restored, monkeypatch):
    _, _, source, _, _, _ = restored
    get = snapshot_citations.get_published_chunk

    async def switch(*args, **kwargs):
        chunk = await get(*args, **kwargs)
        assert chunk
        async with SessionLocal.begin() as other:
            await other.execute(update(Source).where(Source.id == source.id).values(active_snapshot_id=None))
        return chunk

    switched = AsyncMock(side_effect=switch)
    monkeypatch.setattr(snapshot_citations, "get_published_chunk", switched)
    await _unavailable(restored)
    switched.assert_awaited_once()


async def test_same_chunk_changed_after_snapshot_match_is_not_returned(restored, monkeypatch):
    _, manager, source, _, original, _ = restored
    sessions = await manager.get_sag_session_factory(source.sag_source_config_id, source)
    read = snapshot_citations.get_published_chunk

    async def replace_body(engine, source, chunk_id, **kwargs):
        async with sessions.begin() as store:
            row = await store.get(SourceChunk, chunk_id)
            assert row.content.strip() == original.content
            row.content = "Replacement after the snapshot match"
        chunk = await read(engine, source, chunk_id, **kwargs)
        assert chunk.content == "Replacement after the snapshot match"
        return chunk

    replaced = AsyncMock(side_effect=replace_body)
    monkeypatch.setattr(snapshot_citations, "get_published_chunk", replaced)
    await _unavailable(restored)
    replaced.assert_awaited_once()
