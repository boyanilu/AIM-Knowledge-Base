from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from aimlab.sag.db.schema import create_missing_relation_tables
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.core.paths import storage_id


@pytest_asyncio.fixture
async def gc_sessions(tmp_path):
    from sag_api.db import models  # noqa: F401
    from sag_api.db.base import Base

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'meta.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield sessions
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_installation_gc_rejects_current_active_partition(gc_sessions):
    from sag_api.core.errors import ConflictError
    from sag_api.db.models import OctxAsset, OctxInstallation, OctxRelease, Source
    from sag_api.enums import (
        ConnectorKind,
        OctxAssetOwnership,
        OctxInstallationStatus,
        OctxReleaseOrigin,
        SourceStatus,
        SourceType,
    )
    from sag_api.services.octx_gc_service import gc_installation

    async with gc_sessions() as session:
        source = Source(
            name="Active",
            source_type=SourceType.DOCUMENT,
            connector_kind=ConnectorKind.FILE_UPLOAD,
            sag_source_config_id="src_active"[:36],
            status=SourceStatus.ACTIVE,
        )
        asset = OctxAsset(
            id="0191f6a0-0000-7000-8000-000000000201",
            name="Active",
            ownership=OctxAssetOwnership.IMPORTED,
        )
        session.add_all([source, asset])
        await session.flush()
        release = OctxRelease(
            asset_id=asset.id,
            version="1.0.0",
            package_digest="sha256:" + "a" * 64,
            manifest={},
            artifact_key="releases/a.octx",
            created_by=OctxReleaseOrigin.IMPORT,
        )
        session.add(release)
        await session.flush()
        installation = OctxInstallation(
            source_id=source.id,
            release_id=release.id,
            sag_source_config_id="src_active"[:36],
            id_namespace="0191f6a0-0000-7000-8000-000000000202",
            status=OctxInstallationStatus.ACTIVE,
        )
        session.add(installation)
        await session.commit()

        with pytest.raises(ConflictError):
            await gc_installation(
                session,
                installation.id,
                sag_session_factory=None,
                vector_client=object(),
            )


def test_installation_gc_cannot_collect_a_snapshot_or_another_source(tmp_path):
    from uuid import uuid4

    from sag_api.services.octx_gc_service import _controlled_document_path

    source = uuid4().hex
    for path in (tmp_path / source / ".versions" / "old.md", tmp_path / uuid4().hex / "old.md"):
        assert _controlled_document_path(str(path), upload_root=tmp_path, source_id=source) is None


