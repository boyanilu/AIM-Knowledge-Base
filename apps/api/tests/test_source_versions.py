"""Exercise version transactions against a private, file-backed database per case."""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.api.v1.activity import list_activity
from sag_api.core.config import settings
from sag_api.core.errors import ConflictError, NotFoundError, ServiceUnavailableError
from sag_api.core.paths import storage_id
from sag_api.db.base import Base, new_id
from sag_api.db.models import Document, Job, SnapshotResource, Source, SourceSnapshot, UniverseDirtySource, User
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.jobs import source_versions as worker
from sag_api.jobs.control import JobYielded
from sag_api.jobs.inproc import InProcessAsyncQueue
from sag_api.sag import source_version as engine
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.schemas.source_snapshot import SnapshotCreate, SnapshotEdit, SnapshotRestore
from sag_api.services import source_snapshots as versions
from sag_api.services import source_version_cleanup as cleanup
from sag_api.services import source_version_files as files
from sag_api.services.source_operation_service import acquire_operation_lease, touch_source_revision


class Workspace:
    def __init__(self, sessions):
        self.sessions = sessions
        self.queue = AsyncMock()
        self.manager = object()

    async def publish(self, name):
        doc_id = new_id()
        path = Path(settings.upload_dir) / "source" / f"{doc_id}_{name}"
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(name.encode())
        async with self.sessions.begin() as session:
            source = await session.get(Source, "source")
            doc = Document(
                id=doc_id, source_id=source.id, filename=name, storage_path=str(path),
                status=DocumentStatus.READY, size_bytes=path.stat().st_size,
                chunk_count=2, event_count=1, published_operation_id=new_id(),
                sag_source_id=new_id(), vector_identity=configured_embedding_identity(settings),
            )
            session.add(doc)
            source.document_count += 1
            source.chunk_count += doc.chunk_count
            source.event_count += doc.event_count
            await touch_source_revision(session, source.id)
        return doc

    async def history(self):
        async with self.sessions() as session:
            return await versions.list_snapshots(session, "source")

    async def queue_operation(self, target=None, **options):
        revision = (await self.history()).revision
        params = SnapshotRestore(expected_revision=revision) if target else SnapshotCreate(
            expected_revision=revision, **options,
        )
        async with self.sessions() as session:
            return await versions.queue_snapshot(session, "source", params, self.queue, snapshot_id=target)

    async def run(self, operation):
        async with self.sessions() as session:
            job = await session.get(Job, operation.id)
            job.status = JobStatus.RUNNING
            job.started_at = datetime.now(UTC)
            await session.commit()
            await worker.run_snapshot(session, job, engine_manager=self.manager, job_queue=self.queue)
        return await self.history()

    async def complete(self, target=None, **options):
        operation = await self.queue_operation(target, **options)
        history = await self.run(operation)
        assert history.operation.status == JobStatus.SUCCEEDED
        assert history.active_snapshot_id == operation.snapshot_id
        return history.active_snapshot_id


@pytest.fixture
async def workspace(tmp_path, monkeypatch):
    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'versions.db'}")

    @event.listens_for(db.sync_engine, "connect")
    def foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "data_dir", str(tmp_path / "engine"))
    monkeypatch.setattr(settings, "embedding_model", "local-test")

    async def capture(manager, source, documents, directory, *, include_vectors):
        (directory / "inputs").write_text(json.dumps([doc.sag_source_id for doc in documents]))
        return include_vectors

    async def materialize(manager, source, directory, target_id, *, reuse_vectors):
        return {input_id: new_id() for input_id in json.loads((directory / "inputs").read_text())}

    monkeypatch.setattr(engine, "capture", capture)
    monkeypatch.setattr(engine, "materialize", AsyncMock(side_effect=materialize))
    monkeypatch.setattr(engine, "verify_partition", AsyncMock())
    monkeypatch.setattr(engine, "drop_partition", AsyncMock())
    try:
        async with db.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(db, expire_on_commit=False)
        async with sessions.begin() as session:
            session.add(Source(id="source", name="版本试验", sag_source_config_id=new_id()))
            session.add(User(email="reader@example.invalid", password_hash="disabled"))
        workspace = Workspace(sessions)
        await workspace.publish("第一版.md")
        yield workspace
    finally:
        await db.dispose()


