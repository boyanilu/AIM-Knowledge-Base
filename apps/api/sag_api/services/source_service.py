"""信源领域逻辑（单用户，扁平）。"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.connectors import registry
from sag_api.core.async_io import finish_io
from sag_api.core.config import settings
from sag_api.core.edition import check_engine_override
from sag_api.core.error_taxonomy import ErrorCode
from sag_api.core.errors import ConflictError, NotFoundError, ValidationError
from sag_api.core.logging import get_logger
from sag_api.core.paths import source_directory_names
from sag_api.db.base import new_id
from sag_api.db.models import Document, Job, OctxInstallation, OctxTransfer, SnapshotResource, Source
from sag_api.enums import (
    CONNECTOR_SOURCE_TYPE,
    DocumentStatus,
    JobStatus,
    JobType,
    OctxInstallationStatus,
    OctxTransferStatus,
    SourceStatus,
    SourceType,
)
from sag_api.jobs import JobQueue
from sag_api.jobs.scheduling import DELETE_PRIORITY, set_scheduler
from sag_api.sag import EngineManager
from sag_api.sag.octx_vector_protocol import initialize_vector_identity_state
from sag_api.sag.partition import range_delete_request
from sag_api.schemas.source import SourceCreate, SourceUpdate

log = get_logger("services.source")


async def list_sources(session: AsyncSession) -> list[Source]:
    rows = await session.execute(select(Source).order_by(Source.created_at.desc()))
    return list(rows.scalars().all())


async def search_source_candidates(
    session: AsyncSession,
    source_ids: list[str] | None = None,
    *,
    include_hidden: bool = True,
) -> list[Source]:
    """Select a bounded retrieval scope without materializing the source table.

    Explicit `source_ids` preserve the user's @ order and include hidden sources
    by default: naming a source for this turn is the way to reach a hidden one.
    Callers resolving a configured (not per-message) scope pass
    `include_hidden=False`, so a hidden source stays out until it is named.
    An implicit global search uses data density and recency as the cheap
    partition router until a dedicated source-level semantic index is available.
    """
    limit = settings.search_source_candidate_limit
    if source_ids:
        ordered_ids = list(dict.fromkeys(source_ids))
        if len(ordered_ids) > limit:
            raise ValidationError(
                f"单次最多检索 {limit} 个信息源，请通过 @ 缩小范围",
                code=ErrorCode.TOO_MANY_SEARCH_SOURCES,
            )
        conditions = [Source.id.in_(ordered_ids), Source.is_deleting.is_(False)]
        if not include_hidden:
            conditions.append(Source.hidden.is_(False))
        rows = await session.execute(select(Source).where(*conditions))
        by_id = {source.id: source for source in rows.scalars().all()}
        return [by_id[source_id] for source_id in ordered_ids if source_id in by_id]

    rows = await session.execute(
        select(Source)
        .where(Source.is_deleting.is_(False), Source.hidden.is_(False))
        .order_by(
            Source.chunk_count.desc(),
            Source.event_count.desc(),
            Source.updated_at.desc(),
            Source.id,
        )
        .limit(limit)
    )
    return list(rows.scalars().all())


async def list_mcp_scope_sources(
    session: AsyncSession,
    source_id: str | None = None,
) -> list[Source]:
    """Select the sources an MCP session can reach.

    Omitting `source_id` opens the default all-sources scope, which must not
    expose hidden sources. An explicit `source_id` is the MCP equivalent of an
    @ mention, so it still resolves a hidden source on purpose.
    """
    statement = select(Source).order_by(Source.created_at, Source.id)
    if source_id:
        statement = statement.where(Source.id == source_id)
    else:
        statement = statement.where(Source.hidden.is_(False))
    rows = await session.execute(statement)
    return list(rows.scalars().all())


async def get_source(session: AsyncSession, source_id: str) -> Source:
    source = await session.get(Source, source_id)
    if source is None:
        raise NotFoundError("信源不存在")
    return source


async def create_source(
    session: AsyncSession, data: SourceCreate, *, engine_manager: EngineManager
) -> Source:
    connector = registry.get(data.connector_kind)
    connector.validate_config(data.config)
    config = data.config
    overrides = config.get("engine")
    if overrides is not None:
        if not isinstance(overrides, dict):
            raise ValidationError("信源的 engine 配置必须是对象")
        if overrides.get("data_dir"):
            check_engine_override(settings, overrides["data_dir"])
        if settings.edition is not None and "data_dir" in overrides:
            # Never pin a local directory across a restore or an engine generation change.
            config = {**config, "engine": {k: v for k, v in overrides.items() if k != "data_dir"}}
        if "language" in overrides and overrides["language"] not in ("zh", "en"):
            raise ValidationError("信源的 engine.language 仅支持 zh 或 en")
    source_type = CONNECTOR_SOURCE_TYPE.get(data.connector_kind, SourceType.DOCUMENT)

    source = Source(
        name=data.name,
        description=data.description,
        source_type=source_type,
        connector_kind=data.connector_kind,
        sag_source_config_id=f"src_{new_id()[:16]}",
        config=initialize_vector_identity_state(config),
    )
    partition = source.sag_source_config_id

    async def discard_if_unpublished() -> None:
        await session.rollback()
        # A lost commit acknowledgement can leave a fully published source.
        # It may already have documents, so never remove a visible source.
        if await session.scalar(select(Source.id).where(Source.sag_source_config_id == partition)) is None:
            await engine_manager.discard_unpublished_source(partition, source)

    try:
        # Keep the source private until it can accept its first document.
        await engine_manager.provision(partition, source)
        session.add(source)
        await finish_io(session.commit())
    except BaseException:
        try:
            await finish_io(discard_if_unpublished())
        except Exception:  # noqa: BLE001 - preserve the original failure
            log.exception("清理未发布的信源失败 %s", partition)
        raise
    await session.refresh(source)
    return source


async def update_source(
    session: AsyncSession,
    source_id: str,
    data: SourceUpdate,
    *,
    job_queue: JobQueue | None = None,
) -> Source:
    source = await get_source(session, source_id)
    if source.is_deleting:
        raise ConflictError("信源正在删除，无法修改")
    if data.status in {SourceStatus.DELETING, SourceStatus.DELETE_FAILED}:
        raise ValidationError("请通过删除操作更改信源删除状态")
    if data.name is not None:
        source.name = data.name
    if data.description is not None:
        source.description = data.description
    if data.status is not None:
        source.status = data.status
    if data.hidden is not None:
        source.hidden = data.hidden
    await session.commit()
    await session.refresh(source)
    from sag_api.services.universe_service import schedule_universe_refresh

    await schedule_universe_refresh(
        session,
        job_queue,
        source_id=source.id,
        reason="source_updated",
    )
    return source


def octx_delete_ranges(
    installations: list[OctxInstallation], transfers: list[OctxTransfer],
) -> tuple[set[str], set[str]]:
    """Return live or staged partitions and the IDs whose physical cleanup already finished."""
    collected = {
        item.sag_source_config_id for item in installations if item.status == OctxInstallationStatus.GC
    }
    partitions = {item.sag_source_config_id for item in installations}
    for transfer in transfers:
        shadow = (transfer.checkpoint or {}).get("source_config_id")
        if isinstance(shadow, str) and shadow:
            partitions.add(shadow)
    return partitions - collected, collected


async def delete_source(
    session: AsyncSession,
    source_id: str,
    *,
    upload_dir: str,
    job_queue: JobQueue,
) -> Job:
    """Hide the business group and persist one replayable cleanup intent."""
    from sag_api.services.document_service import _document_cleanup_targets, _enqueue_persisted_job
    from sag_api.services.source_operation_service import touch_source_revision

    source = await session.scalar(select(Source).where(Source.id == source_id).with_for_update())
    job = await session.scalar(
        select(Job).where(
            Job.type == JobType.DELETE_SOURCE,
            Job.payload["target_source_id"].as_string() == source_id,
        ).order_by(Job.created_at.desc(), Job.id.desc()).limit(1)
    )
    if source is None and job is None:
        raise NotFoundError("信源不存在")
    if job is not None:
        if job.status == JobStatus.SUCCEEDED:
            return job
        if job.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
            job.status = JobStatus.QUEUED
            job.attempts = 0
            job.error = None
            job.started_at = job.finished_at = None
            job.payload = set_scheduler(job.payload, priority=DELETE_PRIORITY, blocked_reason=None)
            if source is not None:
                source.status = SourceStatus.DELETING
            await session.commit()
            await session.refresh(job)
        await _enqueue_persisted_job(job_queue, job.id)
        return job

    claimed = await session.execute(
        update(Source).where(Source.id == source_id, Source.status == source.status)
        .values(status=SourceStatus.DELETING).execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        await session.rollback()
        return await delete_source(session, source_id, upload_dir=upload_dir, job_queue=job_queue)
    await session.refresh(source)
    documents = list(await session.scalars(select(Document).where(Document.source_id == source_id)))
    paths = set()
    # A source can have both sealed UUID snapshots and newer Base32 publications.
    directories = {str(Path(upload_dir) / name) for name in source_directory_names(source_id)}
    for document in documents:
        closure = await _document_cleanup_targets(session, document)
        paths.update(closure["artifact_paths"])
        directories.update(closure["candidate_directories"])
        document.control_revision += 1
        document.status = DocumentStatus.DELETING
        document.error = None
    active_jobs = await session.scalars(
        select(Job).where(Job.source_id == source_id, Job.status.in_(
            [JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PAUSED],
        ))
    )
    for active in active_jobs:
        active.payload = {**(active.payload or {}), "pause_requested": True}
        if active.status == JobStatus.QUEUED:
            active.status = JobStatus.PAUSED
    installations = list(await session.scalars(select(OctxInstallation).where(OctxInstallation.source_id == source_id)))
    transfers = list(await session.scalars(select(OctxTransfer).where(OctxTransfer.target_source_id == source_id)))
    range_ids, _ = octx_delete_ranges(installations, transfers)
    range_ids.update(await session.scalars(select(SnapshotResource.partition_id).where(
        SnapshotResource.source_id == source_id, SnapshotResource.partition_id.is_not(None),
    )))
    range_ids.add(source.sag_source_config_id)
    for transfer in transfers:
        if transfer.status not in {OctxTransferStatus.READY, OctxTransferStatus.CANCELLED, OctxTransferStatus.EXPIRED}:
            transfer.cancellation_requested = True
    job = Job(type=JobType.DELETE_SOURCE, source_id=source_id, status=JobStatus.QUEUED)
    session.add(job)
    await session.flush()
    requests = {}
    for range_id in sorted(range_ids):
        requests[range_id] = range_delete_request(range_id, job.id).model_dump(mode="json")
    job.payload = set_scheduler({
        "target_source_id": source_id, "delete_requests": requests,
        "source_ranges": sorted(range_ids),
        "artifact_paths": sorted(paths), "candidate_directories": sorted(directories),
    }, priority=DELETE_PRIORITY)
    await touch_source_revision(session, source_id)
    await session.commit()
    await session.refresh(job)
    await _enqueue_persisted_job(job_queue, job.id)
    return job


async def sync_source(session: AsyncSession, source_id: str, *, job_queue: JobQueue) -> Job:
    """触发一次动态连接器同步（如网页抓取）。"""
    source = await get_source(session, source_id)
    if source.is_deleting:
        raise ConflictError("信源正在删除，无法同步")
    connector = registry.get(source.connector_kind)
    if not connector.meta.supports_sync:
        raise ValidationError("该连接器不支持同步")
    job = Job(type=JobType.SYNC_SOURCE, source_id=source.id, status=JobStatus.QUEUED)
    session.add(job)
    await session.commit()
    await session.refresh(job)
    from sag_api.services.document_service import _enqueue_persisted_job

    await _enqueue_persisted_job(job_queue, job.id)
    return job