@pytest.mark.parametrize("bundle", [False, True])
async def test_retired_partition_sweep_defers_reset_until_both_stores_finish(
    document_engine_manager, monkeypatch, bundle,
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from aimlab.sag.storage import partition_exists

    from sag_api.enums import OctxInstallationStatus
    from sag_api.services import knowledge_bundle_import, octx_gc_service

    manager = document_engine_manager
    service = knowledge_bundle_import if bundle else octx_gc_service
    delete_partition = service.delete_source_partition
    partition = "src_retired"
    reset = None
    completed = False
    recreated_owner = None

    async def sweep(partition_id, **resources):
        nonlocal reset, completed, recreated_owner
        recreated_owner = await partition_exists(resources["sag_session_factory"], partition_id)
        reset = asyncio.create_task(manager.apply_settings(manager.settings.model_copy(), reset_engines=True))
        while not manager._lifecycle_gate._waiting_writers and not reset.done():
            await asyncio.sleep(0)
        assert not reset.done()
        await delete_partition(partition_id, **resources)
        completed = not reset.done()

    monkeypatch.setattr(service, "delete_source_partition", sweep)
    async with asyncio.timeout(60):
        if bundle:
            await service._collect_replaced_sources([partition], [], retained_partition_ids=[], engine_manager=manager)
        else:
            installation = SimpleNamespace(
                id="failed", status=OctxInstallationStatus.FAILED, source_id="old", sag_source_config_id=partition,
            )
            session = AsyncMock()
            session.get.side_effect = [installation, None]
            session.execute.return_value = MagicMock()
            session.execute.return_value.scalars.return_value.all.return_value = []
            session.scalar.return_value = None
            await service.gc_installation(session, installation.id, engine_manager=manager)
            assert installation.status is OctxInstallationStatus.GC
        assert completed and reset is not None
        await reset
    assert recreated_owner is False
    assert not manager._lifecycle_gate.locked() and partition not in manager._slots


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_installation_gc_deletes_only_expired_retained_partition(
    gc_sessions, tmp_path, legacy, document_engine_manager
):
    from aimlab.sag.db.models import DataSource
    from aimlab.sag.storage import VectorRecord

    from sag_api.db.models import (
        Document,
        OctxAsset,
        OctxInstallation,
        OctxRelease,
        Source,
    )
    from sag_api.enums import (
        ConnectorKind,
        DocumentStatus,
        OctxAssetOwnership,
        OctxInstallationStatus,
        OctxReleaseOrigin,
        SourceStatus,
        SourceType,
    )
    from sag_api.services.octx_gc_service import gc_installation

    sag_engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'sag.db'}")
    sag_sessions = async_sessionmaker(sag_engine, expire_on_commit=False)
    await create_missing_relation_tables(sag_engine, "normal")
    async with sag_sessions() as sag_session:
        sag_session.add(DataSource(id="src_retained", name="Old"))
        await sag_session.commit()

    try:
        vector = await document_engine_manager.get_vector_store("src_retained")
        rows = [
            VectorRecord(str(i), {"data_source_id": "src_retained"}, {"content_vector": [1.0, 0.0]})
            for i in range(1_025)
        ]
        rows.append(VectorRecord("keep", {"data_source_id": "live"}, {"content_vector": [0.0, 1.0]}))
        assert (await vector.upsert("source_chunks", rows)).success_count == len(rows)
        async with gc_sessions() as session:
            source = Source(
                name="Current",
                source_type=SourceType.DOCUMENT,
                connector_kind=ConnectorKind.FILE_UPLOAD,
                sag_source_config_id="src_current"[:36],
                status=SourceStatus.ACTIVE,
            )
            asset = OctxAsset(
                id="0191f6a0-0000-7000-8000-000000000211",
                name="Old",
                ownership=OctxAssetOwnership.IMPORTED,
            )
            session.add_all([source, asset])
            await session.flush()
            release = OctxRelease(
                asset_id=asset.id,
                version="1.0.0",
                package_digest="sha256:" + "b" * 64,
                manifest={},
                artifact_key="releases/b.octx",
                created_by=OctxReleaseOrigin.IMPORT,
            )
            session.add(release)
            await session.flush()
            installation = OctxInstallation(
                source_id=source.id,
                release_id=release.id,
                sag_source_config_id="src_retained"[:36],
                id_namespace="0191f6a0-0000-7000-8000-000000000212",
                status=OctxInstallationStatus.RETAINED,
                retain_until=datetime.now(UTC) - timedelta(seconds=1),
            )
            session.add(installation)
            await session.flush()
            name = source.id if legacy else storage_id(source.id)
            controlled = tmp_path / "uploads" / name / "old.md"
            controlled.parent.mkdir(parents=True)
            controlled.write_text("old", encoding="utf-8")
            document = Document(
                source_id=source.id,
                filename="old.md",
                storage_path=str(controlled),
                status=DocumentStatus.READY,
                octx_installation_id=installation.id,
                is_active=False,
            )
            session.add(document)
            await session.commit()

            result = await gc_installation(
                session,
                installation.id,
                sag_session_factory=sag_sessions,
                vector_client=vector,
                upload_root=tmp_path / "uploads",
            )
            await session.refresh(installation)
            assert installation.status is OctxInstallationStatus.GC
            assert result["documents"] == 1
            assert await session.get(Document, document.id) is None
            assert not controlled.exists()
        async with sag_sessions() as sag_session:
            assert await sag_session.get(DataSource, "src_retained") is None
        remaining = await vector.get_many("source_chunks", [row.id for row in rows])
        assert [row.id for row in remaining] == ["keep"]
    finally:
        await sag_engine.dispose()


