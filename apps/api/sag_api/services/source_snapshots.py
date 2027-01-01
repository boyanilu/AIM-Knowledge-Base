"""Source-scoped version history. Reads never reconcile, collect files or start work."""

from __future__ import annotations

from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from sqlalchemy import JSON, case, func, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from sag_api.core.config import settings
from sag_api.core.errors import ConflictError, IncompleteImageIndexError, NotFoundError, ServiceUnavailableError
from sag_api.db.base import new_id
from sag_api.db.models import Document, Job, SnapshotResource, Source, SourceSnapshot
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.sag.octx_vector_protocol import configured_embedding_identity, shared_vector_identity
from sag_api.schemas.source_snapshot import (
    SnapshotCreate,
    SnapshotDetail,
    SnapshotDocument,
    SnapshotEdit,
    SnapshotList,
    SnapshotOperation,
    SnapshotOut,
    SnapshotRestore,
)
from sag_api.services.source_operation_service import acquire_transfer_operation_lease

if TYPE_CHECKING:
    from sag_api.jobs.queue import JobQueue

ACTIVE = (JobStatus.QUEUED, JobStatus.RUNNING)
EXCLUDED = (DocumentStatus.PAUSED, DocumentStatus.FAILED)
CHANGED = "信源内容已变化，请刷新后重新确认"
BUSY = "信源正在处理文档或执行其他操作，请稍后重试"


def same_vector_space(identity: dict | None, current: dict | None) -> bool:
    return bool(
        shared_vector_identity([identity, current])
        and identity.get("model_fingerprint")
        and identity["model_fingerprint"] == current.get("model_fingerprint")
    )


def reusable(snapshot: SourceSnapshot) -> bool:
    return snapshot.summary["includes_vectors"] and same_vector_space(
        snapshot.summary.get("identity"), configured_embedding_identity(settings),
    )


def snapshot_out(row: SourceSnapshot) -> SnapshotOut:
    return SnapshotOut(
        id=row.id, name=row.name, note=row.note, created_at=row.created_at,
        updated_at=row.updated_at, size_bytes=row.size_bytes,
        requires_rebuild=not reusable(row), **row.summary,
    )


async def version_source(session: AsyncSession, source_id: str) -> Source:
    source = await session.get(Source, source_id, populate_existing=True)
    if source is None or source.is_deleting:
        raise NotFoundError("信源不存在或正在删除")
    return source


async def get_snapshot(
    session: AsyncSession, source_id: str, snapshot_id: str, *, detail: bool = False,
) -> SourceSnapshot:
    statement = select(SourceSnapshot).where(
        SourceSnapshot.id == snapshot_id, SourceSnapshot.source_id == source_id,
    )
    if detail:
        statement = statement.options(undefer(SourceSnapshot.manifest))
    snapshot = await session.scalar(statement)
    if snapshot is None:
        raise NotFoundError("快照不存在")
    return snapshot


def operation_out(job: Job) -> SnapshotOperation:
    elapsed = None
    if job.finished_at and job.started_at:
        elapsed = max(0, round((job.finished_at - job.started_at).total_seconds() * 1000))
    return SnapshotOperation(
        id=job.id, kind=job.payload["kind"], snapshot_id=job.payload["snapshot_id"],
        status=job.status, progress=job.progress, elapsed_ms=elapsed,
        error=(job.error or "快照操作失败，请重试") if job.status == JobStatus.FAILED else None,
    )


def _counts(session: AsyncSession, source_id: str):
    # CASE also works on servers which do not implement aggregate FILTER.
    ready = func.count(case(((Document.status == DocumentStatus.READY) & Document.has_publication, 1)))
    busy = func.count(case((Document.status.not_in((*EXCLUDED, DocumentStatus.READY)), 1)))
    pending_name = case((Document.has_incomplete_image_index, Document.filename))
    # OceanBase truncates GROUP_CONCAT at 1024 bytes by default. Keep the
    # inventory in this same read without changing connection-wide settings.
    if session.get_bind().dialect.name == "mysql":
        pending_images = func.json_arrayagg(pending_name, type_=JSON)
    else:
        pending_images = func.aggregate_strings(pending_name, "、")
    return select(ready.label("ready"), busy.label("busy"), func.count().label("total"), pending_images).where(
        Document.source_id == source_id, Document.is_active.is_(True),
    )


