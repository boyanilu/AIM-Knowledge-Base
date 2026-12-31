"""文档领域逻辑：上传落盘 → 登记 → 入队处理。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import shutil
from datetime import UTC, datetime
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.async_io import finish_io, run_storage_io
from sag_api.core.config import settings
from sag_api.core.errors import ConflictError, DocumentRestartRequiredError, NotFoundError, ValidationError
from sag_api.core.paths import absolute_path, long_path, resolved_path, storage_id
from sag_api.db.base import new_id
from sag_api.db.models import Document, Job, Source
from sag_api.db.models.job import job_payload_matches
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.jobs import JobQueue
from sag_api.jobs.control import JobPaused
from sag_api.jobs.scheduling import DELETE_PRIORITY, MANUAL_RECOVERY, RESUME_PRIORITY, set_scheduler
from sag_api.parsing.document_paths import is_parsed_only, is_storage_id, original_name
from sag_api.sag.document_identity import processing_identity_restart_reason
from sag_api.sag.document_vector_identity import record_document_vector_identity
from sag_api.sag.dto import extraction_display_percent
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.sag.operations import OperationResult, ProcessSourceRequest, document_references
from sag_api.schemas.document import ingest_input_error
from sag_api.services.document_image_artifacts import image_checkpoint_matches
from sag_api.services.document_image_artifacts import published_asset_image as published_asset_image
from sag_api.services.document_images import image_checkpoint, owns_image_phase, vector_target
from sag_api.services.settings_service import document_vector_publication
from sag_api.services.source_operation_service import touch_source_revision
from sag_api.services.source_version_files import copy_markdown_images

if TYPE_CHECKING:
    from sag_api.sag import EngineManager

async def _enqueue_persisted_job(job_queue: JobQueue, job_id: str) -> None:
    """Dispatch a committed job with queue-level retry supervision when available."""
    durable = getattr(job_queue, "enqueue_durably", None)
    if callable(durable):
        await durable(job_id)
        return
    await job_queue.enqueue(job_id)


async def list_documents(session: AsyncSession, source_id: str) -> list[Document]:
    rows = await session.execute(
        select(Document)
        .where(
            Document.source_id == source_id,
            Document.is_active.is_(True),
        )
        .order_by(Document.created_at.desc(), Document.id.desc())
    )
    return list(rows.scalars().all())


async def get_document(session: AsyncSession, source: Source, document_id: str) -> Document:
    doc = await session.get(Document, document_id)
    if doc is None or doc.source_id != source.id or not doc.is_active:
        raise NotFoundError("文档不存在")
    return doc


async def get_public_document(
    session: AsyncSession,
    source: Source,
    document_id: str,
) -> Document:
    """Resolve a document for public reads after the logical-delete barrier."""
    deleting = await session.scalar(select(Source.is_deleting).where(Source.id == source.id))
    if deleting is not False:
        raise NotFoundError("文档不存在")
    document = await get_document(session, source, document_id)
    if document.status in {
        DocumentStatus.DELETING,
        DocumentStatus.DELETE_FAILED,
    }:
        raise NotFoundError("文档不存在")
    return document


async def read_document_lines(
    document: Document,
    source: Source,
    engine_manager: EngineManager,
) -> list[str] | None:
    """Read the committed body; uploads and candidates have separate preview paths."""
    if not document.has_publication:
        return None
    # Active OCTX installations own immutable published Markdown artifacts.
    path = document.storage_path
    if document.octx_installation_id and path and long_path(path).is_file():
        with long_path(path).open(encoding="utf-8", errors="replace") as file:
            return file.readlines()
    markdown = await engine_manager.get_document_markdown(
        source.sag_source_config_id,
        document.sag_source_id,
        source=source,
    )
    return markdown.splitlines(keepends=True) if markdown else None


async def _lock_source_for_write(session: AsyncSession, source_id: str) -> None:
    # FOR NO KEY UPDATE serializes writers while allowing foreign-key references.
    await session.execute(select(Source.id).where(Source.id == source_id).with_for_update(key_share=True))


async def _unregistered_input(
    session: AsyncSession, source_id: str, model: type[Document] | type[Job], record_id: str, *, committing: bool,
) -> bool:
    """Roll back the failed attempt. A lost COMMIT reply can hide a durable registration."""
    await session.rollback()
    if not committing:
        return True
    async with session.begin():
        # Wait out an in-flight commit on a lost connection before checking the
        # new row in a separate statement. If the check fails, retain the file.
        await _lock_source_for_write(session, source_id)
        return await session.scalar(select(model.id).where(model.id == record_id)) is None


async def create_document_from_upload(
    session: AsyncSession,
    source: Source,
    *,
    filename: str,
    content_type: str,
    data: bytes,
    upload_dir: str,
    job_queue: JobQueue,
) -> tuple[Document, Job]:
    source_id = source.id
    claimed = await session.execute(
        update(Source).where(Source.id == source_id, Source.is_deleting.is_(False))
        .values(document_count=Source.document_count + 1)
    )
    if claimed.rowcount != 1:
        await session.rollback()
        raise ConflictError("信源正在删除或已不存在，无法上传")
    doc_id = new_id()
    safe_name = os.path.basename(filename) or "upload"
    dest_dir = absolute_path(upload_dir) / storage_id(source_id) / storage_id(doc_id)
    storage_path = str(dest_dir / original_name(safe_name))
    created_directory = created_file = committing = False
    try:
        long_path(dest_dir).mkdir(parents=True)
        created_directory = True
        with long_path(storage_path).open("xb") as f:
            created_file = True
            if f.write(data) != len(data):
                raise OSError("原始文件写入不完整")

        document = Document(
            id=doc_id,
            source_id=source_id,
            filename=safe_name,
            content_type=content_type or "application/octet-stream",
            size_bytes=len(data),
            storage_path=storage_path,
            status=DocumentStatus.PENDING,
            processing_stage="queued",
        )
        session.add(document)
        await session.flush()
        job = Job(
            type=JobType.PROCESS_DOCUMENT,
            source_id=source_id,
            document_id=doc_id,
            status=JobStatus.QUEUED,
            payload={"control_revision": document.control_revision},
        )
        session.add(job)
        await touch_source_revision(session, source_id)
        committing = True
        await session.commit()
    except BaseException:
        unbound = await _unregistered_input(session, source_id, Document, doc_id, committing=committing)
        if created_directory and unbound:
            if created_file:
                long_path(storage_path).unlink(missing_ok=True)
            if not any(long_path(dest_dir).iterdir()):
                long_path(dest_dir).rmdir()
        raise
    await session.refresh(document)
    await session.refresh(job)

    await _enqueue_persisted_job(job_queue, job.id)
    return document, job


def _format_messages(messages: list[dict]) -> str:
    lines = ["# 消息", ""]
    for m in messages:
        who = m.get("author") or m.get("role") or "消息"
        ts = f"（{m['ts']}）" if m.get("ts") else ""
        lines.append(f"**{who}**{ts}：{m.get('text') or ''}")
    return "\n\n".join(lines)


async def ingest_content(
    session: AsyncSession,
    source: Source,
    *,
    text: str | None = None,
    title: str | None = None,
    messages: list[dict] | None = None,
    upload_dir: str,
    job_queue: JobQueue,
) -> Document:
    """统一写入：把文本 / 一批消息归一为文档 → 复用 ingest/extract 管线（持续写入）。"""
    if error := ingest_input_error(text, messages):
        raise ValidationError(error)
    if messages:
        content = _format_messages(messages)
        filename = f"{title or f'消息-{len(messages)}条'}.md"
    else:
        content = (f"# {title}\n\n" if title else "") + (text or "")
        filename = f"{title or '文本'}.md"

    document, _job = await create_document_from_upload(
        session,
        source,
        filename=filename,
        content_type="text/markdown",
        data=content.encode("utf-8"),
        upload_dir=upload_dir,
        job_queue=job_queue,
    )
    return document


def _document_upload_root(document: Document) -> Path:
    return Path(settings.upload_dir) / storage_id(document.source_id)


def _snapshot_document_input(document: Document, job_id: str, *, input_path: str | None = None) -> dict:
    """Keep a new attempt's raw bytes outside every prior parser cache."""
    source_root = _document_upload_root(document)
    directory = source_root / storage_id(document.id) / storage_id(job_id)
    original_path = input_path or document.storage_path
    original = Path(original_path)
    markdown_input = original.suffix.lower() in {".md", ".markdown"}
    # A Markdown upload owns <stored stem>.assets. Renaming it to the display
    # name would disconnect the copied relative references from that directory.
    target = directory / (original.name if markdown_input else original_name(document.filename))
    long_path(directory).mkdir(parents=True)
    digest = hashlib.sha256()
    size = 0
    try:
        with long_path(original).open("rb") as source, long_path(target).open("xb") as candidate:
            while block := source.read(64 * 1024):
                candidate.write(block)
                digest.update(block)
                size += len(block)
            candidate.flush()
            os.fsync(candidate.fileno())
        if markdown_input:
            raw = resolved_path(original)
            # Both legacy UUID and Base32 source directories are shared by unrelated documents.
            copy_markdown_images(raw, directory, shared=raw.parent.parent == resolved_path(source_root.parent))
        return {"path": str(target), "directory": str(directory), "sha256": digest.hexdigest(), "size_bytes": size}
    except BaseException:
        shutil.rmtree(long_path(directory))
        raise


