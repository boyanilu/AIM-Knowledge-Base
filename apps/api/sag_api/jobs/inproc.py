"""进程内 asyncio 任务队列 —— 随 API 进程起停。

- N 个 worker 协程从队列取 job_id，加载 Job，维护状态机并分发处理器。
- 启动时核对文档断点，未完成的文档任务等待手动继续。
"""

from __future__ import annotations

import asyncio
import itertools
from contextvars import Context
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker

from sag_api.core.config import settings
from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ApiError, DocumentRestartRequiredError, ServiceUnavailableError, UpstreamError
from sag_api.core.logging import get_logger
from sag_api.db.models import Document, OctxTransfer, Source
from sag_api.db.models.job import job_payload_matches
from sag_api.enums import DocumentStatus, JobStatus, JobType, SourceStatus
from sag_api.jobs.control import JobDeleted, JobPaused, JobYielded
from sag_api.jobs.queue import JobQueue
from sag_api.jobs.scheduling import (
    DELETE_PRIORITY,
    DELETE_WAITING_SOURCE,
    MANUAL_RECOVERY,
    RESUME_PRIORITY,
    SOURCE_BUSY,
    SOURCE_MAINTENANCE,
    get_blocked_reason,
    get_priority,
    set_scheduler,
)
from sag_api.jobs.source_maintenance import SourceMaintenanceState
from sag_api.jobs.tasks import TASK_HANDLERS
from sag_api.sag import EngineManager
from sag_api.services.document_images import DocumentImageError, recover_document_images

log = get_logger("jobs")

# 退避基数（秒）：第 n 次重试等待 base**n。测试可 monkeypatch 缩短。
_BACKOFF_BASE_SECONDS = 2.0
_RECOVERY_LOCK_RETRIES = 4
_TRANSFER_GC_INTERVAL_SECONDS = 15 * 60
_MAINTENANCE_CLOSE_RETRY_SECONDS = 0.5
_RETRY_ENQUEUE_RETRY_SECONDS = 0.5
_MAINTENANCE_JOB_TYPES = {
    JobType.DELETE_DOCUMENT,
    JobType.DELETE_SOURCE,
}


def _now() -> datetime:
    return datetime.now(UTC)


def _is_retryable(exc: Exception) -> bool:
    """瞬时故障（限流/超时/上游暂不可用）可重试；输入/配置类错误不重试。"""
    # 显式实例标记优先于异常类型兜底，避免 retryable=False 的
    # UpstreamError 仍被 isinstance 分支误判为可重试。
    explicit_retryable = getattr(exc, "__dict__", {}).get("retryable")
    if isinstance(explicit_retryable, bool):
        return explicit_retryable
    return bool(getattr(exc, "retryable", False)) or isinstance(
        exc,
        (ServiceUnavailableError, UpstreamError, OperationalError),
    )


def _document_attempt(job):
    conditions = [
        Document.id == job.document_id,
        Document.is_active.is_(True),
        Document.control_revision == job.payload["control_revision"],
    ]
    if job.image_checkpoint:
        conditions.extend([
            Document.processing_stage == "image_indexing",
            Document.published_operation_id == job.image_checkpoint["operation_id"],
            Document.sag_source_id == job.image_checkpoint["publication_id"],
        ])
    return conditions


async def _mark_document_waiting_retry(session, job) -> bool:
    """Keep a retryable document active without discarding its checkpoint."""
    if job.type != JobType.PROCESS_DOCUMENT or not job.document_id:
        return True
    marked = await session.execute(
        update(Document)
        .where(
            *_document_attempt(job),
            Document.status.in_([
                DocumentStatus.PENDING, DocumentStatus.LOADING,
                DocumentStatus.EXTRACTING, DocumentStatus.FAILED,
            ]),
        )
        .values(
            status=DocumentStatus.PENDING,
            processing_stage="image_indexing" if job.image_checkpoint else "waiting_retry",
            processing_run_id=None, error=None,
        )
    )
    return marked.rowcount == 1


async def _set_processing_maintenance(session, job, *, blocked: bool) -> bool:
    """Only one writer may change a queued claim's exact scheduling payload."""
    from sag_api.db.models import Job

    payload = set_scheduler(
        job.payload, priority=None if blocked else RESUME_PRIORITY,
        blocked_reason=SOURCE_MAINTENANCE if blocked else None,
    )
    transition = update(Job).where(
        Job.id == job.id, Job.status == JobStatus.QUEUED, Job.claim_revision == job.claim_revision,
        job_payload_matches(session, job.payload),
    )
    if not blocked:
        payload["resume_requested"] = True
        transition = transition.where(
            Job.document_id.in_(
                select(Document.id).where(
                    Document.id == job.document_id, Document.source_id == job.source_id,
                    Document.is_active.is_(True),
                    Document.status.in_([DocumentStatus.PENDING, DocumentStatus.LOADING, DocumentStatus.EXTRACTING]),
                )
            ),
        )
    changed = await session.execute(
        transition.values(payload=payload).execution_options(synchronize_session="fetch")
    )
    return changed.rowcount == 1


async def _mark_document_queued(session, job) -> None:
    """A released worker no longer owns a live processing snapshot."""
    if job.type != JobType.PROCESS_DOCUMENT or not job.document_id:
        return
    await session.execute(
        update(Document)
        .where(
            *_document_attempt(job),
            Document.status.in_([DocumentStatus.PENDING, DocumentStatus.LOADING, DocumentStatus.EXTRACTING]),
        )
        .values(
            status=DocumentStatus.PENDING, processing_stage="image_indexing" if job.image_checkpoint else "queued",
            processing_run_id=None,
        )
    )


async def _converge_document_paused(session, job) -> None:
    """Finish a won pause transition without overwriting a concurrent resume."""
    from sag_api.db.models import Job

    if job.type != JobType.PROCESS_DOCUMENT or not job.document_id:
        return
    # A lost processing lease can pause the job before the receipt transaction
    # publishes the image checkpoint, without an explicit PAUSING transition.
    statuses = [
        DocumentStatus.PAUSING, DocumentStatus.PENDING, DocumentStatus.LOADING, DocumentStatus.EXTRACTING,
    ]
    await session.execute(
        update(Document)
        .where(
            *_document_attempt(job), Document.status.in_(statuses),
            select(Job.id).where(
                Job.id == job.id, Job.claim_revision == job.claim_revision,
                Job.status.in_([JobStatus.RUNNING, JobStatus.PAUSED]),
            ).exists(),
        )
        .values(status=DocumentStatus.PAUSED, processing_run_id=None, error=None)
    )


