"""Exercise confirmed rebuilds through HTTP, the normal worker and isolated LanceDB storage."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aimlab.sag.exceptions import AIInvalidRequestError, AITransientError
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.core.config import Settings
from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user, get_engine_manager, get_job_queue
from sag_api.db.base import Base
from sag_api.db.models import Document, Job, Setting, Source
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.jobs.inproc import InProcessAsyncQueue
from sag_api.sag import image_index_store, image_vectors
from sag_api.sag.embedding_adapters import DashScopeEmbeddingAdapter
from sag_api.services import embedding_reset as reset
from sag_api.services.document_images import image_checkpoint, vector_target
from sag_api.services.source_operation_service import acquire_source_processing_lease
from tests.test_image_vectors import _make_png

_PATH = "/api/v1/system/model-config/embedding/reset"
_IMAGES = {"scope": "images_only", "target": {}}
_VECTOR = [0.5, 0.5, 0.5, 0.5]


@pytest.fixture
async def workspace(tmp_path, monkeypatch):
    from sag_api.main import create_app

    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'app.db'}")
    async with db.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db, expire_on_commit=False)
    settings = Settings(
        _env_file=None, data_dir=str(tmp_path / "engine"), upload_dir=str(tmp_path / "uploads"),
        active_vector_generation=uuid4().hex, embedding_model="qwen3-vl-embedding",
        embedding_dimensions=4, embedding_api_key="private-key",
        embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    monkeypatch.setattr(reset, "SessionLocal", sessions)
    monkeypatch.setattr(reset, "settings", settings)
    monkeypatch.setattr(reset.settings_service, "_settings", settings)
    probe = AsyncMock(return_value={"ok": True, "dimensions": 4})
    monkeypatch.setattr(reset, "probe_embedding_connection", probe)
    encode = AsyncMock(side_effect=lambda batch: [_VECTOR for _ in batch])
    monkeypatch.setattr(DashScopeEmbeddingAdapter, "batch_generate_multimodal", encode)

    async def apply_settings(_target, *, reset_engines, publish):
        await publish()

    manager = SimpleNamespace(
        settings=settings, get_document_markdown=AsyncMock(side_effect=AssertionError("unexpected SAG read")),
        count_source_vectors=AsyncMock(return_value=2), rebuild_source_vectors=AsyncMock(return_value={"chunks": 1}),
        verify_source_vectors=AsyncMock(), apply_settings=AsyncMock(side_effect=apply_settings),
        discard_vector_generation=AsyncMock(),
    )
    raw = tmp_path / "uploads" / "src" / "doc_报告 (第1版).pdf"
    parsed = raw.with_name(raw.name + ".parsed.v1.md")
    assets = parsed.with_suffix(".assets")
    image = assets / "images" / "1.png"
    image.parent.mkdir(parents=True)
    image.write_bytes(_make_png(160, 100))
    image.with_name("2.png").write_bytes(_make_png(200, 150))
    parsed.write_text(
        f"## Motor\n![A](<{assets.name}/images/1.png>)\n图1. 转子\n\n"
        f'<table><tr><td><img src="{assets.name}/images/2.png" alt="B"></td></tr></table>',
        encoding="utf-8",
    )
    # No original PDF or engine content is needed for either image path.
    async with sessions() as session:
        session.add(Source(id="src", name="Manual", sag_source_config_id="cfg", snapshot_revision=17))
        await session.flush()
        session.add(Document(
            id="doc", source_id="src", sag_source_id="article", published_operation_id="op",
            status=DocumentStatus.READY, filename=raw.name, storage_path=str(raw), vector_identity={"legacy": True},
        ))
        await session.flush()
        session.add(Job(
            type=JobType.PROCESS_DOCUMENT, status=JobStatus.SUCCEEDED, source_id="src", document_id="doc",
            payload={"parsed_artifact": {"path": str(parsed)}, "process_request": {"context": {"operation_id": "op"}}},
        ))
        await session.commit()

    async def session_dependency():
        async with sessions() as session:
            yield session

    queue = SimpleNamespace(enqueue_durably=AsyncMock())
    app = create_app()
    app.dependency_overrides.update({
        get_current_user: lambda: SimpleNamespace(id="user"), get_job_queue: lambda: queue,
        get_session: session_dependency, get_engine_manager: lambda: manager,
    })
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            yield SimpleNamespace(
                sessions=sessions, manager=manager, settings=settings, worker=InProcessAsyncQueue(sessions, manager),
                client=client, image=image, parsed=parsed, encode=encode, probe=probe,
            )
    finally:
        await db.dispose()


async def _enqueue(ws, body=_IMAGES):
    preview = await ws.client.post(f"{_PATH}/preview", json=body)
    preview.raise_for_status()
    token = preview.json()["confirmation_token"]
    queued = await ws.client.post(_PATH, json={**body, "confirmation_token": token})
    assert queued.status_code == 202
    return queued.json()["id"]


async def _run(ws, body=_IMAGES):
    job_id = await _enqueue(ws, body)
    await ws.worker._run_job(job_id)
    status = (await ws.client.get(_PATH)).json()
    assert status["id"] == job_id and "private-key" not in str(status)
    async with ws.sessions() as session:
        assert await reset.pending_target(session) is None
    return status


async def _unfinished_publication(ws, *, paused=False):
    async with ws.sessions() as session:
        doc = await session.get(Document, "doc")
        job = await session.scalar(select(Job).where(Job.type == JobType.PROCESS_DOCUMENT))
        doc.status = DocumentStatus.PAUSED if paused else DocumentStatus.FAILED
        doc.processing_stage = "image_indexing"
        job.status = JobStatus.PAUSED if paused else JobStatus.FAILED
        job.payload = {
            **job.payload, "control_revision": doc.control_revision,
            "process_request": {
                "context": {"operation_id": "op"},
                "source": {"descriptor": {"data_source_id": "cfg", "source_id": "article"}},
            },
        }
        job.image_checkpoint = image_checkpoint(job, "op", "article", vector_target(ws.settings))
        await session.commit()
        return job.id


async def test_images_only_uses_published_inputs_and_repairs_only_changed_images(workspace):
    ws = workspace
    generation = ws.settings.active_vector_generation
    first = await _run(ws)
    assert first["status"] == "succeeded" and first["completed_documents"] == 1
    assert first["scope"] == "images_only" and first["image_references"] == first["image_indexed"] == 2
    assert first["image_pending"] == first["image_reused"] == first["image_failed"] == 0
    batch = ws.encode.await_args.args[0]
    assert len(batch) == 2 and all(item["image"].startswith("data:image/png;base64,") for item in batch)
    assert [item["text"] for item in batch] == ["Motor 图1. 转子", "Motor B"]
    ws.encode.reset_mock()
    second = await _run(ws)
    assert second["image_reused"] == 2 and second["image_pending"] == second["image_indexed"] == 0
    ws.encode.assert_not_awaited()
    ws.image.write_bytes(_make_png(180, 120))
    repaired = await _run(ws)
    assert repaired["image_reused"] == repaired["image_indexed"] == 1
    assert len(ws.encode.await_args.args[0]) == 1
    ws.parsed.write_text(ws.parsed.read_text(encoding="utf-8").replace("转子", "定子"), encoding="utf-8")
    ws.settings.embedding_api_key = "rotated"
    changed = await _run(ws)
    assert changed["image_reused"] == changed["image_indexed"] == 1
    assert [item["text"] for item in ws.encode.await_args.args[0]] == ["Motor 图1. 定子"]
    assert ws.settings.active_vector_generation == generation
    data_dir = ws.settings.effective_data_dir
    assert image_vectors._open_image_table(data_dir, generation).count_rows() == 2
    assert image_vectors._open_image_table(data_dir) is None
    ws.probe.assert_not_awaited()
    for method in ("count_source_vectors", "rebuild_source_vectors", "verify_source_vectors",
                   "apply_settings", "discard_vector_generation", "get_document_markdown"):
        getattr(ws.manager, method).assert_not_awaited()
    async with ws.sessions() as session:
        assert (await session.get(Source, "src")).snapshot_revision == 17
        assert (await session.get(Document, "doc")).vector_identity == {"legacy": True}
        assert await session.scalar(select(Setting)) is None


async def test_image_confirmation_binds_scope_generation_and_input_without_remote_calls(workspace):
    ws = workspace
    api = ws.client
    preview = (await api.post(f"{_PATH}/preview", json=_IMAGES)).json()
    assert preview["image_pending"] == 2
    body = {**_IMAGES, "confirmation_token": preview["confirmation_token"]}
    assert (await api.post(_PATH, json={**body, "scope": "all"})).status_code == 409
    generation = ws.settings.active_vector_generation
    ws.settings.active_vector_generation = uuid4().hex
    assert (await api.post(_PATH, json=body)).status_code == 409
    ws.settings.active_vector_generation = generation
    ws.parsed.write_text("# changed", encoding="utf-8")
    assert (await api.post(_PATH, json=body)).status_code == 409
    dirty = {**_IMAGES, "target": {"embedding_api_key": "replacement"}}
    assert (await api.post(f"{_PATH}/preview", json=dirty)).status_code == 400
    ws.settings.embedding_model = "text-only"
    assert (await api.post(f"{_PATH}/preview", json=_IMAGES)).status_code == 400
    ws.probe.assert_not_awaited()
    ws.encode.assert_not_awaited()
    assert not image_index_store._lancedb_dir(ws.settings.effective_data_dir, generation).exists()


async def test_incompatible_fixed_size_image_table_refuses_billable_repair(workspace):
    ws = workspace
    db = image_index_store._open_lancedb(ws.settings.effective_data_dir, ws.settings.active_vector_generation)
    db.create_table(image_index_store.IMAGE_TABLE_NAME, schema=image_index_store.image_table_schema(8))
    preview = await ws.client.post(f"{_PATH}/preview", json=_IMAGES)
    assert preview.status_code == 409 and "全部向量" in preview.json()["error"]["message"]
    ws.encode.assert_not_awaited()
    ws.probe.assert_not_awaited()


async def test_batch_rejection_merges_only_good_images_and_retries_remaining(workspace):
    ws = workspace
    job_id = await _unfinished_publication(ws)

    def reject_one(batch):
        if any(item["text"].endswith(" B") for item in batch):
            raise AIInvalidRequestError("private-key")
        return [_VECTOR for _ in batch]

    ws.encode.side_effect = reject_one
    result = await _run(ws)
    assert result["status"] == "succeeded"
    assert result["image_indexed"] == result["image_failed"] == 1
    assert result["image_failures"][0]["error_type"] == "InvalidImageEmbedding"
    assert ws.encode.await_count == 3
    async with ws.sessions() as session:
        assert (await session.get(Job, job_id)).status == JobStatus.FAILED
        assert (await session.get(Document, "doc")).status == DocumentStatus.FAILED
    ws.encode.side_effect = lambda batch: [_VECTOR for _ in batch]
    retry = await _run(ws)
    assert retry["image_indexed"] == retry["image_reused"] == 1 and retry["image_failed"] == 0
    async with ws.sessions() as session:
        job, doc = await session.get(Job, job_id), await session.get(Document, "doc")
        assert job.status == JobStatus.SUCCEEDED and job.finished_at and job.image_checkpoint["phase"] == "completed"
        assert doc.status == DocumentStatus.READY and doc.progress == 100 and doc.processed_images == 2
        assert doc.vector_identity == {"legacy": True}
    ws.image.unlink()
    incomplete = await _run(ws)
    assert incomplete["image_total"] == 2 and incomplete["image_failed"] == 1 and incomplete["image_reused"] == 1
    table = image_vectors._open_image_table(ws.settings.effective_data_dir, ws.settings.active_vector_generation)
    assert table.count_rows() == 2


async def test_old_paused_image_checkpoint_still_blocks_schema_repair(workspace):
    from sag_api.services import vector_schema

    ws = workspace
    await _unfinished_publication(ws, paused=True)
    async with ws.sessions() as session:
        doc = await session.get(Document, "doc")
        doc.control_revision += 1
        await session.commit()
        assert await vector_schema._writer_active(session, None)


@pytest.mark.parametrize("fail", [False, True])
async def test_same_model_full_rebuild_checks_images_before_publication(workspace, fail):
    ws = workspace
    job_id = await _unfinished_publication(ws, paused=True)
    previous = ws.settings.active_vector_generation
    # An old image table can have the wrong width even with this model selected.
    db = image_index_store._open_lancedb(ws.settings.effective_data_dir, previous)
    db.create_table("document_images", schema=image_index_store.image_table_schema(8))
    if fail:
        ws.encode.side_effect = RuntimeError("private-key")
    result = await _run(ws, {"target": {}})
    assert result["scope"] == "all" and result["status"] == ("failed" if fail else "succeeded")
    assert ws.settings.active_vector_generation == (previous if fail else result["id"])
    assert ws.manager.discard_vector_generation.await_args.args[0] == (result["id"] if fail else previous)
    ws.manager.rebuild_source_vectors.assert_awaited_once()
    ws.probe.assert_awaited_once()
    async with ws.sessions() as session:
        job, doc = await session.get(Job, job_id), await session.get(Document, "doc")
        assert doc.status == DocumentStatus.PAUSED and job.status == JobStatus.PAUSED
        assert job.finished_at is None and job.image_checkpoint["target"] == vector_target(ws.settings)
        assert doc.progress < 100 and doc.processed_images == (None if fail else 2)
    if fail:
        assert result["image_failed"] == 2
        ws.manager.apply_settings.assert_not_awaited()
    else:
        assert result["image_indexed"] == 2
        ws.manager.verify_source_vectors.assert_awaited_once()
        ws.manager.apply_settings.assert_awaited_once()


@pytest.mark.parametrize("changed", ["publication", "revision", "generation"])
async def test_publication_change_during_encoding_prevents_stale_writes(workspace, changed):
    ws = workspace
    generation = ws.settings.active_vector_generation

    async def change_publication(batch):
        if changed == "generation":
            ws.settings.active_vector_generation = uuid4().hex
        else:
            async with ws.sessions() as session:
                doc = await session.get(Document, "doc")
                if changed == "revision":
                    doc.control_revision += 1
                else:
                    doc.sag_source_id = "replacement"
                await session.commit()
        return [_VECTOR for _ in batch]

    ws.encode.side_effect = change_publication
    result = await _run(ws)
    assert result["status"] == "failed" and result["failed_stage"] == "images"
    assert image_vectors._open_image_table(ws.settings.effective_data_dir, generation) is None
    ws.manager.discard_vector_generation.assert_not_awaited()


async def test_resume_after_merge_before_checkpoint_reuses_durable_rows(workspace, monkeypatch):
    ws = workspace
    job_id = await _enqueue(ws)
    original = image_vectors.write_image_plan

    async def interrupt(**kwargs):
        kwargs["on_progress"] = AsyncMock(side_effect=asyncio.CancelledError)
        await original(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(image_vectors, "write_image_plan", interrupt)
        with pytest.raises(asyncio.CancelledError):
            await ws.worker._run_job(job_id)
    async with ws.sessions() as session:
        job = await session.get(Job, job_id)
        assert job.payload["stage"] == "images" and job.payload["image_indexed"] == 0
        job.status = JobStatus.QUEUED
        await session.commit()
    await ws.worker._run_job(job_id)
    status = (await ws.client.get(_PATH)).json()
    assert status["status"] == "succeeded" and status["image_indexed"] == 2 and status["image_reused"] == 0
    ws.encode.assert_awaited_once()


@pytest.mark.parametrize("images_only", [False, True])
async def test_transient_image_failure_resumes_verified_batches_in_place(workspace, monkeypatch, images_only):
    ws = workspace
    previous = ws.settings.active_vector_generation
    resume = Mock(wraps=reset.resume_image_generation)
    monkeypatch.setattr(reset, "resume_image_generation", resume)
    if images_only:
        await _run(ws)
        ws.encode.reset_mock()
    reused = 2 if images_only else 0
    with ws.parsed.open("a", encoding="utf-8") as markdown:
        for index in range(3, 6 + reused):
            image = ws.image.with_name(f"{index}.png")
            image.write_bytes(_make_png(200, 100 + index))
            markdown.write(f"\n![{index}](<{ws.parsed.with_suffix('.assets').name}/images/{image.name}>)\n")

    retry = Mock()
    monkeypatch.setattr(ws.worker, "_schedule_retry", retry)
    ws.encode.side_effect = [[_VECTOR] * 4, AITransientError("private-key"), [_VECTOR]]
    job_id = await _enqueue(ws, _IMAGES if images_only else {"target": {}})
    await ws.worker._run_job(job_id)
    retry.assert_called_once()
    interim = (await ws.client.get(_PATH)).json()
    assert interim["status"] == "queued" and "private-key" not in str(interim)
    assert interim["image_indexed"] == 4 and interim["image_reused"] == reused
    assert interim["image_pending"] == 1 and interim["completed_documents"] == 0
    resume.assert_not_called()
    assert ws.settings.active_vector_generation == previous
    ws.manager.discard_vector_generation.assert_not_awaited()
    async with ws.sessions() as session:
        assert (await reset.pending_target(session)).value["job_id"] == job_id

    await ws.worker._run_job(job_id)
    result = (await ws.client.get(_PATH)).json()
    assert result["status"] == "succeeded" and result["completed_documents"] == 1
    assert result["image_indexed"] == 5 and result["image_reused"] == reused
    assert result["image_pending"] == result["image_failed"] == 0
    assert [len(call.args[0]) for call in ws.encode.await_args_list] == [4, 1, 1]
    assert ws.encode.await_args_list[1] == ws.encode.await_args_list[2]
    assert ws.manager.rebuild_source_vectors.await_count == (0 if images_only else 1)
    if images_only:
        resume.assert_not_called()
    else:
        resume.assert_called_once()
        assert resume.call_args.args[1] == job_id
    assert ws.settings.active_vector_generation == (previous if images_only else job_id)
    table = image_vectors._open_image_table(ws.settings.effective_data_dir, ws.settings.active_vector_generation)
    assert table.count_rows() == 5 + reused


@pytest.mark.parametrize("timeout", [False, True], ids=["missing-rows", "temporary-read-error"])
async def test_full_rebuild_requires_a_complete_final_image_scan(workspace, monkeypatch, timeout):
    ws = workspace
    previous = ws.settings.active_vector_generation
    original = image_index_store.ImageIndex.reusable_fingerprints

    def scan(*args, **kwargs):
        if ws.encode.await_count:
            if timeout:
                raise TimeoutError("private-key")
            return {}
        return original(*args, **kwargs)

    retry = Mock()
    monkeypatch.setattr(ws.worker, "_schedule_retry", retry)
    job_id = await _enqueue(ws, {"target": {}})
    with monkeypatch.context() as patch:
        patch.setattr(image_index_store.ImageIndex, "reusable_fingerprints", scan)
        await ws.worker._run_job(job_id)
    status = (await ws.client.get(_PATH)).json()
    assert ws.settings.active_vector_generation == previous and "private-key" not in str(status)
    ws.manager.apply_settings.assert_not_awaited()
    if timeout:
        assert status["status"] == "queued"
        retry.assert_called_once()
        ws.manager.discard_vector_generation.assert_not_awaited()
        await ws.worker._run_job(job_id)
        assert (await ws.client.get(_PATH)).json()["status"] == "succeeded"
        assert ws.settings.active_vector_generation == job_id
    else:
        retry.assert_not_called()
        assert status["status"] == "failed" and status["failed_stage"] == "verifying"
        assert ws.manager.discard_vector_generation.await_args.args[0] == job_id
    ws.manager.rebuild_source_vectors.assert_awaited_once()
    ws.encode.assert_awaited_once()


async def test_missing_published_artifacts_cannot_authorize_an_empty_index(workspace):
    ws = workspace
    previous = ws.settings.active_vector_generation
    ws.parsed.unlink()
    ws.image.unlink()
    ws.image.with_name("2.png").unlink()
    ws.image.parent.rmdir()
    ws.manager.get_document_markdown = AsyncMock(return_value="# Truncated SAG text")
    partial = await _run(ws)
    assert partial["image_failures"][0]["error_type"] == "IncompleteImageArtifacts"
    full = await _run(ws, {"target": {}})
    assert full["status"] == "failed" and ws.settings.active_vector_generation == previous
    ws.manager.rebuild_source_vectors.assert_not_awaited()
    ws.encode.assert_not_awaited()


async def test_reset_drains_post_publication_image_writer_before_scanning(workspace, monkeypatch):
    ws = workspace
    job_id = await _enqueue(ws)
    started = asyncio.Event()
    drain = reset.settings_service.wait_for_embedding_writers

    async def wait_for_writers(sessions):
        started.set()
        await drain(sessions)

    monkeypatch.setattr(reset.settings_service, "wait_for_embedding_writers", wait_for_writers)
    async with acquire_source_processing_lease(ws.sessions, "src", "published"):
        worker = asyncio.create_task(ws.worker._run_job(job_id))
        await asyncio.wait_for(started.wait(), timeout=3)
        assert (await ws.client.get(_PATH)).json()["stage"] == "waiting"
        ws.encode.assert_not_awaited()
    await asyncio.wait_for(worker, timeout=10)
    ws.encode.assert_awaited_once()
