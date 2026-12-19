"""Exercise confirmed rebuilds through HTTP, the normal worker and isolated LanceDB storage."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from zleap.sag.exceptions import AIInvalidRequestError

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
from sag_api.services.image_rebuild import sync_published_images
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


async def _run(ws, body=_IMAGES):
    preview = await ws.client.post(f"{_PATH}/preview", json=body)
    preview.raise_for_status()
    token = preview.json()["confirmation_token"]
    queued = await ws.client.post(_PATH, json={**body, "confirmation_token": token})
    assert queued.status_code == 202
    await ws.worker._run_job(queued.json()["id"])
    status = (await ws.client.get(_PATH)).json()
    assert status["id"] == queued.json()["id"] and "private-key" not in str(status)
    async with ws.sessions() as session:
        assert await reset.pending_target(session) is None
    return status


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
    ws.encode.side_effect = lambda batch: [_VECTOR for _ in batch]
    retry = await _run(ws)
    assert retry["image_indexed"] == retry["image_reused"] == 1 and retry["image_failed"] == 0
    ws.image.unlink()
    incomplete = await _run(ws)
    assert incomplete["image_failed"] == 1 and incomplete["image_reused"] == 1
    table = image_vectors._open_image_table(ws.settings.effective_data_dir, ws.settings.active_vector_generation)
    assert table.count_rows() == 2


@pytest.mark.parametrize("fail", [False, True])
async def test_same_model_full_rebuild_checks_images_before_publication(workspace, fail):
    ws = workspace
    previous = ws.settings.active_vector_generation
    if fail:
        ws.encode.side_effect = RuntimeError("private-key")
    result = await _run(ws, {"target": {}})
    assert result["scope"] == "all" and result["status"] == ("failed" if fail else "succeeded")
    assert ws.settings.active_vector_generation == (previous if fail else result["id"])
    assert ws.manager.discard_vector_generation.await_args.args[0] == (result["id"] if fail else previous)
    ws.manager.rebuild_source_vectors.assert_awaited_once()
    ws.probe.assert_awaited_once()
    if fail:
        assert result["image_failed"] == 2
        ws.manager.apply_settings.assert_not_awaited()
    else:
        assert result["image_indexed"] == 2
        ws.manager.verify_source_vectors.assert_awaited_once()
        ws.manager.apply_settings.assert_awaited_once()


async def test_publication_change_during_encoding_prevents_stale_writes(workspace):
    ws = workspace

    async def change_publication(batch):
        async with ws.sessions() as session:
            (await session.get(Document, "doc")).sag_source_id = "replacement"
            await session.commit()
        return [_VECTOR for _ in batch]

    ws.encode.side_effect = change_publication
    result = await _run(ws)
    assert result["status"] == "failed" and result["failed_stage"] == "images"
    assert image_vectors._open_image_table(ws.settings.effective_data_dir, ws.settings.active_vector_generation) is None
    ws.manager.discard_vector_generation.assert_not_awaited()


async def test_resume_after_merge_before_checkpoint_reuses_durable_rows(workspace, monkeypatch):
    ws = workspace
    token = (await ws.client.post(f"{_PATH}/preview", json=_IMAGES)).json()["confirmation_token"]
    job_id = (await ws.client.post(_PATH, json={**_IMAGES, "confirmation_token": token})).json()["id"]
    original = image_vectors.write_image_plan

    async def interrupt(**kwargs):
        await original(**kwargs)
        raise asyncio.CancelledError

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


async def test_newly_published_document_indexes_original_markdown_and_preserves_rows_on_loss(workspace):
    ws = workspace
    async with ws.sessions() as session:
        source = await session.get(Source, "src")
        doc = await session.get(Document, "doc")
        await sync_published_images(session, ws.manager, source, doc, ws.settings)
        ws.manager.get_document_markdown.assert_not_awaited()
        ws.image.unlink()
        with pytest.raises(image_vectors.ImageIndexError):
            await sync_published_images(session, ws.manager, source, doc, ws.settings)
    table = image_vectors._open_image_table(ws.settings.effective_data_dir, ws.settings.active_vector_generation)
    assert table.count_rows() == 2
    ws.encode.assert_awaited_once()


async def test_reset_drains_post_publication_image_writer_before_scanning(workspace):
    ws = workspace
    async with acquire_source_processing_lease(ws.sessions, "src", "published") as lost:
        drain = asyncio.create_task(reset.settings_service.wait_for_embedding_writers(ws.sessions))
        async with ws.sessions() as session:
            source = await session.get(Source, "src")
            doc = await session.get(Document, "doc")
            await sync_published_images(session, ws.manager, source, doc, ws.settings, lease_lost=lost)
        assert not drain.done()
    await asyncio.wait_for(drain, timeout=3)
    ws.encode.assert_awaited_once()
