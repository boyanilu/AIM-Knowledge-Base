"""Inspect active indexes and guard local empty-index changes against other writers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sag_api.core.config import Settings
from sag_api.core.edition import check_engine_override
from sag_api.core.error_taxonomy import ErrorCode
from sag_api.core.errors import ConflictError
from sag_api.core.logging import get_logger
from sag_api.db.base import new_id
from sag_api.db.models import (
    Document,
    Job,
    OctxOperationLease,
    OctxTransfer,
    SnapshotResource,
    Source,
    SourceSnapshot,
)
from sag_api.enums import JobStatus, JobType, OctxTransferDirection, OctxTransferStatus
from sag_api.sag import vector_schema
from sag_api.schemas.embedding_reset import ResetScope
from sag_api.schemas.system import VectorSchemaStatus
from sag_api.services.octx_checkpoint import has_import_progress
from sag_api.services.source_operation_service import acquire_operation_lease

log = get_logger("vector_schema")
INDEX_LEASE = "workspace:embedding-index"
_REPAIR = "empty-index:"


def _busy() -> ConflictError:
    return ConflictError("索引正在使用或已发生变化，请稍后重试。", code=ErrorCode.VECTOR_SCHEMA_BUSY)


async def repair_pending(session: AsyncSession) -> bool:
    return bool(await session.scalar(select(OctxOperationLease.owner_token).where(
        OctxOperationLease.resource_key == INDEX_LEASE,
        OctxOperationLease.owner_token.startswith(_REPAIR),
        OctxOperationLease.expires_at > datetime.now(UTC),
    )))


async def _writer_active(session: AsyncSession, owner: str | None) -> bool:
    from sag_api.services.embedding_reset import pending_target
    from sag_api.services.settings_service import EMBEDDING_WRITER_JOBS

    if await pending_target(session) is not None:
        return True
    writers = Job.type.in_(EMBEDDING_WRITER_JOBS | {JobType.RESET_EMBEDDINGS})
    if await session.scalar(select(Job.id).where(
        writers, Job.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
    ).limit(1)):
        return True
    # Match the same publication and control revision checked by full rebuild
    # at cutover. A stale checkpoint or a different paused writer still blocks.
    paused = await session.execute(
        select(Job, Document).outerjoin(Document, Document.id == Job.document_id)
        .where(writers, Job.status == JobStatus.PAUSED).execution_options(populate_existing=True)
    )
    for job, doc in paused:
        from sag_api.services.document_images import owns_image_phase

        if doc is None or not owns_image_phase(doc, job):
            return True
    active = select(OctxOperationLease.owner_token).where(
        OctxOperationLease.expires_at > datetime.now(UTC),
    )
    token = await session.scalar(active.where(OctxOperationLease.resource_key == INDEX_LEASE))
    if (owner is None and token) or (owner and not (token or "").startswith(owner + ":")):
        return True
    return bool(await session.scalar(active.where(OctxOperationLease.resource_key.startswith("source:")).limit(1)))


async def _protected_content(session: AsyncSession) -> bool:
    for model in (Document, SourceSnapshot, SnapshotResource):
        if await session.scalar(select(model.id).limit(1)):
            return True
    if await session.scalar(select(Source.id).where(
        Source.is_deleting | (Source.document_count > 0) | (Source.chunk_count > 0) | (Source.event_count > 0),
    ).limit(1)):
        return True
    # A failed transfer can own unpublished rows and files even after its job ends.
    # A saved plan alone is safe to regenerate on a new upload.
    transfers = select(OctxTransfer.status, OctxTransfer.checkpoint).where(
        OctxTransfer.direction == OctxTransferDirection.IMPORT,
        OctxTransfer.status.in_((OctxTransferStatus.QUEUED, OctxTransferStatus.IMPORTING,
                                 OctxTransferStatus.INDEXING, OctxTransferStatus.SWITCHING,
                                 OctxTransferStatus.FAILED)),
    )
    for status, saved in await session.execute(transfers.where(OctxTransfer.cancellation_requested.is_(False))):
        if status != OctxTransferStatus.FAILED:
            return True
        if saved and not saved.get("resumed_by") and (saved.get("files_staged") or has_import_progress(
            saved, staged=False,
        )):
            return True
    return False


async def inspect(
    session: AsyncSession, target: Settings, *, owner: str | None = None,
) -> tuple[VectorSchemaStatus, tuple[str, ...]]:
    expected = target.effective_embedding_schema_dimensions
    result = VectorSchemaStatus(status="unknown", expected_dimensions=expected, index_dimensions=[])
    try:
        data_dirs: tuple[str, ...] = ()
        local = None
        if target.sag_vector_provider == "lancedb":
            roots = {Path(target.effective_data_dir).absolute()}
            for config in await session.scalars(select(Source.config)):
                custom = ((config or {}).get("engine") or {}).get("data_dir")
                if custom:
                    check_engine_override(target, custom)
                    roots.add(Path(custom).absolute())
            data_dirs = tuple(sorted(map(str, roots)))
            local = await asyncio.to_thread(vector_schema.inspect_lancedb, data_dirs, target.active_vector_generation)
            widths = local.dimensions
        else:
            widths = await vector_schema.inspect_server_dimensions(target)
        result.index_dimensions = sorted(widths)
        if not widths:
            result.status = "missing"
        elif widths == {expected}:
            result.status = "compatible"
        elif await _writer_active(session, owner):
            result.status = "busy"
        elif await session.scalar(select(Document.id).where(Document.has_publication).limit(1)):
            result.status = "rebuild_required"
        elif (local is not None and local.populated) or await _protected_content(session):
            result.status = "protected"
        elif local is None or target.sag_relational_provider not in (None, "sqlite"):
            # A remote store cannot be proven empty from local metadata. Require
            # an explicit full rebuild and never offer local empty-index repair.
            result.status = "rebuild_required"
        elif await asyncio.to_thread(vector_schema.has_relational_content, data_dirs):
            result.status = "protected"
        else:
            result.status = "repairable"
        return result, data_dirs
    except Exception as exc:
        log.warning("无法检查向量索引 error_type=%s", type(exc).__name__)
        return result, ()


def _reject(status: VectorSchemaStatus) -> None:
    if status.status == "busy":
        raise _busy()
    if status.status in {"protected", "rebuild_required"}:
        message = ("已有入库文档，请在向量模型设置选择「全部向量」重建索引。" if status.status == "rebuild_required"
                   else "检测到未发布数据、快照或未完成的导入，请先检查相关任务。")
        raise ConflictError(message, code=ErrorCode.VECTOR_SCHEMA_PROTECTED)
    raise ConflictError("无法安全确认向量索引结构，请检查存储与访问权限。", code=ErrorCode.VECTOR_SCHEMA_INCOMPATIBLE)


async def check_reset_scope(session: AsyncSession, target: Settings, scope: ResetScope) -> None:
    status, _ = await inspect(session, target)
    if status.status in {"unsupported", "missing", "compatible"}:
        return
    # Only a full rebuild can change column widths. Do not let a direct
    # request bypass the protection for unreadable or unpublished data.
    if scope == "all" and status.status in {"repairable", "rebuild_required"}:
        return
    if status.status == "repairable":
        raise ConflictError("向量维度不匹配，请先重新初始化空索引。", code=ErrorCode.VECTOR_SCHEMA_INCOMPATIBLE)
    _reject(status)


async def initialize_if_needed(
    session: AsyncSession, target: Settings, runtime, commit: Callable[[str], Awaitable[None]], *, repair_only: bool,
) -> bool:
    """Return whether the request was handled here, including an idempotent repair."""
    status, directories = await inspect(session, target)
    if status.status in {"missing", "compatible"}:
        return repair_only
    if status.status == "unsupported" and not repair_only:
        return False
    if status.status != "repairable" or runtime is None or not runtime.ready:
        _reject(status)

    sessions = async_sessionmaker(session.bind, expire_on_commit=False)
    owner = _REPAIR + new_id()
    generation = new_id()
    candidate = target.model_copy(update={"active_vector_generation": generation})

    async def recheck() -> None:
        async with sessions() as current:
            checked, roots = await inspect(current, target, owner=owner)
            if lost.is_set() or checked != status or roots != directories:
                raise _busy()

    async def publish() -> None:
        # The runtime now excludes queries and engine creation, including warmup.
        await recheck()
        try:
            # Keep the lease row locked through the configuration commit. A
            # different process cannot replace an expired lease between the two.
            now = datetime.now(UTC)
            claim = await session.execute(update(OctxOperationLease).where(
                OctxOperationLease.resource_key == INDEX_LEASE,
                OctxOperationLease.owner_token.startswith(owner + ":"),
                OctxOperationLease.expires_at > now,
            ).values(heartbeat_at=now))
            if lost.is_set() or claim.rowcount != 1:
                raise _busy()
            await commit(generation)
        except BaseException:
            # __aexit__ releases the lease using a separate database connection.
            await session.rollback()
            raise

    # Claim the same resource as full resets. New jobs check this lease after
    # registering RUNNING. Never wait for admitted writers under the settings lock.
    async with acquire_operation_lease(sessions, [INDEX_LEASE], owner) as lost:
        await recheck()
        try:
            await vector_schema.prepare_empty_indexes(candidate, directories)
        except Exception as exc:
            log.warning("空索引初始化失败 error_type=%s", type(exc).__name__)
            raise ConflictError("空索引初始化失败，原配置已保留。", code=ErrorCode.VECTOR_SCHEMA_INCOMPATIBLE) from exc
        await runtime.apply_settings(candidate, reset_engines=True, publish=publish)
    return True