@pytest.mark.asyncio
async def test_partition_sweep_stops_before_sql_cleanup_then_retries(tmp_path):
    from aimlab.sag.db.models import DataSource
    from aimlab.sag.storage import VectorTableResult

    from sag_api.sag.partition import delete_source_partition

    db = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'partition.db'}")
    sessions = async_sessionmaker(db, expire_on_commit=False)
    await create_missing_relation_tables(db, "normal")
    async with sessions.begin() as session:
        session.add_all([DataSource(id=key, name=key) for key in ("retired", "live")])

    class PartialDelete:
        fail = True

        async def delete_partition(self, partition, *, on_progress):
            assert partition == "retired"
            plan = ("entities", "chunks")
            await on_progress(plan, None)
            results = (VectorTableResult(0, None, None), VectorTableResult(1, 2, 1))
            return results[:1] if self.fail else results

    vector = PartialDelete()
    try:
        with pytest.raises(RuntimeError, match="Incomplete"):
            await delete_source_partition("retired", sag_session_factory=sessions, vector_client=vector)
        async with sessions() as session:
            assert await session.get(DataSource, "retired") is not None
        vector.fail = False
        await delete_source_partition("retired", sag_session_factory=sessions, vector_client=vector)
        async with sessions() as session:
            assert await session.get(DataSource, "retired") is None
            assert await session.get(DataSource, "live") is not None
    finally:
        await db.dispose()


@pytest.mark.asyncio
async def test_transfer_gc_removes_only_expired_terminal_staging(gc_sessions, tmp_path):
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.octx.storage import OctxStorage
    from sag_api.services.octx_gc_service import gc_expired_transfers

    storage = OctxStorage(tmp_path / "octx", max_upload_bytes=1024)
    expired_dir = storage.staging_dir("expired")
    active_dir = storage.staging_dir("active")
    expired_dir.mkdir(parents=True)
    active_dir.mkdir(parents=True)
    (expired_dir / "input.octx").write_bytes(b"old")
    (active_dir / "input.octx").write_bytes(b"active")
    async with gc_sessions() as session:
        session.add_all(
            [
                OctxTransfer(
                    id="expired",
                    direction=OctxTransferDirection.IMPORT,
                    status=OctxTransferStatus.READY,
                    staging_key="staging/expired/input.octx",
                    expires_at=datetime.now(UTC) - timedelta(seconds=1),
                ),
                OctxTransfer(
                    id="active",
                    direction=OctxTransferDirection.IMPORT,
                    status=OctxTransferStatus.QUEUED,
                    staging_key="staging/active/input.octx",
                    expires_at=datetime.now(UTC) - timedelta(seconds=1),
                ),
            ]
        )
        await session.commit()
        result = await gc_expired_transfers(session, storage=storage)
        assert result == {"transfers": 1, "artifacts": 0}
        assert not expired_dir.exists()
        assert active_dir.exists()


