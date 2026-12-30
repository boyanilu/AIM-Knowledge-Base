"""Exercise the upload worker, restart and manual controls with isolated SQLite and LanceDB."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aimlab.sag.exceptions import AIError, AIInvalidRequestError, AITransientError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.core.config import Settings
from sag_api.db.base import Base
from sag_api.db.models import Document, Job, Source, UniverseDirtySource, User
from sag_api.enums import DocumentStatus, JobStatus
from sag_api.jobs import inproc, tasks
from sag_api.parsing.document_paths import parser_cache_path
from sag_api.parsing.service import PreparedDocument
from sag_api.sag import image_index_store, image_vectors
from sag_api.sag.embedding_adapters import DashScopeEmbeddingAdapter
from sag_api.sag.incremental_processor import IncrementalDocumentProcessor
from sag_api.schemas.document import DocumentOut
from sag_api.services import document_service as documents
from sag_api.services.document_images import vector_target
from tests.document_requests import UncommittedDocumentManager, document_receipt
from tests.test_image_vectors import _make_png


def _vectors(batch):
    return [[float(item["text"].split()[-1]), 1.0, 2.0, 3.0] for item in batch]


def _figures(ws, count=5, *, filtered=0):
    ws.images.mkdir(parents=True, exist_ok=True)
    lines = ["# Chapter"]
    for i in range(1, count + filtered + 1):
        (ws.images / f"{i}.png").write_bytes(_make_png(160 + i if i <= count else 32, 100))
        lines.append(f"![{i}]({ws.images.parent.name}/images/{i}.png)")
    ws.parsed.write_text("\n".join(lines), encoding="utf-8")


@pytest.fixture
async def workspace(tmp_path, monkeypatch, controller_identity):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'app.db'}")
    async with db.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db, expire_on_commit=False)
    settings = Settings(
        _env_file=None, data_dir=str(tmp_path / "engine"), upload_dir=str(tmp_path / "uploads"),
        active_vector_generation=uuid4().hex, embedding_model="qwen3-vl-embedding", job_max_attempts=3,
        embedding_schema_dimensions=4, embedding_request_dimensions=4, embedding_api_key="private-key",
        embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    monkeypatch.setattr(tasks, "SessionLocal", sessions)
    monkeypatch.setattr(inproc, "settings", settings)
    engine = UncommittedDocumentManager()
    engine.settings = settings
    engine.get_operation_status = AsyncMock(return_value=None)
    engine.document_processing_identity = AsyncMock(side_effect=AssertionError("unexpected original input check"))

    async def extract(config_id, bind_request, *, on_stage, on_progress, **_kwargs):
        sdk = Mock()
        sdk.resources.prompts.language = "zh"
        processor = IncrementalDocumentProcessor(sdk, config_id, max_concurrency=1)
        request = await bind_request(processor, None, settings)
        await on_stage("extracting")
        await on_progress(2, 2)
        receipt = document_receipt(request, chunk_count=2, event_count=3)
        engine.get_operation_status.return_value = receipt
        return receipt

    engine.process_document = AsyncMock(side_effect=extract)
    queue = inproc.InProcessAsyncQueue(sessions, engine)
    async with sessions() as session:
        source = Source(id="src", name="Manual", sag_source_config_id="cfg")
        session.add(source)
        await session.commit()
        doc, job = await documents.create_document_from_upload(
            session, source, filename="chapter.pdf", content_type="application/pdf",
            data=b"%PDF-test", upload_dir=settings.upload_dir, job_queue=queue,
        )
    parsed = Path(parser_cache_path(doc.storage_path, "v1"))
    parse = AsyncMock(return_value=PreparedDocument(str(parsed), "mineru"))
    encode = AsyncMock(side_effect=_vectors)
    monkeypatch.setattr(tasks, "prepare_document", parse)
    monkeypatch.setattr(DashScopeEmbeddingAdapter, "batch_generate_multimodal", encode)
    ws = SimpleNamespace(
        sessions=sessions, engine=engine, settings=settings, queue=queue, doc_id=doc.id, job_id=job.id,
        raw=Path(doc.storage_path), parsed=parsed, images=parsed.with_suffix(".assets") / "images",
        parse=parse, encode=encode,
    )
    try:
        yield ws
    finally:
        await ws.queue.stop()
        await db.dispose()


async def _run(ws):
    _, _, job_id = ws.queue._queue.get_nowait()
    assert job_id == ws.job_id
    try:
        await ws.queue._run_job(job_id)
    finally:
        ws.queue._queue.task_done()


def _lose_receipt(ws):
    extract = ws.engine.process_document.side_effect

    async def interrupted(*args, **kwargs):
        await extract(*args, **kwargs)
        raise asyncio.CancelledError

    return interrupted


async def _state(ws):
    async with ws.sessions() as session:
        doc = await session.get(Document, ws.doc_id)
        return DocumentOut.model_validate(doc), await session.get(Job, ws.job_id), await session.get(Source, "src")


async def _resume(ws, action=documents.resume_document):
    async with ws.sessions() as session:
        job = await action(
            session, await session.get(Source, "src"), ws.doc_id, job_queue=ws.queue, engine_manager=ws.engine,
        )
        assert job.id == ws.job_id and job.status == JobStatus.QUEUED
    await _run(ws)


def _rows(ws):
    table = image_index_store._open_image_table(ws.settings.effective_data_dir, ws.settings.active_vector_generation)
    return table.to_arrow().to_pylist() if table is not None else []


async def _assert_ready(ws, count, *, reused=0):
    doc, job, source = await _state(ws)
    assert doc.status == DocumentStatus.READY and doc.progress == 100 and doc.has_publication
    assert job.status == JobStatus.SUCCEEDED and job.progress == 1 and job.finished_at is not None
    assert (source.document_count, source.chunk_count, source.event_count) == (1, 2, 3)
    ws.parse.assert_awaited_once()
    ws.engine.process_document.assert_awaited_once()
    ws.engine.document_processing_identity.assert_not_awaited()
    rows = _rows(ws)
    assert len(rows) == count
    if count:
        assert doc.processed_images == doc.total_images == count and doc.failed_images == 0
        assert doc.reused_images == reused
        assert job.image_checkpoint["phase"] == "completed"
        assert job.image_checkpoint["operation_id"] == ws.engine.get_operation_status.return_value.operation_id
        assert all(r["image_url"].endswith(f"?publication={job.image_checkpoint['publication_id']}") for r in rows)
        assert {r["image_path"]: r["vector"][0] for r in rows} == {f"{i}.png": i for i in range(1, count + 1)}


@pytest.mark.parametrize(("boundary", "submitted", "stored"), [
    ("receipt", 0, 0), ("publication", 0, 0), ("encoded", 4, 0), ("merged", 40, 40), ("verified", 5, 5),
])
async def test_restart_uses_durable_images_without_original_pdf(workspace, monkeypatch, boundary, submitted, stored):
    ws = workspace
    count = 99 if boundary == "merged" else 5
    _figures(ws, count, filtered=2)
    merge = image_index_store.ImageIndex.merge
    write = image_vectors.write_image_plan

    async def interrupt_plan(**kwargs):
        if boundary == "verified":
            await write(**kwargs)
        raise asyncio.CancelledError

    def interrupt_merge(*args, **kwargs):
        if boundary == "encoded":
            raise asyncio.CancelledError
        table = merge(*args, **kwargs)
        if ws.encode.await_count == 10:
            raise asyncio.CancelledError
        return table

    with monkeypatch.context() as patch:
        if boundary == "receipt":
            patch.setattr(ws.engine.process_document, "side_effect", _lose_receipt(ws))
        elif boundary in {"publication", "verified"}:
            patch.setattr(image_vectors, "write_image_plan", interrupt_plan)
        else:
            patch.setattr(image_index_store.ImageIndex, "merge", interrupt_merge)
        with pytest.raises(asyncio.CancelledError):
            await _run(ws)
    doc, job, _ = await _state(ws)
    assert doc.has_publication == (boundary != "receipt") and doc.progress < 100
    assert job.status == JobStatus.RUNNING and job.finished_at is None
    assert sum(len(call.args[0]) for call in ws.encode.await_args_list) == submitted
    assert len(_rows(ws)) == stored
    if boundary == "merged":
        assert doc.processed_images == 36

    ws.raw.unlink()
    ws.encode.reset_mock()
    ws.queue = inproc.InProcessAsyncQueue(ws.sessions, ws.engine)
    await ws.queue._recover()
    _, _, published = await _state(ws)
    await ws.queue._recover()
    ws.encode.assert_not_awaited()
    assert ws.queue._queue.empty()
    doc, job, source = await _state(ws)
    assert source.snapshot_revision == published.snapshot_revision
    if stored < count:
        assert doc.has_publication and doc.status == DocumentStatus.PAUSED
        assert job.status == JobStatus.PAUSED and job.image_checkpoint["phase"] == "image_indexing"
        assert doc.total_images == count and doc.processed_images == stored
        assert (source.chunk_count, source.event_count) == (2, 3)
        await _resume(ws)
        batches = [call.args[0] for call in ws.encode.await_args_list]
        assert len(batches) == (count - stored + 3) // 4
        assert [item["text"] for batch in batches for item in batch] == [
            f"Chapter {i}" for i in range(stored + 1, count + 1)
        ]
    await _assert_ready(ws, count, reused=stored)


async def test_pause_during_image_claim_releases_writer_before_lease_cleanup(workspace, monkeypatch):
    from sqlalchemy import select

    from sag_api.db.models.octx import OctxOperationLease
    from sag_api.services import document_images
    from sag_api.services.source_operation_service import acquire_source_processing_lease

    ws = workspace
    _figures(ws, count=1)
    save = document_images._save

    async def pause_before_claim(*args, **kwargs):
        if kwargs.get("claim"):
            async with ws.sessions() as control:
                await documents.pause_document(control, await control.get(Source, "src"), ws.doc_id)
        await save(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(document_images, "_save", pause_before_claim)
        await _run(ws)
    doc, job, _ = await _state(ws)
    assert doc.status == DocumentStatus.PAUSED and job.status == JobStatus.PAUSED
    async with ws.sessions() as reader:
        assert not list(await reader.scalars(select(OctxOperationLease)))
    async with acquire_source_processing_lease(ws.sessions, "src", ws.job_id, admission_timeout_seconds=0):
        pass
    ws.encode.assert_not_awaited()
    await _resume(ws)
    await _assert_ready(ws, 1)


async def test_pause_during_request_keeps_returned_batch_and_requires_manual_resume(workspace):
    ws = workspace
    _figures(ws)

    async def pause(batch):
        doc, job, _ = await _state(ws)
        assert doc.status == DocumentStatus.EXTRACTING and doc.processing_stage == "image_indexing"
        assert doc.has_publication and doc.processed_chunks == doc.total_chunks == 2
        assert doc.total_images == 5 and doc.processed_images == 0 and 95 <= doc.progress < 100
        assert job.status == JobStatus.RUNNING and job.finished_at is None and job.progress < 1
        async with ws.sessions() as session:
            await documents.pause_document(session, await session.get(Source, "src"), ws.doc_id)
        return _vectors(batch)

    ws.encode.side_effect = pause
    await _run(ws)
    await ws.queue._recover()
    doc, job, _ = await _state(ws)
    assert doc.status == DocumentStatus.PAUSED and job.status == JobStatus.PAUSED
    assert doc.processed_images == len(_rows(ws)) == 4 and ws.queue._queue.empty()
    ws.encode.assert_awaited_once()
    ws.encode.side_effect = _vectors
    await _resume(ws)
    assert ws.encode.await_count == 2 and len(ws.encode.await_args.args[0]) == 1
    await _assert_ready(ws, 5, reused=4)


@pytest.mark.parametrize("user_pause", [False, True])
async def test_image_maintenance_yield_respects_concurrent_user_pause(workspace, monkeypatch, user_pause):
    ws = workspace
    _figures(ws)
    advance = tasks.advance_document_images

    def request_maintenance(batch):
        ws.queue.begin_source_maintenance("src", "cleanup")
        return _vectors(batch)

    async def yield_to_maintenance(*args, **kwargs):
        try:
            await advance(*args, **kwargs)
        except inproc.JobYielded:
            if user_pause:
                async with ws.sessions() as session:
                    await documents.pause_document(session, await session.get(Source, "src"), ws.doc_id)
            raise

    monkeypatch.setattr(tasks, "advance_document_images", yield_to_maintenance)
    ws.encode.side_effect = request_maintenance
    await _run(ws)
    doc, job, _ = await _state(ws)
    assert doc.processing_stage == "image_indexing" and doc.processed_images == 4
    assert doc.status == (DocumentStatus.PAUSED if user_pause else DocumentStatus.PENDING)
    assert job.status == (JobStatus.PAUSED if user_pause else JobStatus.QUEUED)
    await ws.queue.finish_source_maintenance("src", "cleanup")
    ws.encode.side_effect = _vectors
    if user_pause:
        assert ws.queue._queue.empty()
        await _resume(ws)
    else:
        await _run(ws)
    assert [len(call.args[0]) for call in ws.encode.await_args_list] == [4, 1]
    await _assert_ready(ws, 5, reused=4)


@pytest.mark.parametrize("failure", ["missing-file", "provider-rejection", "changed-in-flight"])
async def test_partial_failure_retries_only_the_repaired_image(workspace, failure):
    ws = workspace
    _figures(ws)
    image = ws.images / "2.png"

    def reject_one(batch):
        if any(item["text"] == "Chapter 2" for item in batch):
            if failure == "changed-in-flight":
                image.write_bytes(_make_png(204, 100))
            else:
                raise AIInvalidRequestError("private-key")
        return _vectors(batch)

    if failure == "missing-file":
        image.unlink()
    else:
        ws.encode.side_effect = reject_one
    await _run(ws)
    doc, job, _ = await _state(ws)
    assert doc.status == DocumentStatus.FAILED and doc.has_publication and doc.progress < 100
    assert job.status == JobStatus.FAILED and job.progress < 1
    assert (doc.processed_images, doc.total_images, doc.failed_images) == (4, 5, 1)
    assert len(_rows(ws)) == 4
    assert "private-key" not in str((doc.error, job.error, job.image_checkpoint))
    image.write_bytes(_make_png(162, 100))
    ws.raw.unlink()
    ws.encode.reset_mock()
    ws.encode.side_effect = _vectors
    await _resume(ws, documents.reprocess_document)
    ws.encode.assert_awaited_once()
    assert [item["text"] for item in ws.encode.await_args.args[0]] == ["Chapter 2"]
    await _assert_ready(ws, 5, reused=4)


async def test_image_retry_budget_survives_last_text_attempt(workspace, monkeypatch):
    ws = workspace
    _figures(ws)
    async with ws.sessions() as session:
        (await session.get(Job, ws.job_id)).attempts = ws.settings.job_max_attempts - 1
        await session.commit()
    schedule = Mock()
    monkeypatch.setattr(ws.queue, "_schedule_retry", schedule)

    def timeout_last_batch(batch):
        if len(batch) == 1:
            raise AITransientError("timeout")
        return _vectors(batch)

    ws.encode.side_effect = timeout_last_batch
    await _run(ws)
    doc, job, _ = await _state(ws)
    assert job.status == JobStatus.QUEUED and doc.status == DocumentStatus.PENDING
    assert doc.processing_stage == "image_indexing" and doc.processed_images == 4 and job.progress >= 0.95
    schedule.assert_called_once()
    ws.encode.side_effect = _vectors
    await ws.queue._run_job(ws.job_id)
    assert ws.encode.await_count == 3 and len(ws.encode.await_args.args[0]) == 1
    await _assert_ready(ws, 5, reused=4)


@pytest.mark.parametrize("change", ["replace", "delete", "becomes-eligible", "keeps-changing"])
async def test_completion_rescans_earlier_batches_and_bounds_repairs(workspace, change):
    ws = workspace
    _figures(ws, filtered=1)
    first = ws.images / "1.png"

    def encode(batch):
        if ws.encode.await_count == 2:
            assert len(_rows(ws)) == 4
            if change == "delete":
                first.unlink()
            elif change == "becomes-eligible":
                (ws.images / "6.png").write_bytes(_make_png(166, 100))
            else:
                first.write_bytes(_make_png(211, 101))
        if ws.encode.await_count == 3 and change == "keeps-changing":
            (ws.images / "2.png").write_bytes(_make_png(212, 102))
        return _vectors(batch)

    ws.encode.side_effect = encode
    await _run(ws)
    if change in {"delete", "keeps-changing"}:
        doc, job, _ = await _state(ws)
        assert doc.status == DocumentStatus.FAILED and doc.has_publication and doc.progress < 100
        assert job.status == JobStatus.FAILED and job.progress < 1
        assert (doc.processed_images, doc.total_images) == (4, 5)
        assert doc.failed_images == int(change == "delete")
        assert ws.encode.await_count == (2 if change == "delete" else 3)
        # An old vector must not rank a missing file or a new file with different bytes.
        stale = "1.png" if change == "delete" else "2.png"
        hits = await image_vectors.search_images(
            ws.settings.effective_data_dir, [1.0, 1.0, 2.0, 3.0],
            generation=ws.settings.active_vector_generation, top_k=5,
        )
        assert len(hits) == 4 and all(stale not in hit.image_url for hit in hits)
        if change == "delete":
            first.write_bytes(_make_png(214, 105))
        ws.encode.side_effect = _vectors
        await _resume(ws, documents.reprocess_document)
    requested = [[item["text"] for item in call.args[0]] for call in ws.encode.await_args_list]
    changed = "Chapter 6" if change == "becomes-eligible" else "Chapter 1"
    assert requested[2:] == [[changed]] + ([["Chapter 2"]] if change == "keeps-changing" else [])
    reused = 4 if change in {"delete", "keeps-changing"} else 0
    await _assert_ready(ws, 6 if change == "becomes-eligible" else 5, reused=reused)
    _, job, _ = await _state(ws)
    model = image_vectors.build_multimodal_embedding_adapter(ws.settings)
    try:
        current = image_vectors.prepare_image_index(
            data_dir=ws.settings.effective_data_dir, generation=ws.settings.active_vector_generation,
            source_id="src", document_id=ws.doc_id, publication_id=job.image_checkpoint["publication_id"],
            upload_dir=ws.settings.upload_dir, markdown=ws.parsed.read_text(encoding="utf-8"), adapter=model,
            published_parent=ws.parsed.parent, expected_assets_dir=ws.images.parent.name,
        )
        assert current.scan.complete and not current.pending
    finally:
        await model.close()


async def test_resume_discards_missing_reused_row_and_keeps_other_images_searchable(workspace):
    ws = workspace
    _figures(ws)

    async def pause(batch):
        async with ws.sessions() as session:
            await documents.pause_document(session, await session.get(Source, "src"), ws.doc_id)
        return _vectors(batch)

    ws.encode.side_effect = pause
    await _run(ws)
    assert len(_rows(ws)) == 4
    (ws.images / "2.png").unlink()
    ws.encode.side_effect = _vectors
    await _resume(ws)
    doc, job, _ = await _state(ws)
    assert job.status == JobStatus.FAILED and (doc.processed_images, doc.failed_images) == (4, 1)
    assert {row["image_path"] for row in _rows(ws)} == {"1.png", "3.png", "4.png", "5.png"}
    assert [len(call.args[0]) for call in ws.encode.await_args_list] == [4, 1]


@pytest.mark.parametrize("transient", [False, True])
async def test_provider_failure_leaves_outstanding_images_distinct_from_rejections(workspace, monkeypatch, transient):
    ws = workspace
    _figures(ws, count=8)
    monkeypatch.setattr(ws.queue, "_schedule_retry", Mock())

    def provider(batch):
        if batch[0]["text"] == "Chapter 5":
            if transient:
                raise AITransientError("private-provider-message")
            raise AIError("private-provider-message", details={"failure_kind": "invalid_embedding_dimensions"})
        return _vectors(batch)

    ws.encode.side_effect = provider
    await _run(ws)
    if transient:
        for _ in range(ws.settings.job_max_attempts - 1):
            await ws.queue._run_job(ws.job_id)
    doc, job, _ = await _state(ws)
    assert doc.status == DocumentStatus.FAILED and job.status == JobStatus.FAILED
    assert (doc.processed_images, doc.total_images, doc.failed_images) == (4, 8, 0)
    assert ("重试次数" if transient else "维度") in doc.error
    assert "private-provider-message" not in str((doc.error, job.error, job.image_checkpoint))
    ws.encode.reset_mock()
    ws.encode.side_effect = _vectors
    await _resume(ws, documents.reprocess_document)
    ws.encode.assert_awaited_once()
    assert [item["text"] for item in ws.encode.await_args.args[0]] == [f"Chapter {n}" for n in range(5, 9)]
    await _assert_ready(ws, 8, reused=4)


@pytest.mark.parametrize("case", ["no-images", "filtered", "text-only"])
async def test_no_image_requests_needed(workspace, case):
    ws = workspace
    if case == "text-only":
        ws.settings.embedding_model = "text-embedding-3-small"
    elif case == "filtered":
        # No eligible images means no vectors to validate against the table's width.
        db = image_index_store._open_lancedb(ws.settings.effective_data_dir, ws.settings.active_vector_generation)
        db.create_table(image_index_store.IMAGE_TABLE_NAME, schema=image_index_store.image_table_schema(2))
    _figures(ws, count=int(case == "text-only"), filtered=int(case == "filtered"))
    await _run(ws)
    ws.encode.assert_not_awaited()
    await _assert_ready(ws, 0)


async def test_lease_lost_during_receipt_rolls_back_and_can_resume(workspace, monkeypatch):
    ws = workspace
    _figures(ws)
    lease = asyncio.Event()
    publish = documents.publish_document_result

    @asynccontextmanager
    async def processing_lease(*_args, **_kwargs):
        yield lease

    async def lose_lease(*args, **kwargs):
        accepted = await publish(*args, **kwargs)
        lease.set()
        return accepted

    with monkeypatch.context() as patch:
        patch.setattr(tasks, "acquire_source_processing_lease", processing_lease)
        patch.setattr(documents, "publish_document_result", lose_lease)
        await _run(ws)
    doc, job, source = await _state(ws)
    assert lease.is_set() and doc.status == DocumentStatus.PAUSED and not doc.has_publication
    assert job.status == JobStatus.PAUSED and job.image_checkpoint is None
    # Upload reserves the document. Only publication may add its chunks and events.
    assert (source.document_count, source.chunk_count, source.event_count) == (1, 0, 0)
    ws.encode.assert_not_awaited()
    await _resume(ws)
    await _assert_ready(ws, 5)


@pytest.mark.parametrize("change", ["lease", "delete", "generation", "endpoint"])
async def test_inflight_response_cannot_write_after_losing_ownership(workspace, monkeypatch, change):
    ws = workspace
    _figures(ws)
    lease = asyncio.Event()
    original_generation = ws.settings.active_vector_generation

    @asynccontextmanager
    async def processing_lease(*_args, **_kwargs):
        yield lease

    async def invalidate(batch):
        if change == "lease":
            lease.set()
        elif change == "delete":
            async with ws.sessions() as control:
                await documents.delete_document(control, await control.get(Source, "src"), ws.doc_id)
        elif change == "generation":
            ws.settings.active_vector_generation = uuid4().hex
        else:
            ws.settings.embedding_base_url = "https://new.example/api/v1"
        return _vectors(batch)

    monkeypatch.setattr(tasks, "acquire_source_processing_lease", processing_lease)
    ws.encode.side_effect = invalidate
    await _run(ws)
    ws.encode.assert_awaited_once()
    doc, job, _ = await _state(ws)
    assert doc.status == {"delete": DocumentStatus.DELETING, "lease": DocumentStatus.PAUSED}.get(
        change, DocumentStatus.FAILED,
    )
    assert doc.processed_images == 0 and job.status != JobStatus.SUCCEEDED
    assert _rows(ws) == []
    ws.settings.active_vector_generation = original_generation
    assert _rows(ws) == []


def test_image_target_uses_the_actual_endpoint_without_credentials():
    settings = Settings(
        _env_file=None, embedding_model="qwen3-vl-embedding",
        embedding_base_url="https://provider.example/compatible-mode/v1", embedding_api_key="private-key",
    )
    saved = vector_target(settings)
    assert "provider.example" not in str(saved) and "private-key" not in str(saved)
    settings.embedding_api_key = "rotated-key"
    settings.embedding_base_url = "https://provider.example/api/v1/"
    assert vector_target(settings) == saved
    settings.embedding_base_url = "https://provider.example/gateway/api/v1"
    assert vector_target(settings) != saved


@pytest.mark.parametrize("legacy", [False, True])
async def test_receipt_before_generation_switch_cannot_publish_a_missing_candidate(workspace, legacy):
    ws = workspace
    _figures(ws)
    ws.engine.process_document.side_effect = _lose_receipt(ws)
    with pytest.raises(asyncio.CancelledError):
        await _run(ws)
    async with ws.sessions() as session:
        doc = await session.get(Document, ws.doc_id)
        doc.sag_source_id, doc.published_operation_id = "previous-article", "previous-operation"
        if legacy:
            job = await session.get(Job, ws.job_id)
            job.payload = {k: v for k, v in job.payload.items() if k != "vector_target"}
        await session.commit()
    ws.settings.active_vector_generation = uuid4().hex
    await ws.queue._recover()
    doc, job, _ = await _state(ws)
    assert job.status == JobStatus.PAUSED and not job.image_checkpoint
    assert doc.status == DocumentStatus.PAUSED and doc.has_publication
    async with ws.sessions() as session:
        previous = await session.get(Document, ws.doc_id)
        assert previous.sag_source_id == "previous-article"
        assert previous.published_operation_id == "previous-operation"
    ws.encode.assert_not_awaited()


async def test_invalid_receipt_does_not_leave_a_live_document_with_a_failed_job(workspace):
    ws = workspace
    _figures(ws)
    extract = ws.engine.process_document.side_effect

    async def invalid_receipt(*args, **kwargs):
        result = await extract(*args, **kwargs)
        return result.model_copy(update={"request_digest": "a" * 64})

    ws.engine.process_document.side_effect = invalid_receipt
    await _run(ws)
    doc, job, _ = await _state(ws)
    assert job.status == JobStatus.FAILED and doc.status == DocumentStatus.FAILED
    assert not doc.has_publication and not job.image_checkpoint
    ws.encode.assert_not_awaited()


async def test_recovery_finishes_stale_row_cleanup_under_the_worker_lease(workspace, monkeypatch):
    ws = workspace
    _figures(ws, count=1)
    write = image_vectors.write_image_plan

    async def interrupted(**kwargs):
        await write(**kwargs)
        row, = _rows(ws)
        table = image_index_store._open_image_table(
            ws.settings.effective_data_dir, ws.settings.active_vector_generation,
        )
        table.add([{**row, "image_path": "old.png", "image_url": row["image_url"].replace("1.png", "old.png")}])
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(image_vectors, "write_image_plan", interrupted)
        with pytest.raises(asyncio.CancelledError):
            await _run(ws)
    await ws.queue._recover()
    doc, job, _ = await _state(ws)
    assert doc.progress == 99 and job.status == JobStatus.PAUSED and len(_rows(ws)) == 2
    await _resume(ws)
    ws.encode.assert_awaited_once()
    await _assert_ready(ws, 1, reused=1)


async def test_startup_publishes_text_and_registers_one_graph_refresh_before_images(workspace):
    ws = workspace
    _figures(ws)
    async with ws.sessions() as session:
        session.add(User(email="reader@example.test", password_hash="test-only"))
        await session.commit()
    ws.engine.process_document.side_effect = _lose_receipt(ws)
    with pytest.raises(asyncio.CancelledError):
        await _run(ws)
    await ws.queue._recover()
    await ws.queue._recover()
    async with ws.sessions() as session:
        dirty = (await session.scalars(select(UniverseDirtySource))).one()
        assert dirty.source_id == "src" and dirty.revision == 1
        queued = (await session.scalars(select(Job).where(Job.id != ws.job_id))).one()
        assert queued.status == JobStatus.QUEUED
    ws.encode.assert_not_awaited()