def _processing_input_path(document: Document, payload: dict) -> str:
    request = payload.get("process_request") or {}
    return (
        (payload.get("input_artifact") or {}).get("path")
        or (request.get("source", {}).get("original_file") or {}).get("path")
        or document.storage_path
    )


def _require_failed_processing_job(
    source: Source, document: Document, job: Job | None, *, images_only: bool = False,
) -> None:
    """A retry from a stale failed row must never start a new operation."""
    if (
        job is None or document.status != DocumentStatus.FAILED or job.status != JobStatus.FAILED
        or job.type not in {JobType.PROCESS_DOCUMENT, JobType.REPROCESS_DOCUMENT}
        or job.source_id != source.id or job.document_id != document.id or source.is_deleting
        or job.payload.get("control_revision", document.control_revision) != document.control_revision
        or job.payload.get("replacement_job_id")
    ):
        raise ConflictError("文档或任务状态已变化，请刷新后重试")
    request = job.payload.get("process_request")
    if request:
        descriptor = request.get("source", {}).get("descriptor") or {}
        if descriptor.get("data_source_id") != source.sag_source_config_id:
            raise ConflictError("文档所属信源已变化，请刷新后重试")
    if images_only or document.processing_stage == "image_indexing" or job.image_checkpoint is not None:
        if not owns_image_phase(document, job):
            raise ConflictError("图片任务或发布版本已变化，请刷新后重试")


def _failed_restart_conditions(source: Source, document: Document, job: Job):
    """Keep the failed attempt and any previous publication intact until confirmation."""
    _require_failed_processing_job(source, document, job)
    original = Path(_processing_input_path(document, job.payload))
    # A failed replacement owns a separate input while the old version is still published.
    if job.image_checkpoint is not None and original != Path(document.storage_path):
        raise ConflictError("文档原文件路径已变化，请刷新后重试")
    if is_parsed_only(document) or not long_path(original).is_file():
        raise DocumentRestartRequiredError("resume_input_unavailable")
    return (
        Document.source_id.in_(select(Source.id).where(
            Source.id == source.id, Source.is_deleting.is_(False),
            Source.sag_source_config_id == source.sag_source_config_id,
        )),
        Document.processing_stage == document.processing_stage,
        Document.octx_installation_id.is_(None),
        Document.sag_source_id == document.sag_source_id,
        Document.published_operation_id == document.published_operation_id,
        Document.storage_path == document.storage_path,
    )


async def _restart_confirmation_error(
    session: AsyncSession, source: Source, document: Document, job: Job, engine_manager: EngineManager, reason: str,
    *, restart_from_original: bool = False,
) -> DocumentRestartRequiredError:
    """An explicit restart prompt leaves the failed job available for checkpoint retry."""
    needs_hold = (
        not restart_from_original and document.status == DocumentStatus.FAILED and job.status == JobStatus.FAILED
    )
    expected_job = JobStatus.FAILED if restart_from_original else JobStatus.PAUSED
    expected_document = DocumentStatus.FAILED if restart_from_original else DocumentStatus.PAUSED
    for _ in range(4):
        publication = _failed_restart_conditions(source, document, job) if restart_from_original else ()
        payload = dict(job.payload or {})
        try:
            target = await engine_manager.document_processing_identity(
                source.sag_source_config_id, _processing_input_path(document, payload), source=source,
            )
        except OSError:
            return DocumentRestartRequiredError("resume_input_unavailable")
        binding = {
            "job_id": job.id, "control_revision": document.control_revision,
            "operation_id": (payload.get("process_request") or {}).get("context", {}).get("operation_id"),
            **target,
        }
        if restart_from_original:
            binding.update(
                restart_from_original=True, publication_id=document.sag_source_id,
                published_operation_id=document.published_operation_id, processing_stage=document.processing_stage,
            )
        now = datetime.now(UTC).timestamp()
        confirmation = payload.get("restart_confirmation") or {}
        if (
            not needs_hold
            and confirmation.get("restart_from_original", False) == restart_from_original
            and all(confirmation.get(key) == value for key, value in binding.items())
            and confirmation.get("expires_at", 0) > now
        ):
            return DocumentRestartRequiredError(reason, confirmation_token=confirmation["token"])
        confirmation = {**binding, "token": secrets.token_urlsafe(32), "expires_at": now + 15 * 60}
        if needs_hold:
            # An unreadable target must leave the original failure intact. Persist
            # the prompt and its binding in the same transaction as the pause.
            prompt = DocumentRestartRequiredError(reason, confirmation_token=confirmation["token"])
            if not await hold_document_for_restart(session, job, prompt, confirmation=confirmation):
                raise ConflictError("文档或任务状态已变化，请刷新后重试")
            return prompt
        changed = await session.execute(
            update(Job)
            .where(
                Job.id == job.id,
                Job.status == expected_job,
                job_payload_matches(session, payload),
                Job.document_id.in_(
                    select(Document.id).where(
                        Document.id == document.id,
                        Document.is_active.is_(True),
                        Document.control_revision == document.control_revision,
                        Document.status == expected_document,
                        *publication,
                    )
                ),
            )
            .values(payload={**payload, "restart_confirmation": confirmation})
            .execution_options(synchronize_session=False)
        )
        if changed.rowcount == 1:
            await session.commit()
            await session.refresh(job)
            return DocumentRestartRequiredError(reason, confirmation_token=confirmation["token"])
        await session.rollback()
        await session.refresh(document)
        await session.refresh(job)
        if document.status != expected_document or job.status != expected_job:
            raise ConflictError("文档或任务状态已变化，请刷新后重试")
        await session.refresh(source)
    raise ConflictError("文档或任务状态已变化，请刷新后重试")