async def test_history_scoped_diff_atomic_switch_and_warm_reuse(workspace, monkeypatch):
    ws = workspace
    first = await ws.complete(name="基线", note="备注")
    second_doc = await ws.publish("第一版.md")  # Identical filename, different document.
    history = await ws.history()
    assert history.active_snapshot_id is None
    assert "storage_path" not in history.model_dump_json() and "fingerprint" not in history.model_dump_json()
    async with ws.sessions() as session:
        with pytest.raises(NotFoundError):
            await versions.snapshot_detail(session, "another", first)
        detail = await versions.snapshot_detail(session, "source", first)
        assert [item.change for item in detail.documents] == ["unchanged", "removed"]
        edited = await versions.edit_snapshot(session, "source", first, SnapshotEdit(name="第一版"))
        assert edited.name == "第一版" and edited.note == "备注"

    second = await ws.complete()
    with pytest.raises(ConflictError, match=versions.CHANGED):
        async with ws.sessions() as session:
            await versions.queue_snapshot(
                session, "source", SnapshotRestore(expected_revision=detail.revision), ws.queue, snapshot_id=first,
            )
    # Even with no post-commit dispatch, recovery must see a dirty graph and its job.
    monkeypatch.setattr(worker, "_after_commit", AsyncMock())
    await ws.complete(first)
    async with ws.sessions() as session:
        assert await session.scalar(select(UniverseDirtySource.reason)) == "snapshot_restored"
        assert await session.scalar(select(Job.id).where(Job.type == JobType.INDEX_UNIVERSE))
        assert not (await session.get(Document, second_doc.id)).is_active
        for scope in (None, ["source"]):
            activity = await list_activity(limit=10, source_ids=scope, session=session)
            assert len(activity) == 1 and activity[0]["id"] != second_doc.id
        assert (await versions.snapshot_detail(session, "source", first)).documents[0].change == "unchanged"

    await ws.complete(second)
    engine.materialize.assert_awaited_once()
    engine.verify_partition.assert_awaited_once()
    async with ws.sessions() as session:
        await versions.delete_snapshot(session, "source", second, ws.manager)
        assert (await session.get(Document, second_doc.id)).is_active
        assert Path(second_doc.storage_path).is_file()
    assert (await ws.history()).active_snapshot_id is None


async def test_partial_save_excludes_unpublished_documents_without_marking_live_content_as_saved(workspace):
    ws = workspace
    waiting = await ws.publish("排队.md")
    async with ws.sessions.begin() as session:
        (await session.get(Document, waiting.id)).status = DocumentStatus.PENDING
    assert (await ws.history()).busy_count == 1
    with pytest.raises(ConflictError, match=versions.BUSY):
        await ws.queue_operation()
    async with ws.sessions.begin() as session:
        (await session.get(Document, waiting.id)).status = DocumentStatus.PAUSED
        session.add_all([
            Document(
                source_id="source", filename=f"{status}.md", storage_path="unused",
                status=status, sag_source_id=None,
            )
            for status in (DocumentStatus.FAILED, DocumentStatus.READY)
        ])
    op = await ws.queue_operation()
    state = await ws.run(op)
    assert state.operation.status == JobStatus.SUCCEEDED and state.active_snapshot_id is None
    assert (state.ready_count, state.excluded_count, state.busy_count) == (1, 3, 0)
    saved, = state.snapshots
    assert saved.document_count == 1 and saved.excluded_count == 3
    async with ws.sessions() as session:
        diff = await versions.snapshot_detail(session, "source", saved.id)
        assert sum(doc.change == "removed" for doc in diff.documents) == 3
    await ws.complete(saved.id)
    assert (await ws.history()).excluded_count == 0


async def test_snapshot_rechecks_published_images_before_capture_and_unblocks_after_retry(workspace):
    ws = workspace
    doc = await ws.publish("图册.md")
    op = await ws.queue_operation()
    async with ws.sessions.begin() as session:
        current = await session.get(Document, doc.id)
        current.status = DocumentStatus.EXTRACTING
        current.processing_stage = "image_indexing"
    history = await ws.run(op)
    assert history.operation.status == JobStatus.FAILED and not history.snapshots
    assert history.incomplete_image_documents == "图册.md"
    assert "图册.md" in history.operation.error and "图片索引" in history.operation.error

    async with ws.sessions.begin() as session:
        (await session.get(Document, doc.id)).status = DocumentStatus.FAILED
    with pytest.raises(ConflictError, match="图册.md"):
        await ws.queue_operation(include_vectors=False)
    async with ws.sessions.begin() as session:
        current = await session.get(Document, doc.id)
        current.status, current.processing_stage = DocumentStatus.READY, "ready"
    assert (await ws.history()).incomplete_image_documents is None
    await ws.complete()
    assert (await ws.history()).snapshots[0].document_count == 2


