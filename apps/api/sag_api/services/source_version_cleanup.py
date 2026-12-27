"""Reclaim only named, unowned version resources. Never sweep uploads by age or glob."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import settings
from sag_api.core.errors import ConflictError, ServiceUnavailableError
from sag_api.core.paths import resolved_path, source_location
from sag_api.db.models import Document, Job, SnapshotResource, Source, SourceSnapshot
from sag_api.enums import JobStatus, JobType
from sag_api.services import source_version_files as files
from sag_api.services.source_snapshots import ACTIVE, version_gate

log = logging.getLogger(__name__)


def retire_partition(
    session: AsyncSession, source_id: str, partition_id: str | None, documents: list[Document],
) -> SnapshotResource:
    resource = SnapshotResource(
        source_id=source_id, partition_id=partition_id,
        # SQLite's server default only has second precision. Rapid switches
        # must evict by retirement order rather than by random resource ID.
        created_at=datetime.now(UTC), documents={doc.id: doc.id for doc in documents},
    )
    session.add(resource)
    return resource


async def finish_io(work):
    """Let writers close handles before cancellation unwinds the source gate."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


def _remove_files(source_id: str, document_ids: list[str], targets: list[dict]) -> None:
    from sag_api.sag.image_vectors import delete_by_documents
    from sag_api.services.deletion_cleanup import (
        octx_document_workspace_dir,
        remove_documents_upload_prefix_files,
        remove_parsed_sidecars_strict,
        remove_path_strict,
    )

    for record in targets:
        for kind, remove in (
            ("artifact_paths", remove_parsed_sidecars_strict), ("candidate_directories", remove_path_strict),
        ):
            for raw in record[kind]:
                root, target = source_location(settings.upload_dir, source_id, raw)
                if target == root or resolved_path(target) != target or target.is_relative_to(root / ".versions"):
                    raise ValueError("Unexpected path in retired source")
                remove(str(target))
    files.remove_restored_files(source_id, document_ids)
    if document_ids:
        delete_by_documents(
            settings.effective_data_dir, document_ids, settings=settings, all_generations=True, strict=True,
        )
        remove_documents_upload_prefix_files(settings.upload_dir, source_id, document_ids)
    for doc_id in document_ids:
        workspace = octx_document_workspace_dir(settings.effective_data_dir, doc_id)
        if workspace is not None:
            remove_path_strict(workspace)


async def retired_documents(session: AsyncSession, source: Source, resource: SnapshotResource) -> list[Document]:
    """Called under the source lease before any partition or file removal."""
    if resource.source_id != source.id or resource.cache_for is not None:
        raise ConflictError("版本资源仍在使用")
    if resource.partition_id and await session.scalar(
        select(Source.id).where(Source.sag_source_config_id == resource.partition_id)
    ):
        raise ConflictError("当前索引不可回收")
    ids = list(resource.documents.values())
    docs = list(await session.scalars(select(Document).where(Document.id.in_(ids)))) if ids else []
    if any(doc.is_active or doc.source_id != source.id for doc in docs):
        raise ConflictError("当前文档不可回收")
    return docs


async def collect_resource(session: AsyncSession, source: Source, resource: SnapshotResource, engine_manager) -> None:
    """Caller holds the source lease. The durable row survives any failed cleanup."""
    from sag_api.sag.source_version import drop_partition
    from sag_api.services.document_service import document_cleanup_targets

    docs = await retired_documents(session, source, resource)
    if resource.archive_id:
        if await session.get(SourceSnapshot, resource.archive_id):
            raise ConflictError("已发布的快照不可回收")
        await finish_io(asyncio.to_thread(files.remove_snapshot, source.id, resource.archive_id))
    if resource.partition_id or resource.documents:
        ids = list(resource.documents.values())
        if resource.partition_id:
            await finish_io(drop_partition(engine_manager, source, resource.partition_id, resource_id=resource.id))
            resource.partition_id = None
            await session.commit()
        jobs = defaultdict(list)
        if docs:
            for job in await session.scalars(select(Job).where(Job.document_id.in_(ids))):
                jobs[job.document_id].append(job)
        targets = [document_cleanup_targets(doc, jobs[doc.id]) for doc in docs]
        await finish_io(asyncio.to_thread(_remove_files, source.id, ids, targets))
        if docs:
            await session.execute(delete(Document).where(
                Document.source_id == source.id, Document.is_active.is_(False), Document.id.in_(ids),
            ))
    await session.delete(resource)
    await session.commit()


async def collect_staging(session: AsyncSession, source: Source, job_id: str, manager) -> None:
    """On failure or restart only work belonging to this exact attempt is eligible."""
    rows = list(await session.scalars(select(SnapshotResource).where(
        SnapshotResource.source_id == source.id, SnapshotResource.job_id == job_id,
        SnapshotResource.cache_for.is_(None),
    )))
    for row in rows:
        await collect_resource(session, source, row, manager)


def _disposable():
    return (
        SnapshotResource.cache_for.is_(None),
        ~exists(select(Job.id).where(Job.id == SnapshotResource.job_id, Job.status.in_(ACTIVE))),
    )


async def schedule_snapshot_cleanup(session: AsyncSession) -> list[str]:
    """Run after recovery and periodically. Healthy histories cost one indexed check."""
    sources = await session.scalars(
        select(SnapshotResource.source_id).join(Source).where(
            Source.is_deleting.is_(False), *_disposable(),
            ~exists(select(Job.id).where(
                Job.source_id == SnapshotResource.source_id, Job.type == JobType.SNAPSHOT_CLEANUP,
                Job.status.in_(ACTIVE),
            )),
        ).distinct()
    )
    jobs = [Job(source_id=source_id, type=JobType.SNAPSHOT_CLEANUP, status=JobStatus.QUEUED) for source_id in sources]
    if jobs:
        session.add_all(jobs)
        await session.flush()
    return [job.id for job in jobs]


async def run_snapshot_cleanup(session: AsyncSession, job: Job, *, engine_manager, job_queue=None) -> None:
    """A busy source keeps its targets until the next sweep."""
    job_id, source_id = job.id, job.source_id
    try:
        async with version_gate(session, source_id, "version-cleanup") as lost:
            ids = list(await session.scalars(select(SnapshotResource.id).where(
                SnapshotResource.source_id == source_id, *_disposable(),
            )))
            failed = False
            for resource_id in ids:
                source = await session.get(Source, source_id, populate_existing=True)
                if not source or source.is_deleting or lost.is_set():
                    return
                resource = await session.get(SnapshotResource, resource_id)
                if resource is None:
                    continue
                try:
                    await collect_resource(session, source, resource, engine_manager)
                except Exception:
                    # One locked file must not strand every subsequent resource.
                    failed = True
                    await session.rollback()
                    log.exception("快照资源清理失败，保留重试记录 resource=%s", resource_id)
            if failed:
                raise ServiceUnavailableError("部分快照资源清理失败，将自动重试")
    except ConflictError:
        log.info("快照资源暂时不可清理，将自动重试 job=%s", job_id)