async def reprocess_document(
    session: AsyncSession,
    source: Source,
    document_id: str,
    *,
    job_queue: JobQueue,
    engine_manager: EngineManager,
    confirmation_token: str | None = None,
    restart_from_original: bool = False,
    retry_from_checkpoint: bool = False,
    retry_images_only: bool = False,
) -> Job:
    """Resume compatible work or queue a fresh candidate without withdrawing a publication."""
    if retry_from_checkpoint and retry_images_only:
        raise ValidationError("请选择一种重试方式")
    if (retry_from_checkpoint or retry_images_only) and (restart_from_original or confirmation_token is not None):
        raise ValidationError("断点重试不能同时确认重新解析文档")
    document = await get_document(session, source, document_id)
    if document.status in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}:
        raise ConflictError("文档正在删除或删除失败，无法重新处理")
    confirmed_job = None
    confirmed_identity = None
    publication = ()
    expected_job = JobStatus.FAILED if restart_from_original else JobStatus.PAUSED
    if confirmation_token is not None:
        # A prior confirmation can have retired a Job still cached by this session.
        confirmed_job = await session.scalar(select(Job).where(
            Job.document_id == document.id,
            Job.payload["restart_confirmation"]["token"].as_string() == confirmation_token,
        ).execution_options(populate_existing=True))
        if confirmed_job is None:
            raise ConflictError("重跑确认已失效，请重新执行恢复操作")
        confirmation = confirmed_job.payload["restart_confirmation"]
        if (
            confirmation["job_id"] != confirmed_job.id
            or confirmation.get("restart_from_original", False) != restart_from_original
        ):
            raise ConflictError("重跑确认对应的任务已变化，请重新执行恢复操作")
        replacement_id = confirmed_job.payload.get("replacement_job_id")
        if replacement_id:
            replacement = await session.get(Job, replacement_id)
            if replacement is None or replacement.document_id != document.id:
                raise ConflictError("重跑任务已变化，请刷新后重试")
            return replacement
        if restart_from_original:
            publication = _failed_restart_conditions(source, document, confirmed_job)
            if (
                confirmation.get("publication_id") != document.sag_source_id
                or confirmation.get("published_operation_id") != document.published_operation_id
                or confirmation.get("processing_stage") != document.processing_stage
            ):
                raise ConflictError("文档任务或发布版本已变化，请刷新后重试")
        if (
            confirmed_job.status != expected_job
            or (not restart_from_original and document.status != DocumentStatus.PAUSED)
            or confirmation["control_revision"] != document.control_revision
            or confirmation["operation_id"]
            != (confirmed_job.payload.get("process_request") or {}).get("context", {}).get("operation_id")
        ):
            raise ConflictError("文档或任务状态已变化，请刷新后重试")
        if confirmation["expires_at"] <= datetime.now(UTC).timestamp():
            raise await _restart_confirmation_error(
                session, source, document, confirmed_job, engine_manager, "confirmation_expired",
                restart_from_original=restart_from_original,
            )
        try:
            confirmed_identity = await engine_manager.document_processing_identity(
                source.sag_source_config_id, _processing_input_path(document, confirmed_job.payload), source=source,
            )
        except OSError:
            raise DocumentRestartRequiredError("resume_input_unavailable") from None
        if any(confirmation.get(key) != value for key, value in confirmed_identity.items()):
            raise await _restart_confirmation_error(
                session, source, document, confirmed_job, engine_manager, "confirmation_target_changed",
                restart_from_original=restart_from_original,
            )
    latest = confirmed_job or await session.scalar(
        select(Job).where(Job.document_id == document.id).order_by(
            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PAUSED]).desc(),
            # SQLite timestamps can tie. A retired job must never outrank its replacement by UUID.
            (Job.payload["control_revision"].as_integer() == document.control_revision).is_(True).desc(),
            Job.created_at.desc(), Job.id.desc(),
        ).limit(1)
    )
    if retry_from_checkpoint or retry_images_only:
        _require_failed_processing_job(source, document, latest, images_only=retry_images_only)
    if restart_from_original and confirmed_job is None:
        if latest is None:
            raise ConflictError("当前文档没有可从头处理的失败任务")
        reason = (
            "image_reprocessing_requested" if document.processing_stage == "image_indexing"
            else "document_reprocessing_requested"
        )
        raise await _restart_confirmation_error(
            session, source, document, latest, engine_manager, reason,
            restart_from_original=True,
        )
    if (
        confirmed_job is None
        and document.status == DocumentStatus.FAILED
        and latest is not None
        and latest.type == JobType.PROCESS_DOCUMENT
        and latest.status == JobStatus.FAILED
    ):
        return await _resume_document_job(
            session, source, document, latest, job_queue=job_queue, engine_manager=engine_manager,
        )
    if (
        confirmed_job is None
        and latest is not None
        and latest.status != JobStatus.SUCCEEDED
        and document.status != DocumentStatus.READY
    ):
        payload = latest.payload or {}
        reason = payload.get("restart_required")
        if latest.type == JobType.REPROCESS_DOCUMENT or (
            payload.get("process_checkpoint") and not payload.get("process_request")
        ):
            reason = "legacy_checkpoint"
        if reason:
            raise await _restart_confirmation_error(session, source, document, latest, engine_manager, reason)
    if (
        confirmed_job is None
        and latest is not None
        and latest.status in {JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PAUSED}
    ):
        return latest

    original_status, revision = document.status, document.control_revision
    source_id = source.id
    committing = False
    job_id = new_id()
    try:
        artifact = await asyncio.to_thread(
            _snapshot_document_input, document, job_id,
            input_path=_processing_input_path(document, confirmed_job.payload) if confirmed_job else None,
        )
    except OSError as error:
        # A confirmed input can disappear between identity verification and copying.
        if confirmed_job is not None and error.filename and (
            long_path(error.filename) == long_path(_processing_input_path(document, confirmed_job.payload))
        ):
            raise DocumentRestartRequiredError("resume_input_unavailable") from None
        raise
    try:
        if confirmed_identity is not None:
            copied_identity = await engine_manager.document_processing_identity(
                source.sag_source_config_id, artifact["path"], source=source,
            )
            if copied_identity != confirmed_identity:
                raise await _restart_confirmation_error(
                    session, source, document, confirmed_job, engine_manager, "confirmation_target_changed",
                    restart_from_original=restart_from_original,
                )
        claimed = await session.execute(
            update(Document)
            .where(
                Document.id == document.id,
                Document.is_active.is_(True),
                Document.status == original_status,
                Document.control_revision == revision,
                *publication,
            )
            .values(
                status=DocumentStatus.PENDING,
                processing_stage="queued",
                processing_run_id=None,
                control_revision=revision + 1,
                progress=0,
                processed_chunks=None,
                total_chunks=None,
                processed_images=None,
                total_images=None,
                reused_images=None,
                failed_images=None,
                error=None,
                error_layer=None,
                error_stage=None,
            )
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            await session.rollback()
            current = await session.get(Document, document_id, populate_existing=True)
            if confirmed_job is not None:
                await session.refresh(confirmed_job)
                replacement_id = confirmed_job.payload.get("replacement_job_id")
                replacement = await session.get(Job, replacement_id) if replacement_id else None
                if replacement is not None and replacement.document_id == document_id:
                    shutil.rmtree(long_path(artifact["directory"]))
                    return replacement
                raise ConflictError("文档或任务状态已变化，请刷新后重试")
            if current is not None and current.status not in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}:
                existing = await session.scalar(
                    select(Job)
                    .where(
                        Job.document_id == document_id,
                        Job.type == JobType.PROCESS_DOCUMENT,
                        Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PAUSED]),
                    )
                    .order_by(Job.created_at.desc(), Job.id.desc())
                    .limit(1)
                )
                if existing is not None:
                    shutil.rmtree(long_path(artifact["directory"]))
                    return existing
            raise ConflictError("文档状态已变化，请刷新后重试")
        job = Job(
            id=job_id,
            type=JobType.PROCESS_DOCUMENT,
            source_id=source.id,
            document_id=document_id,
            status=JobStatus.QUEUED,
            payload={
                "input_artifact": artifact,
                "previous_storage_path": document.storage_path,
                # A legacy publication may have no original process job.
                **({"derived_source_ids": [document.sag_source_id]} if document.sag_source_id else {}),
                "control_revision": revision + 1,
                **({"confirmed_identity": confirmed_identity} if confirmed_identity is not None else {}),
            },
        )
        if confirmed_job is not None:
            retired = await session.execute(update(Job).where(
                Job.id == confirmed_job.id,
                Job.status == expected_job,
                job_payload_matches(session, confirmed_job.payload),
            ).values(
                status=JobStatus.FAILED, finished_at=datetime.now(UTC), error="任务已被确认重跑的新任务替代",
                payload={**confirmed_job.payload, "replacement_job_id": job.id},
            ).execution_options(synchronize_session=False))
            if retired.rowcount != 1:
                raise ConflictError("文档或任务状态已变化，请刷新后重试")
        session.add(job)
        await touch_source_revision(session, source.id)
        committing = True
        await session.commit()
    except BaseException:
        if await _unregistered_input(session, source_id, Job, job_id, committing=committing):
            shutil.rmtree(long_path(artifact["directory"]))
        raise
    await session.refresh(document)
    await session.refresh(job)
    await _enqueue_persisted_job(job_queue, job.id)
    return job