async def test_reparse_cannot_hide_the_unfinished_publication_from_snapshot_capture(workspace):
    ws = workspace
    doc = await ws.publish("补图.md")
    op = await ws.queue_operation()
    async with ws.sessions.begin() as session:
        current = await session.get(Document, doc.id)
        session.add(Job(
            source_id=doc.source_id, document_id=doc.id, type=JobType.PROCESS_DOCUMENT,
            status=JobStatus.FAILED, payload={"replacement_job_id": new_id()},
            image_checkpoint={
                "phase": "image_indexing", "operation_id": doc.published_operation_id,
                "publication_id": doc.sag_source_id, "control_revision": doc.control_revision,
            },
        ))
        current.control_revision += 1
        current.status, current.processing_stage = DocumentStatus.PENDING, "queued"
    assert (await ws.history()).incomplete_image_documents == "补图.md"

    async with ws.sessions.begin() as session:
        current = await session.get(Document, doc.id)
        current.status, current.processing_stage = DocumentStatus.FAILED, "parsing"
    history = await ws.run(op)
    assert history.operation.status == JobStatus.FAILED and not history.snapshots
    assert "补图.md" in history.operation.error and "图片索引" in history.operation.error
    with pytest.raises(ConflictError, match="补图.md"):
        await ws.queue_operation(include_vectors=False)

    async with ws.sessions.begin() as session:
        current = await session.get(Document, doc.id)
        current.published_operation_id, current.sag_source_id = new_id(), new_id()
        current.status, current.processing_stage = DocumentStatus.READY, "ready"
    await ws.complete()
    assert (await ws.history()).snapshots[0].document_count == 2


async def test_switch_retires_paused_image_work_only_on_commit(workspace, monkeypatch):
    ws = workspace
    target = await ws.complete()
    doc = await ws.publish("待继续.md")
    async with ws.sessions.begin() as session:
        current = await session.get(Document, doc.id)
        current.status, current.processing_stage = DocumentStatus.PAUSED, "image_indexing"
        job = Job(
            source_id="source", document_id=doc.id, type=JobType.PROCESS_DOCUMENT,
            status=JobStatus.PAUSED, image_checkpoint={"phase": "image_indexing"},
        )
        session.add(job)
    with pytest.raises(ConflictError, match="待继续.md"):
        await ws.queue_operation()
    switch = worker._switch

    async def interrupt_switch(*args):
        await switch(*args)
        raise OSError("interrupted before commit")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_switch", interrupt_switch)
        history = await ws.run(await ws.queue_operation(target))
    assert history.operation.status == JobStatus.FAILED and history.incomplete_image_documents == "待继续.md"
    async with ws.sessions() as session:
        assert (await session.get(Job, job.id)).status == JobStatus.PAUSED
    await ws.complete(target)
    assert (await ws.history()).incomplete_image_documents is None
    async with ws.sessions() as session:
        assert not (await session.get(Document, doc.id)).is_active
        retired = await session.get(Job, job.id)
        assert retired.status == JobStatus.FAILED and retired.finished_at


async def test_rapid_switches_keep_two_latest_partitions_and_all_saved_versions(workspace):
    ws = workspace
    versions_by_age = [await ws.complete()]
    for name in ("二.md", "三.md", "四.md"):
        last = await ws.publish(name)
        versions_by_age.append(await ws.complete())
    first, second, third, fourth = versions_by_age
    for target in (first, second, third):
        await ws.complete(target)
    async with ws.sessions() as session:
        parked = select(SnapshotResource.cache_for).where(SnapshotResource.cache_for.is_not(None))
        assert set(await session.scalars(parked)) == {first, second}
        job = await session.scalar(select(Job).where(Job.type == JobType.SNAPSHOT_CLEANUP))
        await cleanup.run_snapshot_cleanup(session, job, engine_manager=ws.manager)
        assert await session.get(Document, last.id) is None and not Path(last.storage_path).exists()
        assert set(await session.scalars(parked)) == {first, second}
    assert [item.id for item in (await ws.history()).snapshots] == versions_by_age[::-1]
    await ws.complete(second)
    assert engine.materialize.await_count == 3
    await ws.complete(fourth)
    assert engine.materialize.await_count == 4
    assert (await ws.history()).ready_count == 4


