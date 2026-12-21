"""Finish an already published document without reopening its original input or SAG operation."""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import Settings
from sag_api.core.embedding_policy import dashscope_base_url
from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ApiError, ConflictError, ServiceUnavailableError, UpstreamError
from sag_api.db.base import new_id
from sag_api.db.models import Document, Job, Source
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.jobs.control import JobPaused, JobYielded
from sag_api.jobs.scheduling import MANUAL_RECOVERY, SOURCE_MAINTENANCE, get_blocked_reason, set_scheduler
from sag_api.sag import image_vectors
from sag_api.sag.dto import image_display_percent
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.services.document_image_artifacts import image_checkpoint_matches, resolve_document_image_artifacts
from sag_api.services.settings_service import document_vector_publication
from sag_api.services.source_operation_service import invalidate_snapshot

if TYPE_CHECKING:
    from sag_api.jobs.queue import JobQueue
    from sag_api.sag import EngineManager


def vector_target(settings: Settings) -> dict:
    """Bind a durable request to its generation and credential-free embedding inputs."""
    images = image_vectors.is_image_embedding_enabled(settings)
    endpoint = settings.effective_embedding_base_url or ""
    url = urlsplit(dashscope_base_url(endpoint) if images else endpoint)
    identity = [
        url.scheme, url.hostname, url.port, url.path.rstrip("/"),
        configured_embedding_identity(settings), settings.effective_embedding_request_dimensions,
        settings.embedding_max_tokens,
    ]
    return {
        "generation": settings.active_vector_generation,
        "config_digest": hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
        "images": images,
    }


def image_checkpoint(job: Job, operation_id: str, publication_id: str, target: dict) -> dict:
    """Issued only by the transaction that makes the matching text publication visible."""
    return {
        "version": 1, "phase": "image_indexing", "job_id": job.id,
        "document_id": job.document_id, "source_id": job.source_id,
        "operation_id": operation_id, "publication_id": publication_id,
        "control_revision": job.payload["control_revision"], "target": target,
        "attempts": 0,
    }


def owns_image_phase(document: Document, job: Job) -> bool:
    return (
        image_checkpoint_matches(document, job)
        and job.image_checkpoint["control_revision"] == document.control_revision
        and job.image_checkpoint["phase"] == "image_indexing"
        and document.processing_stage == "image_indexing"
    )


def _paused_by_user(document: Document, job: Job) -> bool:
    return bool(
        (job.payload or {}).get("pause_requested")
        or document.status == DocumentStatus.PAUSING
        or job.status == JobStatus.PAUSED and get_blocked_reason(job.payload) != MANUAL_RECOVERY
    )


def _verified_inputs(plan: image_vectors.ImageIndexPlan) -> set[tuple[image_vectors.AssetKey, str]]:
    pending = {(item.assets_dir, item.image_path) for item in plan.pending}
    return {(key, digest) for key, digest in plan.fingerprints.items() if key not in pending}


def _scan_progress(
    plan: image_vectors.ImageIndexPlan, *, initial: set[tuple[image_vectors.AssetKey, str]] | None = None,
) -> dict:
    scan = plan.scan
    failed = scan.missing_files + scan.invalid_paths
    verified = len(plan.fingerprints) - len(plan.pending)
    # Rows written earlier in this attempt are verified, but were not reused.
    reused = verified if initial is None else len(initial & _verified_inputs(plan))
    return {
        "manifest": hashlib.sha256(json.dumps(sorted(plan.fingerprints.items())).encode()).hexdigest(),
        "references": scan.references_found, "filtered": scan.filtered,
        "missing_files": scan.missing_files, "invalid_paths": scan.invalid_paths,
        "total_images": len(plan.fingerprints) + failed, "processed_images": verified,
        "reused_images": reused, "failed_images": failed, "error_type": None,
    }


def _document_conditions(doc: Document):
    return (
        Document.id == doc.id, Document.source_id == doc.source_id, Document.has_publication,
        Document.control_revision == doc.control_revision, Document.processing_run_id == doc.processing_run_id,
        Document.processing_stage == "image_indexing", Document.sag_source_id == doc.sag_source_id,
        Document.published_operation_id == doc.published_operation_id, Document.storage_path == doc.storage_path,
        Document.source_id.in_(select(Source.id).where(Source.is_deleting.is_(False))),
    )