def _job_input_id(payload: dict | None) -> str | None:
    """Read the bound input, retaining historical unfinished IDs for cleanup only."""
    request = (payload or {}).get("process_request")
    if isinstance(request, dict):
        descriptor = (request.get("source") or {}).get("descriptor") or {}
        value = descriptor.get("source_id")
    else:
        checkpoint = (payload or {}).get("process_checkpoint")
        value = checkpoint.get("source_id") if isinstance(checkpoint, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


async def _document_cleanup_targets(session: AsyncSession, document: Document) -> dict:
    """Persist the input and artifact closure before document Jobs are removed."""
    jobs = list(await session.scalars(select(Job).where(Job.document_id == document.id)))
    return document_cleanup_targets(document, jobs)


def document_cleanup_targets(document: Document, jobs: list[Job]) -> dict:
    inputs = {document.sag_source_id} if document.sag_source_id else set()
    paths = {document.storage_path} if document.storage_path else set()
    # A killed snapshot may precede its Job commit. The document owns this
    # complete subtree, including attempts whose bindings never reached SQL.
    source_dir = _document_upload_root(document)
    directories = {str(source_dir / ".document-candidates" / document.id)}
    folder = storage_id(document.id)
    if is_storage_id(folder):
        directories.add(str(source_dir / folder))
    for candidate in jobs:
        payload = candidate.payload or {}
        input_id = _job_input_id(payload)
        if input_id:
            inputs.add(input_id)
        inputs.update(
            value.strip() for value in payload.get("derived_source_ids", []) if isinstance(value, str) and value.strip()
        )
        paths.update(value for value in payload.get("artifact_paths", []) if isinstance(value, str) and value)
        directories.update(
            value for value in payload.get("candidate_directories", []) if isinstance(value, str) and value
        )
        artifact = payload.get("input_artifact") or {}
        request = payload.get("process_request") or {}
        original = (request.get("source") or {}).get("original_file") or {}
        for value in (payload.get("previous_storage_path"), artifact.get("path"), original.get("path")):
            if isinstance(value, str) and value:
                paths.add(value)
        if artifact.get("directory"):
            directories.add(artifact["directory"])
    return {
        "derived_source_ids": sorted(inputs),
        "artifact_paths": sorted(paths),
        "candidate_directories": sorted(directories),
    }


def _source_document_filter(source_id: str):
    return (
        Document.source_id == source_id,
        Document.is_active.is_(True),
        Document.status.not_in([DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED]),
    )


def _source_sum_clause(source_id: str, column):
    """Aggregate committed counts even while a replacement is paused or failed."""
    return (
        select(func.coalesce(func.sum(column), 0))
        .where(Document.source_id == source_id, Document.has_publication)
        .scalar_subquery()
    )


async def _refresh_source_counts(session: AsyncSession, source: Source) -> None:
    """Serialize with uploads before taking the snapshot for all three counts."""
    # PostgreSQL READ COMMITTED takes a snapshot at statement start. An UPDATE
    # waiting on an upload's source lock would still aggregate pre-upload rows.
    await _lock_source_for_write(session, source.id)
    document_count = select(func.count(Document.id)).where(*_source_document_filter(source.id)).scalar_subquery()
    await session.execute(
        update(Source)
        .where(Source.id == source.id)
        .values(
            document_count=document_count,
            chunk_count=_source_sum_clause(source.id, Document.chunk_count),
            event_count=_source_sum_clause(source.id, Document.event_count),
        )
        .execution_options(synchronize_session=False)
    )
    await session.refresh(
        source,
        attribute_names=["document_count", "chunk_count", "event_count"],
    )


async def qualify_historical_publications(session: AsyncSession) -> None:
    """Classify pre-upgrade references once, without executing or removing data."""
    documents = list((await session.scalars(select(Document).where(Document.control_revision == 0))).all())
    affected_sources = set()
    for document in documents:
        old_input = document.sag_source_id
        published = document.status == DocumentStatus.READY and bool(old_input)
        values = {"control_revision": 1}
        if not published:
            values.update(sag_source_id=None, chunk_count=0, event_count=0)
        claimed = await session.execute(
            update(Document)
            .where(Document.id == document.id, Document.control_revision == 0)
            .values(**values)
        )
        if claimed.rowcount != 1:
            continue
        affected_sources.add(document.source_id)
        if published:
            continue
        deleting = document.status in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}
        if not deleting:
            document.status = DocumentStatus.PAUSED
            document.processing_stage = "waiting_manual"
            document.processing_run_id = None
        job = await session.scalar(
            select(Job)
            .where(
                Job.document_id == document.id,
                Job.type.in_([JobType.PROCESS_DOCUMENT, JobType.REPROCESS_DOCUMENT, JobType.DELETE_DOCUMENT]),
            )
            .order_by(Job.created_at.desc(), Job.id.desc())
            .limit(1)
        )
        if job is None:
            job = Job(
                type=JobType.DELETE_DOCUMENT if deleting else JobType.PROCESS_DOCUMENT,
                source_id=document.source_id,
                document_id=document.id,
                status=JobStatus.PAUSED,
                payload={"target_document_id": document.id} if deleting else {},
            )
            session.add(job)
            if not deleting:
                document.error = "历史任务缺少完成记录，请确认后重新处理；原始数据已保留"
        payload = dict(job.payload or {})
        if old_input:
            payload["derived_source_ids"] = sorted({old_input, *(payload.get("derived_source_ids") or [])})
        if deleting and job.type == JobType.DELETE_DOCUMENT and job.status == JobStatus.FAILED:
            job.payload = payload
            continue
        payload["restart_required"] = "legacy_checkpoint"
        job.payload = set_scheduler(payload, blocked_reason=MANUAL_RECOVERY)
        job.status = JobStatus.PAUSED
    await session.flush()
    for source_id in affected_sources:
        source = await session.get(Source, source_id)
        if source is not None:
            await _refresh_source_counts(session, source)


class DocumentReceipt(Enum):
    UNFINISHED = auto()
    EXTRACT_PREPARED = auto()
    STALE = auto()
    IMAGES = auto()
    COMPLETE = auto()


