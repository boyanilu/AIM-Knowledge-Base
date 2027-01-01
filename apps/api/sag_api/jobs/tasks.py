"""任务处理器 —— 按 JobType 分发。

队列负责执行准入和重试；处理器负责领域对象的阶段状态与计数。
需要与发布或记录删除原子确认的成功终态，在同一个业务事务中保存。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, case, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.async_io import finish_io, run_storage_io
from sag_api.core.db import SessionLocal
from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import (
    ApiError,
    ConflictError,
    DocumentRestartRequiredError,
    NotFoundError,
    ValidationError,
)
from sag_api.core.logging import get_logger
from sag_api.db.base import new_id
from sag_api.db.models import AgentBinding, Document, Job, OctxInstallation, OctxTransfer, SnapshotResource, Source
from sag_api.db.models.job import job_payload_matches
from sag_api.enums import BindingTargetType, DocumentStatus, JobStatus, JobType
from sag_api.jobs.control import JobPaused, JobYielded
from sag_api.jobs.octx_tasks import (
    export_octx,
    gc_octx_installation,
    gc_octx_transfers,
    import_octx,
    preflight_octx,
)
from sag_api.jobs.scheduling import SOURCE_BUSY, SOURCE_MAINTENANCE
from sag_api.jobs.source_versions import run_snapshot
from sag_api.parsing import ParsePaused, prepare_document
from sag_api.sag import EngineManager
from sag_api.sag.document_identity import (
    configured_extraction_model,
    document_processing_identity,
    processing_identity_restart_reason,
)
from sag_api.sag.document_vector_identity import refresh_source_vector_identity
from sag_api.sag.dto import extraction_display_percent
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.sag.operations import (
    DeleteDataSourceRequest,
    DeleteSourceRequest,
    OperationContext,
    OperationResult,
    ProcessSourceRequest,
    VectorTableResult,
    document_references,
)
from sag_api.sag.partition import range_delete_request, require_delete_completion
from sag_api.services.document_images import advance_document_images, vector_target
from sag_api.services.embedding_reset import run_reset
from sag_api.services.source_operation_service import (
    acquire_operation_lease,
    acquire_source_exclusive_lease,
    acquire_source_processing_lease,
)
from sag_api.services.source_version_cleanup import run_snapshot_cleanup

log = get_logger("jobs")

TaskHandler = Callable[[AsyncSession, Job], Awaitable[None]]

# 文档失败时的当前状态 → 链路环节。这是「唯一知道 stage 的地方」的兜底映射：
# 当异常本身没带 stage（非 ApiError，例如逃逸的 jsonschema 错误）时，用文档处在
# 哪个状态推断它卡在哪个环节。
_STATUS_TO_STAGE: dict[DocumentStatus, ErrorStage] = {
    DocumentStatus.PENDING: ErrorStage.PARSE,
    DocumentStatus.LOADING: ErrorStage.PARSE,
    DocumentStatus.EXTRACTING: ErrorStage.EXTRACT,
}
_PROCESS_FENCE_TOKEN = 1
_CONTROL_TRANSITION_STATES = {
    DocumentStatus.PAUSING,
    DocumentStatus.DELETING,
    DocumentStatus.DELETE_FAILED,
}
_DELETE_CONTROL_STATES = {
    DocumentStatus.DELETING,
    DocumentStatus.DELETE_FAILED,
}
_PARSER_UPLOAD_STATES = {"uploading", "uploaded", "waiting-file"}
_PARSER_QUEUE_STATES = {"created", "pending", "queued", "queueing"}
_PARSER_DONE_STATES = {"done", "success", "succeeded", "completed", "finished"}
_PARSER_FAILED_STATES = {"failed", "failure", "error", "cancelled", "canceled", "fallback_failed"}
_PARSER_SOURCES = {"mineru", "markitdown", "anydoc", "original"}
_SECRET_QUERY_KEYS = re.compile(r"(?i)([?&](?:token|key|signature|credential|authorization|x-amz-[^=]+)=)[^&#\s]+")
_BEARER_TOKEN = re.compile(r"(?i)bearer\s+\S+")
_API_KEY = re.compile(r"(?i)\b(?:sk|ak)-[a-z0-9._-]{6,}\b")
_URL = re.compile(r"https?://[^\s；，,]+")


def _mineru_details(state: dict[str, Any] | None = None) -> tuple[str, str]:
    current = state or {}
    service = current.get("mineru_service")
    if service == "official":
        model = current.get("mineru_model")
        return "official", model if model in {"vlm", "pipeline"} else "vlm"
    if service == "self_hosted":
        if current.get("mineru_model") == "pipeline":
            return "self_hosted", "pipeline"
        tier = current.get("mineru_tier")
        return "self_hosted", tier if isinstance(tier, str) and tier else "default"
    if service == "302":
        version = str(current.get("mineru_version") or "").lower()
        # The public contract predates 302's 2.0 label. "pipeline" is the
        # closest stable representation; importantly, it does not claim 2.5.
        return "302", "2.5" if version in {"2.5", "v2.5"} else "pipeline"
    return "302", "2.5"


def _redact_parser_reason(value: object) -> str | None:
    if value is None:
        return None
    message = " ".join(str(value).split())
    if not message:
        return None
    message = _SECRET_QUERY_KEYS.sub(r"\1[REDACTED]", message)
    message = _BEARER_TOKEN.sub("Bearer [REDACTED]", message)
    message = _API_KEY.sub("[REDACTED]", message)
    message = _URL.sub("[URL REDACTED]", message)
    return message[:300]


def _fallback_reason(state: dict[str, Any], source: str) -> str | None:
    """回退原因按来源解析器取值，回退目标自己的失败作为兜底。"""
    fallback = state.get("fallback")
    if isinstance(fallback, dict):
        return _redact_parser_reason(fallback.get(f"{source}_error") or fallback.get("markitdown_error"))
    return _redact_parser_reason(state.get("error") or state.get("message"))


def _parser_state_values(state: dict[str, Any]) -> dict[str, str | None]:
    raw_provider = state.get("provider")
    provider = raw_provider if raw_provider in _PARSER_SOURCES else None
    raw_status = str(state.get("status") or "").lower()
    fallback = isinstance(state.get("fallback"), dict)
    if raw_status.startswith("fallback_") or fallback:
        failed = raw_status == "fallback_failed"
        # 回退来源取实际来源解析器；旧记录只在顶层 provider 上标记来源。
        source = provider or _legacy_fallback_source(state) or "mineru"
        status = "failed" if failed else "fallback"
        parser_provider = source if failed else "markitdown"
        fallback_from = source
    elif raw_status in _PARSER_UPLOAD_STATES or state.get("upload_url") and not state.get("task_id"):
        status = "uploading"
        parser_provider = provider
        fallback_from = None
    elif raw_status in _PARSER_QUEUE_STATES or state.get("task_id") and not raw_status:
        status = "queued"
        parser_provider = provider
        fallback_from = None
    elif raw_status in _PARSER_DONE_STATES:
        status = "done"
        parser_provider = provider
        fallback_from = None
    elif raw_status in _PARSER_FAILED_STATES:
        status = "failed"
        parser_provider = provider
        fallback_from = None
    else:
        status = "running"
        parser_provider = provider
        fallback_from = None
    mineru_provider = mineru_model = None
    if "mineru" in {parser_provider, fallback_from}:
        mineru_provider, mineru_model = _mineru_details(state)
    return {
        "parser_provider": parser_provider,
        "mineru_provider": mineru_provider,
        "mineru_model": mineru_model,
        "parser_status": status,
        "fallback_from": fallback_from,
        "fallback_reason": _fallback_reason(state, fallback_from) if fallback_from else None,
    }


def _legacy_fallback_source(state: dict[str, Any]) -> str | None:
    """从旧回退记录里读出真实来源解析器。

    历史 MinerU 状态没有 `fallback.fallback_from`，来源在顶层 `provider` 上；
    两者都缺失时无法确认来源，交由调用方按 MinerU 兼容处理。
    """
    fallback = state.get("fallback")
    if isinstance(fallback, dict):
        recorded = fallback.get("fallback_from")
        if isinstance(recorded, str) and recorded in _PARSER_SOURCES:
            return recorded
    recorded = state.get("provider")
    return recorded if isinstance(recorded, str) and recorded in _PARSER_SOURCES else None


def _prepared_parser_values(prepared, state: dict[str, Any] | None) -> dict[str, str | None]:  # noqa: ANN001
    mineru_provider = mineru_model = None
    if "mineru" in {prepared.provider, prepared.fallback_from}:
        mineru_provider, mineru_model = _mineru_details(state)
    return {
        "parser_provider": prepared.provider,
        "mineru_provider": mineru_provider,
        "mineru_model": mineru_model,
        "parser_status": "fallback" if prepared.fallback_from else "done",
        "fallback_from": prepared.fallback_from,
        "fallback_reason": _redact_parser_reason(prepared.fallback_error),
    }


def _cleared_parser_values() -> dict[str, None]:
    """重新处理前清空上一轮的解析器信息，避免旧状态冒充本轮结果。"""
    return {
        "parser_provider": None,
        "mineru_provider": None,
        "mineru_model": None,
        "parser_status": None,
        "fallback_from": None,
        "fallback_reason": None,
    }


async def _yield_after_document_transition_lost(
    session: AsyncSession,
    document_id: str,
    control_revision: int,
    owns_claim: ColumnElement[bool],
) -> None:
    """Converge a winning pause/delete intent without overwriting it."""
    await session.rollback()
    paused = await session.execute(
        update(Document)
        .where(
            Document.id == document_id,
            Document.control_revision == control_revision,
            Document.status == DocumentStatus.PAUSING,
            owns_claim,
        )
        .values(status=DocumentStatus.PAUSED, error=None)
        .execution_options(synchronize_session=False)
    )
    if paused.rowcount == 1:
        await session.commit()
    else:
        await session.rollback()
    raise JobPaused()


def _classify_document_failure(e: Exception, current_status: DocumentStatus) -> tuple[ErrorLayer, ErrorStage]:
    """推断失败的责任层与链路环节。

    优先信任领域异常自带的 layer/stage（LLM 分类、引擎翻译层都会填）；
    否则退化为「按文档当前状态猜环节」，责任层归 engine（aimlab-sag 抽取/入库
    过程中逃逸的裸异常，如 jsonschema.ValidationError，几乎都发生在引擎侧）。
    """
    if isinstance(e, ApiError) and e.layer is not None and e.stage is not None:
        return e.layer, e.stage
    stage = _STATUS_TO_STAGE.get(current_status, ErrorStage.EXTRACT)
    return ErrorLayer.ENGINE, stage


@asynccontextmanager
async def _job_lease(
    session: AsyncSession, lease: AbstractAsyncContextManager[asyncio.Event],
) -> AsyncIterator[asyncio.Event]:
    async with AsyncExitStack() as admission:
        try:
            lost = await admission.enter_async_context(lease)
        except ConflictError as error:
            raise JobYielded(SOURCE_BUSY) from error
        try:
            yield lost
        except BaseException:
            # A cooperative pause or lost claim can leave even a zero-row UPDATE
            # holding SQLite's writer lock. Release it before the lease's separate
            # session tries to DELETE. Completed checkpoints are already committed.
            await finish_io(session.rollback())
            raise


async def process_document(session: AsyncSession, job: Job, *, engine_manager: EngineManager, job_queue=None) -> None:
    document = await session.get(Document, job.document_id) if job.document_id else None
    if document is None:
        raise NotFoundError("文档不存在")
    lease = acquire_source_processing_lease(SessionLocal, document.source_id, job.id, admission_timeout_seconds=0)
    async with _job_lease(session, lease) as lease_lost:
        await _process_document_unlocked(
            session,
            job,
            engine_manager=engine_manager,
            job_queue=job_queue,
            lease_lost=lease_lost,
        )


async def _process_document_unlocked(
    session: AsyncSession, job: Job, *, engine_manager: EngineManager, lease_lost: asyncio.Event, job_queue=None
) -> None:
    """解析、入库并按 chunk 并发抽取；每个 chunk 完成即保存断点。"""
    document = await session.get(Document, job.document_id) if job.document_id else None
    if document is None:
        raise NotFoundError("文档不存在")
    source = await session.get(Source, document.source_id)
    if source is None:
        raise NotFoundError("信源不存在")
    control_revision = (job.payload or {}).get("control_revision", document.control_revision)
    if document.control_revision != control_revision:
        raise JobPaused()
    saved_request = (job.payload or {}).get("process_request")
    if saved_request is None and (job.payload or {}).get("process_checkpoint"):
        raise ValidationError("旧任务断点不能直接恢复，请确认重新处理文档")
    from sag_api.services.document_service import DocumentReceipt, reconcile_document_receipt

    # A replacement worker owns the job even before it has initialized a new display run.
    document_id, job_id, claim_revision = document.id, job.id, job.claim_revision
    claimed_job = (Job.id == job_id, Job.claim_revision == claim_revision, Job.status == job.status)
    owns_claim = select(Job.id).where(*claimed_job).exists()

    async def accept_receipt(result: OperationResult | None = None, run: str | None = None) -> DocumentReceipt:
        if lease_lost.is_set():
            raise JobPaused()
        receipt = await reconcile_document_receipt(
            session, source, document, job, engine_manager, result=result, expected_run_id=run,
            job_queue=job_queue, lease_lost=lease_lost,
        )
        if receipt == DocumentReceipt.STALE:
            await _yield_after_document_transition_lost(session, document_id, control_revision, owns_claim)
        if receipt == DocumentReceipt.IMAGES:
            await advance_document_images(
                session, source, document, job, engine_manager, lease_lost=lease_lost, job_queue=job_queue,
            )
        return receipt

    receipt = await accept_receipt()
    if receipt in (DocumentReceipt.COMPLETE, DocumentReceipt.IMAGES):
        return
    request = ProcessSourceRequest.model_validate(saved_request) if saved_request is not None else None
    input_artifact = (job.payload or {}).get("input_artifact")
    input_path = input_artifact["path"] if input_artifact else document.storage_path
    preserve_publication = document.has_publication
    scheduler_yield_reason: str | None = None

    async def refresh_payload() -> dict:
        await session.refresh(job, attribute_names=["payload"])
        return dict(job.payload or {})

    run_id = new_id()
    previous_run_id = document.processing_run_id
    active_states = [DocumentStatus.PENDING, DocumentStatus.LOADING, DocumentStatus.EXTRACTING]

    async def update_display(values: dict, *, condition=None, initialize: bool = False) -> bool:
        # Let the short progress transaction settle before releasing the lease.
        # Cancelling an in-flight SQLite UPDATE RETURNING can strand a writer.
        return await finish_io(write_display(values, condition=condition, initialize=initialize))

    async def write_display(values: dict, *, condition, initialize: bool) -> bool:
        # Display writes have their own transaction and must never poison the
        # checkpoint session. Run identity also fences callbacks after resume.
        try:
            async with SessionLocal() as progress_session:
                statement = update(Document).where(
                    Document.id == document_id,
                    Document.control_revision == control_revision,
                    owns_claim,
                    Document.processing_run_id == (previous_run_id if initialize else run_id),
                    Document.status.in_(active_states + ([DocumentStatus.FAILED] if initialize else [])),
                )
                if condition is not None:
                    statement = statement.where(condition)
                statement = statement.values(**values)
                if progress_session.get_bind().dialect.update_returning:
                    changed = await progress_session.execute(statement.returning(Document.progress))
                    percent = changed.scalar_one_or_none()
                else:
                    # Keep the claim in the UPDATE. Its row lock protects this
                    # read until both display values have been committed.
                    changed = await progress_session.execute(statement)
                    if changed.rowcount != 1:
                        return False
                    percent = await progress_session.scalar(
                        select(Document.progress).where(Document.id == document_id)
                    )
                if percent is None:
                    return False
                if "progress" in values:
                    saved = await progress_session.execute(
                        update(Job).where(*claimed_job).values(progress=percent / 100)
                    )
                    if saved.rowcount != 1:
                        return False
                await progress_session.commit()
                return True
        except Exception as exc:  # noqa: BLE001 - display state is best effort
            log.warning("文档处理状态更新失败 doc=%s error_type=%s", document_id, type(exc).__name__)
            return False

    display = {
        "processing_run_id": run_id,
        "processing_stage": "queued",
        # A bound request resumes the same operation. New inputs clear both
        # counts when the replacement is created.
        "processed_chunks": (document.processed_chunks or 0) if request is not None else None,
        "total_chunks": document.total_chunks if request is not None else None,
        "status": DocumentStatus.PENDING if document.status == DocumentStatus.FAILED else document.status,
    }
    if request is not None and document.processed_chunks and document.total_chunks:
        display["progress"] = extraction_display_percent(document.processed_chunks, document.total_chunks)
    if receipt == DocumentReceipt.EXTRACT_PREPARED:
        display.update(
            status=DocumentStatus.EXTRACTING, processing_stage="finalizing",
            processed_chunks=document.total_chunks, progress=90,
        )
    display_initialized = await update_display(display, initialize=True)

    async def on_stage(stage: str) -> None:
        stage = "parsing" if stage == "loading" else stage
        if stage not in {"parsing", "chunking", "indexing", "waiting_extraction", "extracting", "finalizing"}:
            return
        values: dict = {"processing_stage": stage}
        if stage in {"parsing", "chunking", "indexing"}:
            values["status"] = DocumentStatus.LOADING
            # Each preparation stage raises a floor so progress never regresses;
            # only the transition into indexing is a distinct, visible step.
            floor = 18 if stage == "indexing" else 10
            values["progress"] = case((Document.progress < floor, floor), else_=Document.progress)
        else:
            values["status"] = DocumentStatus.EXTRACTING
            if stage == "waiting_extraction":
                values.update(
                    progress=case((Document.progress < 20, 20), else_=Document.progress),
                    processed_chunks=case((Document.processed_chunks.is_(None), 0), else_=Document.processed_chunks),
                )
            elif stage == "extracting":
                values["progress"] = case(
                    (or_(Document.processed_chunks.is_(None), Document.processed_chunks == 0), 20),
                    else_=Document.progress,
                )
            elif stage == "finalizing":
                values["progress"] = case((Document.progress < 90, 90), else_=Document.progress)
        await update_display(values)

    async def on_progress(completed: int, total: int) -> None:
        if total <= 0 or completed < 0:
            return
        await update_display(
            {
                "processing_stage": "finalizing" if completed >= total else "extracting",
                "processed_chunks": completed,
                "total_chunks": total,
                "progress": extraction_display_percent(completed, total),
            },
            condition=(
                (Document.status == DocumentStatus.EXTRACTING)
                & or_(
                    Document.processed_chunks.is_(None),
                    Document.processed_chunks < completed,
                    # A start event can fill in a total without increasing the count.
                    (Document.processed_chunks == completed)
                    & or_(Document.total_chunks.is_(None), Document.total_chunks != total),
                )
            ),
        )

    async def save_parser_result(values: dict, *, state: dict | None = None, parsed_path: str | None = None) -> None:
        for _ in range(4):
            payload = await refresh_payload()
            next_payload = {**payload, "parser_result": values}
            if state is not None:
                next_payload["document_parser"] = state
            if parsed_path is not None:
                next_payload["parsed_artifact"] = {"path": parsed_path}
            saved = await session.execute(
                update(Job)
                .where(
                    *claimed_job,
                    job_payload_matches(session, payload),
                    Job.document_id.in_(
                        select(Document.id).where(
                            Document.id == document_id,
                            Document.control_revision == control_revision,
                            Document.is_active.is_(True),
                            Document.status.in_(active_states + [DocumentStatus.PAUSING]),
                        )
                    ),
                )
                .values(payload=next_payload)
                .execution_options(synchronize_session=False)
            )
            if saved.rowcount == 1:
                if not preserve_publication:
                    await session.execute(
                        update(Document)
                        .where(
                            Document.id == document_id,
                            Document.control_revision == control_revision,
                            Document.status.in_(active_states + [DocumentStatus.PAUSING, DocumentStatus.PAUSED]),
                        )
                        .values(**values)
                        .execution_options(synchronize_session=False)
                    )
                await session.commit()
                await session.refresh(job, attribute_names=["payload"])
                return
            await session.rollback()
            await session.refresh(document)
            await session.refresh(source)
            await session.refresh(job)
            if (
                document.control_revision != control_revision or job.claim_revision != claim_revision
                or not document.is_active or document.status not in active_states + [DocumentStatus.PAUSING]
            ):
                raise JobPaused()
        raise ValidationError("任务控制状态已变化，请重新执行恢复操作")

    async def on_parser_state(state: dict) -> None:
        await session.refresh(document)
        if lease_lost.is_set() or document.control_revision != control_revision:
            return
        if display_initialized and document.processing_run_id != run_id:
            return
        if document.status not in active_states:
            # A remote task may have been accepted while pause was in flight.
            # Persist its ID under the same claim without undoing pause intent.
            if document.status == DocumentStatus.PAUSING and state.get("task_id"):
                await save_parser_result(_parser_state_values(state), state=state)
            return
        await update_display(
            {
                "status": DocumentStatus.LOADING,
                "processing_stage": "parsing",
                "progress": case((Document.progress < 10, 10), else_=Document.progress),
            }
        )
        await save_parser_result(_parser_state_values(state), state=state)

    async def should_pause() -> bool:
        nonlocal scheduler_yield_reason
        if lease_lost.is_set():
            scheduler_yield_reason = None
            return True
        async with SessionLocal() as control_session:
            current_job = await control_session.get(Job, job_id)
            if current_job is None or current_job.claim_revision != claim_revision:
                return True
            current_document = await control_session.get(Document, document_id)
            if (
                current_document is None
                or current_document.control_revision != control_revision
                or not current_document.is_active
                or (display_initialized and current_document.processing_run_id != run_id)
            ):
                return True
            if current_job.status == JobStatus.PAUSED or (current_job.payload or {}).get("pause_requested"):
                scheduler_yield_reason = None
                return True
        if job_queue is not None and job_queue.source_maintenance_requested(source.id):
            scheduler_yield_reason = SOURCE_MAINTENANCE
            return True
        # 信源正在被删除：请求在途处理任务尽快让路并释放处理租约，使同步删除
        # 能在 HTTP 窗口内完成，而非被动等待解析/抽取自然结束。此处按“暂停”语义
        # 处理（不设置 yield 原因）——文档随后会随信源级联删除。
        if job_queue is not None and job_queue.source_stop_requested(source.id):
            return True
        return False

    async def _pause_or_yield() -> None:
        """把当前文档落到 PAUSED 或让行，供解析/抽取两个阶段共用。"""
        await session.refresh(document)
        if document.control_revision != control_revision:
            raise JobPaused()
        if scheduler_yield_reason == SOURCE_MAINTENANCE and document.status not in _CONTROL_TRANSITION_STATES:
            raise JobYielded(SOURCE_MAINTENANCE)
        if document.status in _DELETE_CONTROL_STATES:
            raise JobPaused()
        expected_status = document.status
        paused = await session.execute(
            update(Document)
            .where(
                Document.id == document.id,
                Document.control_revision == control_revision,
                Document.status == expected_status,
                owns_claim,
            )
            .values(status=DocumentStatus.PAUSED, error=None)
            .execution_options(synchronize_session=False)
        )
        if paused.rowcount != 1:
            await _yield_after_document_transition_lost(session, document_id, control_revision, owns_claim)
        await session.commit()
        raise JobPaused()

    # A worker retry reuses the document row. Clear the previous attempt's
    # failure before parsing can block for a long time. A fresh parse clears
    # stale provenance; retries retain saved parser tasks and chunk resumes
    # retain their completed parser result. A replacement keeps the published
    # provenance until the completion transaction selects the candidate.
    # A winning pause/delete intent (document-side transition state) is left
    # untouched so concurrent control flows are never overwritten.
    if document.status not in _CONTROL_TRANSITION_STATES:
        saved_parser = (job.payload or {}).get("document_parser")
        resuming_parse = isinstance(saved_parser, dict) and bool(saved_parser)
        reset = {"error": None}
        if request is None and not resuming_parse and not preserve_publication:
            reset.update(_cleared_parser_values())
        # A missed display update can also mean the worker was replaced before parsing.
        if not display_initialized or any(getattr(document, field) is not None for field in reset):
            cleared = await session.execute(
                update(Document).where(
                    Document.id == document_id,
                    Document.control_revision == control_revision,
                    Document.status.in_(active_states + [DocumentStatus.FAILED]),
                    Document.processing_run_id == (run_id if display_initialized else previous_run_id),
                    owns_claim,
                ).values(**reset)
            )
            if cleared.rowcount != 1:
                await _yield_after_document_transition_lost(session, document_id, control_revision, owns_claim)
        await session.commit()

    try:
        prepared = None
        parser_stage = False

        async def bind_request(processor, config, runtime_settings) -> ProcessSourceRequest:
            nonlocal request, prepared, parser_stage
            try:
                identity = await document_processing_identity(
                    config,
                    runtime_settings,
                    source.sag_source_config_id,
                    input_path,
                )
            except OSError:
                raise DocumentRestartRequiredError("resume_input_unavailable") from None
            for _ in range(4):
                payload = await refresh_payload()
                saved = payload.get("process_request")
                if saved is not None:
                    request = ProcessSourceRequest.model_validate(saved)
                confirmed = payload.get("confirmed_identity")
                if confirmed is not None and confirmed != identity:
                    raise DocumentRestartRequiredError("confirmation_target_changed")
                baseline = payload.get("processing_identity")
                if baseline is not None:
                    reason = processing_identity_restart_reason(baseline, identity)
                    if reason:
                        raise DocumentRestartRequiredError(reason)
                    break
                if request is not None or payload.get("document_parser"):
                    raise DocumentRestartRequiredError("legacy_processing_identity")
                stored = await session.execute(
                    update(Job)
                    .where(
                        *claimed_job,
                        job_payload_matches(session, payload),
                        Job.document_id.in_(
                            select(Document.id).where(
                                Document.id == document_id,
                                Document.control_revision == control_revision,
                            )
                        ),
                    )
                    .values(payload={**payload, "processing_identity": identity})
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
                if stored.rowcount == 1:
                    break
            else:
                raise ValidationError("任务控制状态已变化，请重新执行恢复操作")
            if request is not None:
                return request
            parser_stage = True
            await on_stage("parsing")
            try:
                prepared = await prepare_document(
                    input_path,
                    runtime_settings,
                    state=(job.payload or {}).get("document_parser"),
                    on_state=on_parser_state,
                    should_pause=should_pause,
                )
            except ParsePaused:
                await _pause_or_yield()
            parser_stage = False
            parser_state = (job.payload or {}).get("document_parser")
            await save_parser_result(_prepared_parser_values(prepared, parser_state), parsed_path=str(prepared.path))
            if prepared.fallback_from:
                log.warning(
                    "文档解析已降级 doc=%s job=%s from=%s to=%s cached=%s error=%s",
                    document.id,
                    getattr(job, "id", None),
                    prepared.fallback_from,
                    prepared.provider,
                    prepared.cached,
                    _redact_parser_reason(prepared.fallback_error),
                )
            if prepared is None:
                raise RuntimeError("文档解析结果缺失")
            operation_id = new_id()
            candidate = await processor.build_request(
                prepared.path,
                context=OperationContext(
                    operation_id=operation_id,
                    idempotency_key=operation_id,
                    request_digest="0" * 64,
                    fence_scope=source.sag_source_config_id,
                    fence_token=_PROCESS_FENCE_TOKEN,
                    owner_id=job.id,
                    isolation="input",
                ),
                input_id=new_id(),
                original_path=input_path,
            )
            current = await document_processing_identity(
                config,
                runtime_settings,
                source.sag_source_config_id,
                input_path,
            )
            reason = processing_identity_restart_reason(identity, current)
            if reason or candidate.source.original_sha256 != identity["original_sha256"]:
                raise DocumentRestartRequiredError(
                    "confirmation_target_changed"
                    if (job.payload or {}).get("confirmed_identity")
                    else reason or "resume_input_changed",
                )
            for _ in range(4):
                payload = await refresh_payload()
                saved = payload.get("process_request")
                if saved is not None:
                    request = ProcessSourceRequest.model_validate(saved)
                    return request
                bound = await session.execute(
                    update(Job)
                    .where(
                        *claimed_job,
                        job_payload_matches(session, payload),
                        Job.document_id.in_(
                            select(Document.id).where(
                                Document.id == document_id,
                                Document.control_revision == control_revision,
                            )
                        ),
                    )
                    .values(
                        payload={
                            **payload,
                            "process_request": candidate.model_dump(mode="json"),
                            "processing_identity": identity,
                            "control_revision": control_revision,
                            "extraction_model": configured_extraction_model(runtime_settings),
                            "vector_identity": configured_embedding_identity(runtime_settings),
                            "vector_target": vector_target(runtime_settings),
                        }
                    )
                    .execution_options(synchronize_session=False)
                )
                await session.commit()
                if bound.rowcount == 1:
                    request = candidate
                    await session.refresh(job, attribute_names=["payload"])
                    return request
            await session.refresh(document)
            if document.control_revision != control_revision:
                raise JobPaused()
            raise ValidationError("任务控制状态已变化，请重新执行恢复操作")

        result = await engine_manager.process_document(
            source.sag_source_config_id,
            bind_request,
            source=source,
            on_stage=on_stage,
            on_progress=on_progress,
            should_pause=should_pause,
            document_title=Path(document.filename).stem.strip(),
        )
        if result is None or result.failure_code == "cancelled":
            await _pause_or_yield()
        if result.status != "succeeded" or result.checkpoint != "ready":
            from sag_api.sag.errors import operation_failure

            raise operation_failure(result, stage=ErrorStage.EXTRACT)
        chunks, events = document_references(result)
        if request is None or result.source_id != request.source.descriptor.source_id:
            raise RuntimeError("文档完成结果与持久请求不一致")
        token_usage = int(((result.extraction_progress or {}).get("token_usage") or {}).get("total_tokens") or 0)
    except (JobPaused, JobYielded, DocumentRestartRequiredError):
        raise
    except Exception as e:  # noqa: BLE001 - 记录到文档后再上抛给 worker
        await session.refresh(document)
        if document.control_revision != control_revision:
            raise JobPaused() from e
        if document.status in _CONTROL_TRANSITION_STATES or document.status == DocumentStatus.PAUSED:
            await _yield_after_document_transition_lost(session, document_id, control_revision, owns_claim)
        layer, stage = _classify_document_failure(e, document.status)
        expected_status = document.status
        message = getattr(e, "message", None) or str(e)
        public_message = message
        parser_failure_values: dict[str, str | None] = {}
        parser_state = (job.payload or {}).get("document_parser")
        parser_failed = parser_stage and isinstance(parser_state, dict)
        if parser_failed:
            public_message = _redact_parser_reason(message) or "文档解析失败"
            # 有解析器上下文的普通解析失败与回退失败都要落 parser_status=failed：
            # 只处理 fallback_failed 会让“AnyDoc 直接失败”在文档上仍显示 done。
            parser_failure_values = _parser_state_values(parser_state)
            parser_failure_values["parser_status"] = "failed"
            parser_failure_values["fallback_reason"] = _redact_parser_reason(message)
            if preserve_publication:
                parser_failure_values = {}
        failed = await session.execute(
            update(Document)
            .where(
                Document.id == document.id,
                Document.control_revision == control_revision,
                Document.status == expected_status,
                owns_claim,
            )
            .values(
                status=DocumentStatus.FAILED,
                error=public_message,
                error_layer=layer.value,
                error_stage=stage.value,
                **parser_failure_values,
            )
            .execution_options(synchronize_session=False)
        )
        if failed.rowcount != 1:
            await _yield_after_document_transition_lost(session, document_id, control_revision, owns_claim)
        log.warning(
            "文档处理失败 doc=%s layer=%s stage=%s error=%s",
            document.id,
            layer.value,
            stage.value,
            public_message,
        )
        await session.commit()
        raise

    await session.refresh(document)
    if document.status in _DELETE_CONTROL_STATES:
        raise JobPaused()
    await refresh_payload()
    await accept_receipt(result, run_id if display_initialized else previous_run_id)
    log.info(
        "文档处理完成 doc=%s parser=%s cached=%s chunks=%d events=%d tokens=%d",
        document.id,
        prepared.provider if prepared is not None else "checkpoint",
        prepared.cached if prepared is not None else True,
        chunks.chunk_count,
        events.event_count,
        token_usage,
    )


async def delete_document_task(
    session: AsyncSession, job: Job, *, engine_manager: EngineManager, job_queue=None
) -> None:
    if not job.source_id:
        raise NotFoundError("删除任务缺少信源")
    lease = acquire_source_exclusive_lease(SessionLocal, job.source_id, f"document-delete:{job.id}")
    async with _job_lease(session, lease):
        await _delete_document_task_unlocked(session, job, engine_manager=engine_manager, job_queue=job_queue)


async def _delete_document_task_unlocked(
    session: AsyncSession, job: Job, *, engine_manager: EngineManager, job_queue=None
) -> None:
    """清理已取得信源维护窗口的文档派生数据、文件和记录。"""
    target_document_id = job.document_id or str((job.payload or {}).get("target_document_id") or "")
    if not target_document_id:
        raise NotFoundError("删除任务缺少文档")
    document = await session.get(Document, target_document_id)
    if document is None:
        return
    source = await session.get(Source, document.source_id)
    if source is None:
        raise NotFoundError("信源不存在")

    await session.refresh(document)
    from sag_api.core.config import settings
    from sag_api.sag.image_vectors import delete_by_document
    from sag_api.services.deletion_cleanup import (
        octx_document_workspace_dir,
        remove_document_upload_prefix_files,
        remove_parsed_sidecars_strict,
        remove_path_strict,
    )
    from sag_api.services.document_service import _document_cleanup_targets, _refresh_source_counts

    async def set_delete_progress(progress: float, stage: str) -> None:
        job.progress = max(float(job.progress or 0.0), progress)
        job.payload = {**(job.payload or {}), "delete_stage": stage}
        await session.commit()

    targets = await _document_cleanup_targets(session, document)
    bound = dict((job.payload or {}).get("delete_requests") or {})
    tokens: dict[str, int] = {}
    histories = (await session.scalars(select(Job).where(Job.document_id == document.id))).all()
    for historical in histories:
        payload = historical.payload or {}
        process = payload.get("process_request")
        # Imported bundles and local versions bind a parsed artifact to an
        # operation ID. That binding is not a native engine request or a fence.
        artifact_only = (
            historical.status == JobStatus.SUCCEEDED and payload.get("parsed_artifact")
            and isinstance(process, dict) and process.keys() == {"context"}
            and isinstance(process["context"], dict) and process["context"].keys() == {"operation_id"}
        )
        if process and not artifact_only:
            request = ProcessSourceRequest.model_validate(process)
            input_id = request.source.descriptor.source_id
            if request.source.descriptor.data_source_id == source.sag_source_config_id:
                tokens[input_id] = max(tokens.get(input_id, 0), request.context.fence_token)
        for serialized in (payload.get("delete_requests") or {}).values():
            request = DeleteSourceRequest.model_validate(serialized)
            if request.data_source_id == source.sag_source_config_id:
                tokens[request.source_id] = max(tokens.get(request.source_id, 0), request.context.fence_token)
    for input_id in targets["derived_source_ids"]:
        if input_id not in bound:
            operation_id = new_id()
            digest = sha256(
                json.dumps(
                    {
                        "operation_type": "delete_source",
                        "data_source_id": source.sag_source_config_id,
                        "source_id": input_id,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest()
            bound[input_id] = DeleteSourceRequest(
                context=OperationContext(
                    operation_id=operation_id,
                    idempotency_key=operation_id,
                    request_digest=digest,
                    fence_scope=source.sag_source_config_id,
                    # A historical publication can outlive its process Job.
                    # Its original input fence can still exist in the engine.
                    fence_token=tokens.get(input_id, _PROCESS_FENCE_TOKEN) + 1,
                    owner_id=job.id,
                    isolation="input",
                ),
                data_source_id=source.sag_source_config_id,
                source_id=input_id,
            ).model_dump(mode="json")
        request = DeleteSourceRequest.model_validate(bound[input_id])
        if request.data_source_id != source.sag_source_config_id or request.source_id != input_id:
            raise ConflictError("文档删除请求与目标不匹配", layer=ErrorLayer.ENGINE, stage=ErrorStage.PERSIST)
    job.payload = {
        **(job.payload or {}),
        **targets,
        "target_document_id": document.id,
        "delete_requests": bound,
        "delete_stage": "preparing",
    }
    job.progress = max(float(job.progress or 0.0), 0.1)
    await session.commit()

    derived_ids = targets["derived_source_ids"]
    if derived_ids:
        await set_delete_progress(0.2, "engine_data")
        for idx, derived_source_id in enumerate(derived_ids, start=1):
            request = DeleteSourceRequest.model_validate(bound[derived_source_id])
            result = await engine_manager.delete_data(request, source=source)
            require_delete_completion(request, result)
            step_progress = 0.2 + 0.35 * (idx / len(derived_ids))
            await set_delete_progress(round(step_progress, 3), "engine_data")

    runtime_settings = getattr(engine_manager, "settings", None)
    effective_data_dir = (
        runtime_settings.effective_data_dir if runtime_settings is not None else settings.effective_data_dir
    )
    upload_dir = runtime_settings.upload_dir if runtime_settings is not None else settings.upload_dir

    active_generation = (
        getattr(runtime_settings, "active_vector_generation", None) if runtime_settings is not None else None
    )
    await set_delete_progress(0.65, "image_vectors")
    await run_storage_io(
        delete_by_document,
        effective_data_dir,
        document.id,
        settings=runtime_settings or settings,
        generation=active_generation,
        all_generations=True,
        strict=True,
    )

    await set_delete_progress(0.75, "files")
    for path in targets["artifact_paths"]:
        await run_storage_io(remove_parsed_sidecars_strict, path)
    for directory in targets["candidate_directories"]:
        await run_storage_io(remove_path_strict, directory)
    await run_storage_io(remove_document_upload_prefix_files, upload_dir, source.id, document.id)
    doc_workspace = octx_document_workspace_dir(effective_data_dir, document.id)
    if doc_workspace is not None:
        await run_storage_io(remove_path_strict, doc_workspace)

    # All external cleanup completed before deleting SQL Document so crash-replay stays idempotent.
    job.document_id = None
    await session.flush()
    await session.delete(document)
    await session.flush()
    await _refresh_source_counts(session, source)
    await refresh_source_vector_identity(session, source)
    job.status = JobStatus.SUCCEEDED
    job.progress = 1.0
    job.payload = {**(job.payload or {}), "delete_stage": "completed"}
    job.finished_at = datetime.now(UTC)
    job.error = None
    await session.commit()
    if job_queue is not None:
        from sag_api.services.universe_service import schedule_universe_refresh

        try:
            await schedule_universe_refresh(
                session,
                job_queue,
                source_id=source.id,
                reason="document_deleted",
            )
        except Exception:  # noqa: BLE001 - 派生视图刷新不影响核心删除结果
            log.exception("文档已删除，但知识宇宙刷新调度失败 source=%s", source.id)
            # Core deletion was committed above. Roll back only the optional
            # refresh scheduling transaction so the worker can still persist
            # the delete Job's SUCCEEDED terminal state and release maintenance.
            await session.rollback()


async def delete_source_task(session: AsyncSession, job: Job, *, engine_manager: EngineManager, job_queue=None) -> None:
    source_id = str((job.payload or {}).get("target_source_id") or "")
    if not source_id:
        raise NotFoundError("删除任务缺少信源")
    lease = acquire_source_exclusive_lease(SessionLocal, source_id, f"source-delete:{job.id}")
    async with _job_lease(session, lease):
        await _delete_source_task_unlocked(session, job, engine_manager=engine_manager, job_queue=job_queue)


async def _delete_source_task_unlocked(
    session: AsyncSession, job: Job, *, engine_manager: EngineManager, job_queue=None,
) -> None:

    from sag_api.core.config import settings
    from sag_api.enums import OctxInstallationStatus, OctxTransferStatus
    from sag_api.sag.image_vectors import delete_by_source
    from sag_api.sag.source_version import prepare_retired_delete
    from sag_api.services.deletion_cleanup import (
        octx_document_workspace_dir,
        octx_source_workspace_dir,
        octx_transfer_staging_dir,
        remove_parsed_sidecars_strict,
        remove_path_strict,
    )
    from sag_api.services.document_service import _document_cleanup_targets
    from sag_api.services.octx_storage_service import DEFAULT_STORAGE, require_octx_storage_binding, storage_fingerprint
    from sag_api.services.source_service import octx_delete_ranges
    from sag_api.services.source_version_cleanup import retired_documents

    async def set_delete_progress(progress: float, stage: str) -> None:
        job.progress = max(float(job.progress or 0.0), progress)
        job.payload = {**job.payload, "delete_stage": stage, "delete_progress": deepcopy(summary)}
        await session.commit()

    async def record_vector_table(kinds: tuple[str, ...], result: VectorTableResult | None) -> None:
        partition = partitions[summary["partition"] - 1]
        tables = partition["tables"]
        if result is None:
            if tuple(table["kind"] for table in tables) != kinds:
                partition["tables"] = [{"kind": kind, "status": "pending"} for kind in kinds]
                await set_delete_progress(0.2, "engine_data")
            return
        table = tables[result.position]
        if result.elapsed_ms is None:
            if table["status"] == "pending":
                table["status"] = "skipped"
        else:
            # A replay can acknowledge zero rows after an earlier successful delete.
            rows = result.deleted_rows
            if table["status"] == "deleted":
                previous = table["deleted_rows"]
                rows = previous + rows if previous is not None and rows is not None else None
            table.update(
                status="deleted", deleted_rows=rows, elapsed_ms=table.get("elapsed_ms", 0) + result.elapsed_ms,
            )
        await set_delete_progress(0.2, "engine_data")

    payload = dict(job.payload or {})
    source_id = str(payload.get("target_source_id") or "")
    bound = dict(payload.get("delete_requests") or {})
    if not source_id or not bound:
        raise ConflictError("信源删除缺少持久请求", layer=ErrorLayer.API, stage=ErrorStage.PERSIST)
    source = await session.get(Source, source_id, populate_existing=True)
    if source is None and job.status == JobStatus.SUCCEEDED:
        return
    if source is None or job.source_id != source_id or not source.is_deleting:
        raise ConflictError("信源删除状态已变化")
    # A drained parser may have recorded artifacts after the original delete
    # intent. Capture them before any engine or filesystem cleanup.
    paths = set(payload.get("artifact_paths") or [])
    directories = set(payload.get("candidate_directories") or [])
    document_ids = set(payload.get("document_ids") or [])
    documents = (await session.scalars(select(Document).where(Document.source_id == source_id))).all()
    for document in documents:
        document_ids.add(document.id)
        closure = await _document_cleanup_targets(session, document)
        paths.update(closure["artifact_paths"])
        directories.update(closure["candidate_directories"])
    installations = list(await session.scalars(
        select(OctxInstallation).where(OctxInstallation.source_id == source_id)
        .execution_options(populate_existing=True)
    ))
    transfers = list(await session.scalars(
        select(OctxTransfer).where(OctxTransfer.target_source_id == source_id).execution_options(populate_existing=True)
    ))
    require_octx_storage_binding(source, installations, transfers, engine_manager)
    ranges, collected = octx_delete_ranges(installations, transfers)
    ranges.add(source.sag_source_config_id)
    resources = (await session.scalars(select(SnapshotResource).where(
        SnapshotResource.source_id == source_id, SnapshotResource.partition_id.is_not(None),
    ))).all()
    ranges.update(resource.partition_id for resource in resources)
    for finished in collected - ranges:
        bound.pop(finished, None)
    # Old jobs can have a stored shadow ID without a surviving installation.
    # Never guess which database owned it when the source has a private store.
    if set(bound) - ranges and storage_fingerprint(source, engine_manager) != DEFAULT_STORAGE:
        raise ConflictError("无法确认待删除分区的存储位置")
    ranges.update(bound)
    occupied = select(Source.id).where(
        Source.id != source_id, Source.sag_source_config_id.in_(ranges),
    ).union_all(
        select(SnapshotResource.source_id).where(
            SnapshotResource.source_id != source_id, SnapshotResource.partition_id.in_(ranges),
        ),
        select(OctxInstallation.source_id).where(
            OctxInstallation.source_id != source_id, OctxInstallation.sag_source_config_id.in_(ranges),
            OctxInstallation.status != OctxInstallationStatus.GC,
        ),
    )
    if await session.scalar(occupied.limit(1)) is not None:
        raise ConflictError("当前索引不可回收，分区仍归其他信源使用")
    cleanup_transfer_ids = set(payload.get("cleanup_transfer_ids") or [])
    terminal_cleanup_states = {
        OctxTransferStatus.FAILED,
        OctxTransferStatus.CANCELLED,
        OctxTransferStatus.EXPIRED,
    }
    for transfer in transfers:
        if transfer.status in terminal_cleanup_states:
            cleanup_transfer_ids.add(transfer.id)
    for range_id in ranges:
        if range_id not in bound:
            bound[range_id] = range_delete_request(range_id, job.id).model_dump(mode="json")
    # Both collectors use their durable row ID to recover the same engine command.
    retirements = {
        item.sag_source_config_id: item.id for item in installations
        if item.status in {OctxInstallationStatus.RETAINED, OctxInstallationStatus.FAILED}
    }
    for resource in resources:
        if resource.cache_for is not None:
            continue
        await retired_documents(session, source, resource)
        if resource.partition_id in retirements:
            raise ConflictError("同一分区存在多个回收任务")
        retirements[resource.partition_id] = resource.id
    for range_id, retirement_id in retirements.items():
        request = await prepare_retired_delete(
            engine_manager, source, range_id, retirement_id,
            job_id=job.id, bound=DeleteDataSourceRequest.model_validate(bound[range_id]),
        )
        if request is None:
            del bound[range_id]
        else:
            bound[range_id] = request.model_dump(mode="json")
    for resource in resources:
        if resource.partition_id not in bound:
            resource.partition_id = None
    job.payload = {
        **payload,
        "artifact_paths": sorted(paths),
        "candidate_directories": sorted(directories),
        "document_ids": sorted(document_ids),
        "cleanup_transfer_ids": sorted(cleanup_transfer_ids),
        "delete_requests": bound,
        "source_ranges": sorted(bound),
        "delete_stage": "preparing",
    }
    job.progress = max(float(job.progress or 0.0), 0.1)
    await session.commit()

    # Rebind by ID on retry. A drained transfer can add another range and JSON
    # object iteration order is not stable across database backends.
    previous = {item["range_id"]: item for item in (payload.get("delete_progress") or {}).get("partitions", [])}
    partitions = [
        deepcopy(previous.get(key, {"range_id": key, "tables": [], "completed": False})) for key in bound
    ]
    summary = {"partition": 1, "partitions": partitions}
    for idx, (range_id, serialized) in enumerate(bound.items(), start=1):
        request = DeleteDataSourceRequest.model_validate(serialized)
        if request.data_source_id != range_id:
            raise ConflictError("信源删除请求与目标不匹配")
        summary["partition"] = idx
        await set_delete_progress(0.2, "engine_data")
        result = await engine_manager.delete_data(
            request, source=source, on_vector_progress=record_vector_table,
        )
        require_delete_completion(request, result)
        partitions[idx - 1]["completed"] = True
        step_progress = 0.2 + 0.35 * (idx / len(bound))
        await set_delete_progress(round(step_progress, 3), "engine_data")
    for range_id in bound:
        await engine_manager.release(range_id)

    runtime_settings = getattr(engine_manager, "settings", None)
    effective_data_dir = (
        runtime_settings.effective_data_dir if runtime_settings is not None else settings.effective_data_dir
    )

    active_generation = (
        getattr(runtime_settings, "active_vector_generation", None) if runtime_settings is not None else None
    )
    await set_delete_progress(0.65, "image_vectors")
    await run_storage_io(
        delete_by_source,
        effective_data_dir,
        source_id,
        settings=runtime_settings or settings,
        generation=active_generation,
        all_generations=True,
        strict=True,
    )

    await set_delete_progress(0.75, "files")
    for path in sorted(paths):
        await run_storage_io(remove_parsed_sidecars_strict, path)
    for directory in sorted(directories):
        await run_storage_io(remove_path_strict, directory)
    source_workspace = octx_source_workspace_dir(effective_data_dir, source_id)
    if source_workspace is not None:
        await run_storage_io(remove_path_strict, source_workspace)
    for doc_id in sorted(document_ids):
        doc_workspace = octx_document_workspace_dir(effective_data_dir, doc_id)
        if doc_workspace is not None:
            await run_storage_io(remove_path_strict, doc_workspace)
    for transfer_id in sorted(cleanup_transfer_ids):
        staging_dir = octx_transfer_staging_dir(effective_data_dir, transfer_id)
        if staging_dir is not None:
            await run_storage_io(remove_path_strict, staging_dir)

    # Keep the request and cleanup intent outside Source's CASCADE boundary.
    job.source_id = None
    await session.flush()
    await session.execute(AgentBinding.__table__.delete().where(
        AgentBinding.target_type == BindingTargetType.SOURCE, AgentBinding.target_id == source_id,
    ))
    await session.delete(source)
    job.status = JobStatus.SUCCEEDED
    job.progress = 1.0
    job.payload = {**(job.payload or {}), "delete_stage": "completed"}
    job.finished_at = datetime.now(UTC)
    job.error = None
    await session.commit()
    if job_queue is not None:
        from sag_api.services.universe_service import schedule_universe_refresh

        try:
            await schedule_universe_refresh(session, job_queue, source_id=None, reason="source_deleted")
        except Exception:  # noqa: BLE001 - cleanup was already committed
            log.exception("信源已删除，但知识宇宙刷新调度失败 source=%s", source_id)
            await session.rollback()


async def sync_source(session: AsyncSession, job: Job, *, engine_manager=None, job_queue=None) -> None:
    if not job.source_id:
        raise NotFoundError("信源不存在")
    lease = acquire_operation_lease(SessionLocal, [f"source:{job.source_id}"], owner=f"source-sync:{job.id}")
    async with _job_lease(session, lease):
        await _sync_source_unlocked(session, job, job_queue=job_queue)


async def _sync_source_unlocked(session: AsyncSession, job: Job, *, job_queue=None) -> None:
    """动态连接器同步：discover → fetch → 登记文档并入队处理（复用 ingest→extract 管线）。"""
    # 延迟导入避免与 jobs 包的循环依赖
    from sag_api.connectors import registry
    from sag_api.core.config import settings
    from sag_api.services.document_service import create_document_from_upload

    source = await session.get(Source, job.source_id) if job.source_id else None
    if source is None:
        raise NotFoundError("信源不存在")

    connector = registry.get(source.connector_kind)
    discovered = await connector.discover(source.config or {})
    fetched = 0
    for d in discovered:
        try:
            local = await connector.fetch(source.config or {}, d)
            with open(local.path, "rb") as f:
                data = f.read()
        except Exception as e:  # noqa: BLE001 - 单篇失败不影响整体同步
            log.warning("同步抓取失败 %s：%s", d.external_id, getattr(e, "message", None) or e)
            continue
        await create_document_from_upload(
            session,
            source,
            filename=local.filename,
            content_type=local.content_type,
            data=data,
            upload_dir=settings.upload_dir,
            job_queue=job_queue,
        )
        try:
            os.remove(local.path)
        except OSError:
            pass
        fetched += 1

    job.progress = 1.0
    job.payload = {**(job.payload or {}), "discovered": len(discovered), "fetched": fetched}
    await session.commit()
    log.info("同步完成 source=%s 发现=%d 抓取=%d", source.id, len(discovered), fetched)


async def index_universe(session: AsyncSession, job: Job, *, engine_manager: EngineManager, job_queue=None) -> None:
    """Rebuild one user's aggregate universe overview from authoritative graph data."""
    from sag_api.db.models import User
    from sag_api.services.universe_service import rebuild_universe_overview

    user_id = str((job.payload or {}).get("user_id") or "")
    if not user_id or await session.get(User, user_id) is None:
        raise NotFoundError("知识宇宙所属用户不存在")
    job.progress = 0.1
    await session.commit()
    overview = await rebuild_universe_overview(session, engine_manager, user_id)
    job.progress = 1.0
    job.payload = {**(job.payload or {}), "overview_id": overview.id}
    await session.commit()


TASK_HANDLERS: dict[JobType, TaskHandler] = {
    JobType.SOURCE_SNAPSHOT: run_snapshot,
    JobType.SNAPSHOT_CLEANUP: run_snapshot_cleanup,
    JobType.RESET_EMBEDDINGS: run_reset,
    JobType.PROCESS_DOCUMENT: process_document,
    JobType.DELETE_DOCUMENT: delete_document_task,
    JobType.DELETE_SOURCE: delete_source_task,
    JobType.SYNC_SOURCE: sync_source,
    JobType.INDEX_UNIVERSE: index_universe,
    JobType.OCTX_PREFLIGHT: preflight_octx,
    JobType.OCTX_IMPORT: import_octx,
    JobType.OCTX_EXPORT: export_octx,
    JobType.OCTX_GC_INSTALLATION: gc_octx_installation,
    JobType.OCTX_GC_TRANSFER: gc_octx_transfers,
}