async def test_markdown_attachment_checksums_preserve_legacy_records_and_guard_cached_files(workspace):
    first = await workspace.complete()
    doc = await workspace.publish("manual.md")
    raw = Path(doc.storage_path).parent / storage_id(doc.id) / "original.md"
    raw.parent.mkdir()
    raw.write_bytes(b"![](cover.png)")
    image = raw.parent / "cover.png"
    image.write_bytes(b"saved")
    async with workspace.sessions.begin() as session:
        doc.storage_path, doc.size_bytes = str(raw), raw.stat().st_size
        session.add(doc)
        session.add(worker._artifact_job(doc, str(raw), first))
    second = await workspace.complete()
    async with workspace.sessions() as session:
        snapshot = await versions.get_snapshot(session, "source", second, detail=True)
        record = snapshot.manifest["files"][doc.id]
        # Older releases compare every key of the individual file record.
        assert set(record) == {"name", "size_bytes", "sha256", "parsed", "markdown_only"}
        assert set(snapshot.manifest["markdown_images_sha256"]) == {doc.id}
    await workspace.complete(first)
    image.write_bytes(b"other")
    await workspace.complete(second)
    assert engine.materialize.await_count == 2
    async with workspace.sessions() as session:
        restored = await session.scalar(select(Document).where(
            Document.snapshot_origin_id == doc.id, Document.is_active.is_(True),
        ))
        assert (Path(restored.storage_path).parent / "cover.png").read_bytes() == b"saved"


async def test_invalid_parked_copy_falls_back_and_mismatched_model_rebuilds(workspace, monkeypatch):
    ws = workspace
    first = await ws.complete()
    second_doc = await ws.publish("增量.md")
    second = await ws.complete()
    await ws.complete(first)
    Path(second_doc.storage_path).unlink()
    await ws.complete(second)
    assert engine.materialize.await_count == 2
    assert engine.materialize.await_args.kwargs["reuse_vectors"]
    monkeypatch.setattr(settings, "embedding_model", "different-model")
    assert all(s.requires_rebuild for s in (await ws.history()).snapshots)
    await ws.complete(first)
    assert engine.materialize.await_count == 3
    assert not engine.materialize.await_args.kwargs["reuse_vectors"]


async def test_archive_without_vectors_rebuilds_once_then_reuses_installed_index(workspace):
    ws = workspace
    first = await ws.complete(include_vectors=False)
    await ws.publish("增量.md")
    second = await ws.complete(include_vectors=False)
    await ws.complete(first)
    assert not engine.materialize.await_args.kwargs["reuse_vectors"]
    await ws.complete(second)
    await ws.complete(first)
    engine.materialize.assert_awaited_once()
    assert engine.verify_partition.await_count == 2
    assert not any(item.includes_vectors for item in (await ws.history()).snapshots)


async def test_polling_cannot_collect_live_files_and_cancellation_is_compensated(workspace, monkeypatch):
    ws = workspace
    op = await ws.queue_operation()
    with pytest.raises(ConflictError):
        await ws.queue_operation()
    root = files.snapshot_dir("source", op.snapshot_id)
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_capture(*args, **kwargs):
        with (root / "engine" / "writing").open("wb") as writer:
            entered.set()
            await release.wait()
            writer.write(b"completed")
        return True

    monkeypatch.setattr(engine, "capture", delayed_capture)
    task = asyncio.create_task(ws.run(op))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        async with ws.sessions() as session:
            statements = []
            event.listen(session.sync_session, "do_orm_execute", lambda _: statements.append(True))
            history = await versions.list_snapshots(session, "source")
            assert len(statements) == 1  # One consistent view, including the operation receipt.
            assert history.operation.status == JobStatus.RUNNING and not history.snapshots
            assert not await cleanup.schedule_snapshot_cleanup(session)
            assert (root / "engine" / "writing").is_file()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done() and root.is_dir()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not root.exists()
    # A process restart reclaims the same durable job, rebuilding its private files.
    assert (await ws.run(op)).active_snapshot_id == op.snapshot_id