def _job_conditions(job: Job):
    target = job.image_checkpoint["target"]
    return (
        Job.id == job.id, Job.document_id == job.document_id, Job.source_id == job.source_id,
        Job.status == job.status, Job.claim_revision == job.claim_revision,
        Job.image_checkpoint["phase"].as_string() == "image_indexing",
        Job.image_checkpoint["operation_id"].as_string() == job.image_checkpoint["operation_id"],
        Job.image_checkpoint["target", "config_digest"].as_string() == target["config_digest"],
        Job.image_checkpoint["target", "generation"].as_string() == target["generation"],
    )


async def _save(
    session: AsyncSession, doc: Document, job: Job, checkpoint: dict, *,
    complete: bool = False, claim: bool = False, full_reset: bool = False,
) -> None:
    """Advance both rows together. Only the terminal transition may expose 100%."""
    checkpoint = {**checkpoint, "verified_at": datetime.now(UTC).isoformat()}
    counts = {key: checkpoint.get(key) for key in (
        "processed_images", "total_images", "reused_images", "failed_images",
    )}
    percent = image_display_percent(counts["processed_images"] or 0, counts["total_images"] or 0)
    document_values = {**counts, "progress": percent}
    job_values = {"progress": percent / 100}
    statuses = [doc.status]
    if complete:
        checkpoint.update(phase="completed", error_type=None)
        document_values.update(
            progress=100, status=DocumentStatus.READY, processing_stage="ready", processing_run_id=None,
            error=None, error_stage=None, error_layer=None,
        )
        job_values.update(
            progress=1.0, status=JobStatus.SUCCEEDED, finished_at=datetime.now(UTC), error=None,
            payload=set_scheduler(
                {k: v for k, v in job.payload.items() if k not in {"pause_requested", "failure_retryable"}},
                blocked_reason=None,
            ),
        )
    elif claim:
        document_values.update(
            status=DocumentStatus.EXTRACTING, processing_run_id=new_id(),
            error=None, error_stage=None, error_layer=None,
        )
    elif job.status == JobStatus.RUNNING:
        # A pause arriving during a model call permits that batch to be recorded.
        statuses.append(DocumentStatus.PAUSING)
    changed = await session.execute(
        update(Document).where(*_document_conditions(doc), Document.status.in_(statuses))
        .values(**document_values).execution_options(synchronize_session="fetch")
    )
    if changed.rowcount != 1:
        raise JobPaused()
    changed = await session.execute(
        update(Job).where(*_job_conditions(job)).values(image_checkpoint=checkpoint, **job_values)
        .execution_options(synchronize_session="fetch")
    )
    if changed.rowcount != 1:
        raise JobPaused()
    if complete and not full_reset:
        # The publication did not change, but the previously blocked snapshot is now available.
        await invalidate_snapshot(session, doc.source_id)


async def _prepare(
    session: AsyncSession, engine_manager: EngineManager, source: Source, doc: Document,
    settings: Settings, adapter,
) -> image_vectors.ImageIndexPlan:
    artifacts = await resolve_document_image_artifacts(
        session, engine_manager, source, doc, upload_dir=settings.upload_dir,
    )
    if not artifacts.complete or not artifacts.markdown or artifacts.origin == "published":
        raise image_vectors.ImageIndexError(0, 0, "ImageArtifactsUnavailable")
    return await asyncio.to_thread(
        image_vectors.prepare_image_index, data_dir=settings.effective_data_dir,
        generation=settings.active_vector_generation, source_id=source.id, document_id=doc.id,
        publication_id=doc.sag_source_id, upload_dir=settings.upload_dir, markdown=artifacts.markdown,
        adapter=adapter, published_parent=artifacts.published_parent, expected_assets_dir=artifacts.expected_assets_dir,
    )