async def _pause_claimed_job(session, job) -> None:
    from sag_api.db.models import Job

    paused = await session.execute(
        update(Job)
        .where(
            Job.id == job.id,
            Job.status.in_([JobStatus.RUNNING, JobStatus.PAUSED]),
            Job.claim_revision == job.claim_revision,
        )
        .values(status=JobStatus.PAUSED, finished_at=None, error=None)
    )
    if paused.rowcount:
        await _converge_document_paused(session, job)
        log.info("任务已暂停 job=%s progress=%.0f%%", job.id, job.progress * 100)


async def _record_document_failure(session, job, error: Exception, message: str) -> bool:
    """Receipt and image errors can escape before the extraction handler records a failure."""
    changed = await session.execute(
        update(Document).where(
            *_document_attempt(job),
            Document.status.in_([DocumentStatus.PENDING, DocumentStatus.LOADING, DocumentStatus.EXTRACTING]),
        ).values(
            status=DocumentStatus.FAILED, error=message, processing_run_id=None,
            error_layer=getattr(error, "layer", ErrorLayer.API),
            error_stage=getattr(error, "stage", ErrorStage.PERSIST),
        )
    )
    if changed.rowcount:
        return True
    # Preserve an earlier domain error or a winning deletion. Only an
    # actual pause of this revision should leave that job resumable.
    status = await session.scalar(select(Document.status).where(*_document_attempt(job)))
    return status not in {DocumentStatus.PAUSING, DocumentStatus.PAUSED}