@pytest.mark.parametrize("failure", ["lost-revision", "transaction", "damaged"])
async def test_failed_switch_never_replaces_current_publication(workspace, monkeypatch, failure):
    ws = workspace
    target = await ws.complete()
    original = await ws.publish("保留.md")
    active = await ws.complete()
    op = await ws.queue_operation(target)
    if failure == "lost-revision":
        prepare = worker._prepare

        async def invalidate(*args):
            prepared = await prepare(*args)
            async with ws.sessions.begin() as concurrent:
                await touch_source_revision(concurrent, "source")
            return prepared

        monkeypatch.setattr(worker, "_prepare", invalidate)
    elif failure == "damaged":
        (files.snapshot_dir("source", target) / "engine" / "inputs").write_bytes(b"corrupt")
    else:
        publish = worker._publish

        async def fail_before_commit(*args, **kwargs):
            await publish(*args, **kwargs)
            raise OSError("private error with local path")

        monkeypatch.setattr(worker, "_publish", fail_before_commit)

    history = await ws.run(op)
    assert history.operation.status == JobStatus.FAILED and "private" not in history.operation.error
    assert history.active_snapshot_id == (None if failure == "lost-revision" else active)
    assert history.ready_count == 2 and len(history.snapshots) == 2
    async with ws.sessions() as session:
        assert not await session.scalar(select(SnapshotResource))
        assert not await session.scalar(select(UniverseDirtySource))
        assert (await session.get(Document, original.id)).is_active
    assert Path(original.storage_path).is_file()
    if failure == "damaged":
        engine.materialize.assert_not_awaited()
    else:
        engine.drop_partition.assert_awaited_once()


async def test_file_cleanup_retry_does_not_delete_the_partition_twice(workspace, monkeypatch):
    ws = workspace
    partition = new_id()
    async with ws.sessions() as session:
        source = await session.get(Source, "source")
        resource = cleanup.retire_partition(session, source.id, partition, [])
        resource.documents = {"retired": new_id()}
        await session.commit()
        with monkeypatch.context() as patch:
            patch.setattr(cleanup, "_remove_files", Mock(side_effect=PermissionError("busy")))
            with pytest.raises(PermissionError):
                await cleanup.collect_resource(session, source, resource, ws.manager)
        await session.refresh(resource)
        assert resource.partition_id is None and resource.documents
        monkeypatch.setattr(cleanup, "_remove_files", Mock())
        await cleanup.collect_resource(session, source, resource, ws.manager)
        engine.drop_partition.assert_awaited_once_with(ws.manager, source, partition, resource_id=resource.id)


async def test_unpublished_archive_and_failed_deletion_are_retried(workspace, monkeypatch):
    ws = workspace
    saved = await ws.complete()
    op = await ws.queue_operation()
    busy = Mock(side_effect=PermissionError("busy"))
    with monkeypatch.context() as patch:
        patch.setattr(files, "remove_snapshot", busy)
        patch.setattr(worker, "_publish", AsyncMock(side_effect=OSError("commit failed")))
        history = await ws.run(op)
        assert history.active_snapshot_id == saved and history.operation.status == JobStatus.FAILED
        assert files.snapshot_dir("source", op.snapshot_id).exists()
        async with ws.sessions() as session:
            async with acquire_operation_lease(ws.sessions, ["workspace:embedding-index"], "reset"):
                with pytest.raises(ConflictError):
                    await versions.delete_snapshot(session, "source", saved, ws.manager)
            assert await session.get(SourceSnapshot, saved)
            with pytest.raises(ServiceUnavailableError, match="自动重试"):
                await versions.delete_snapshot(session, "source", saved, ws.manager)
        assert busy.call_count == 2
    assert not (await ws.history()).snapshots
    async with ws.sessions() as session:
        jobs = await cleanup.schedule_snapshot_cleanup(session)
        assert len(jobs) == 1
        await session.commit()
        remove = files.remove_snapshot
        attempted = []

        def locked_file(source_id, snapshot_id):
            attempted.append(snapshot_id)
            if len(attempted) == 1:
                raise PermissionError("file in use")
            remove(source_id, snapshot_id)

        with monkeypatch.context() as patch:
            patch.setattr(files, "remove_snapshot", locked_file)
            with pytest.raises(ServiceUnavailableError):
                await cleanup.run_snapshot_cleanup(session, await session.get(Job, jobs[0]), engine_manager=ws.manager)
        assert set(attempted) == {op.snapshot_id, saved}
        assert list(await session.scalars(select(SnapshotResource.archive_id))) == attempted[:1]
        await cleanup.run_snapshot_cleanup(session, await session.get(Job, jobs[0]), engine_manager=ws.manager)
        assert not await session.scalar(select(SnapshotResource))
    for archived in [saved, op.snapshot_id]:
        assert not files.snapshot_dir("source", archived).exists()
    assert (await ws.history()).ready_count == 1


