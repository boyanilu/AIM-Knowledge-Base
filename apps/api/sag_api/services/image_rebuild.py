"""Plan and repair publication-scoped image rows without parsing original documents."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import Settings
from sag_api.core.errors import ConflictError
from sag_api.core.logging import get_logger
from sag_api.db.models import Document, Source
from sag_api.sag import EngineManager, image_vectors
from sag_api.sag.image_index_store import ImageIndexDimensionMismatch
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
        for source in sources:
            documents = await session.scalars(
                select(Document).where(Document.source_id == source.id, Document.has_publication)
                .order_by(Document.id).execution_options(populate_existing=True)
            )
            for doc in documents:
                artifacts = DocumentImageArtifacts()
                plan = None
                error_type = None
                try:
                    artifacts = await resolve_document_image_artifacts(
                        session, engine_manager, source, doc, upload_dir=target.upload_dir,
                    )
                    if artifacts.origin == "none":
                        error_type = "ImageArtifactsUnavailable"
                    else:
                        plan = await asyncio.to_thread(
                            image_vectors.prepare_image_index,
                            data_dir=engine_manager.settings.effective_data_dir, generation=generation,
                            source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
                            upload_dir=target.upload_dir, markdown=artifacts.markdown, adapter=adapter,
                            published_parent=artifacts.published_parent,
                            expected_assets_dir=artifacts.expected_assets_dir,
                        )
                        summary.image_references += plan.scan.references_found
                        summary.image_filtered += plan.scan.filtered
                        summary.image_failed += plan.scan.missing_files + plan.scan.invalid_paths
                        summary.image_total += len(plan.fingerprints)
                        summary.image_pending += len(plan.pending)
                        if not plan.scan.complete:
                            error_type = "IncompleteImageReferences"
                        elif not artifacts.complete:
                            error_type = "IncompleteImageArtifacts"
                except ImageIndexDimensionMismatch:
                    raise ConflictError("图片索引维度不匹配，请选择「全部向量」重建") from None
                except Exception as error:
                    error_type = type(error).__name__
                if error_type:
                    summary.image_failures.append(_failure(doc, error_type))
                # Retain only image inputs and provenance, never the entire workspace's Markdown.
                result.documents.append(DocumentImages(source, doc, artifacts.origin, artifacts.complete, plan))
    finally:
        await adapter.close()
    summary.image_reused = summary.image_total - summary.image_pending
    return result


async def check_publication(session: AsyncSession, doc: Document) -> None:
    current = await session.scalar(
        select(Document.id).join(Source, Source.id == Document.source_id).where(
            Document.id == doc.id, Document.source_id == doc.source_id,
            Document.has_publication, Source.is_deleting.is_(False),
            Document.sag_source_id == doc.sag_source_id, Document.published_operation_id == doc.published_operation_id,
            Document.storage_path == doc.storage_path,
        )
    )
    if not current:
        raise ConflictError("文档发布版本已变化，请重新预览图片范围")


async def sync_published_images(
    session: AsyncSession, engine_manager: EngineManager, source: Source, document: Document, target: Settings,
    *, lease_lost: asyncio.Event | None = None,
) -> None:
    """Index a newly committed publication. Leave the old index intact when ownership is uncertain."""
    artifacts = await resolve_document_image_artifacts(
        session, engine_manager, source, document, upload_dir=target.upload_dir,
    )
    if not artifacts.complete:
        log.warning("已发布图片资源不完整 doc=%s origin=%s", document.id, artifacts.origin)
        if not artifacts.markdown:
            return
    generation = target.active_vector_generation
    await session.commit()

    async def guard():
        await check_publication(session, document)
        if target.active_vector_generation != generation or (lease_lost and lease_lost.is_set()):
            raise ConflictError("活动向量代或文档处理锁已变化，停止写入图片索引")

    await image_vectors.index_document_images_if_enabled(
        settings=target, source_id=source.id, document_id=document.id, publication_id=document.sag_source_id,
        markdown=artifacts.markdown, published_parent=artifacts.published_parent,
        expected_assets_dir=artifacts.expected_assets_dir, generation=generation,
        before_write=guard, repair_only=not artifacts.complete,
    )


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
    """Persist progress after every document. Failed documents never erase other rows."""
    summary = images.summary
    indexed = min(previously_indexed, summary.image_reused)
    summary.image_reused -= indexed
    failures = {failure.document_id: failure for failure in summary.image_failures}
    await checkpoint(stage="images", completed_documents=0, image_indexed=indexed, **summary.model_dump())
    adapter = image_vectors.build_multimodal_embedding_adapter(target)
    if adapter is None:
        raise ConflictError("当前模型不支持图片向量")
    try:
        for completed, entry in enumerate(images.documents, 1):
            doc, plan = entry.document, entry.plan
            if plan and plan.pending:
                await checkpoint(current_source=entry.source.name)

                async def guard(document=doc):
                    if lease_lost and lease_lost.is_set():
                        raise ConflictError("向量重建锁已失效")
                    await check_publication(session, document)
                    if engine_manager.settings.active_vector_generation != target.active_vector_generation:
                        raise ConflictError("活动向量代已变化，请重新预览图片范围")

                try:
                    await image_vectors.write_image_plan(
                        plan=plan, adapter=adapter, source_id=doc.source_id, document_id=doc.id,
                        publication_id=doc.sag_source_id, data_dir=engine_manager.settings.effective_data_dir,
                        generation=generation, before_write=guard, repair_only=repair_only or not entry.complete,
                    )
                    indexed += len(plan.pending)
                except ConflictError:
                    raise
                except Exception as error:
                    if isinstance(error, image_vectors.ImageIndexError):
                        successful, kind = error.indexed, error.error_type
                    else:
                        successful, kind = 0, type(error).__name__
                    failures[doc.id] = _failure(doc, kind)
                    indexed += successful
                    summary.image_failed += len(plan.pending) - successful
                    log.warning("图片向量重建失败 source=%s doc=%s error_type=%s", doc.source_id, doc.id, kind)
                summary.image_pending -= len(plan.pending)
            summary.image_failures = list(failures.values())
            await checkpoint(
                completed_documents=completed, current_source=entry.source.name,
                image_indexed=indexed, **summary.model_dump(),
            )
    finally:
        await adapter.close()