class DocumentImageError(ApiError):
    """Carry a safe failure category to the queue, never provider payloads or file names."""

    def __init__(self, cause: Exception):
        kind = cause.error_type if isinstance(cause, image_vectors.ImageIndexError) else type(cause).__name__
        details = getattr(cause, "details", None)
        if isinstance(details, dict):
            if details.get("failure_kind") == "invalid_embedding_dimensions":
                kind = "AIInvalidEmbeddingDimensions"
            elif details.get("failure_kind") == "invalid_embedding_response":
                kind = "AIInvalidEmbeddingResponse"
        self.error_type = kind
        message = {
            "ImageArtifactsUnavailable": "缺少可核验的解析工件，请恢复原解析结果后继续",
            "IncompleteImageReferences": "图片缺失、损坏或路径无效，请修复后继续",
            "ImageFileChanged": "图片在处理期间发生变化，请核对后继续",
            "InvalidImageEmbedding": "图片向量无效，请检查图片和模型后继续",
            "ImageIndexDimensionMismatch": "图片向量维度不匹配，请重建全部向量",
            "ImageTargetChanged": "目标向量代或配置已变化，请重建全部向量",
            "AIInvalidEmbeddingDimensions": "模型返回的向量维度与配置不符，请检查模型和维度设置后重试",
            "AIInvalidEmbeddingResponse": "模型返回的向量数据不完整或无效，请检查模型服务后重试",
            "AITransientError": "图片向量服务暂时不可用，请稍后重试",
            "AIAuthError": "图片向量服务认证失败，请检查连接设置后重试",
        }.get(kind, "请检查图片和模型服务后继续图片向量化")
        transient = isinstance(
            cause, (TimeoutError, ConnectionError, OperationalError, ServiceUnavailableError, UpstreamError),
        )
        provider = kind.startswith("AI") or (transient and not isinstance(cause, OperationalError))
        super().__init__(
            f"正文已可检索，图片索引未完成。{message}",
            layer=ErrorLayer.LLM if provider else ErrorLayer.STORE, stage=ErrorStage.EMBED,
            retryable=getattr(cause, "retryable", transient),
        )


def _runtime_settings(engine_manager: EngineManager) -> Settings:
    return getattr(engine_manager, "settings", None) or engine_manager._settings


def _check_target(engine_manager: EngineManager, checkpoint: dict) -> None:
    if checkpoint["target"] != vector_target(_runtime_settings(engine_manager)):
        raise image_vectors.ImageIndexError(0, 0, "ImageTargetChanged")


async def advance_document_images(
    session: AsyncSession, source: Source, doc: Document, job: Job, engine_manager: EngineManager,
    *, lease_lost: asyncio.Event, job_queue: JobQueue | None,
) -> None:
    """Called only by the document worker under its original processing lease."""
    if not owns_image_phase(doc, job) or job.status != JobStatus.RUNNING:
        raise JobPaused()
    checkpoint = dict(job.image_checkpoint)

    def check_writer() -> None:
        if lease_lost.is_set():
            raise JobPaused()
        _check_target(engine_manager, checkpoint)

    async def guard(*, pause: bool = True) -> None:
        check_writer()
        state = (await session.execute(
            select(Document.status, Job.payload["pause_requested"].as_boolean())
            .join(Job, Job.document_id == Document.id)
            .where(*_document_conditions(doc), *_job_conditions(job))
        )).one_or_none()
        await session.commit()  # no transaction across a provider call
        check_writer()
        if state is None:
            raise JobPaused()
        status, requested = state
        if status not in (DocumentStatus.EXTRACTING, DocumentStatus.PENDING, DocumentStatus.PAUSING):
            raise JobPaused()
        if pause:
            if requested or status == DocumentStatus.PAUSING or (
                job_queue and job_queue.source_stop_requested(source.id)
            ):
                raise JobPaused()
            if job_queue and job_queue.source_maintenance_requested(source.id):
                raise JobYielded(SOURCE_MAINTENANCE)

    async def before_write() -> None:
        await guard(pause=False)

    async def progress(verified: int, total: int, failed: int) -> None:
        check_writer()
        checkpoint.update(
            processed_images=verified, failed_images=failed + checkpoint["total_images"] - total,
        )
        await _save(session, doc, job, checkpoint)
        check_writer()
        await session.commit()

    async def index_and_recheck(target: Settings, adapter) -> None:
        plan = await _prepare(session, engine_manager, source, doc, target, adapter)
        await guard()
        initial = _verified_inputs(plan)
        checkpoint.update(_scan_progress(plan))
        await _save(session, doc, job, checkpoint, claim=True)
        check_writer()
        await session.commit()
        await image_vectors.discard_obsolete_images(plan, before_write=before_write)

        # Batch readback proves what was written, not that the files still match.
        # Resolve the publication again, including reused and previously filtered
        # files. Allow one correction pass so a moving input cannot loop forever.
        for correction in (False, True):
            verified = await image_vectors.write_image_plan(
                plan=plan, adapter=adapter, data_dir=target.effective_data_dir,
                generation=target.active_vector_generation, source_id=source.id, document_id=doc.id,
                publication_id=doc.sag_source_id,
                before_batch=guard, before_write=before_write, on_progress=progress,
            )
            if not plan.scan.complete or verified != len(plan.fingerprints):
                raise image_vectors.ImageIndexError(0, 0, "IncompleteImageReferences")
            await guard()
            current = await _prepare(session, engine_manager, source, doc, target, adapter)
            await guard()
            checkpoint.update(_scan_progress(current, initial=initial))
            if current.scan.complete and not current.pending and current.fingerprints == plan.fingerprints:
                return
            await image_vectors.discard_obsolete_images(current, before_write=before_write)
            await _save(session, doc, job, checkpoint)
            check_writer()
            await session.commit()
            if not current.scan.complete:
                raise image_vectors.ImageIndexError(0, checkpoint["failed_images"], "IncompleteImageReferences")
            if correction:
                raise image_vectors.ImageIndexError(0, 0, "ImageFileChanged")
            plan = current

    try:
        await guard()
        target = _runtime_settings(engine_manager).model_copy(deep=True)
        adapter = image_vectors.build_multimodal_embedding_adapter(target)
        if adapter is not None:
            try:
                await index_and_recheck(target, adapter)
            finally:
                await adapter.close()
        elif checkpoint["target"]["images"]:
            raise image_vectors.ImageIndexError(0, 0, "ImageTargetChanged")
        await guard()
        async with document_vector_publication(session, admitted_writer=True):
            check_writer()
            await _save(session, doc, job, checkpoint, complete=True)
            check_writer()
            await session.commit()
    except (JobPaused, JobYielded):
        raise
    except Exception as exc:
        # Failure, retry budget and document status are committed by the queue together.
        raise DocumentImageError(exc) from None