def _matches_document_request(
    source: Source, document: Document, job: Job, request: ProcessSourceRequest, result: OperationResult,
) -> bool:
    return (
        result.operation_id == request.context.operation_id
        and result.request_digest == request.context.request_digest
        and result.data_source_id == source.sag_source_config_id == request.source.descriptor.data_source_id
        and job.document_id == document.id and job.source_id == source.id == document.source_id
        and result.source_id == request.source.descriptor.source_id
    )


async def publish_document_result(
    session: AsyncSession,
    source: Source,
    document: Document,
    job: Job,
    result: OperationResult,
    *,
    expected_run_id: str | None,
    expected_job_status: JobStatus | None = None,
    target: dict | None = None,
) -> bool:
    """Publish the text and its image checkpoint in the same transaction."""
    revision = (job.payload or {}).get("control_revision")
    if type(revision) is not int or revision != document.control_revision:
        return False
    request = ProcessSourceRequest.model_validate((job.payload or {}).get("process_request"))
    if (
        result.status != "succeeded"
        or result.checkpoint != "ready"
        or not _matches_document_request(source, document, job, request, result)
    ):
        raise ConflictError("文档完成结果与持久请求不一致")
    if document.published_operation_id == result.operation_id:
        return document.sag_source_id == result.source_id and (
            job.status == JobStatus.SUCCEEDED or owns_image_phase(document, job)
        )
    chunks, events = document_references(result)
    target = target or job.payload.get("vector_target")
    checkpoint = (
        image_checkpoint(job, result.operation_id, result.source_id, target)
        if target and target["images"] else None
    )
    job_values = (
        {"image_checkpoint": checkpoint, "progress": 0.95, "finished_at": None, "error": None}
        if checkpoint else {
            "status": JobStatus.SUCCEEDED, "progress": 1.0, "finished_at": datetime.now(UTC), "error": None,
            "payload": {key: value for key, value in (job.payload or {}).items() if key != "pause_requested"},
        }
    )
    claimed_job = await session.execute(
        update(Job)
        .where(
            Job.id == job.id,
            Job.claim_revision == job.claim_revision,
            Job.status == expected_job_status if expected_job_status is not None
            else Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PAUSED]),
            job_payload_matches(session, job.payload),
        )
        .values(**job_values)
        .execution_options(synchronize_session=False)
    )
    if claimed_job.rowcount != 1:
        await session.rollback()
        return False
    artifact = (job.payload or {}).get("input_artifact")
    artifact_values = {}
    if artifact:
        if request.source.original_file is None or request.source.original_file.path != artifact["path"]:
            raise ConflictError("文档候选工件与持久请求不一致")
        artifact_values = {"storage_path": artifact["path"], "size_bytes": artifact["size_bytes"]}
    parser_result = (job.payload or {}).get("parser_result") or {}
    artifact_values.update({
        key: parser_result[key]
        for key in (
            "parser_provider", "mineru_provider", "mineru_model", "parser_status", "fallback_from", "fallback_reason",
        )
        if key in parser_result
    })
    image_status = document.status if document.status in {
        DocumentStatus.PAUSED, DocumentStatus.PAUSING, DocumentStatus.FAILED,
    } else DocumentStatus.EXTRACTING
    published = await session.execute(
        update(Document)
        .where(
            Document.id == document.id,
            Document.source_id.in_(select(Source.id).where(Source.id == source.id, Source.is_deleting.is_(False))),
            Document.is_active.is_(True),
            Document.control_revision == revision,
            Document.processing_run_id == expected_run_id,
            Document.status.not_in([DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED, DocumentStatus.READY]),
        )
        .values(
            status=image_status if checkpoint else DocumentStatus.READY,
            processing_stage="image_indexing" if checkpoint else "ready",
            processing_run_id=None,
            sag_source_id=result.source_id,
            published_operation_id=result.operation_id,
            extraction_model=(job.payload or {}).get("extraction_model"),
            chunk_count=chunks.chunk_count,
            event_count=events.event_count,
            processed_chunks=chunks.chunk_count,
            total_chunks=chunks.chunk_count,
            progress=95 if checkpoint else 100,
            processed_images=None, total_images=None, reused_images=None, failed_images=None,
            token_usage=int(((result.extraction_progress or {}).get("token_usage") or {}).get("total_tokens") or 0),
            error=None, error_layer=None, error_stage=None,
            **artifact_values,
        )
        .execution_options(synchronize_session=False)
    )
    if published.rowcount != 1:
        await session.rollback()
        return False
    await session.refresh(document)
    await session.refresh(job)
    await _refresh_source_counts(session, source)
    await record_document_vector_identity(session, source, document, (job.payload or {}).get("vector_identity"))
    await touch_source_revision(session, source.id)
    return True


async def _recover_extraction_progress(
    session: AsyncSession, source: Source, document: Document, job: Job,
    request: ProcessSourceRequest, result: OperationResult,
) -> None:
    """The durable chunk checkpoint can advance between display polls and a crash."""
    summary = result.extraction_progress or {}
    done, total = summary.get("chunk_succeeded"), summary.get("chunk_total")
    revision = job.payload.get("control_revision")
    if (
        type(done) is not int or type(total) is not int or not 0 < done < total
        or type(revision) is not int or revision != document.control_revision
        or job.payload.get("restart_required") or not _matches_document_request(source, document, job, request, result)
        or document.total_chunks not in (None, total) or (document.processed_chunks or 0) >= done
    ):
        return
    percent = extraction_display_percent(done, total)
    claimed_job = (Job.id == job.id, Job.status == job.status, Job.claim_revision == job.claim_revision)
    changed = await session.execute(
        update(Document).where(
            Document.id == document.id, Document.control_revision == revision, Document.is_active.is_(True),
            select(Job.id).where(*claimed_job).exists(),
            Document.status.in_([
                DocumentStatus.PENDING, DocumentStatus.LOADING, DocumentStatus.EXTRACTING,
                DocumentStatus.PAUSING, DocumentStatus.PAUSED,
            ]),
            Document.processing_run_id == document.processing_run_id,
            Document.processed_chunks == document.processed_chunks, Document.total_chunks == document.total_chunks,
        ).values(processing_stage="extracting", processed_chunks=done, total_chunks=total, progress=percent)
    )
    if changed.rowcount == 1:
        await session.execute(
            update(Job).where(*claimed_job).values(progress=percent / 100)
        )