@pytest.mark.asyncio
async def test_gc_finds_untracked_bundle_zip_once_and_keeps_unrelated_files(gc_sessions, tmp_path):
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import JobStatus, OctxTransferDirection, OctxTransferStatus
    from sag_api.octx.storage import OctxStorage
    from sag_api.services.knowledge_bundle_export import TRANSFER_KIND, artifact_key_for
    from sag_api.services.octx_gc_service import gc_expired_transfers, schedule_transfer_gc

    storage = OctxStorage(tmp_path / "octx", max_upload_bytes=1024)
    expired = datetime.now(UTC) - timedelta(hours=1)
    async with gc_sessions() as session:
        for name, kind, direction in (
            ("lost", TRANSFER_KIND, OctxTransferDirection.EXPORT),
            ("import", TRANSFER_KIND, OctxTransferDirection.IMPORT),
            ("other", "octx", OctxTransferDirection.EXPORT),
        ):
            session.add(OctxTransfer(
                id=name, direction=direction, status=OctxTransferStatus.FAILED, expires_at=expired,
                checkpoint={"transfer_kind": kind, "progress_detail": {"phase": "hashing"}},
            ))
            archive = storage.resolve_key(artifact_key_for(name))
            archive.parent.mkdir(parents=True)
            archive.write_bytes(b"zip")
            archive.chmod(0o400)
        await session.commit()

        job = await schedule_transfer_gc(session)
        assert job is not None
        assert await gc_expired_transfers(session, storage=storage) == {"transfers": 0, "artifacts": 1}
        job.status = JobStatus.SUCCEEDED
        await session.commit()
        assert await schedule_transfer_gc(session) is None
    assert not storage.resolve_key(artifact_key_for("lost")).exists()
    for name in ("import", "other"):
        assert storage.resolve_key(artifact_key_for(name)).read_bytes() == b"zip"


@pytest.mark.asyncio
async def test_gc_unlinks_readonly_staging_without_changing_published_release(gc_sessions, tmp_path):
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.octx.storage import OctxStorage
    from sag_api.services.octx_gc_service import gc_expired_transfers, schedule_transfer_gc

    storage = OctxStorage(tmp_path / "octx", max_upload_bytes=1024)
    staged = storage.staging_dir("linked") / "input.octx"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"immutable")
    release = storage.resolve_key(storage.publish_release(staged, "asset", "1.0.0", "sha256:" + "a" * 64))
    before = release.stat()
    assert before.st_nlink == 2

    async with gc_sessions() as session:
        session.add(OctxTransfer(
            id="linked", direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.READY,
            staging_key="staging/linked/input.octx", expires_at=datetime.now(UTC) - timedelta(seconds=1),
        ))
        await session.commit()
        assert await gc_expired_transfers(session, storage=storage) == {"transfers": 1, "artifacts": 0}
        assert await schedule_transfer_gc(session) is None

    assert not staged.parent.exists()
    assert release.read_bytes() == b"immutable"
    after = release.stat()
    assert after.st_nlink == 1
    assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (before.st_ino, before.st_mode, before.st_mtime_ns)