class InProcessAsyncQueue(JobQueue):
    def __init__(
        self,
        session_factory: async_sessionmaker,
        engine_manager: EngineManager,
        *,
        concurrency: int = 2,
    ) -> None:
        self._session_factory = session_factory
        self._engine_manager = engine_manager
        self._concurrency = concurrency
        self._queue: asyncio.PriorityQueue[tuple[int, int, str]] = asyncio.PriorityQueue()
        self._enqueue_sequence = itertools.count()
        self._workers: list[asyncio.Task] = []
        self._transfer_gc_task: asyncio.Task | None = None
        self._retry_tasks: set[asyncio.Task] = set()
        self._index_writable = asyncio.Event()
        self._index_writable.set()
        self._universe_user_locks: dict[str, asyncio.Lock] = {}
        self._maintenance = SourceMaintenanceState()
        self._started = False

    # --- 维护窗口状态的兼容访问器 ---
    # 状态本身已移入 SourceMaintenanceState（见 sag_api/jobs/source_maintenance.py）；
    # 这里保留原有字段名，让既有调用点与测试继续按原方式读写。

    @property
    def _source_maintenance_jobs(self) -> dict[str, set[str]]:
        return self._maintenance.jobs

    @property
    def _source_maintenance_tasks(self) -> dict[str, asyncio.Task]:
        return self._maintenance.tasks

    @property
    def _source_maintenance_ready(self) -> set[str]:
        return self._maintenance.ready

    @property
    def _source_maintenance_dispatched(self) -> dict[str, str]:
        return self._maintenance.dispatched

    @property
    def _source_maintenance_closing(self) -> set[str]:
        return self._maintenance.closing

    async def enqueue(self, job_id: str) -> None:
        from sag_api.db.models import Job

        for attempt in range(_RECOVERY_LOCK_RETRIES):
            try:
                async with self._session_factory() as session:
                    job = await session.get(Job, job_id)
                    if job is None:
                        return
                    if get_blocked_reason(job.payload) == MANUAL_RECOVERY:
                        return
                    if job.type == JobType.PROCESS_DOCUMENT and job.source_id:
                        if job.status != JobStatus.QUEUED:
                            return
                        source = await session.get(Source, job.source_id, populate_existing=True)
                        if source is None or source.is_deleting:
                            job.status = JobStatus.PAUSED
                            job.payload = set_scheduler(job.payload, blocked_reason=SOURCE_MAINTENANCE)
                            await session.commit()
                            return
                    if job.type in _MAINTENANCE_JOB_TYPES and job.source_id:
                        source_id = job.source_id
                        if self._maintenance.dispatched.get(source_id) == job_id:
                            return
                        self.begin_source_maintenance(source_id, job_id)
                        if job.status == JobStatus.QUEUED:
                            job.payload = set_scheduler(job.payload, blocked_reason=DELETE_WAITING_SOURCE)
                            await session.commit()
                        if source_id in self._maintenance.ready:
                            await self._dispatch_next_maintenance(source_id)
                        else:
                            self._schedule_source_maintenance(source_id)
                        return
                    if job.type == JobType.PROCESS_DOCUMENT and job.source_id:
                        source_id = job.source_id
                        if self.source_maintenance_requested(source_id):
                            if get_blocked_reason(job.payload) == SOURCE_MAINTENANCE:
                                return
                            if not await _set_processing_maintenance(session, job, blocked=True):
                                return
                            await session.commit()
                            # The closing scan may have run before this commit.
                            if self.source_maintenance_requested(source_id):
                                return
                        if source_id in self._maintenance.closing:
                            self._maintenance.deferred.setdefault(source_id, set()).add(job_id)
                            return
                        if get_blocked_reason(job.payload) == SOURCE_MAINTENANCE:
                            if not await _set_processing_maintenance(session, job, blocked=False):
                                return
                            await session.commit()
                    if get_blocked_reason(job.payload):
                        return
                    priority = get_priority(job.payload)
                await self._queue.put((priority, next(self._enqueue_sequence), job_id))
                return
            except OperationalError as error:
                locked = "database is locked" in str(error).lower()
                if not locked or attempt == _RECOVERY_LOCK_RETRIES - 1:
                    raise
                await asyncio.sleep(0.08 * (2**attempt))

    async def enqueue_durably(self, job_id: str) -> None:
        """Dispatch now when possible and supervise a retry after any failure."""
        try:
            await self.enqueue(job_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - durable row remains recoverable
            log.exception("持久化任务首次派发失败，转后台重排 job=%s", job_id, extra={"job_id": job_id})
            self._schedule_retry(job_id, 0.0)

    def begin_source_maintenance(self, source_id: str, job_id: str) -> None:
        self._maintenance.jobs.setdefault(source_id, set()).add(job_id)

    def source_maintenance_requested(self, source_id: str) -> bool:
        return bool(self._maintenance.jobs.get(source_id))

    def request_source_stop(self, source_id: str) -> None:
        self._maintenance.stop_requested.add(source_id)

    def clear_source_stop(self, source_id: str) -> None:
        self._maintenance.stop_requested.discard(source_id)

    def source_stop_requested(self, source_id: str) -> bool:
        return source_id in self._maintenance.stop_requested

    def _schedule_source_maintenance(self, source_id: str) -> None:
        current = self._maintenance.tasks.get(source_id)
        if current is not None and not current.done():
            return
        # Shared work and its completion callback must outlive the request without retaining it.
        task = asyncio.create_task(
            self._coordinate_source_maintenance(source_id),
            name=f"sag-source-maintenance-{source_id}",
            context=Context(),
        )
        self._maintenance.tasks[source_id] = task

        def discard(completed: asyncio.Task) -> None:
            if self._maintenance.tasks.get(source_id) is completed:
                self._maintenance.tasks.pop(source_id, None)

        task.add_done_callback(discard, context=Context())

    async def _record_source_maintenance_window_failure(
        self,
        source_id: str,
        error: Exception,
    ) -> bool:
        """Bound maintenance admission failures and persist their final state."""
        from sag_api.db.models import Job

        registered_ids = set(self._maintenance.jobs.get(source_id, set()))
        if not registered_ids:
            return False

        message = getattr(error, "message", None) or str(error)
        retry_ids: set[str] = set()
        async with self._session_factory() as session:
            jobs = list(
                (
                    await session.scalars(
                        select(Job).where(
                            Job.id.in_(registered_ids),
                            Job.source_id == source_id,
                            Job.type.in_(_MAINTENANCE_JOB_TYPES),
                            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
                        )
                    )
                ).all()
            )
            for job in jobs:
                job.attempts += 1
                if _is_retryable(error) and job.attempts < settings.job_max_attempts:
                    job.status = JobStatus.QUEUED
                    job.finished_at = None
                    job.error = f"第 {job.attempts} 次建立信源维护窗口失败，将重试：{message}"
                    retry_ids.add(job.id)
                    if job.type == JobType.DELETE_DOCUMENT and job.document_id:
                        document = await session.get(Document, job.document_id)
                        if document is not None:
                            document.status = DocumentStatus.DELETING
                            document.error = None
                    if job.type == JobType.DELETE_SOURCE:
                        source = await session.get(Source, source_id)
                        if source is not None:
                            source.status = SourceStatus.DELETING
                    continue

                job.status = JobStatus.FAILED
                job.error = message
                job.finished_at = _now()
                if job.type == JobType.DELETE_DOCUMENT and job.document_id:
                    document = await session.get(Document, job.document_id)
                    if document is not None:
                        document.status = DocumentStatus.DELETE_FAILED
                        document.error = message
                if job.type == JobType.DELETE_SOURCE:
                    source = await session.get(Source, source_id)
                    if source is not None:
                        source.status = SourceStatus.DELETE_FAILED
            await session.commit()

        active = self._maintenance.jobs.get(source_id)
        if active is None:
            return False
        terminal_ids = registered_ids - retry_ids
        active.difference_update(terminal_ids)
        dispatched = self._maintenance.dispatched.get(source_id)
        if dispatched in terminal_ids:
            self._maintenance.dispatched.pop(source_id, None)
        return bool(active)

    async def _release_maintenance_lease(self, source_id: str) -> None:
        """Retry the original admission pause even if the source was switched or deleted."""
        leases = self._maintenance.leases
        if source_id not in leases:
            return
        lease = leases[source_id]
        await self._engine_manager.end_document_maintenance(lease)
        if leases.get(source_id) is lease:
            leases.pop(source_id, None)

    async def _coordinate_source_maintenance(self, source_id: str) -> None:
        """Wait for a maintenance window without consuming a job worker."""
        from sag_api.db.models import Source

        delay = 0.5
        while self.source_maintenance_requested(source_id):
            window_open = False
            source = None
            source_config_id = ""
            try:
                async with self._session_factory() as session:
                    source = await session.get(Source, source_id)
                    if source is None:
                        return
                    source_config_id = source.sag_source_config_id
                self._maintenance.leases[source_id] = await self._engine_manager.begin_document_maintenance(
                    source_config_id,
                    source=source,
                )
                window_open = True
                if not self.source_maintenance_requested(source_id):
                    await self._release_maintenance_lease(source_id)
                    return
                self._maintenance.ready.add(source_id)
                await self._dispatch_next_maintenance(source_id)
                if (
                    source_id not in self._maintenance.ready
                    and source_id not in self._maintenance.closing
                    and self.source_maintenance_requested(source_id)
                ):
                    # A new control request arrived while this coordinator was
                    # closing an empty/ghost window. Reuse the tracked task to
                    # open the next window instead of spawning an untracked one.
                    continue
                return
            except asyncio.CancelledError:
                if window_open and source is not None:
                    try:
                        await self._release_maintenance_lease(source_id)
                    except Exception:  # noqa: BLE001 - stop() retries ready windows
                        self._maintenance.ready.add(source_id)
                        log.exception(
                            "取消协调器时释放信源维护窗口失败 source=%s",
                            source_id,
                        )
                    else:
                        self._maintenance.ready.discard(source_id)
                else:
                    self._maintenance.ready.discard(source_id)
                raise
            except Exception as error:  # noqa: BLE001 - coordinator retries off-worker
                if window_open and source is not None:
                    log.exception("信源维护窗口内协调失败 source=%s", source_id)
                    self._maintenance.ready.add(source_id)
                    while source_id in self._maintenance.ready:
                        try:
                            await self._release_maintenance_lease(source_id)
                            self._maintenance.ready.discard(source_id)
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001 - retry before reopening
                            log.exception(
                                "重试释放信源维护窗口失败 source=%s",
                                source_id,
                            )
                            await asyncio.sleep(delay)
                else:
                    log.error("建立信源维护窗口失败", extra={"error_code": "maintenance_failed", "failure": error})
                    self._maintenance.ready.discard(source_id)

                try:
                    retry = await self._record_source_maintenance_window_failure(
                        source_id,
                        error,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - preserve fence until persisted
                    log.exception(
                        "持久化信源维护窗口失败状态异常，后台重试 source=%s",
                        source_id,
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30.0)
                    continue
                if not retry:
                    await self._close_source_maintenance(source_id)
                    return
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)

    async def _dispatch_next_maintenance(self, source_id: str) -> None:
        """Dispatch at most one maintenance job per source while its window stays open."""
        if source_id not in self._maintenance.ready or source_id in self._maintenance.closing:
            return
        from sag_api.db.models import Job

        active_ids = self._maintenance.jobs.get(source_id, set())
        if not active_ids:
            return
        registered_ids = set(active_ids)
        registered_dispatched = self._maintenance.dispatched.get(source_id)
        query_ids = set(registered_ids)
        if registered_dispatched is not None:
            query_ids.add(registered_dispatched)
        close_empty_window = False
        async with self._session_factory() as session:
            live_jobs = list(
                (
                    await session.scalars(
                        select(Job)
                        .where(
                            Job.id.in_(query_ids),
                            Job.source_id == source_id,
                            Job.type.in_(_MAINTENANCE_JOB_TYPES),
                            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
                        )
                        .order_by(Job.created_at, Job.id)
                    )
                ).all()
            )
            live_ids = {candidate.id for candidate in live_jobs}
            stale_ids = registered_ids - live_ids
            current_ids = self._maintenance.jobs.get(source_id)
            if current_ids is None:
                return
            # Only remove IDs from the snapshot queried above. A new maintenance
            # request may be registered while the database query is awaiting;
            # it must survive this reconciliation and open its own window.
            current_ids.difference_update(stale_ids)
            dispatched = self._maintenance.dispatched.get(source_id)
            if dispatched is not None and dispatched == registered_dispatched and dispatched not in live_ids:
                self._maintenance.dispatched.pop(source_id, None)
                dispatched = None
            if stale_ids:
                log.warning(
                    "清理失效的信源维护任务 source=%s jobs=%s",
                    source_id,
                    sorted(stale_ids),
                )
            if source_id not in self._maintenance.ready or source_id in self._maintenance.closing:
                return
            if not current_ids:
                close_empty_window = True
            else:
                running = next(
                    (
                        candidate
                        for candidate in live_jobs
                        if candidate.id in current_ids and candidate.status == JobStatus.RUNNING
                    ),
                    None,
                )
                if running is not None:
                    self._maintenance.dispatched[source_id] = running.id
                    return
                if dispatched is not None:
                    return
                job = next(
                    (
                        candidate
                        for candidate in live_jobs
                        if candidate.id in current_ids and candidate.status == JobStatus.QUEUED
                    ),
                    None,
                )
                if job is None:
                    return
                job.payload = set_scheduler(job.payload, blocked_reason=None)
                priority = get_priority(job.payload)
                job_id = job.id
                # Both enqueue() and the coordinator may dispatch. Reserve the
                # source before the next await, but publish only after commit.
                self._maintenance.dispatched[source_id] = job_id
                try:
                    await session.commit()
                    await self._queue.put((priority, next(self._enqueue_sequence), job_id))
                except BaseException:
                    if self._maintenance.dispatched.get(source_id) == job_id:
                        self._maintenance.dispatched.pop(source_id, None)
                    raise
        if close_empty_window:
            await self._close_source_maintenance(source_id)

    async def _close_source_maintenance(self, source_id: str) -> None:
        if source_id in self._maintenance.closing:
            return
        self._maintenance.closing.add(source_id)

        from sag_api.db.models import Job, Source

        current_task = asyncio.current_task()
        coordinator = self._maintenance.tasks.get(source_id)
        closing_in_coordinator = coordinator is current_task
        try:
            if coordinator is not None and not closing_in_coordinator and not coordinator.done():
                coordinator.cancel()
                await asyncio.gather(coordinator, return_exceptions=True)

            # First make every blocked PROCESS job durable. If engine release
            # then fails transiently, retain these IDs and retry only the engine
            # phase so no wake-up can be lost or duplicated.
            while True:
                candidate_ready_ids: set[str] = set()
                candidate_source = None
                try:
                    async with self._session_factory() as session:
                        candidate_source = await session.get(Source, source_id)
                        rows = list(
                            (
                                await session.scalars(
                                    select(Job)
                                    .where(
                                        Job.source_id == source_id,
                                        Job.type == JobType.PROCESS_DOCUMENT,
                                        Job.status == JobStatus.QUEUED,
                                    )
                                    .join(
                                        Document,
                                        Job.document_id == Document.id,
                                    )
                                    .where(
                                        Document.status.in_(
                                            [
                                                DocumentStatus.PENDING,
                                                DocumentStatus.LOADING,
                                                DocumentStatus.EXTRACTING,
                                            ]
                                        )
                                    )
                                )
                            ).all()
                        )
                        for blocked in rows:
                            if candidate_source is None or candidate_source.is_deleting:
                                continue
                            if get_blocked_reason(blocked.payload) != SOURCE_MAINTENANCE:
                                continue
                            if await _set_processing_maintenance(session, blocked, blocked=False):
                                candidate_ready_ids.add(blocked.id)
                        await session.commit()
                    ready_ids = candidate_ready_ids
                    break
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - close must remain retryable
                    log.exception(
                        "持久化信源维护唤醒失败，后台重试 source=%s",
                        source_id,
                    )
                    await asyncio.sleep(_MAINTENANCE_CLOSE_RETRY_SECONDS)

            # Persist wake-ups before reopening engine admission. A restart can
            # recover this durable state even if cancellation happens before the
            # in-memory enqueue below.
            while source_id in self._maintenance.leases:
                try:
                    await self._release_maintenance_lease(source_id)
                    break
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - keep the window tracked and retry
                    log.exception(
                        "释放信源维护窗口失败，后台重试 source=%s",
                        source_id,
                    )
                    await asyncio.sleep(_MAINTENANCE_CLOSE_RETRY_SECONDS)

            self._maintenance.ready.discard(source_id)
            self._maintenance.closing.discard(source_id)
            ready_ids.update(self._maintenance.deferred.pop(source_id, ()))
            if self.source_maintenance_requested(source_id):
                # A new control request can arrive while the old window closes.
                # The current coordinator continues its loop; a worker-owned
                # close starts a fresh coordinator after the old one is gone.
                if not closing_in_coordinator:
                    self._schedule_source_maintenance(source_id)
            else:
                self._maintenance.jobs.pop(source_id, None)
            for ready_id in ready_ids:
                await self.enqueue_durably(ready_id)
        finally:
            # Never leave a source permanently fenced if database or engine
            # cleanup is cancelled during shutdown.
            self._maintenance.closing.discard(source_id)

    async def finish_source_maintenance(self, source_id: str, job_id: str) -> None:
        active = self._maintenance.jobs.get(source_id)
        if active is not None:
            active.discard(job_id)
        if self._maintenance.dispatched.get(source_id) == job_id:
            self._maintenance.dispatched.pop(source_id, None)
        if active:
            if source_id in self._maintenance.ready:
                await self._dispatch_next_maintenance(source_id)
            else:
                self._schedule_source_maintenance(source_id)
            return
        await self._close_source_maintenance(source_id)

    def _schedule_retry(self, job_id: str, delay: float) -> None:
        """退避后重新入队（不阻塞 worker）。"""

        async def _later() -> None:
            try:
                await asyncio.sleep(delay)
                retry_delay = _RETRY_ENQUEUE_RETRY_SECONDS
                while True:
                    try:
                        await self.enqueue(job_id)
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - durable row needs dispatch
                        log.exception("延迟重排入队失败，后台重试 job=%s", job_id, extra={"job_id": job_id})
                        await asyncio.sleep(retry_delay)
                        retry_delay = min(max(retry_delay * 2, 0.0), 60.0)
            except asyncio.CancelledError:
                pass

        task = asyncio.create_task(_later(), name=f"sag-retry-{job_id}", context=Context())
        self._retry_tasks.add(task)
        task.add_done_callback(self._retry_tasks.discard, context=Context())

    async def _schedule_transfer_gc(self) -> None:
        from sag_api.services.octx_gc_service import schedule_transfer_gc
        from sag_api.services.source_version_cleanup import schedule_snapshot_cleanup

        while True:
            await asyncio.sleep(_TRANSFER_GC_INTERVAL_SECONDS)
            try:
                async with self._session_factory() as session:
                    job = await schedule_transfer_gc(session)
                    snapshot_jobs = await schedule_snapshot_cleanup(session)
                    job_id = job.id if job is not None else None
                    # Persist expired decisions even when a sweep is already queued.
                    await session.commit()
                if job_id is not None:
                    await self.enqueue_durably(job_id)
                for snapshot_job in snapshot_jobs:
                    await self.enqueue_durably(snapshot_job)
            except Exception:
                log.exception("定期调度过期导入导出文件清理失败")

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        try:
            # Recover before workers begin consuming so a failed startup cannot
            # leave detached workers holding database sessions.
            await self._recover()
            for i in range(self._concurrency):
                self._workers.append(asyncio.create_task(self._worker_loop(i), name=f"sag-worker-{i}"))
            self._transfer_gc_task = asyncio.create_task(self._schedule_transfer_gc(), name="sag-transfer-gc")
        except BaseException:
            await self.stop()
            raise
        log.info("任务队列已启动（并发=%d）", self._concurrency)

    async def stop(self) -> None:
        if self._transfer_gc_task is not None:
            self._transfer_gc_task.cancel()
            await asyncio.gather(self._transfer_gc_task, return_exceptions=True)
            self._transfer_gc_task = None
        # Stop every task that can mutate maintenance state before reading that
        # state. In particular, a delete worker may finish maintenance while
        # shutdown is awaiting a database lookup; iterating the live set there
        # used to raise ``Set changed size during iteration`` and abort the rest
        # of application cleanup.
        maintenance_tasks = list(self._maintenance.tasks.values())
        for task in maintenance_tasks:
            task.cancel()
        retry_tasks = list(self._retry_tasks)
        for t in retry_tasks:
            t.cancel()
        workers = list(self._workers)
        for worker in workers:
            worker.cancel()

        if maintenance_tasks:
            await asyncio.gather(*maintenance_tasks, return_exceptions=True)
        if retry_tasks:
            await asyncio.gather(*retry_tasks, return_exceptions=True)
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._maintenance.tasks.clear()
        self._retry_tasks.clear()
        self._workers.clear()

        for source_id in tuple(self._maintenance.leases):
            try:
                await self._release_maintenance_lease(source_id)
            except Exception:  # noqa: BLE001 - one source must not abort shutdown
                log.exception("停机释放信源维护窗口失败 source=%s", source_id)
        self._universe_user_locks.clear()
        self._maintenance.jobs.clear()
        self._maintenance.ready.clear()
        self._maintenance.dispatched.clear()
        self._maintenance.closing.clear()
        self._maintenance.deferred.clear()
        self._started = False

    async def _recover(self) -> None:
        """Read receipts and gate unfinished document work until a manual action."""
        from sag_api.db.models import Job, Source
        from sag_api.services.document_service import (
            DocumentReceipt,
            qualify_historical_publications,
            reconcile_document_receipt,
        )
        from sag_api.services.source_version_cleanup import schedule_snapshot_cleanup

        def orphan_delete_payload(document_id: str) -> dict:
            return set_scheduler(
                {"target_document_id": document_id}, priority=DELETE_PRIORITY, blocked_reason=MANUAL_RECOVERY,
            )

        def paused_stage(document: Document, job: Job) -> str:
            # The scheduler and PAUSED status prevent execution independently
            # of the last observed step displayed to the user.
            if job.image_checkpoint:
                return "image_indexing"
            payload = job.payload or {}
            if job.type != JobType.PROCESS_DOCUMENT or payload.get("restart_required"):
                return "waiting_manual"
            stage = document.processing_stage
            if stage in {"parsing", "chunking", "indexing", "waiting_extraction", "extracting"}:
                return stage
            # Queuing, retry and older restarts can replace the step. Only
            # infer extraction from partial progress on a bound operation.
            if (
                stage in {"queued", "waiting_retry", "waiting_manual"} and payload.get("process_request")
                and 0 < (document.processed_chunks or 0) < (document.total_chunks or 0)
            ):
                return "extracting"
            return "waiting_manual"

        manual_types = {
            JobType.PROCESS_DOCUMENT, JobType.REPROCESS_DOCUMENT, JobType.DELETE_DOCUMENT, JobType.DELETE_SOURCE,
        }
        dispatch_ids = []
        for attempt in range(_RECOVERY_LOCK_RETRIES):
            try:
                async with self._session_factory() as session:
                    await qualify_historical_publications(session)
                    await schedule_snapshot_cleanup(session)
                    await session.commit()
                    rows = list(
                        (
                            await session.scalars(
                                select(Job).where(
                                    Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PAUSED])
                                )
                            )
                        ).all()
                    )
                    active_by_document = {}
                    for candidate in rows:
                        target = candidate.document_id or str((candidate.payload or {}).get("target_document_id") or "")
                        if target and candidate.type in manual_types:
                            active_by_document.setdefault((target, candidate.type), []).append(candidate)
                    for candidates in active_by_document.values():
                        keeper = max(
                            candidates,
                            key=lambda candidate: (
                                bool((candidate.payload or {}).get("process_request")),
                                candidate.started_at is not None,
                                candidate.created_at,
                                candidate.id,
                            ),
                        )
                        for duplicate in candidates:
                            if duplicate.id == keeper.id:
                                continue
                            duplicate.status = JobStatus.FAILED
                            duplicate.error = "任务已被较新的文档任务取代"
                            duplicate.finished_at = _now()
                            duplicate.payload = {**(duplicate.payload or {}), "superseded_by_job_id": keeper.id}
                    await session.commit()
                    for job in rows:
                        await session.refresh(job)
                        if job.status == JobStatus.FAILED:
                            continue
                        if job.type not in manual_types:
                            if job.status == JobStatus.RUNNING:
                                job.status = JobStatus.QUEUED
                                await session.commit()
                            continue
                        job_record_id = job.id
                        target = job.document_id or str((job.payload or {}).get("target_document_id") or "")
                        document = await session.get(Document, target) if target else None
                        # Older restarts inserted an empty placeholder over a failed cleanup.
                        # Detach only untouched placeholders when the bound operation still exists.
                        if (
                            job.type == JobType.DELETE_DOCUMENT and job.status == JobStatus.PAUSED
                            and document is not None and document.status == DocumentStatus.DELETE_FAILED
                            and job.document_id == document.id and job.source_id == document.source_id
                            and job.started_at is None and not job.attempts and not job.claim_revision
                            and not job.progress and not job.error and job.payload == orphan_delete_payload(target)
                        ):
                            original = await session.scalar(
                                select(Job).where(
                                    Job.document_id == target, Job.source_id == job.source_id,
                                    Job.type == JobType.DELETE_DOCUMENT, Job.status == JobStatus.FAILED,
                                    Job.created_at <= job.created_at,
                                ).order_by(Job.created_at.desc(), Job.id.desc()).limit(1)
                            )
                            if original and original.payload.get("delete_requests") and not original.payload.get(
                                "superseded_by_job_id"
                            ):
                                job.document_id = None
                                job.status = JobStatus.FAILED
                                job.error = "已恢复原删除失败任务"
                                job.finished_at = _now()
                                job.payload = {**job.payload, "superseded_by_job_id": original.id}
                                await session.commit()
                                continue
                        source = await session.get(Source, job.source_id) if job.source_id else None
                        saved = (job.payload or {}).get("process_request")
                        if (
                            job.type == JobType.PROCESS_DOCUMENT
                            and saved
                            and source is not None
                            and document is not None
                            and document.status not in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}
                        ):
                            try:
                                receipt = await reconcile_document_receipt(
                                    session, source, document, job, self._engine_manager, recover_progress=True,
                                )
                                if receipt == DocumentReceipt.COMPLETE:
                                    continue
                                if receipt == DocumentReceipt.IMAGES and await recover_document_images(
                                    session, source, document, job, self._engine_manager,
                                ):
                                    continue
                                await session.refresh(job)
                                await session.refresh(document)
                            except Exception as error:  # noqa: BLE001 - one unreadable receipt cannot start or erase work
                                log.warning(
                                    "启动读取文档结果失败 job=%s error_type=%s", job_record_id, type(error).__name__
                                )
                                await session.rollback()
                                await session.refresh(job)
                                if document is not None:
                                    await session.refresh(document)
                        payload = dict(job.payload or {})
                        payload.pop("resume_requested", None)
                        job.payload = set_scheduler(payload, blocked_reason=MANUAL_RECOVERY)
                        job.status = JobStatus.PAUSED
                        job.finished_at = None
                        if (
                            document is not None and document.is_active
                            and payload.get("control_revision", document.control_revision) == document.control_revision
                            and document.status not in {
                                DocumentStatus.READY, DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED,
                            }
                        ):
                            document.status = DocumentStatus.PAUSED
                            document.processing_stage = paused_stage(document, job)
                            document.processing_run_id = None
                        await session.commit()
                    # A lost cleanup Job must not cause an orphan to be deleted automatically.
                    deleting = list(
                        (
                            await session.scalars(
                                select(Document).join(Source, Document.source_id == Source.id).where(
                                    Document.status.in_([DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED]),
                                    Source.is_deleting.is_(False),
                                )
                            )
                        ).all()
                    )
                    for document in deleting:
                        cleanup = await session.scalar(
                            select(Job.id)
                            .where(
                                Job.document_id == document.id,
                                Job.type == JobType.DELETE_DOCUMENT,
                                # Failed cleanup still owns its bound delete requests and error.
                                Job.status.in_([
                                    JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PAUSED, JobStatus.FAILED,
                                ]),
                            )
                            .limit(1)
                        )
                        if cleanup is None:
                            session.add(
                                Job(
                                    type=JobType.DELETE_DOCUMENT,
                                    source_id=document.source_id,
                                    document_id=document.id,
                                    status=JobStatus.PAUSED,
                                    payload=orphan_delete_payload(document.id),
                                )
                            )
                    await session.commit()
                    pending = list(
                        (
                            await session.scalars(
                                select(Job)
                                .where(
                                    Job.status == JobStatus.QUEUED,
                                )
                                .order_by(Job.created_at, Job.id)
                            )
                        ).all()
                    )
                    dispatch_ids = [job.id for job in pending if not get_blocked_reason(job.payload)]
                break
            except OperationalError as error:
                if "database is locked" not in str(error).lower() or attempt == _RECOVERY_LOCK_RETRIES - 1:
                    raise
                await asyncio.sleep(0.08 * (2**attempt))
        for job_id in dispatch_ids:
            await self.enqueue(job_id)

    async def _worker_loop(self, idx: int) -> None:
        worker = asyncio.current_task()
        # Cancellation is forwarded to the job. Its cleanup may return or
        # raise another exception, so check the worker before taking more work.
        while worker is None or not worker.cancelling():
            _priority, _sequence, job_id = await self._queue.get()
            running = asyncio.create_task(self._run(job_id), name=f"sag-job-{job_id}")
            try:
                await running
            except asyncio.CancelledError:
                if worker is not None and worker.cancelling():
                    raise
                log.info("worker#%d 已取消 job=%s", idx, job_id)
            except Exception:  # noqa: BLE001
                log.exception("worker#%d 处理 job=%s 异常", idx, job_id, extra={"job_id": job_id})
            finally:
                self._queue.task_done()

    async def _run(self, job_id: str) -> None:
        from sag_api.db.models import Job
        from sag_api.services.settings_service import EMBEDDING_WRITER_JOBS

        async with self._session_factory() as session:
            job = await session.get(Job, job_id)
            # 队列里可能残留暂停前的 job_id，也可能被重复 enqueue；只有 QUEUED
            # 才能启动，避免同一任务被两个 worker 同时执行。
            if job is None or job.status != JobStatus.QUEUED:
                return
            kind = job.type
            universe_user_id = (
                str((job.payload or {}).get("user_id") or "") if job.type == JobType.INDEX_UNIVERSE else ""
            )

        if kind in EMBEDDING_WRITER_JOBS:
            # Park this worker until cutover instead of repeatedly claiming queued writes.
            await self._index_writable.wait()
        if universe_user_id:
            lock = self._universe_user_locks.setdefault(universe_user_id, asyncio.Lock())
            async with lock:
                await self._run_job(job_id)
            return
        await self._run_job(job_id)

    async def _run_job(self, job_id: str) -> None:
        from sag_api.db.models import Job
        from sag_api.services.settings_service import EMBEDDING_WRITER_JOBS, embedding_reset_pending

        async with self._session_factory() as session:
            job = await session.get(Job, job_id)
            if job is None or job.status != JobStatus.QUEUED:
                return
            if job.type == JobType.REPROCESS_DOCUMENT:
                from sag_api.services.document_service import hold_document_for_restart

                if not await hold_document_for_restart(session, job, DocumentRestartRequiredError("legacy_checkpoint")):
                    job.status = JobStatus.PAUSED
                    job.payload = set_scheduler(
                        {**(job.payload or {}), "restart_required": "legacy_checkpoint"},
                        blocked_reason=MANUAL_RECOVERY,
                    )
                    await session.commit()
                return
            payload = dict(job.payload or {})
            if get_blocked_reason(payload) == MANUAL_RECOVERY:
                return
            if job.type == JobType.PROCESS_DOCUMENT and job.source_id:
                source = await session.get(Source, job.source_id, populate_existing=True)
                if source is None or source.is_deleting:
                    job.status = JobStatus.PAUSED
                    job.payload = set_scheduler(payload, blocked_reason=SOURCE_MAINTENANCE)
                    await session.commit()
                    return
            if job.type == JobType.PROCESS_DOCUMENT and job.document_id:
                document = await session.get(Document, job.document_id, populate_existing=True)
                if document is not None:
                    payload.setdefault("control_revision", document.control_revision)
                    if payload["control_revision"] != document.control_revision:
                        job.status = JobStatus.PAUSED
                        await session.commit()
                        return
            is_resume = bool(payload.pop("resume_requested", False))
            payload.pop("failure_retryable", None)
            previous_attempts = job.attempts
            claim_revision = job.claim_revision + 1
            claim = await session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == JobStatus.QUEUED, Job.claim_revision == job.claim_revision)
                .values(
                    payload=payload,
                    status=JobStatus.RUNNING,
                    claim_revision=claim_revision,
                    started_at=_now(),
                    finished_at=None,
                    attempts=max(job.attempts, 1) if is_resume else job.attempts + 1,
                    progress=job.progress if is_resume else max(job.progress, 0.05),
                    error=None,
                )
            )
            await session.commit()
            if claim.rowcount != 1:
                return
            # Keep our original revision across commits and rollbacks. A refresh by ID
            # alone could pick up a replacement worker's claim.
            claimed = (Job.id == job_id, Job.claim_revision == claim_revision)
            current_claim = select(Job).where(*claimed).execution_options(populate_existing=True)
            running = update(Job).where(*claimed, Job.status == JobStatus.RUNNING)
            job = await session.scalar(current_claim)
            if job is None or job.status != JobStatus.RUNNING:
                return

            handler = TASK_HANDLERS.get(job.type)
            if handler is None:
                failed = await session.execute(
                    running.values(
                        status=JobStatus.FAILED,
                        error=f"未知任务类型：{job.type}",
                        finished_at=_now(),
                    )
                )
                await session.commit()
                if failed.rowcount:
                    log.error("未知任务类型 job=%s", job_id, extra={"error_code": "unknown_job", "job_id": job_id})
                return

            claimed_type = job.type
            claimed_source_id = job.source_id
            release_source_maintenance = False
            retry_source_maintenance = False
            parked_for_maintenance = False
            retry_delay_to_schedule: float | None = None

            try:
                # Register RUNNING before checking the reservation. A reset can
                # now drain every admitted writer, even if their claims raced.
                if claimed_type in EMBEDDING_WRITER_JOBS and await embedding_reset_pending(session):
                    raise JobYielded(SOURCE_BUSY)
                if claimed_type == JobType.RESET_EMBEDDINGS:
                    self._index_writable.clear()
                try:
                    await handler(session, job, engine_manager=self._engine_manager, job_queue=self)
                    # A handler can finish cleanup without re-raising cancellation.
                    # Do not mark an interrupted claim as successful.
                    task = asyncio.current_task()
                    if task is not None and task.cancelling():
                        raise asyncio.CancelledError
                finally:
                    if claimed_type == JobType.RESET_EMBEDDINGS:
                        self._index_writable.set()
                if (
                    claimed_type == JobType.PROCESS_DOCUMENT and job.image_checkpoint
                    and job.status == JobStatus.RUNNING
                ):
                    # Only a verified image completion transaction can finish this job.
                    raise JobPaused()
                succeeded = await session.execute(
                    running.where(Job.image_checkpoint.is_(None)).values(
                        status=JobStatus.SUCCEEDED,
                        progress=1.0,
                        finished_at=_now(),
                        error=None,
                    )
                )
                release_source_maintenance = bool(succeeded.rowcount and claimed_type in _MAINTENANCE_JOB_TYPES)
            except asyncio.CancelledError:
                raise
            except JobDeleted:
                if claimed_type in _MAINTENANCE_JOB_TYPES and claimed_source_id:
                    await self.finish_source_maintenance(claimed_source_id, job_id)
                return
            except JobYielded as yielded:
                await session.rollback()
                job = await session.scalar(current_claim)
                if job is not None and job.status == JobStatus.PAUSED:
                    await _converge_document_paused(session, job)
                    log.info("任务已被并发暂停，忽略让行信号 job=%s", job_id)
                elif job is not None:
                    busy = yielded.reason == SOURCE_BUSY
                    payload = set_scheduler(
                        job.payload,
                        blocked_reason=None if busy else yielded.reason,
                    )
                    if busy and is_resume:
                        payload["resume_requested"] = True
                    release = running
                    if job.type == JobType.PROCESS_DOCUMENT:
                        # A pause may win after the worker decides to yield. Never
                        # leave a PAUSING document attached to a blocked QUEUED job.
                        release = release.where(Job.payload["pause_requested"].as_boolean().is_not(True))
                    yielded_update = await session.execute(
                        release.values(
                            payload=payload,
                            status=JobStatus.QUEUED,
                            finished_at=None,
                            error=None,
                            attempts=previous_attempts if busy else job.attempts,
                        )
                    )
                    if yielded_update.rowcount:
                        await _mark_document_queued(session, job)
                        parked_for_maintenance = yielded.reason == SOURCE_MAINTENANCE
                        if busy:
                            retry_delay_to_schedule = 0.25
                            retry_source_maintenance = claimed_type in _MAINTENANCE_JOB_TYPES
                        log.info(
                            "任务临时让行 job=%s reason=%s",
                            job_id,
                            yielded.reason,
                        )
                    elif job.type == JobType.PROCESS_DOCUMENT:
                        await _pause_claimed_job(session, job)
            except JobPaused:
                await session.rollback()
                job = await session.scalar(current_claim)
                if job is not None:
                    await _pause_claimed_job(session, job)
            except DocumentRestartRequiredError as error:
                from sag_api.services.document_service import hold_document_for_restart

                await session.rollback()
                job = await session.scalar(current_claim)
                if job is not None and job.status == JobStatus.RUNNING:
                    if await hold_document_for_restart(session, job, error):
                        log.info("文档等待确认重跑 job=%s reason=%s", job_id, error.reason)
            except Exception as e:  # noqa: BLE001
                # Cleanup can replace CancelledError. Preserve the interrupted
                # claim for startup recovery instead of scheduling a new retry.
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError from e
                await session.rollback()
                # A handler may have committed an identity or parser checkpoint
                # before failing. Rollback alone then leaves the old payload cached.
                job = await session.scalar(current_claim)
                if job is None:
                    return
                if job.status == JobStatus.PAUSED:
                    await _converge_document_paused(session, job)
                    log.info("任务已被并发暂停，忽略 handler 失败 job=%s", job_id)
                    await session.commit()
                    return
                safe_failure = None
                if job.type in {JobType.OCTX_PREFLIGHT, JobType.OCTX_IMPORT}:
                    from sag_api.services.knowledge_bundle_errors import public_import_error
                    from sag_api.services.knowledge_bundle_export import is_knowledge_bundle_transfer

                    transfer_id = (job.payload or {}).get("transfer_id")
                    transfer = await session.get(OctxTransfer, transfer_id) if transfer_id else None
                    if transfer and is_knowledge_bundle_transfer(transfer):
                        # The original exception can contain sensitive details even for ApiError.
                        safe = public_import_error(transfer.error)
                        safe_failure = ApiError(
                            safe["message"], code=safe["code"], layer=ErrorLayer(safe.get("layer", ErrorLayer.API)),
                            stage=ErrorStage(safe.get("stage", ErrorStage.UNKNOWN)), retryable=safe["retryable"],
                        )
                msg = safe_failure.message if safe_failure else getattr(e, "message", None) or str(e)
                attempts = job.attempts
                image_failure = job.image_checkpoint is not None
                if image_failure:
                    if not isinstance(e, DocumentImageError):
                        e = DocumentImageError(e)
                    msg = e.message
                    attempts = job.image_checkpoint.get("attempts", 0) + 1
                    if e.retryable and attempts >= settings.job_max_attempts:
                        msg += "。已达到自动重试次数上限"
                    image_checkpoint = {**job.image_checkpoint, "attempts": attempts, "error_type": e.error_type}
                delete_cleanup = job.type in _MAINTENANCE_JOB_TYPES
                retry = _is_retryable(e) and attempts < settings.job_max_attempts
                if job.status == JobStatus.RUNNING:
                    if retry:
                        # This control CAS takes the document write lock before
                        # requeueing. A won deletion/retirement cannot be undone.
                        retry = await _mark_document_waiting_retry(session, job)
                    if retry:
                        # 退避重排：状态回 QUEUED，延迟 base**attempts 秒后重新入队
                        delay = min(_BACKOFF_BASE_SECONDS ** min(attempts, 10), 60.0)
                        retry_values: dict[str, object] = {
                            "status": JobStatus.QUEUED,
                            "error": f"第 {attempts} 次失败，将重试：{msg}",
                        }
                        if image_failure:
                            retry_values["image_checkpoint"] = image_checkpoint
                        elif not delete_cleanup:
                            retry_values["progress"] = 0.0
                        retry_update = await session.execute(running.values(**retry_values))
                        if not retry_update.rowcount:
                            await session.rollback()
                            return
                        if delete_cleanup and job.document_id:
                            document = await session.get(Document, job.document_id)
                            if document is not None:
                                document.status = DocumentStatus.DELETING
                                document.error = None
                        if job.type == JobType.DELETE_SOURCE and claimed_source_id:
                            source = await session.get(Source, claimed_source_id)
                            if source is not None:
                                source.status = SourceStatus.DELETING
                        retry_delay_to_schedule = delay
                        retry_source_maintenance = claimed_type in _MAINTENANCE_JOB_TYPES
                        release_source_maintenance = bool(delete_cleanup and claimed_source_id)
                        log.error(
                            "任务可重试 job=%s（第 %d/%d 次），%.1fs 后重排：%s",
                            job_id,
                            attempts,
                            settings.job_max_attempts,
                            delay,
                            msg,
                            extra={"error_code": "job_retry", "job_id": job_id, "failure": safe_failure or e},
                        )
                    else:
                        failure_values = {"status": JobStatus.FAILED, "error": msg, "finished_at": _now()}
                        failure_transition = running
                        if job.type == JobType.PROCESS_DOCUMENT and job.document_id:
                            if not await _record_document_failure(session, job, e, msg):
                                await _converge_document_paused(session, job)
                                failure_values = {"status": JobStatus.PAUSED, "finished_at": None, "error": None}
                            elif image_failure:
                                failure_values["image_checkpoint"] = image_checkpoint
                            else:
                                failure_values["payload"] = {**job.payload, "failure_retryable": _is_retryable(e)}
                                failure_transition = failure_transition.where(job_payload_matches(session, job.payload))
                        failed_update = await session.execute(failure_transition.values(**failure_values))
                        if not failed_update.rowcount:
                            await session.rollback()
                            return
                        if job.type == JobType.DELETE_DOCUMENT and job.document_id:
                            document = await session.get(Document, job.document_id)
                            if document is not None:
                                document.status = DocumentStatus.DELETE_FAILED
                                document.error = msg
                            release_source_maintenance = bool(claimed_source_id)
                        if job.type == JobType.DELETE_SOURCE:
                            source = await session.get(Source, claimed_source_id) if claimed_source_id else None
                            if source is not None:
                                source.status = SourceStatus.DELETE_FAILED
                            release_source_maintenance = bool(claimed_source_id)
                        if failure_values["status"] == JobStatus.FAILED:
                            log.error(
                                "任务失败 job=%s（尝试 %d 次）：%s",
                                job_id,
                                attempts,
                                msg,
                                extra={"error_code": "job_failed", "job_id": job_id, "failure": safe_failure or e},
                            )
            if claimed_type in _MAINTENANCE_JOB_TYPES and claimed_source_id:
                # Cleanup may already have committed its terminal state with
                # the record deletion, including before a late lease-exit error.
                completed = await session.scalar(select(Job.id).where(*claimed, Job.status == JobStatus.SUCCEEDED))
                release_source_maintenance = release_source_maintenance or completed is not None
            await session.commit()
            if (
                parked_for_maintenance and claimed_source_id
                and not self.source_maintenance_requested(claimed_source_id)
            ):
                await self.enqueue_durably(job_id)
            if retry_delay_to_schedule is not None:
                self._schedule_retry(job_id, retry_delay_to_schedule)
            if retry_source_maintenance and claimed_source_id:
                if self._maintenance.dispatched.get(claimed_source_id) == job_id:
                    self._maintenance.dispatched.pop(claimed_source_id, None)
            if release_source_maintenance and claimed_source_id:
                await self.finish_source_maintenance(claimed_source_id, job_id)