async def reconcile_document_receipt(
    session: AsyncSession, source: Source, document: Document, job: Job, engine_manager: EngineManager,
    *, result: OperationResult | None = None, expected_run_id: str | None = None, job_queue: JobQueue | None = None,
    lease_lost: asyncio.Event | None = None, recover_progress: bool = False,
) -> DocumentReceipt:
    """The worker, manual retry and startup all accept exactly the same durable result."""
    if job.image_checkpoint is not None:
        if (
            job.status == JobStatus.SUCCEEDED and document.status == DocumentStatus.READY
            and image_checkpoint_matches(document, job) and job.image_checkpoint["phase"] == "completed"
        ):
            return DocumentReceipt.COMPLETE
        return DocumentReceipt.IMAGES if owns_image_phase(document, job) else DocumentReceipt.STALE
    saved = (job.payload or {}).get("process_request")
    if not document.is_active or document.status in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}:
        return DocumentReceipt.STALE
    if result is None and saved:
        request = ProcessSourceRequest.model_validate(saved)
        expected_run_id = document.processing_run_id
        async with engine_manager.use_concurrently(source.sag_source_config_id, source) as engine:
            result = await engine.get_operation_status(request.context.operation_id)
        # An exact replay of a prepared extraction skips all extraction progress events.
        if (
            job.status == JobStatus.RUNNING and result is not None and result.checkpoint == "extract_prepared"
            and (result.status == "running" or (result.status == "failed" and result.retryable is True))
            and job.payload.get("control_revision") == document.control_revision
            and _matches_document_request(source, document, job, request, result)
        ):
            return DocumentReceipt.EXTRACT_PREPARED
        if recover_progress and result is not None and result.status != "succeeded":
            await _recover_extraction_progress(session, source, document, job, request, result)
    if result is None or result.status != "succeeded" or result.checkpoint != "ready":
        if job.status == JobStatus.FAILED:
            retry = (job.payload or {}).get("failure_retryable")
            can_retry = retry is True or (
                retry is None and result is not None
                and (result.status in {"accepted", "running"} or result.retryable is True)
            )
            if not can_retry or (result is not None and result.status == "failed" and result.retryable is not True):
                raise DocumentRestartRequiredError("operation_not_retryable")
        return DocumentReceipt.UNFINISHED

    if document.published_operation_id == result.operation_id:
        if document.sag_source_id == result.source_id and job.status == JobStatus.SUCCEEDED:
            return DocumentReceipt.COMPLETE
        return DocumentReceipt.STALE

    from sag_api.services.universe_service import universe_refresh_transaction

    pcd = None
    if settings.has_feature("pcd"):
        from sag_api.services.pcd_service import prepare_pcd_index, replace_pcd_index

        pcd = await prepare_pcd_index(document, job)
    async with document_vector_publication(session, admitted_writer=lease_lost is not None):
        bound = job.payload.get("vector_target")
        runtime = getattr(engine_manager, "settings", None)
        target = vector_target(runtime) if runtime is not None else bound
        if bound is not None and target != bound:
            raise DocumentRestartRequiredError("resume_configuration_changed")
        # A legacy, unpublished candidate cannot prove coverage by a newer generation.
        legacy_identity = job.payload.get("vector_identity")
        if bound is None and runtime is not None and (
            target["generation"] is not None
            or legacy_identity and legacy_identity != configured_embedding_identity(runtime)
        ):
            raise DocumentRestartRequiredError("resume_configuration_changed")

        async with universe_refresh_transaction(
            session, source_id=source.id, reason="document_processed",
        ) as (_, created):
            if not await publish_document_result(
                session, source, document, job, result, expected_run_id=expected_run_id,
                expected_job_status=job.status, target=target,
            ):
                await session.rollback()
                return DocumentReceipt.STALE
            if pcd is not None:
                await replace_pcd_index(session, source, document, pcd)
            if lease_lost is not None and lease_lost.is_set():
                raise JobPaused()
    # Startup will dispatch persisted refresh jobs in its normal queue scan.
    if job_queue is not None:
        for refresh in created:
            await _enqueue_persisted_job(job_queue, refresh.id)
    return DocumentReceipt.IMAGES if job.image_checkpoint else DocumentReceipt.COMPLETE


async def _commit_document_job_transition(
    session: AsyncSession,
    document: Document,
    job: Job,
    *,
    expected_document_status: DocumentStatus,
    document_values: dict,
    expected_job_status: JobStatus,
    job_values: dict,
) -> bool:
    """Atomically claim one document control transition and its process job."""
    if (job.payload or {}).get("control_revision", document.control_revision) != document.control_revision:
        return False
    claimed_document = await session.execute(
        update(Document)
        .where(
            Document.id == document.id,
            Document.is_active.is_(True),
            Document.control_revision == document.control_revision,
            Document.status == expected_document_status,
        )
        .values(**document_values)
        .execution_options(synchronize_session=False)
    )
    if claimed_document.rowcount != 1:
        await session.rollback()
        return False

    job_transition = update(Job).where(
        Job.id == job.id,
        Job.document_id == document.id,
        Job.type == job.type,
        Job.status == expected_job_status,
        Job.claim_revision == job.claim_revision,
    )
    if "payload" in job_values:
        job_transition = job_transition.where(job_payload_matches(session, job.payload))
    claimed_job = await session.execute(
        job_transition.values(**job_values).execution_options(synchronize_session=False)
    )
    if claimed_job.rowcount != 1:
        await session.rollback()
        return False

    await session.commit()
    await session.refresh(document)
    await session.refresh(job)
    return True


async def hold_document_for_restart(
    session: AsyncSession, job: Job, error: DocumentRestartRequiredError, *, confirmation: dict | None = None,
) -> bool:
    """Persist a confirmation gate without replacing the request or publication."""
    document = await session.get(Document, job.document_id, populate_existing=True) if job.document_id else None
    if (
        job.type not in {JobType.PROCESS_DOCUMENT, JobType.REPROCESS_DOCUMENT}
        or document is None
        or document.status not in {
            DocumentStatus.PENDING, DocumentStatus.LOADING, DocumentStatus.EXTRACTING,
            DocumentStatus.PAUSING, DocumentStatus.PAUSED,
            DocumentStatus.FAILED,
        }
    ):
        return False
    payload = {**(job.payload or {}), "restart_required": error.reason}
    if confirmation is not None:
        if document.status != DocumentStatus.FAILED or document.control_revision != confirmation["control_revision"]:
            return False
        payload["restart_confirmation"] = confirmation
    return await _commit_document_job_transition(
        session,
        document,
        job,
        expected_document_status=document.status,
        document_values={
            "status": DocumentStatus.PAUSED,
            "processing_stage": "waiting_confirmation",
            "processing_run_id": None,
            "error": error.message,
            "error_layer": error.layer.value,
            "error_stage": error.stage.value,
        },
        expected_job_status=job.status,
        job_values={
            "status": JobStatus.PAUSED,
            "finished_at": None,
            "error": error.message,
            "payload": set_scheduler(payload, blocked_reason=MANUAL_RECOVERY),
        },
    )


async def _raise_document_control_conflict(
    session: AsyncSession,
    document_id: str,
    *,
    action: str,
    fallback: str,
) -> None:
    """Report the winning concurrent transition after a failed control CAS."""
    await session.rollback()
    current = await session.get(Document, document_id, populate_existing=True)
    if current is None:
        raise ConflictError("文档已删除，请刷新后重试")
    if current.status in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}:
        raise ConflictError(f"文档正在删除或删除失败，无法{action}")
    raise ConflictError(fallback)