@pytest.mark.asyncio
async def test_periodic_gc_expires_abandoned_decisions_without_restart(gc_sessions, tmp_path, monkeypatch):
    from sag_api.db.models import OctxTransfer
    from sag_api.enums import OctxTransferDirection, OctxTransferStatus
    from sag_api.jobs import inproc, octx_tasks
    from sag_api.octx.storage import OctxStorage

    storage = OctxStorage(tmp_path / "octx", max_upload_bytes=1024)
    monkeypatch.setattr(octx_tasks, "default_octx_storage", lambda: storage)
    monkeypatch.setattr(inproc, "_TRANSFER_GC_INTERVAL_SECONDS", 0.05)
    queue = inproc.InProcessAsyncQueue(gc_sessions, object(), concurrency=1)
    await queue.start()
    try:
        now = datetime.now(UTC)
        past = now - timedelta(seconds=1)
        future = now + timedelta(hours=24)
        async with gc_sessions() as session:
            for name, status, deadline in (
                ("abandoned", OctxTransferStatus.DECISION_REQUIRED, past),
                ("waiting", OctxTransferStatus.DECISION_REQUIRED, future),
                ("accepted", OctxTransferStatus.QUEUED, past),
            ):
                upload = storage.staging_dir(name) / "input.zip"
                upload.parent.mkdir(parents=True)
                upload.write_bytes(b"input")
                upload.chmod(0o400)
                session.add(OctxTransfer(
                    id=name, direction=OctxTransferDirection.IMPORT, status=status,
                    staging_key=f"staging/{name}/input.zip", decision_expires_at=deadline, expires_at=future,
                ))
            await session.commit()

        async with asyncio.timeout(5):
            while True:
                async with gc_sessions() as session:
                    abandoned = await session.get(OctxTransfer, "abandoned")
                    if abandoned.staging_key is None:
                        assert abandoned.status is OctxTransferStatus.EXPIRED
                        assert not storage.staging_dir("abandoned").exists()
                        waiting = await session.get(OctxTransfer, "waiting")
                        assert waiting.status is OctxTransferStatus.DECISION_REQUIRED
                        assert (await session.get(OctxTransfer, "accepted")).status is OctxTransferStatus.QUEUED
                        break
                await asyncio.sleep(0.01)
        for name in ("waiting", "accepted"):
            assert (storage.staging_dir(name) / "input.zip").read_bytes() == b"input"
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_periodic_gc_removes_readonly_zip_and_retries_only_failed_staging(gc_sessions, tmp_path, monkeypatch):
    from sqlalchemy import select

    from sag_api.db.models import Job, OctxTransfer
    from sag_api.enums import JobStatus, JobType, OctxTransferDirection, OctxTransferStatus
    from sag_api.jobs import inproc, octx_tasks
    from sag_api.services import octx_gc_service as gc
    from sag_api.services.knowledge_bundle_export import KnowledgeBundleStorage

    storage = KnowledgeBundleStorage(tmp_path / "octx", max_upload_bytes=1024)
    upload = storage.staging_dir("locked") / "input.zip"
    upload.parent.mkdir(parents=True)
    upload.write_bytes(b"input")
    upload.chmod(0o400)
    temporary = tmp_path / "export.zip"
    temporary.write_bytes(b"download")
    key = storage.publish_artifact(temporary, "finished")
    expired = datetime.now(UTC) - timedelta(minutes=1)
    async with gc_sessions() as session:
        session.add_all([
            OctxTransfer(
                id="locked", direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.READY,
                staging_key="staging/locked/input.zip", expires_at=expired,
            ),
            OctxTransfer(
                id="finished", direction=OctxTransferDirection.EXPORT, status=OctxTransferStatus.READY,
                artifact_key=key, expires_at=expired,
            ),
        ])
        await session.commit()

    remove = gc.remove_path_strict
    locked = True

    def simulate_busy_path(path):
        if path.name == "locked" and locked:
            raise PermissionError("still open")
        return remove(path)

    monkeypatch.setattr(gc, "remove_path_strict", simulate_busy_path)
    monkeypatch.setattr(octx_tasks, "default_octx_storage", lambda: storage)
    monkeypatch.setattr(inproc, "_TRANSFER_GC_INTERVAL_SECONDS", 0.05)
    queue = inproc.InProcessAsyncQueue(gc_sessions, object(), concurrency=1)
    await queue.start()
    timer = queue._transfer_gc_task
    try:
        async with asyncio.timeout(5):
            while True:
                async with gc_sessions() as session:
                    done = await session.scalar(select(Job.id).where(
                        Job.type == JobType.OCTX_GC_TRANSFER, Job.status == JobStatus.SUCCEEDED,
                    ))
                    if done:
                        assert (await session.get(OctxTransfer, "locked")).staging_key
                        assert (await session.get(OctxTransfer, "finished")).artifact_key is None
                        break
                await asyncio.sleep(0.01)
            assert upload.exists() and not storage.resolve_key(key).exists()
            locked = False
            while upload.exists():
                await asyncio.sleep(0.01)
            async with gc_sessions() as session:
                while (await session.get(OctxTransfer, "locked", populate_existing=True)).staging_key:
                    await asyncio.sleep(0.01)
                assert await gc.schedule_transfer_gc(session) is None
    finally:
        await queue.stop()
    assert timer.done()