async def test_cleanup_delays_execution_but_not_admission_and_job_revalidates(workspace):
    ws = workspace
    async with acquire_operation_lease(ws.sessions, ["source:source"], "version-cleanup"):
        op = await ws.queue_operation()
        with pytest.raises(JobYielded):
            await ws.run(op)
    await ws.publish("排队期间的更新.md")
    history = await ws.run(op)
    assert history.operation.status == JobStatus.FAILED and history.operation.error == versions.CHANGED
    assert history.ready_count == 2 and not history.snapshots


async def test_restart_discards_partial_write_then_completes_only_once(workspace):
    ws = workspace
    op = await ws.queue_operation()
    async with ws.sessions.begin() as session:
        job = await session.get(Job, op.id)
        job.status = JobStatus.RUNNING
        session.add(SnapshotResource(source_id="source", archive_id=op.snapshot_id, job_id=job.id))
    root = files.snapshot_dir("source", op.snapshot_id)
    root.mkdir(parents=True)
    (root / "interrupted").write_text("unfinished")
    queue = InProcessAsyncQueue(ws.sessions, ws.manager)
    try:
        await queue._recover()
        assert (await ws.history()).operation.status == JobStatus.QUEUED
        assert (root / "interrupted").is_file()
        await queue._run_job(op.id)
        await queue._run_job(op.id)
        history = await ws.history()
        assert history.operation.status == JobStatus.SUCCEEDED
        assert [item.id for item in history.snapshots] == [op.snapshot_id]
        assert (root / "engine" / "inputs").is_file() and not (root / "interrupted").exists()
    finally:
        await queue.stop()


async def test_failed_parallel_copy_drains_writer_before_cleanup(workspace, monkeypatch):
    op = await workspace.queue_operation()
    root = files.snapshot_dir("source", op.snapshot_id)
    finished = asyncio.Event()

    async def writer(*args, **kwargs):
        await asyncio.sleep(0.02)
        (root / "engine" / "last").write_bytes(b"closed")
        finished.set()
        return False

    monkeypatch.setattr(engine, "capture", writer)
    monkeypatch.setattr(files, "capture_files", Mock(side_effect=OSError("disk full")))
    history = await workspace.run(op)
    assert history.operation.status == JobStatus.FAILED
    assert finished.is_set() and not root.exists() and not history.snapshots


async def test_delete_source_sweeps_both_active_and_parked_ranges(workspace):
    from sag_api.jobs.tasks import _delete_source_task_unlocked
    from sag_api.services.source_service import delete_source
    from tests.document_requests import deletion_receipt

    ws = workspace
    first = await ws.complete()
    await ws.publish("新增.md")
    await ws.complete()
    await ws.complete(first)
    manager = AsyncMock()
    manager.settings = settings
    manager.delete_data.side_effect = lambda request, **_: deletion_receipt(request)
    async with ws.sessions() as session:
        source = await session.get(Source, "source")
        source.config = {"engine": {"data_dir": settings.data_dir}}
        parked = await session.scalar(select(SnapshotResource.partition_id))
        ranges = {source.sag_source_config_id, parked}
        assert len(ranges) == 2 and None not in ranges
        await session.commit()
        job = await delete_source(session, "source", upload_dir=settings.upload_dir, job_queue=ws.queue)
        assert set(job.payload["source_ranges"]) == ranges
        await _delete_source_task_unlocked(session, job, engine_manager=manager)
        calls = manager.delete_data.await_args_list
        assert {call.args[0].data_source_id for call in calls} == ranges
        assert all(call.kwargs["source"] is source for call in calls)
    async with ws.sessions() as session:
        for model in (Source, SourceSnapshot, SnapshotResource, Document):
            assert await session.scalar(select(model)) is None
    assert not (Path(settings.upload_dir) / "source").exists()
