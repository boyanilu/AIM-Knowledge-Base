"""Document registration, display checkpoints and aggregate updates under PostgreSQL locks."""

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import UploadFile
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from sag_api.api.v1 import documents
from sag_api.core.config import settings
from sag_api.db.models import Document, Job, Source
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.jobs import tasks
from sag_api.services import document_service
from tests.integration.test_document_failed_recovery import postgres_business_sessions as postgres_business_sessions


async def _wait_for_blocked(sessions, pid):
    async with sessions() as observer:
        query = text("SELECT cardinality(pg_blocking_pids(:pid)) > 0")
        while not await observer.scalar(query, {"pid": pid}):
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("first", ["document", "job"])
async def test_delete_during_progress_write_preserves_the_latest_job(
    postgres_business_sessions, tmp_path, monkeypatch, first,
):
    sessions = postgres_business_sessions
    async with sessions.begin() as session:
        source = Source(name="deletion", sag_source_config_id=uuid4().hex)
        session.add(source)
        await session.flush()
        doc = Document(
            source_id=source.id, filename="old.md", status=DocumentStatus.EXTRACTING,
            storage_path=str(tmp_path / "old.md"),
        )
        session.add(doc)
        await session.flush()
        job = Job(source_id=source.id, document_id=doc.id, type=JobType.PROCESS_DOCUMENT, status=JobStatus.RUNNING)
        session.add(job)

    async with asyncio.timeout(15), sessions() as progress, sessions() as deleting:
        writes = {
            "document": update(Document).where(Document.id == doc.id).values(progress=48),
            "job": update(Job).where(Job.id == job.id).values(progress=0.48, payload={"checkpoint": "saved"}),
        }
        await progress.execute(writes.pop(first))
        pid = await deleting.scalar(text("SELECT pg_backend_pid()"))
        contended = asyncio.Event()
        scalars = deleting.scalars

        async def observe_lock(*args, **kwargs):
            try:
                return await scalars(*args, **kwargs)
            except DBAPIError as error:
                assert error.orig.sqlstate == "55P03"
                contended.set()
                raise

        monkeypatch.setattr(deleting, "scalars", observe_lock)

        async def finish():
            if first == "document":
                await _wait_for_blocked(sessions, pid)
            else:
                await contended.wait()
            await progress.execute(next(iter(writes.values())))
            await progress.commit()

        async with asyncio.TaskGroup() as group:
            group.create_task(finish())
            cleanup = await document_service.delete_document(deleting, await deleting.get(Source, source.id), doc.id)
    async with sessions() as reader:
        saved = await reader.get(Job, job.id)
        assert saved.progress == 0.48 and saved.payload == {"checkpoint": "saved", "pause_requested": True}
        assert (await reader.get(Document, doc.id)).status == DocumentStatus.DELETING
        assert (await reader.get(Job, cleanup.id)).status == JobStatus.QUEUED


@pytest.mark.parametrize("order", ["upload_committed", "upload_locked", "delete_locked"])
async def test_upload_and_delete_keep_source_counts(postgres_business_sessions, tmp_path, monkeypatch, order):
    sessions = postgres_business_sessions
    monkeypatch.setattr(documents, "SessionLocal", sessions)
    monkeypatch.setattr(tasks, "SessionLocal", sessions)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(tasks, "run_storage_io", AsyncMock())
    async with sessions.begin() as session:
        source = Source(name="counts", sag_source_config_id=uuid4().hex, chunk_count=7, event_count=8)
        session.add(source)
        await session.flush()
        old = Document(
            source_id=source.id, filename="a.md", status=DocumentStatus.DELETING,
            storage_path=str(tmp_path / "a.md"), chunk_count=7, event_count=8,
        )
        session.add(old)
        await session.flush()
        job = Job(source_id=source.id, document_id=old.id, type=JobType.DELETE_DOCUMENT, status=JobStatus.RUNNING)
        session.add(job)

    ready = asyncio.Event()
    locked = asyncio.Event()
    release = asyncio.Event()
    uploaded = asyncio.Event()
    upload_pid = asyncio.get_running_loop().create_future()
    refresh = document_service._refresh_source_counts

    async def wait_for_blocked(pid):
        await _wait_for_blocked(sessions, pid)
        release.set()

    async def controlled_refresh(session, source):
        if order == "delete_locked":
            await refresh(session, source)
            ready.set()
            await wait_for_blocked(await upload_pid)
            return
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        ready.set()
        await locked.wait()
        if order == "upload_locked":
            async with asyncio.TaskGroup() as group:
                group.create_task(wait_for_blocked(pid))
                group.create_task(refresh(session, source))
        else:
            release.set()
            await uploaded.wait()
            await refresh(session, source)

    monkeypatch.setattr(document_service, "_refresh_source_counts", controlled_refresh)

    async def upload():
        await ready.wait()
        async with sessions() as session:
            upload_pid.set_result(await session.scalar(text("SELECT pg_backend_pid()")))
            commit = session.commit

            async def controlled_commit():
                locked.set()
                await release.wait()
                await commit()
                uploaded.set()

            monkeypatch.setattr(session, "commit", controlled_commit)
            await documents.upload(
                source.id, file=UploadFile(io.BytesIO(b"new"), filename="b.md"),
                session=session, job_queue=SimpleNamespace(enqueue=AsyncMock()),
            )

    async def remove():
        async with sessions() as session:
            cleanup = await session.get(Job, job.id)
            await tasks.delete_document_task(session, cleanup, engine_manager=SimpleNamespace())
            assert cleanup.status == JobStatus.SUCCEEDED

    async with asyncio.timeout(30), asyncio.TaskGroup() as group:
        group.create_task(remove())
        group.create_task(upload())

    async with sessions() as session:
        remaining = list(await session.scalars(select(Document).where(Document.source_id == source.id)))
        current = await session.get(Source, source.id)
        assert [doc.filename for doc in remaining] == ["b.md"]
        assert current.document_count == len(remaining)
        assert current.chunk_count == sum(doc.chunk_count for doc in remaining)
        assert current.event_count == sum(doc.event_count for doc in remaining)