async def recover_document_images(
    session: AsyncSession, source: Source, doc: Document, job: Job, engine_manager: EngineManager,
) -> bool:
    """Startup can verify an existing publication locally, but must never start a model request."""
    checkpoint = dict(job.image_checkpoint)
    _check_target(engine_manager, checkpoint)
    target = _runtime_settings(engine_manager)
    adapter = image_vectors.build_multimodal_embedding_adapter(target)
    complete = not checkpoint["target"]["images"]
    if adapter is not None:
        try:
            plan = await _prepare(session, engine_manager, source, doc, target, adapter)
        finally:
            await adapter.close()
        checkpoint.update(_scan_progress(plan))
        complete = await _verified_locally(plan)
    complete = complete and not _paused_by_user(doc, job)
    async with document_vector_publication(session, admitted_writer=False):
        _check_target(engine_manager, checkpoint)
        await _save(session, doc, job, checkpoint, complete=complete)
        if complete:
            await session.commit()
    return complete


async def _verified_locally(plan: image_vectors.ImageIndexPlan) -> bool:
    if not plan.scan.complete or plan.pending:
        return False
    # An interrupted cleanup can leave extra, searchable rows. Only a worker
    # holding the processing lease may remove them, even when all keys match.
    return not await image_vectors.verify_image_plan(plan)


async def reconcile_rebuilt_images(
    session: AsyncSession, *, target: Settings, publications: dict[str, tuple[str, str, str | None]],
    plans: dict[str, image_vectors.ImageIndexPlan], full_reset: bool,
) -> None:
    """Reconcile only rows covered by the rebuild's final inventory, inside its cutover transaction."""
    binding = vector_target(target)
    rows = await session.execute(
        select(Document, Job).join(Job, Job.document_id == Document.id)
        .where(
            Document.has_publication, Document.processing_stage == "image_indexing",
            Job.type == JobType.PROCESS_DOCUMENT, Job.image_checkpoint.is_not(None),
            Job.status.in_([JobStatus.QUEUED, JobStatus.PAUSED, JobStatus.FAILED]),
        ).execution_options(populate_existing=True).with_for_update()
    )
    for doc, job in rows:
        if not owns_image_phase(doc, job):
            continue
        if publications.get(doc.id) != (doc.source_id, doc.sag_source_id, doc.published_operation_id):
            continue
        checkpoint = dict(job.image_checkpoint)
        if not full_reset and checkpoint["target"] != binding:
            continue
        if binding["images"]:
            plan = plans.get(doc.id)
            if plan is None or not await _verified_locally(plan):
                if full_reset:
                    raise ConflictError("文档图片索引未完成，已保留原向量代")
                continue
            checkpoint.update(_scan_progress(plan))
        elif full_reset:
            checkpoint.update(processed_images=0, total_images=0, reused_images=0, failed_images=0, manifest=None)
        else:
            continue
        checkpoint["target"] = binding
        try:
            await _save(
                session, doc, job, checkpoint, complete=not _paused_by_user(doc, job), full_reset=full_reset,
            )
        except JobPaused:
            raise ConflictError("图片任务状态已变化，请重新预览重建范围") from None
