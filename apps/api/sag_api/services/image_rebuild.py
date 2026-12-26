"""Plan and repair publication-scoped image rows without parsing original documents."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import Settings
from sag_api.core.errors import ConflictError, ServiceUnavailableError
from sag_api.core.logging import get_logger
from sag_api.db.models import Document, Source
from sag_api.sag import EngineManager, image_vectors
from sag_api.sag.image_index_store import DatabaseError, ImageIndexDimensionMismatch, generation_exists
from sag_api.schemas.embedding_reset import ImageResetFailure, ImageResetSummary
from sag_api.services.document_image_artifacts import DocumentImageArtifacts, resolve_document_image_artifacts

log = get_logger("image_rebuild")


@dataclass(slots=True)
class DocumentImages:
    source: Source
    document: Document
    origin: str
    complete: bool
    plan: image_vectors.ImageIndexPlan | None


@dataclass(slots=True)
class ImageRebuildPlan:
    documents: list[DocumentImages] = field(default_factory=list)
    summary: ImageResetSummary = field(default_factory=ImageResetSummary)

    def signature(self, *, include_pending: bool) -> str:
        """Bind confirmation to the inputs. A resumed job may already have filled some missing rows."""
        digest = hashlib.sha256()
        for entry in self.documents:
            plan = entry.plan
            manifest = [
                entry.document.id, entry.document.sag_source_id, entry.document.published_operation_id,
                entry.document.control_revision, entry.document.storage_path,
                entry.origin, entry.complete,
                sorted(plan.fingerprints.items()) if plan else None,
            ]
            if include_pending and plan:
                manifest.append([(item.assets_dir, item.image_path) for item in plan.pending])
            digest.update(json.dumps(manifest).encode())
        digest.update(self.summary.model_dump_json(exclude={"image_pending", "image_reused"}).encode())
        return digest.hexdigest()


def _failure(document: Document, error_type: str) -> ImageResetFailure:
    return ImageResetFailure(
        source_id=document.source_id, document_id=document.id, filename=document.filename, error_type=error_type,
    )


def _raise_if_unavailable(error: Exception) -> None:
    if getattr(error, "retryable", isinstance(error, (TimeoutError, ConnectionError))):
        # Do not turn a transient provider or storage failure into a permanent manifest mismatch.
        raise ServiceUnavailableError("图片向量服务暂时不可用") from None


async def plan_images(
    session: AsyncSession, engine_manager: EngineManager, sources: list[Source],
    target: Settings, generation: str | None,
) -> ImageRebuildPlan:
    """Resolve one publication at a time. No OCR, provider calls or writes during preflight."""
    result = ImageRebuildPlan()
    adapter = image_vectors.build_multimodal_embedding_adapter(target)
    if adapter is None:
        return result
    summary = result.summary
    try:
        try:
            read_existing = await asyncio.to_thread(generation_exists, target, generation)
        except DatabaseError:
            raise ServiceUnavailableError("图片向量存储暂时不可用") from None
        for source in sources:
            documents = await session.scalars(
                select(Document).where(Document.source_id == source.id, Document.has_publication)
                .order_by(Document.id).execution_options(populate_existing=True)
            )
            for doc in documents:
                artifacts = DocumentImageArtifacts()
                complete = False
                plan = None
                error_type = None
                try:
                    artifacts = await resolve_document_image_artifacts(
                        session, engine_manager, source, doc, upload_dir=target.upload_dir,
                    )
                    # Engine text can omit images at chunk boundaries, even when no sidecar survived.
                    complete = artifacts.complete and artifacts.origin != "published"
                    if not artifacts.markdown.strip():
                        error_type = "ImageArtifactsUnavailable"
                    else:
                        plan = await asyncio.to_thread(
                            image_vectors.prepare_image_index, settings=target, read_existing=read_existing,
                            data_dir=engine_manager.settings.effective_data_dir, generation=generation,
                            source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
                            upload_dir=target.upload_dir, markdown=artifacts.markdown, adapter=adapter,
                            published_parent=artifacts.published_parent,
                            expected_assets_dir=artifacts.expected_assets_dir,
                            native_markdown=artifacts.native_markdown,
                        )
                        summary.image_references += plan.scan.references_found
                        summary.image_filtered += plan.scan.filtered
                        unreadable = plan.scan.missing_files + plan.scan.invalid_paths
                        summary.image_failed += unreadable
                        summary.image_total += len(plan.fingerprints) + unreadable
                        summary.image_reused += len(plan.fingerprints) - len(plan.pending)
                        summary.image_pending += len(plan.pending)
                        if not plan.scan.complete:
                            error_type = "IncompleteImageReferences"
                        elif not complete:
                            error_type = "IncompleteImageArtifacts"
                except ImageIndexDimensionMismatch:
                    raise ConflictError("图片索引维度不匹配，请选择「全部向量」重建") from None
                except SQLAlchemyError:
                    raise
                except Exception as error:
                    _raise_if_unavailable(error)
                    error_type = type(error).__name__
                if error_type:
                    summary.image_failures.append(_failure(doc, error_type))
                # Retain only image inputs and provenance, never the entire workspace's Markdown.
                result.documents.append(DocumentImages(source, doc, artifacts.origin, complete, plan))
    finally:
        await adapter.close()
    return result


async def check_publication(session: AsyncSession, doc: Document, source: Source) -> None:
    current = await session.scalar(
        select(Document.id).join(Source, Source.id == Document.source_id).where(
            Document.id == doc.id, Document.source_id == doc.source_id,
            Document.has_publication, Source.is_deleting.is_(False),
            Source.sag_source_config_id == source.sag_source_config_id,
            Document.sag_source_id == doc.sag_source_id, Document.published_operation_id == doc.published_operation_id,
            Document.storage_path == doc.storage_path, Document.control_revision == doc.control_revision,
        )
    )
    if not current:
        raise ConflictError("文档发布版本已变化，请重新预览图片范围")


async def rebuild_images(
    session: AsyncSession,
    engine_manager: EngineManager,
    target: Settings,
    generation: str | None,
    images: ImageRebuildPlan,
    *,
    repair_only: bool,
    checkpoint: Callable[..., Awaitable[None]],
    previously_indexed: int = 0,
    lease_lost: asyncio.Event | None = None,
) -> None:
    """Checkpoint verified batches and let the queue retry against the same generation."""
    from sag_api.jobs.control import JobYielded
    from sag_api.services.document_images import vector_target

    summary = images.summary
    indexed = min(previously_indexed, summary.image_reused)
    summary.image_reused -= indexed
    failures = {failure.document_id: failure for failure in summary.image_failures}
    await checkpoint(stage="images", completed_documents=0, image_indexed=indexed, **summary.model_dump())
    active = vector_target(engine_manager.settings)
    adapter = image_vectors.build_multimodal_embedding_adapter(target)
    if adapter is None:
        raise ConflictError("当前模型不支持图片向量")

    async def write_document(entry: DocumentImages) -> int:
        doc, plan = entry.document, entry.plan
        if plan is None or (repair_only and not plan.pending):
            return 0
        await checkpoint(current_source=entry.source.name)
        successful = 0

        async def guard():
            await check_publication(session, doc, entry.source)
            await session.commit()  # Release the read transaction before any provider request.
            if lease_lost and lease_lost.is_set():
                raise ConflictError("向量重建锁已失效")
            if (
                active["generation"] != target.active_vector_generation
                or active != vector_target(engine_manager.settings)
            ):
                raise ConflictError("活动向量代或模型已变化，请重新预览图片范围")

        async def record_batch(verified: int, total: int, failed: int):
            nonlocal successful
            await guard()
            # The writer reports all verified rows, including those found on this attempt's scan.
            successful = verified - (total - len(plan.pending))
            await checkpoint(
                image_indexed=indexed + successful, image_failed=summary.image_failed + failed,
                image_pending=summary.image_pending - successful - failed,
            )

        try:
            await image_vectors.write_image_plan(
                plan=plan, adapter=adapter, source_id=doc.source_id, document_id=doc.id,
                publication_id=doc.sag_source_id, data_dir=engine_manager.settings.effective_data_dir,
                generation=generation, before_batch=guard, before_write=guard, on_progress=record_batch,
                repair_only=repair_only or not entry.complete,
            )
            successful = len(plan.pending)
        except (ConflictError, JobYielded, SQLAlchemyError):
            raise
        except Exception as error:
            _raise_if_unavailable(error)
            kind = type(error).__name__
            if isinstance(error, image_vectors.ImageIndexError):
                successful, kind = error.indexed, error.error_type
            failures[doc.id] = _failure(doc, kind)
            summary.image_failed += len(plan.pending) - successful
            log.warning("图片向量重建失败 source=%s doc=%s error_type=%s", doc.source_id, doc.id, kind)
        await guard()
        summary.image_pending -= len(plan.pending)
        return successful

    try:
        for completed, entry in enumerate(images.documents, 1):
            indexed += await write_document(entry)
            summary.image_failures = list(failures.values())
            await checkpoint(
                completed_documents=completed, current_source=entry.source.name,
                image_indexed=indexed, **summary.model_dump(),
            )
    finally:
        await adapter.close()