def _pending_names(value: str | list[str | None] | None) -> str | None:
    if isinstance(value, list):
        return "、".join(name for name in value if name is not None) or None
    return value


async def list_snapshots(session: AsyncSession, source_id: str) -> SnapshotList:
    # Use one statement even on SQLite without BEGIN for SELECT. A poll must never
    # pair the new task receipt with a previous revision or document inventory.
    counts = _counts(session, source_id).subquery()
    rows = (await session.execute(
        select(Source.snapshot_revision, Source.active_snapshot_id, Job, SourceSnapshot, counts)
        .select_from(Source).join(counts, true())
        .outerjoin(Job, Job.id == Source.snapshot_job_id)
        .outerjoin(SourceSnapshot, SourceSnapshot.source_id == Source.id)
        .where(Source.id == source_id, Source.is_deleting.is_(False))
        .order_by(SourceSnapshot.created_at.desc(), SourceSnapshot.id.desc())
        .execution_options(populate_existing=True)
    )).all()
    if not rows:
        raise NotFoundError("信源不存在或正在删除")
    revision, active_id, job, _, ready, busy, total, pending_images = rows[0]
    snapshots = [snapshot_out(row.SourceSnapshot) for row in rows if row.SourceSnapshot]
    return SnapshotList(
        source_id=source_id, revision=revision,
        active_snapshot_id=active_id, operation=operation_out(job) if job else None,
        ready_count=ready, excluded_count=total - ready - busy, busy_count=busy, snapshots=snapshots,
        incomplete_image_documents=_pending_names(pending_images),
        total_bytes=sum(item.size_bytes for item in snapshots),
    )


async def snapshot_detail(session: AsyncSession, source_id: str, snapshot_id: str) -> SnapshotDetail:
    snapshot = await get_snapshot(session, source_id, snapshot_id, detail=True)
    rows = (await session.execute(
        select(Source.snapshot_revision, Document).select_from(Source)
        .outerjoin(Document, (Document.source_id == Source.id) & Document.is_active.is_(True))
        .where(Source.id == source_id, Source.is_deleting.is_(False))
        .order_by(Document.created_at, Document.id)
        .execution_options(populate_existing=True)
    )).all()
    if not rows:
        raise NotFoundError("信源不存在或正在删除")
    current = {doc.snapshot_origin_id or doc.id: doc for _, doc in rows if doc}
    documents = []
    for item in snapshot.manifest["documents"]:
        doc = current.pop(item["origin"], None)
        same = doc and doc.status == DocumentStatus.READY and (
            doc.published_operation_id or doc.sag_source_id
        ) == item["publication"]
        documents.append(SnapshotDocument(
            **item, change="added" if doc is None else "unchanged" if same else "changed",
        ))
    documents.extend(
        SnapshotDocument(
            id=doc.id, filename=doc.filename, size_bytes=doc.size_bytes,
            chunk_count=doc.chunk_count, event_count=doc.event_count, change="removed",
        ) for doc in current.values()
    )
    return SnapshotDetail(snapshot=snapshot_out(snapshot), revision=rows[0].snapshot_revision, documents=documents)


@asynccontextmanager
async def version_gate(
    session: AsyncSession, source_id: str, owner: str, *,
    mode: Literal["worker", "history", "delete"] = "worker",
):
    """Separate short history edits from exclusive work on a source partition.

    An accepted job can wait behind cleanup. Its worker must acquire the source
    gate and recheck the revision before it can touch data. Deletion needs both
    gates because it removes a history item and may also reclaim a partition.
    """
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    resources = []
    if mode != "worker":
        resources.append(f"snapshot-control:{source_id}")
    if mode != "history":
        resources.append(f"source:{source_id}")
    # Background tasks are registered embedding writers. Synchronous deletion
    # can also drop parked vectors, and has no running job for a reset to drain.
    if mode == "delete":
        resources.append("workspace:embedding-index")
    async with AsyncExitStack() as stack:
        try:
            lost = await stack.enter_async_context(acquire_transfer_operation_lease(
                factory, resources, owner, drain_source_ids=[] if mode == "history" else [source_id],
                drain_timeout_seconds=0,
            ))
        except ConflictError as exc:
            raise ConflictError(BUSY, retryable=True) from exc
        try:
            yield lost
        except BaseException:
            await session.rollback()
            raise