async def pause_document(session: AsyncSession, source: Source, document_id: str) -> Job:
    """协作式暂停：已开始的分块跑完并保存断点，不再领取新分块。"""
    document = await get_document(session, source, document_id)
    if document.status in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}:
        raise ConflictError("文档正在删除或删除失败，无法停止抽取")
    if document.status not in {
        DocumentStatus.PENDING,
        DocumentStatus.LOADING,
        DocumentStatus.EXTRACTING,
    }:
        raise ConflictError("抽取任务已经结束或状态已变化，无法停止")
    document_record_id = document.id
    expected_document_status = document.status
    job = await session.scalar(
        select(Job)
        .where(
            Job.document_id == document_record_id,
            Job.type == JobType.PROCESS_DOCUMENT,
            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    if job is None:
        await _raise_document_control_conflict(
            session,
            document_record_id,
            action="停止抽取",
            fallback="当前文档没有可停止的抽取任务",
        )

    if job.status == JobStatus.QUEUED:
        if await _commit_document_job_transition(
            session,
            document,
            job,
            expected_document_status=expected_document_status,
            document_values={"status": DocumentStatus.PAUSED},
            expected_job_status=JobStatus.QUEUED,
            job_values={
                "status": JobStatus.PAUSED,
                "payload": {**(job.payload or {}), "pause_requested": True},
            },
        ):
            return job
        await _raise_document_control_conflict(
            session,
            document_record_id,
            action="停止抽取",
            fallback="文档或抽取任务状态已变化，请刷新后重试",
        )

    if job.status != JobStatus.RUNNING:
        raise ConflictError("抽取任务已经结束，无法停止")
    if await _commit_document_job_transition(
        session,
        document,
        job,
        expected_document_status=expected_document_status,
        document_values={"status": DocumentStatus.PAUSING},
        expected_job_status=JobStatus.RUNNING,
        job_values={"payload": {**(job.payload or {}), "pause_requested": True}},
    ):
        return job
    await _raise_document_control_conflict(
        session,
        document_record_id,
        action="停止抽取",
        fallback="文档或抽取任务状态已变化，请刷新后重试",
    )


async def resume_document(
    session: AsyncSession,
    source: Source,
    document_id: str,
    *,
    job_queue: JobQueue,
    engine_manager: EngineManager,
) -> Job:
    """把暂停任务原样重新入队，处理器会跳过断点中已完成的分块。"""
    document = await get_document(session, source, document_id)
    if document.status in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}:
        raise ConflictError("文档正在删除或删除失败，无法继续")
    if document.status != DocumentStatus.PAUSED:
        raise ConflictError("当前文档不是已暂停状态，无法继续")
    document_record_id = document.id
    job = await session.scalar(
        select(Job)
        .where(
            Job.document_id == document_record_id,
            Job.type.in_([JobType.PROCESS_DOCUMENT, JobType.REPROCESS_DOCUMENT]),
            Job.status == JobStatus.PAUSED,
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    if job is None:
        await _raise_document_control_conflict(
            session,
            document_record_id,
            action="继续",
            fallback="当前文档没有可继续的暂停任务",
        )
    return await _resume_document_job(
        session, source, document, job, job_queue=job_queue, engine_manager=engine_manager,
    )


async def _resume_document_job(
    session: AsyncSession,
    source: Source,
    document: Document,
    job: Job,
    *,
    job_queue: JobQueue,
    engine_manager: EngineManager,
) -> Job:
    """Requeue the same compatible attempt; the SDK owns durable recovery."""
    document_record_id = document.id
    expected_document_status, expected_job_status = document.status, job.status
    retrying_failed = expected_document_status == DocumentStatus.FAILED
    try:
        receipt = await reconcile_document_receipt(
            session, source, document, job, engine_manager, job_queue=job_queue, recover_progress=True,
        )
    except DocumentRestartRequiredError as error:
        raise await _restart_confirmation_error(
            session, source, document, job, engine_manager, error.reason,
        ) from None
    if receipt == DocumentReceipt.COMPLETE:
        return job
    if receipt == DocumentReceipt.STALE:
        raise ConflictError("文档或任务状态已变化，请刷新后重试")

    payload = dict(job.payload or {})
    images = receipt == DocumentReceipt.IMAGES
    if images:
        # The accepted operation owns its parsed artifacts. It no longer needs
        # the original file, parser settings, or access to the SAG engine.
        expected_document_status, expected_job_status = document.status, job.status
    else:
        if (
            job.type == JobType.REPROCESS_DOCUMENT
            or payload.get("restart_required")
            or (payload.get("process_checkpoint") and not payload.get("process_request"))
        ):
            current = await session.get(Document, document_record_id, populate_existing=True)
            if current is None or current.status != expected_document_status:
                raise ConflictError("文档状态已变化，请刷新后重试")
            raise await _restart_confirmation_error(
                session, source, document, job, engine_manager, payload.get("restart_required") or "legacy_checkpoint",
            )
        baseline = payload.get("processing_identity")
        if baseline is None and (payload.get("process_request") or payload.get("document_parser")):
            raise await _restart_confirmation_error(
                session, source, document, job, engine_manager, "legacy_processing_identity",
            )
        if baseline is not None:
            try:
                target = await engine_manager.document_processing_identity(
                    source.sag_source_config_id, _processing_input_path(document, payload), source=source,
                )
            except OSError:
                raise DocumentRestartRequiredError("resume_input_unavailable") from None
            reason = processing_identity_restart_reason(baseline, target)
            if reason:
                raise await _restart_confirmation_error(session, source, document, job, engine_manager, reason)
    # A subsequent failure of this same job must not revive a canceled restart prompt.
    payload.pop("restart_confirmation", None)
    payload.pop("pause_requested", None)
    payload.pop("failure_retryable", None)
    payload["resume_requested"] = True
    resumed_payload = set_scheduler(
        payload,
        priority=RESUME_PRIORITY,
        blocked_reason=None,
    )
    resumed_status = DocumentStatus.EXTRACTING if payload.get("process_request") else DocumentStatus.PENDING
    if not await _commit_document_job_transition(
        session,
        document,
        job,
        expected_document_status=expected_document_status,
        document_values={
            "status": resumed_status,
            "error": None,
            "error_layer": None,
            "error_stage": None,
            "processing_stage": "image_indexing" if images else "queued",
            "processing_run_id": None,
        },
        expected_job_status=expected_job_status,
        job_values={
            "payload": resumed_payload,
            "status": JobStatus.QUEUED,
            "started_at": None,
            "finished_at": None,
            "error": None,
            **({"attempts": 0} if retrying_failed and not images else {}),
            **({"image_checkpoint": {**job.image_checkpoint, "attempts": 0, "error_type": None}}
               if retrying_failed and images else {}),
        },
    ):
        await _raise_document_control_conflict(
            session,
            document_record_id,
            action="继续",
            fallback="文档或抽取任务状态已变化，请刷新后重试",
        )
    await _enqueue_persisted_job(job_queue, job.id)
    return job


async def _finish_pending_delete(
    session: AsyncSession, document: Document, cleanup: Job,
) -> Job:
    """A never-started input needs only file cleanup, outside the worker queue."""
    from sag_api.services.deletion_cleanup import remove_parsed_sidecars_strict, remove_path_strict

    try:
        for path in cleanup.payload["artifact_paths"]:
            await run_storage_io(remove_parsed_sidecars_strict, path)
        for directory in cleanup.payload["candidate_directories"]:
            await run_storage_io(remove_path_strict, directory)
    except OSError:
        cleanup.status = JobStatus.FAILED
        cleanup.error = "文件清理失败，请检查文件占用或权限后继续删除"
        document.status = DocumentStatus.DELETE_FAILED
        document.error = cleanup.error
    else:
        cleanup.document_id = None
        await session.flush()
        await session.delete(document)
        cleanup.status = JobStatus.SUCCEEDED
        cleanup.progress = 1.0
        cleanup.payload = {**cleanup.payload, "delete_stage": "completed"}
    cleanup.finished_at = datetime.now(UTC)
    await session.commit()
    await session.refresh(cleanup)
    return cleanup


async def _concurrent_delete(session: AsyncSession, source_id: str, document_id: str) -> Job | None:
    return await session.scalar(
        select(Job).where(
            Job.source_id == source_id,
            Job.type == JobType.DELETE_DOCUMENT,
            Job.payload["target_document_id"].as_string() == document_id,
            Job.payload["superseded_by_job_id"].as_string().is_(None),
        ).order_by(Job.created_at.desc(), Job.id.desc()).limit(1)
        .execution_options(populate_existing=True)
    )


async def _processing_jobs_for_delete(session: AsyncSession, document_id: str) -> list[Job]:
    jobs = select(Job).where(
        Job.document_id == document_id, Job.type == JobType.PROCESS_DOCUMENT,
        Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
    ).order_by(Job.id).execution_options(populate_existing=True)
    if session.get_bind().dialect.name != "postgresql":
        return list(await session.scalars(jobs.with_for_update()))

    # Progress writers take the document first. A parser can already own the
    # job while saving its checkpoint. Never wait on it while holding the
    # document: rolling back the savepoint releases our lock before retrying.
    document = select(Document.id).where(Document.id == document_id).with_for_update(key_share=True)
    for attempt in range(7):
        if attempt:
            await asyncio.sleep(0.01 * 2**(attempt - 1))
        try:
            async with session.begin_nested():
                await session.execute(document)
                return list(await session.scalars(jobs.with_for_update(nowait=True)))
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) != "55P03":  # PostgreSQL lock_not_available
                raise
    raise ConflictError("文档处理任务正在更新，请稍后重试删除")


async def delete_document(
    session: AsyncSession,
    source: Source,
    document_id: str,
    *,
    job_queue: JobQueue | None = None,
) -> Job:
    document = await get_document(session, source, document_id)
    source_record_id = source.id
    existing = await session.scalar(
        select(Job)
        .where(
            Job.document_id == document.id,
            Job.type == JobType.DELETE_DOCUMENT,
        )
        .order_by(Job.created_at.desc())
        .limit(1)
    )
    if (
        existing is not None
        and existing.status == JobStatus.RUNNING
        and (existing.payload or {}).get("cleanup_mode") == "metadata_only"
    ):
        return existing
    active_jobs = await _processing_jobs_for_delete(session, document.id)

    # A document whose processor has never started cannot have written any
    # engine-side records. Delete it inside this request so it is never held up
    # by unrelated long-running ingestion or cleanup work.
    metadata_only = (
        document.status == DocumentStatus.PENDING
        and not document.sag_source_id
        and all(
            active_job.status == JobStatus.QUEUED
            and active_job.started_at is None
            and active_job.attempts == 0
            and not _job_input_id(active_job.payload)
            for active_job in active_jobs
        )
    )
    if metadata_only:
        cleanup_targets = await _document_cleanup_targets(session, document)
        metadata_only = not cleanup_targets["derived_source_ids"]
    if metadata_only:
        target_document_id = document.id
        candidate_job_ids = [candidate.id for candidate in active_jobs]
        if candidate_job_ids:
            fenced_jobs = await session.execute(
                update(Job)
                .where(
                    Job.id.in_(candidate_job_ids),
                    Job.document_id == target_document_id,
                    Job.type == JobType.PROCESS_DOCUMENT,
                    Job.status == JobStatus.QUEUED,
                    Job.started_at.is_(None),
                    Job.attempts == 0,
                )
                .values(status=JobStatus.PAUSED)
                .execution_options(synchronize_session=False)
            )
            if fenced_jobs.rowcount != len(candidate_job_ids):
                # A worker claimed the processor after the optimistic read.
                # Roll back any partial fence and use cooperative deletion.
                await session.rollback()
                completed = await _concurrent_delete(session, source_record_id, target_document_id)
                if completed is not None:
                    return completed
                current_source = await session.get(
                    Source,
                    source_record_id,
                    populate_existing=True,
                )
                if current_source is None:
                    raise NotFoundError("信源不存在")
                return await delete_document(
                    session,
                    current_source,
                    target_document_id,
                    job_queue=job_queue,
                )
        claimed = await session.execute(
            update(Document)
            .where(
                Document.id == target_document_id,
                Document.is_active.is_(True),
                Document.status == DocumentStatus.PENDING,
                Document.sag_source_id.is_(None),
                Document.control_revision == document.control_revision,
            )
            .values(status=DocumentStatus.DELETING, error=None, control_revision=document.control_revision + 1)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            await session.rollback()
            completed = await _concurrent_delete(session, source_record_id, target_document_id)
            if completed is not None:
                return completed
            raise ConflictError("文档状态已变化，请刷新后重试")
        cleanup = Job(
            type=JobType.DELETE_DOCUMENT,
            source_id=source.id,
            document_id=target_document_id,
            status=JobStatus.RUNNING,
            progress=0.75,
            attempts=1,
            payload=set_scheduler(
                {
                    "target_document_id": target_document_id, "cleanup_mode": "metadata_only",
                    "delete_stage": "files", **cleanup_targets,
                },
                priority=DELETE_PRIORITY,
            ),
            started_at=datetime.now(UTC),
        )
        session.add(cleanup)
        await session.flush()
        await _refresh_source_counts(session, source)
        await touch_source_revision(session, source.id)
        await session.commit()
        return await finish_io(_finish_pending_delete(session, document, cleanup))

    if existing is None:
        original_status = document.status
        claimed = await session.execute(
            update(Document)
            .where(
                Document.id == document.id, Document.is_active.is_(True), Document.status == original_status,
                Document.control_revision == document.control_revision,
            )
            .values(status=DocumentStatus.DELETING, error=None, control_revision=document.control_revision + 1)
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount != 1:
            await session.rollback()
            existing = await session.scalar(
                select(Job)
                .where(
                    Job.document_id == document_id,
                    Job.type == JobType.DELETE_DOCUMENT,
                    Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
                )
                .order_by(Job.created_at.desc(), Job.id.desc())
                .limit(1)
            )
            if existing is None:
                raise ConflictError("文档状态已变化，请刷新后重试")
            if job_queue is not None:
                job_queue.begin_source_maintenance(source_record_id, existing.id)
                await _enqueue_persisted_job(job_queue, existing.id)
            return existing
        await session.refresh(document)

    # A worker may have bound its durable request since the optimistic check.
    # After the revision fence, re-read even cached ORM objects before merging
    # the pause intent and storing the complete cleanup plan.
    latest = list(await session.scalars(
        select(Job).where(Job.document_id == document.id).order_by(Job.id)
        .with_for_update().execution_options(populate_existing=True)
    ))
    cleanup_targets = document_cleanup_targets(document, latest)
    for job in latest:
        if job.type != JobType.PROCESS_DOCUMENT or job.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
            continue
        job.payload = {**(job.payload or {}), "pause_requested": True}
        if job.status == JobStatus.QUEUED:
            job.status = JobStatus.PAUSED
    document.status = DocumentStatus.DELETING
    document.error = None
    if existing is not None:
        if existing.status not in {JobStatus.QUEUED, JobStatus.RUNNING}:
            resumed = await session.execute(
                update(Job).where(Job.id == existing.id, Job.status == existing.status).values(
                    status=JobStatus.QUEUED, attempts=0, error=None, started_at=None, finished_at=None,
                    payload=set_scheduler(existing.payload, priority=DELETE_PRIORITY, blocked_reason=None),
                ).execution_options(synchronize_session=False)
            )
            if resumed.rowcount != 1:
                await session.rollback()
                raise ConflictError("删除任务状态已变化，请刷新后重试")
        await _refresh_source_counts(session, source)
        await session.commit()
        await session.refresh(existing)
        if job_queue is not None:
            job_queue.begin_source_maintenance(source.id, existing.id)
            await _enqueue_persisted_job(job_queue, existing.id)
        return existing

    delete_job = Job(
        type=JobType.DELETE_DOCUMENT,
        source_id=source.id,
        document_id=document.id,
        status=JobStatus.QUEUED,
        payload=set_scheduler(
            {
                "target_document_id": document.id,
                **cleanup_targets,
            },
            priority=DELETE_PRIORITY,
        ),
    )
    session.add(delete_job)
    await _refresh_source_counts(session, source)
    await touch_source_revision(session, source.id)
    await session.commit()
    await session.refresh(delete_job)
    if job_queue is not None:
        job_queue.begin_source_maintenance(source.id, delete_job.id)
        await _enqueue_persisted_job(job_queue, delete_job.id)
    return delete_job
