"""A probed draft is confirmed once; a partially written index never becomes active."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aimlab.sag.exceptions import StorageError
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.core.config import Settings
from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user, get_engine_manager, get_job_queue
from sag_api.core.errors import ConfigurationError
from sag_api.db.base import Base
from sag_api.db.models import Document, Job, Setting, Source
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.jobs.inproc import InProcessAsyncQueue
from sag_api.jobs.tasks import TASK_HANDLERS
from sag_api.sag import EngineManager, vector_reset
from sag_api.services import document_images
from sag_api.services import embedding_reset as reset


def test_reset_requires_a_replacement_key_when_switching_embedding_origins(monkeypatch):
    stock = Settings(
        _env_file=None, embedding_api_key="saved-key", embedding_base_url="https://old.invalid/v1",
    )
    monkeypatch.setattr(reset, "settings", stock)
    patch = {"embedding_base_url": "https://new.invalid/v1"}
    with pytest.raises(ConfigurationError):
        reset._target_settings(patch)
    target = reset._target_settings({**patch, "embedding_api_key": "replacement-key"})
    assert target.effective_embedding_api_key == "replacement-key"


@pytest.mark.parametrize("fail_build", [False, True], ids=["publish", "failed-batch"])
async def test_reset_probes_before_confirmation_and_only_publishes_complete_vectors(tmp_path, monkeypatch, fail_build):
    from sag_api.main import create_app

    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reset.db'}")
    async with db.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db, expire_on_commit=False)
    monkeypatch.setattr(reset, "SessionLocal", sessions)
    stock = Settings(_env_file=None, embedding_model="original", embedding_dimensions=2)
    monkeypatch.setattr(reset, "settings", stock)
    monkeypatch.setattr(reset.settings_service, "_settings", stock)
    connection_probe = AsyncMock(return_value={"ok": False, "message": "Connection unavailable"})
    monkeypatch.setattr(reset, "probe_embedding_connection", connection_probe)
    reconcile = AsyncMock(wraps=document_images.reconcile_rebuilt_images)
    monkeypatch.setattr(document_images, "reconcile_rebuilt_images", reconcile)
    extraction = {"model": "extraction-v1", "provider": "test"}
    old_identity = {"model": "original", "provider": "test", "dimensions": 2}
    async with sessions() as session:
        source = Source(id="source", name="Publications", sag_source_config_id="source-config")
        session.add(source)
        await session.flush()
        session.add_all([
            Document(id=name, source_id=source.id, sag_source_id=name, status=DocumentStatus.READY,
                     filename=name, storage_path="missing", vector_identity=identity, extraction_model=extraction)
            for name, identity in [("known", old_identity), ("historical", None)]
        ])
        await session.commit()

    async def session_dependency():
        async with sessions() as session:
            yield session

    queue = SimpleNamespace(enqueue_durably=AsyncMock())
    app = create_app()
    app.dependency_overrides.update({
        get_session: session_dependency, get_current_user: lambda: SimpleNamespace(id="user"),
        get_job_queue: lambda: queue, get_engine_manager: lambda: SimpleNamespace(settings=stock),
    })
    path = "/api/v1/system/model-config/embedding/reset"
    target = {"embedding_model": "next", "embedding_dimensions": 4, "embedding_api_key": "pending-secret"}
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
            failed = await client.post(path + "/preview", json={"target": target})
            assert failed.status_code == 400
            assert (await client.get(path)).json() is None
            connection_probe.return_value = {"ok": True, "dimensions": 4}
            preview = (await client.post(path + "/preview", json={"target": target})).json()
            assert "pending-secret" not in str(preview)
            assert {row["model"] for row in preview["distribution"]} == {"original", None}
            assert preview["document_count"] == 2 and preview["target"]["dimensions"] == 4
            token = preview["confirmation_token"]
            changed = await client.post(path, json={"target": {**target, "embedding_dimensions": 3},
                                                    "confirmation_token": token})
            assert changed.status_code == 409
            changed_url = await client.post(
                path,
                json={
                    "target": {**target, "embedding_base_url": "https://other-endpoint.invalid/v1"},
                    "confirmation_token": token,
                },
            )
            assert changed_url.status_code == 409
            body = {"target": target, "confirmation_token": token}
            connection_probe.reset_mock()
            with monkeypatch.context() as patch:
                patch.setattr(stock, "active_vector_generation", "a" * 32)
                assert (await client.post(path, json=body)).status_code == 409
            accepted = await client.post(path, json=body)
            assert accepted.status_code == 202
            job_id = accepted.json()["id"]
            assert (await client.post(path, json=body)).json()["id"] == job_id
            queue.enqueue_durably.assert_awaited_once_with(job_id)

            async def rebuild(source, inputs, config, generation, checkpoint, on_checkpoint):
                assert sorted(inputs) == ["historical", "known"] and generation == job_id
                assert config.embedding_model == "next" and stock.embedding_model == "original"
                await on_checkpoint({"completed_vectors": 2})
                progress = (await client.get(path)).json()
                assert (progress["current_source"], progress["completed_vectors"], progress["total_vectors"]) == (
                    source.name, 2, 4,
                )
                if fail_build:
                    raise ValueError("upstream echoed pending-secret")
                return {"chunks": 2}

            async def apply_settings(_target, *, reset_engines, publish):
                assert reset_engines
                await publish()

            async def verify(source, inputs, _target, _generation):
                assert source.id == "source" and set(inputs) == {"known", "historical"}
                async with sessions() as mutations:
                    removed = await mutations.get(Document, "known")
                    removed.status = DocumentStatus.DELETING
                    mutations.add(Source(name="Empty", sag_source_config_id="created-during-build"))
                    await mutations.commit()

            manager = SimpleNamespace(settings=stock, count_source_vectors=AsyncMock(return_value=4),
                                      rebuild_source_vectors=rebuild, verify_source_vectors=verify,
                                      apply_settings=apply_settings,
                                      discard_vector_generation=AsyncMock())
            worker = InProcessAsyncQueue(sessions, manager)
            retry = Mock()
            monkeypatch.setattr(worker, "_schedule_retry", retry)
            sync_handler = AsyncMock()
            monkeypatch.setitem(TASK_HANDLERS, JobType.SYNC_SOURCE, sync_handler)
            async with sessions() as session:
                job = await session.get(Job, job_id)
                assert "pending-secret" not in str(job.payload)
                writer = Job(type=JobType.SYNC_SOURCE, source_id="source")
                session.add(writer)
                await session.commit()
            await worker._run_job(writer.id)
            sync_handler.assert_not_awaited()
            retry.assert_called_once()
            await worker._run_job(job_id)
            await worker._run_job(writer.id)
            sync_handler.assert_awaited_once()
            result = (await client.get(path)).json()
            assert "pending-secret" not in str(result)
            assert result["id"] == job_id
            assert result["status"] == ("failed" if fail_build else "succeeded")
            assert stock.active_vector_generation == (None if fail_build else job_id)

            replay = await client.post(path, json=body)
            assert replay.status_code == 202
            assert replay.json() == result
            assert (await client.post(path, json={**body, "scope": "images_only"})).status_code == 409
            other_target = {**target, "embedding_model": "other"}
            assert (await client.post(path, json={**body, "target": other_target})).status_code == 409
            app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="other")
            assert (await client.post(path, json=body)).status_code == 409
            queue.enqueue_durably.assert_awaited_once_with(job_id)
            connection_probe.assert_not_awaited()

            manager.discard_vector_generation.assert_awaited_once()
            assert manager.discard_vector_generation.await_args.args[0] == (job_id if fail_build else None)
            async with sessions() as session:
                assert await session.scalar(select(Setting.id).where(Setting.scope == "embedding_reset")) is None
                documents = list((await session.scalars(select(Document).order_by(Document.id))).all())
                assert all(doc.extraction_model == extraction and doc.sag_source_id == doc.id for doc in documents)
                if fail_build:
                    reconcile.assert_not_awaited()
                    assert [doc.vector_identity for doc in documents] == [None, old_identity]
                    assert result["failed_stage"] == "building"
                else:
                    reconcile.assert_awaited_once()
                    coverage = reconcile.await_args.kwargs
                    assert coverage["full_reset"] and coverage["target"].active_vector_generation == job_id
                    assert coverage["publications"] == {"historical": ("source", "historical", None)}
                    assert coverage["plans"] == {}
                    assert documents[0].vector_identity["model"] == "next"
                    assert documents[1].status == DocumentStatus.DELETING
                    assert documents[1].vector_identity == old_identity
                    assert result["completed_vectors"] == result["total_vectors"] == 4
    finally:
        await db.dispose()


@pytest.mark.parametrize("retryable", [True, False])
async def test_reset_retains_candidate_only_until_validation_retries_exhausted(tmp_path, monkeypatch, retryable):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'queue.db'}")
    sessions = async_sessionmaker(db, expire_on_commit=False)
    stock = Settings(_env_file=None, data_dir=str(tmp_path), embedding_model="local/test", job_max_attempts=2)
    manager = EngineManager(stock)
    queue = InProcessAsyncQueue(sessions, manager)
    retry, discard = Mock(), AsyncMock()
    monkeypatch.setattr(reset, "SessionLocal", sessions)
    monkeypatch.setattr(reset, "settings", stock)
    monkeypatch.setattr(queue, "_schedule_retry", retry)
    monkeypatch.setattr(manager, "rebuild_source_vectors", AsyncMock(return_value={"chunks": 0}))
    monkeypatch.setattr(manager, "discard_vector_generation", discard)
    failure = StorageError("read failed", retryable=retryable)
    verify = AsyncMock(side_effect=failure)
    monkeypatch.setattr(vector_reset.vector_rebuild, "verify_published_vectors", verify)
    try:
        async with db.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add(Source(id="one", name="One", sag_source_config_id="cfg"))
            await session.flush()
            inventory = await reset._inventory(session)
            job = Job(type=JobType.RESET_EMBEDDINGS, payload={
                "scope": "all", "inventory": inventory.signature,
                "target_signature": reset._target_signature(stock), "stage": "queued",
            })
            session.add(job)
            await session.flush()
            session.add(Setting(scope=reset._SCOPE, key=reset._TARGET, value={"job_id": job.id, "settings": {}}))
        for attempt in range(1, stock.job_max_attempts + 1):
            await queue._run_job(job.id)
            async with sessions() as session:
                result = await session.get(Job, job.id)
                pending = await reset.pending_target(session)
                assert verify.await_count == result.attempts == attempt
                if retryable and attempt < stock.job_max_attempts:
                    assert result.status == JobStatus.QUEUED and pending.value["job_id"] == job.id
                    discard.assert_not_awaited()
                    continue
                assert result.status == JobStatus.FAILED and result.payload["failed_stage"] == "verifying"
                assert pending is None
                discard.assert_awaited_once()
                break
        assert retry.call_count == (stock.job_max_attempts - 1 if retryable else 0)
    finally:
        await db.dispose()


async def test_image_rebuild_records_sanitized_failure_and_processes_later_documents(tmp_path, monkeypatch):
    from uuid import uuid4

    from sag_api.sag import image_vectors
    from sag_api.services.image_rebuild import plan_images, rebuild_images
    from tests.test_image_vectors import _make_png

    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'image-failures.db'}")
    async with db.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(db, expire_on_commit=False)
    target = Settings(
        _env_file=None,
        data_dir=str(tmp_path / "engine"),
        upload_dir=str(tmp_path / "uploads"),
        embedding_model="qwen3-vl-embedding",
        embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        embedding_api_key="sk-test",
        embedding_dimensions=4,
    )
    calls = []
    uploads = tmp_path / "uploads" / "source"

    async def fail_first_document(**kwargs):
        calls.append(kwargs["document_id"])
        if kwargs["document_id"] == "doc-1":
            raise ValueError("provider request contained a private endpoint and credential")
        return 1

    monkeypatch.setattr(image_vectors, "write_image_plan", fail_first_document)
    manager = SimpleNamespace(
        settings=target,
        get_document_markdown=AsyncMock(side_effect=AssertionError("unexpected SAG read")),
    )

    try:
        async with sessions() as session:
            source = Source(id="source", name="Publications", sag_source_config_id="source-config")
            session.add(source)
            await session.flush()
            for document_id in ("doc-1", "doc-2"):
                sidecar = f"{document_id}_doc.pdf.parsed.v1"
                image = uploads / (sidecar + ".assets") / "images" / "figure.png"
                image.parent.mkdir(parents=True)
                image.write_bytes(_make_png(200, 100))
                (uploads / (sidecar + ".md")).write_text(f"![]({sidecar}.assets/images/figure.png)", encoding="utf-8")
            session.add_all([
                Document(
                    id=document_id, source_id=source.id, sag_source_id=f"pub-{document_id}",
                    status=DocumentStatus.READY, filename=f"{document_id}.pdf",
                    storage_path=str(uploads / f"{document_id}_doc.pdf"),
                )
                for document_id in ("doc-1", "doc-2")
            ])
            await session.commit()
            generation = uuid4().hex
            images = await plan_images(session, manager, [source], target, generation)
            checkpoint = AsyncMock()
            await rebuild_images(session, manager, target, generation, images, repair_only=True, checkpoint=checkpoint)
            result = checkpoint.await_args.kwargs

        assert calls == ["doc-1", "doc-2"]
        assert result["image_indexed"] == 1
        assert result["image_failures"] == [{
            "source_id": "source",
            "document_id": "doc-1",
            "filename": "doc-1.pdf",
            "error_type": "ValueError",
        }]
        assert "private endpoint" not in str(result["image_failures"])
        assert "credential" not in str(result["image_failures"])
    finally:
        await db.dispose()