async def _editable(session: AsyncSession, source_id: str) -> Source:
    source = await version_source(session, source_id)
    if source.snapshot_job_id:
        job = await session.get(Job, source.snapshot_job_id, populate_existing=True)
        if job and job.status in ACTIVE:
            raise ConflictError(BUSY)
    return source


async def queue_snapshot(
    session: AsyncSession, source_id: str, body: SnapshotCreate | SnapshotRestore, queue: JobQueue,
    *, snapshot_id: str | None = None,
) -> SnapshotOperation:
    from sag_api.services.settings_service import embedding_reset_pending

    # Always dispatch a committed job, including when releasing its lease fails.
    async with AsyncExitStack() as dispatch, version_gate(
        session, source_id, "version-admission", mode="history",
    ) as lost:
        source = await _editable(session, source_id)
        if source.snapshot_revision != body.expected_revision:
            raise ConflictError(CHANGED)
        ready, busy, _, pending_images = (await session.execute(_counts(session, source_id))).one()
        if isinstance(body, SnapshotCreate) and (names := _pending_names(pending_images)) is not None:
            raise IncompleteImageIndexError(names)
        if busy or await embedding_reset_pending(session):
            raise ConflictError(BUSY)
        now = datetime.now(UTC)
        if isinstance(body, SnapshotCreate):
            if not ready:
                raise ConflictError("没有已就绪的文档可保存")
            snapshot_id = new_id()
            options = {
                "kind": "create", "name": body.name or now.astimezone().strftime("%Y-%m-%d %H:%M:%S"),
                "note": body.note, "include_vectors": body.include_vectors,
            }
        else:
            await get_snapshot(session, source_id, snapshot_id)
            if source.active_snapshot_id == snapshot_id:
                raise ConflictError("该版本已是当前版本")
            options = {"kind": "restore"}
        job = Job(
            id=new_id(), type=JobType.SOURCE_SNAPSHOT, source_id=source_id,
            status=JobStatus.QUEUED, created_at=now,
            payload={
                **options, "snapshot_id": snapshot_id, "revision": body.expected_revision,
                "partition": source.sag_source_config_id,
            },
        )
        claimed = await session.execute(
            update(Source).where(
                Source.id == source_id, Source.is_deleting.is_(False),
                Source.snapshot_revision == body.expected_revision,
                Source.snapshot_job_id == source.snapshot_job_id,
            ).values(snapshot_job_id=job.id)
        )
        if claimed.rowcount != 1 or lost.is_set():
            raise ConflictError(CHANGED)
        session.add(job)
        await session.commit()
        dispatch.push_async_callback(queue.enqueue_durably, job.id)
        return operation_out(job)


async def edit_snapshot(
    session: AsyncSession, source_id: str, snapshot_id: str, body: SnapshotEdit,
) -> SnapshotOut:
    async with version_gate(session, source_id, "version-edit", mode="history"):
        await _editable(session, source_id)
        row = await get_snapshot(session, source_id, snapshot_id)
        row.name = body.name or row.name
        if "note" in body.model_fields_set:
            row.note = body.note
        await session.commit()
        await session.refresh(row)
        return snapshot_out(row)


async def delete_snapshot(
    session: AsyncSession, source_id: str, snapshot_id: str, engine_manager,
) -> None:
    from sag_api.services.source_version_cleanup import collect_resource

    async with version_gate(session, source_id, "version-delete", mode="delete") as lost:
        source = await _editable(session, source_id)
        row = await get_snapshot(session, source_id, snapshot_id)
        cached = await session.scalar(select(SnapshotResource).where(SnapshotResource.cache_for == row.id))
        if cached:
            cached.cache_for = None
        pending = SnapshotResource(source_id=source_id, archive_id=snapshot_id)
        session.add(pending)
        await session.execute(
            update(Source).where(Source.id == source_id, Source.active_snapshot_id == snapshot_id)
            .values(active_snapshot_id=None, snapshot_revision=Source.snapshot_revision + 1)
        )
        await session.delete(row)
        if lost.is_set():
            raise ConflictError(CHANGED)
        # A crash between SQL removal and disk deletion leaves an exact, retryable target.
        await session.commit()
        try:
            await collect_resource(session, source, pending, engine_manager)
            if cached:
                await collect_resource(session, source, cached, engine_manager)
        except Exception as exc:
            raise ServiceUnavailableError("快照已移出历史记录，存储清理失败，将自动重试") from exc
