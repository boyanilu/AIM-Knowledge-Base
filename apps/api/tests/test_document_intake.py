"""Originals, decoded input and registration must agree across all intake paths."""

import asyncio
import io
import os
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from aimlab.sag.pipeline import ChunkStage, ParseStage
from fastapi import FastAPI, UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.api.v1 import documents
from sag_api.core.config import settings
from sag_api.core.errors import ValidationError
from sag_api.core.paths import long_path
from sag_api.db.base import Base
from sag_api.db.models import Document, Job, Source
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.jobs import inproc, tasks
from sag_api.jobs.scheduling import DELETE_PRIORITY, MANUAL_RECOVERY, get_blocked_reason, set_scheduler
from sag_api.parsing import prepare_document
from sag_api.parsing.mineru import MinerU302Client
from sag_api.sag.document_identity import _input_identity
from sag_api.sag.engine_manager import DocumentMaintenanceLease
from sag_api.sag.incremental_processor import IncrementalDocumentProcessor
from sag_api.services import document_service
from sag_api.services.document_image_artifacts import read_publication_markdown
from tests.document_requests import RecordingQueue, UncommittedDocumentManager, deletion_receipt, document_request
from tests.test_document_durable_processing import admitted_document_task as admitted_document_task


@pytest.fixture
async def intake(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/intake.db")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(documents, "SessionLocal", sessions)
    monkeypatch.setattr(tasks, "SessionLocal", sessions)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions() as session:
            source = Source(name="intake", sag_source_config_id=uuid4().hex)
            session.add(source)
            await session.commit()
            yield session, source, SimpleNamespace(enqueue=AsyncMock())
    finally:
        await engine.dispose()


@pytest.mark.parametrize("allowed", [set(), {".txt"}])
async def test_upload_accepts_nonempty_file_and_rejects_empty_file(intake, monkeypatch, allowed):
    session, source, queue = intake
    monkeypatch.setattr(settings, "allowed_upload_exts", allowed)
    result = await documents.upload(
        source.id, file=UploadFile(io.BytesIO(b"ok"), filename="A.txt"), session=session, job_queue=queue,
    )
    with pytest.raises(ValidationError, match="文件内容为空"):
        await documents.upload(
            source.id, file=UploadFile(io.BytesIO(), filename="Empty.txt"), session=session, job_queue=queue,
        )
    queue.enqueue.assert_awaited_once_with(result.job_id)
    assert await session.scalar(select(func.count(Document.id))) == 1
    assert await session.scalar(select(func.count(Job.id))) == 1


async def test_ingest_requires_one_input_before_writing(intake):
    session, source, queue = intake
    app = FastAPI()
    app.include_router(documents.router)
    app.state.job_queue = queue
    app.dependency_overrides[documents.get_current_user_or_connector] = lambda: None
    app.dependency_overrides[documents.get_session] = lambda: session
    url = f"/sources/{source.id}/documents/ingest"
    payload = {"text": "alpha", "messages": [{"text": "beta"}]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for invalid in (payload, {**payload, "messages": []}, {}, {"text": ""}, {"messages": []}):
            response = await client.post(url, json=invalid)
            assert response.status_code == 422
            assert "text 或 messages" in response.text or "text 和 messages 不能同时提供" in response.text
            with pytest.raises(ValidationError, match="text.*messages"):
                await document_service.ingest_content(
                    session, source, upload_dir=settings.upload_dir, job_queue=queue, **invalid,
                )
        queue.enqueue.assert_not_awaited()
        assert not Path(settings.upload_dir).exists()
        for name, expected in (("text", "alpha"), ("messages", "beta")):
            response = await client.post(url, json={name: payload[name]})
            assert response.status_code == 201
            original = await session.get(Document, response.json()["id"])
            assert expected in long_path(original.storage_path).read_text(encoding="utf-8")
    assert await session.scalar(select(func.count(Document.id))) == 2


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
async def test_native_markdown_preview_request_and_restart_keep_original_bytes(intake, encoding):
    session, source, queue = intake
    content = "# Alpha\nFirst.\n\n# Beta\n第二段。\n\n# Gamma\n![图](images/diagram.png)\n"
    raw = content.encode(encoding)
    response = await documents.upload(
        source.id, file=UploadFile(io.BytesIO(raw), filename="A.md"), session=session, job_queue=queue,
    )
    doc = await session.get(Document, response.id)
    path = Path(doc.storage_path)
    (path.parent / "images").mkdir()
    (path.parent / "images/diagram.png").write_bytes(b"diagram")
    preview = await documents.get_preview(source.id, doc.id, session=session)
    assert preview.body.decode("utf-8") == content
    original_identity = _input_identity(str(path), settings.upload_dir)
    assert original_identity["sha256"] == sha256(raw).hexdigest()
    assert sha256(b"diagram").hexdigest() in original_identity["images"].values()
    attempt = document_service._snapshot_document_input(doc, uuid4().hex)
    assert _input_identity(attempt["path"], settings.upload_dir) == original_identity
    processor = IncrementalDocumentProcessor(
        SimpleNamespace(resources=SimpleNamespace(prompts=SimpleNamespace(language="en"))),
        source.sag_source_config_id, max_concurrency=1, chunk_mode="heading_strict",
    )
    for original in (str(path), attempt["path"]):
        prepared = await prepare_document(original, settings)
        request = await processor.build_request(
            prepared.path, context=document_request(source.sag_source_config_id).context,
            input_id=doc.id, original_path=original,
        )
        published = read_publication_markdown(Path(original), original_identity["sha256"])
        assert request.source.content == published == content
        assert request.source.original_sha256 == request.context.request_digest == original_identity["sha256"]
        assert long_path(original).read_bytes() == raw
        parsed = await ParseStage().run(request.source)
        assert len((await ChunkStage().run(parsed, request.chunk_options)).chunks) == 3
    path.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(ValidationError, match="编码"):
        _input_identity(str(path), settings.upload_dir)
    with pytest.raises(ValidationError, match="编码"):
        await documents.get_preview(source.id, doc.id, session=session)


@pytest.mark.parametrize(
    "failure", ["collision", "partial_write", "short_write", "flush", "before_commit", "after_commit"],
)
async def test_upload_failure_cleans_only_uncommitted_originals(intake, monkeypatch, failure):
    session, source, queue = intake
    source_id = source.id
    data = b"x" * 1024
    if failure in {"collision", "partial_write", "short_write"}:
        original_open = Path.open

        def open_file(path, *args, **kwargs):
            if failure == "collision" and args == ("xb",):
                path.write_bytes(b"existing")
            stream = original_open(path, *args, **kwargs)
            if args == ("xb",):
                write = stream.write

                def partial_write(content):
                    written = write(content[:17])
                    if failure == "short_write":
                        return written
                    raise OSError("partial write")

                stream.write = partial_write
            return stream

        monkeypatch.setattr(Path, "open", open_file)
    elif failure == "flush":
        monkeypatch.setattr(session, "flush", AsyncMock(side_effect=OSError("unavailable")))
    else:
        commit = session.commit

        async def interrupted_commit():
            if failure == "after_commit":
                await commit()
            raise OSError("commit interrupted")

        monkeypatch.setattr(session, "commit", interrupted_commit)

    with pytest.raises(OSError):
        await document_service.create_document_from_upload(
            session, source, filename="demo.txt", content_type="text/plain", data=data,
            upload_dir=settings.upload_dir, job_queue=queue,
        )
    queue.enqueue.assert_not_awaited()
    committed = int(failure == "after_commit")
    assert await session.scalar(select(Source.document_count).where(Source.id == source_id)) == committed
    assert await session.scalar(select(func.count(Document.id))) == committed
    assert await session.scalar(select(func.count(Job.id))) == committed
    expected = [b"existing"] if failure == "collision" else [data] * committed
    assert [f.read_bytes() for f in Path(settings.upload_dir).rglob("*") if f.is_file()] == expected


async def test_reprocessing_keeps_committed_candidate_after_lost_reply(intake, monkeypatch):
    session, source, queue = intake
    raw = Path(settings.upload_dir) / "previous.md"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(b"# Previous")
    document = Document(
        source_id=source.id, filename=raw.name, storage_path=str(raw),
        status=DocumentStatus.READY, sag_source_id="previous-input",
    )
    session.add(document)
    await session.commit()
    document_id, commit = document.id, session.commit

    async def lost_reply():
        await commit()
        raise OSError("commit reply lost")

    monkeypatch.setattr(session, "commit", lost_reply)
    with pytest.raises(OSError, match="commit reply lost"):
        await document_service.reprocess_document(
            session, source, document_id, job_queue=queue, engine_manager=UncommittedDocumentManager(),
        )
    async with documents.SessionLocal() as reader:
        candidate = await reader.scalar(select(Job).where(Job.document_id == document_id))
        assert long_path(candidate.payload["input_artifact"]["path"]).read_bytes() == raw.read_bytes()


@pytest.mark.parametrize("encoding", ["utf-16", "shift_jis", "gb18030"])
async def test_upload_and_reprocess_publish_decoded_input_with_effective_chunks(admitted_document_task, encoding):
    session, manager, config, _, source, _, _, _ = admitted_document_task
    config.document_chunk_mode = "heading_strict"
    if encoding == "shift_jis":
        pytest.importorskip("anydoc")
        config.document_parser = "anydoc"
        name, body = "A.csv", "氏名,住所,金額\n佐藤,東京,120\n"
        expected = ("氏名", "住所", "金額", "佐藤", "東京")
    elif encoding == "gb18030":
        config.document_parser = "markitdown"
        name, body = "A.csv", "姓名,城市,金额\n张三,北京,120\n"
        expected = ("姓名", "城市", "金额", "张三", "北京")
    else:
        name, body = "A.md", "# Alpha\nFirst.\n\n# Beta\nSecond.\n\n# Gamma\nThird.\n"
        expected = ("Alpha", "Beta", "Gamma")
    raw = body.encode(encoding)
    result = await documents.upload(
        source.id, file=UploadFile(io.BytesIO(raw), filename=name), session=session, job_queue=RecordingQueue(),
    )
    worker = inproc.InProcessAsyncQueue(documents.SessionLocal, manager)
    try:
        for repeat in (False, True):
            async with documents.SessionLocal() as control:
                job_id = result.job_id
                if repeat:
                    candidate = await document_service.reprocess_document(
                        control, await control.get(Source, source.id), result.id,
                        job_queue=RecordingQueue(), engine_manager=manager,
                    )
                    job_id = candidate.id
                await worker._run_job(job_id)
                doc = await control.get(Document, result.id, populate_existing=True)
                assert doc.status == DocumentStatus.READY, doc.error
                assert doc.chunk_count == (1 if name.endswith(".csv") else 3)
                assert long_path(doc.storage_path).read_bytes() == raw
                job = await control.get(Job, job_id, populate_existing=True)
                assert job.payload["process_request"]["chunk_options"]["strategy"] == "heading_strict"
                published = await manager.get_document_markdown(source.sag_source_config_id, doc.sag_source_id)
                assert all(value in published for value in expected)
    finally:
        await worker.stop()


@pytest.mark.parametrize("order", ["before_scan", "during_release", "after_release"])
async def test_upload_while_maintenance_closes_runs_once(intake, monkeypatch, order):
    session, source, _ = intake
    ending, release = asyncio.Event(), asyncio.Event()

    async def end_maintenance(_lease):
        ending.set()
        await release.wait()

    engine = SimpleNamespace(process_document=AsyncMock(return_value=None), end_document_maintenance=end_maintenance)
    queue = inproc.InProcessAsyncQueue(documents.SessionLocal, engine, concurrency=1)
    queue.begin_source_maintenance(source.id, "previous-delete")
    queue._maintenance.leases[source.id] = DocumentMaintenanceLease(source.sag_source_config_id)
    block = inproc._set_processing_maintenance
    close = None

    async def overlap(*args, blocked):
        nonlocal close
        if blocked and order != "before_scan":
            close = asyncio.create_task(queue.finish_source_maintenance(source.id, "previous-delete"))
            await asyncio.wait_for(ending.wait(), timeout=10)
            if order == "after_release":
                release.set()
                await close
        return await block(*args, blocked=blocked)

    monkeypatch.setattr(inproc, "_set_processing_maintenance", overlap)
    try:
        result = await documents.upload(
            source.id, file=UploadFile(io.BytesIO(b"new"), filename="next.txt"), session=session, job_queue=queue,
        )
        release.set()
        if close:
            await close
        else:
            await queue.finish_source_maintenance(source.id, "previous-delete")
        assert queue._queue.qsize() == 1
        assert queue._queue.get_nowait()[-1] == result.job_id
        await queue._run_job(result.job_id)
        queue._queue.task_done()
        await queue.enqueue(result.job_id)
        assert queue._queue.empty() and not queue._retry_tasks
        engine.process_document.assert_awaited_once()
        async with documents.SessionLocal() as reader:
            row = await reader.get(Job, result.job_id)
            assert row.status == JobStatus.PAUSED and get_blocked_reason(row.payload) is None
    finally:
        release.set()
        if close:
            await close
        await queue.stop()


async def test_busy_pending_original_survives_failed_delete_and_restart(intake, monkeypatch):
    from sag_api.services import deletion_cleanup

    session, source, queue = intake
    result = await documents.upload(
        source.id, file=UploadFile(io.BytesIO(b"pending"), filename="A.txt"), session=session, job_queue=queue,
    )
    raw = Path((await session.get(Document, result.id)).storage_path)
    with monkeypatch.context() as patch:
        if os.name != "nt":
            def busy(_path):
                raise PermissionError("file in use")

            patch.setattr(deletion_cleanup, "remove_parsed_sidecars_strict", busy)
        with raw.open("rb") if os.name == "nt" else nullcontext():
            cleanup = await document_service.delete_document(session, source, result.id)
    assert raw.read_bytes() == b"pending"
    assert cleanup.status == JobStatus.FAILED and cleanup.document_id == result.id
    assert cleanup.payload["delete_stage"] == "files" and cleanup.error
    worker = inproc.InProcessAsyncQueue(documents.SessionLocal, SimpleNamespace())
    await worker._recover()
    async with documents.SessionLocal() as control:
        visible, = await documents.list_(source.id, session=control)
        assert visible.status == DocumentStatus.DELETE_FAILED
        assert visible.deletion_job.id == cleanup.id and visible.deletion_job.error == cleanup.error
        retry = await document_service.delete_document(control, await control.get(Source, source.id), result.id)
        assert retry.id == cleanup.id and retry.status == JobStatus.QUEUED
    await worker._run_job(cleanup.id)
    async with documents.SessionLocal() as reader:
        assert await reader.get(Document, result.id) is None
        assert (await reader.get(Job, cleanup.id)).status == JobStatus.SUCCEEDED
        assert (await reader.get(Source, source.id)).document_count == 0
    assert not raw.exists()
    await worker.stop()


@pytest.mark.parametrize("during_create", [True, False])
async def test_pause_keeps_accepted_parser_task_and_polls_it_on_resume(
    intake, monkeypatch, controller_identity, during_create,
):
    session, source, queue = intake
    result = await documents.upload(
        source.id, file=UploadFile(io.BytesIO(b"%PDF-test"), filename="A.pdf"), session=session, job_queue=queue,
    )
    config = settings.model_copy(update={
        "document_parser": "mineru", "mineru_provider": "302", "mineru_base_url": "http://127.0.0.1:1",
        "mineru_api_key": "stub", "mineru_poll_interval": 0.01,
    })
    created, polls = [], []

    async def pause():
        async with documents.SessionLocal() as control:
            await documents.pause(source.id, result.id, session=control)

    async def api_request(self, method, _path, **kwargs):
        if method == "POST":
            created.append(f"task-{len(created) + 1}")
            if during_create and len(created) == 1:
                await pause()
            return httpx.Response(200, json={"task_id": created[-1]})
        polls.append(kwargs["params"]["task_id"])
        await pause()
        return httpx.Response(200, json="pending")

    async def process(_range_id, bind, **_kwargs):
        await bind(None, None, config)
        pytest.fail("parser should have stopped at pause")

    monkeypatch.setattr(MinerU302Client, "_upload", AsyncMock(return_value="https://example.invalid/doc.pdf"))
    monkeypatch.setattr(MinerU302Client, "_api_request", api_request)
    manager = UncommittedDocumentManager()
    manager.process_document = process
    worker = inproc.InProcessAsyncQueue(documents.SessionLocal, manager)
    await worker._run_job(result.job_id)
    async with documents.SessionLocal() as control:
        first = await control.get(Job, result.job_id)
        assert first.status == JobStatus.PAUSED and first.payload["document_parser"]["task_id"] == "task-1"
        await documents.resume(source.id, result.id, session=control, job_queue=queue, engine_manager=manager)
    await worker._run_job(result.job_id)
    assert created == ["task-1"]
    assert polls == ["task-1"] * (1 if during_create else 2)
    await worker.stop()


@pytest.mark.parametrize("state", ["current", "legacy", "shadowed"])
async def test_restart_preserves_failed_deletion_error_progress_and_request(intake, state):
    session, source, _ = intake
    document = Document(
        source_id=source.id, filename="old.md", storage_path=str(Path(settings.upload_dir) / "old.md"),
        status=DocumentStatus.READY, sag_source_id="old-publication",
    )
    session.add(document)
    await session.commit()
    cleanup = await document_service.delete_document(session, source, document.id)
    operations = []

    async def delete_data(request, *, source):
        operations.append(request.context)
        if len(operations) == 1:
            return deletion_receipt(request, status="failed", failure_message="cleanup failed", retryable=False)
        return deletion_receipt(request)

    manager = SimpleNamespace(delete_data=delete_data)
    worker = inproc.InProcessAsyncQueue(documents.SessionLocal, manager)
    await worker._run_job(cleanup.id)
    await worker.stop()
    async with documents.SessionLocal() as reader:
        failed = await reader.get(Job, cleanup.id)
        assert failed.status == JobStatus.FAILED and failed.error and failed.progress == 0.2
        bound = failed.payload["delete_requests"]
        if state == "legacy":
            old = await reader.get(Document, document.id)
            old.control_revision = 0
            await reader.commit()
        elif state == "shadowed":
            placeholder = Job(
                type=JobType.DELETE_DOCUMENT, source_id=source.id, document_id=document.id, status=JobStatus.PAUSED,
                payload=set_scheduler(
                    {"target_document_id": document.id}, priority=DELETE_PRIORITY, blocked_reason=MANUAL_RECOVERY,
                ),
            )
            reader.add(placeholder)
            await reader.commit()
    restarted = inproc.InProcessAsyncQueue(documents.SessionLocal, manager)
    await restarted._recover()
    assert restarted._queue.empty() and len(operations) == 1
    async with documents.SessionLocal() as control:
        visible, = await documents.list_(source.id, session=control)
        assert visible.status == DocumentStatus.DELETE_FAILED
        assert visible.deletion_job.id == cleanup.id and visible.deletion_job.status == JobStatus.FAILED
        assert visible.deletion_job.error == failed.error and visible.deletion_job.progress == failed.progress
        assert await control.scalar(select(func.count(Job.id)).where(Job.document_id == document.id)) == 1
        if state == "shadowed":
            detached = await control.get(Job, placeholder.id)
            assert detached.document_id is None and detached.payload["superseded_by_job_id"] == cleanup.id
            assert (await document_service._concurrent_delete(control, source.id, document.id)).id == cleanup.id
        retry = await document_service.delete_document(control, await control.get(Source, source.id), document.id)
        assert retry.id == cleanup.id and retry.payload["delete_requests"] == bound
    await restarted._run_job(cleanup.id)
    assert len(operations) == 2 and operations[0] == operations[1]
    async with documents.SessionLocal() as reader:
        assert (await reader.get(Job, cleanup.id)).status == JobStatus.SUCCEEDED
        assert await reader.get(Document, document.id) is None
    await restarted.stop()
