"""Confirm a probed embedding connection and publish one complete workspace index."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections import Counter
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import jwt
from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.chatbot_config import EmbeddingModelDraft
from sag_api.core.config import Settings, expand_embedding_dimensions, settings
from sag_api.core.db import SessionLocal
from sag_api.core.embedding_policy import same_embedding_origin
from sag_api.core.errors import ConfigurationError, ConflictError, ServiceUnavailableError
from sag_api.core.logging import get_logger
from sag_api.db.base import new_id
from sag_api.db.models import Document, Job, OctxDocumentBinding, Setting, Source
from sag_api.enums import JobStatus, JobType
from sag_api.sag.document_vector_identity import refresh_source_vector_identity
from sag_api.sag.embedding_probe import probe_embedding_connection
from sag_api.sag.image_index_store import register_image_generation, resume_image_generation
from sag_api.sag.image_vectors import is_image_embedding_enabled
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.schemas.embedding_reset import (
    EmbeddingModel,
    EmbeddingUsage,
    ResetConfirmation,
    ResetPreview,
    ResetScope,
    ResetStatus,
)
from sag_api.services import settings_service
from sag_api.services.image_rebuild import plan_images, rebuild_images
from sag_api.services.source_operation_service import (
    acquire_operation_lease,
    touch_source_revision,
    wait_for_vector_readers,
)
from sag_api.services.vector_schema import INDEX_LEASE, check_reset_scope, repair_pending

if TYPE_CHECKING:
    from sag_api.jobs.queue import JobQueue

_AUDIENCE = "knowledge-embedding-reset"
_SCOPE = "embedding_reset"
_TARGET = "pending_target"
log = get_logger("embedding_reset")


def _digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def _target_signature(target: Settings) -> str:
    connection = [
        configured_embedding_identity(target),
        target.effective_embedding_base_url,
        target.effective_embedding_request_dimensions,
        target.effective_embedding_api_key,
    ]
    return hmac.new(settings.secret_key.encode(), _digest(connection).encode(), hashlib.sha256).hexdigest()


def _target_patch(draft: EmbeddingModelDraft) -> dict:
    patch = draft.model_dump(exclude_unset=True)
    if not patch.get("embedding_api_key"):
        patch.pop("embedding_api_key", None)
    if patch.get("embedding_base_url") == "":
        patch["embedding_base_url"] = None
    # Probe the same normalized URL that the settings overlay will publish on restart.
    return settings_service._normalize_overrides(expand_embedding_dimensions(patch))


def _target_settings(patch: dict) -> Settings:
    target = settings.model_copy(update=patch, deep=True)
    # A replacement key belongs to the new endpoint. Protect existing credentials when switching services.
    if "embedding_base_url" in patch and "embedding_api_key" not in patch and target.effective_embedding_api_key:
        default_url = "https://api.openai.com/v1"
        if not same_embedding_origin(
            target.effective_embedding_base_url or default_url, settings.effective_embedding_base_url or default_url,
        ):
            raise ConfigurationError("目标向量服务地址已更改，请填写该服务的密钥后测试连接")
    return target


@dataclass
class Inventory:
    sources: list[Source]
    inputs: dict[str, list[str]]
    distribution: list[EmbeddingUsage]
    signature: str
    document_count: int
    partitions: dict[str, str]
    publication_digests: set[str]
    publications: dict[str, tuple[str, str, str | None]]

    def covered_by(self, built: Inventory) -> bool:
        """Deletes are already hidden; a newly created empty source needs no vectors."""
        return self.publication_digests <= built.publication_digests and all(
            built.partitions[source_id] == partition
            for source_id, partition in self.partitions.items() if source_id in built.partitions
        )


async def _inventory(session: AsyncSession) -> Inventory:
    rows = await session.execute(
        select(Source, Document.id, Document.sag_source_id, Document.published_operation_id, Document.vector_identity)
        .outerjoin(Document, and_(Source.id == Document.source_id, Document.has_publication))
        .where(Source.is_deleting.is_(False))
        .order_by(Source.id, Document.id)
        .execution_options(populate_existing=True)
    )
    sources = []
    inputs = {}
    partitions = {}
    publication_digests = set()
    publications = {}
    usage = Counter()
    signature = hashlib.sha256()
    for source, doc_id, input_id, operation, identity in rows:
        if source.id not in inputs:
            sources.append(source)
            inputs[source.id] = []
            overrides = (source.config or {}).get("engine") or {}
            partitions[source.id] = _digest([source.id, source.sag_source_config_id, overrides.get("data_dir")])
            signature.update(partitions[source.id].encode())
        if doc_id is not None:
            inputs[source.id].append(input_id)
            publications[doc_id] = (source.id, input_id, operation)
            publication = _digest([source.id, doc_id, input_id, operation, identity])
            publication_digests.add(publication)
            signature.update(publication.encode())
            model = identity if isinstance(identity, dict) else {}
            usage[model.get("model"), model.get("provider"), model.get("dimensions")] += 1
    distribution = [
        EmbeddingUsage(model=model, provider=provider, dimensions=dimensions, document_count=count)
        for (model, provider, dimensions), count in sorted(usage.items(), key=lambda item: tuple(
            str(value or "") for value in item[0]
        ))
    ]
    return Inventory(
        sources, inputs, distribution, signature.hexdigest(), sum(usage.values()), partitions,
        publication_digests, publications,
    )


def _reset_target(scope: ResetScope, draft: EmbeddingModelDraft) -> tuple[dict, Settings]:
    if scope == "images_only":
        if draft.model_fields_set:
            raise ConfigurationError("仅补建图片向量时请先保存或撤销模型配置更改")
        if not is_image_embedding_enabled(settings):
            raise ConfigurationError("仅补建图片向量需要已启用的多模态向量模型")
    patch = _target_patch(draft)
    return patch, _target_settings(patch)


async def preview(
    session: AsyncSession, user_id: str, draft: EmbeddingModelDraft, *, scope: ResetScope = "all", engine_manager,
) -> ResetPreview:
    _, target = _reset_target(scope, draft)
    await check_reset_scope(session, target, scope)
    if scope == "all":
        probe = await probe_embedding_connection(target)
        if not probe["ok"]:
            raise ConfigurationError(probe["message"], code=probe.get("code"))
        if probe.get("dimensions") != target.effective_embedding_schema_dimensions:
            raise ConfigurationError("模型返回的向量维度与目标索引维度不符")
    inventory = await _inventory(session)
    job_id = new_id()
    generation = target.active_vector_generation if scope == "images_only" else job_id
    images = await plan_images(session, engine_manager, inventory.sources, target, generation)
    token = jwt.encode({
        "aud": _AUDIENCE, "sub": user_id, "jti": job_id,
        "exp": datetime.now(UTC) + timedelta(minutes=10),
        "scope": scope, "generation": target.active_vector_generation,
        "inventory": inventory.signature, "target": _target_signature(target),
        "images": images.signature(include_pending=True),
    }, settings.secret_key, algorithm="HS256")
    return ResetPreview(
        scope=scope, confirmation_token=token,
        target=EmbeddingModel.model_validate(configured_embedding_identity(target)),
        distribution=inventory.distribution, document_count=inventory.document_count,
        source_count=len(inventory.sources), **images.summary.model_dump(),
    )


def _status(job: Job) -> ResetStatus:
    return ResetStatus.model_validate({
        **(job.payload or {}), "id": job.id, "status": job.status, "progress": job.progress,
        "error": job.error, "stage": "failed" if job.status == JobStatus.FAILED else job.payload["stage"],
    })


async def latest_status(session: AsyncSession) -> ResetStatus | None:
    job = await session.scalar(select(Job).where(Job.type == JobType.RESET_EMBEDDINGS).order_by(
        Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.PAUSED]).desc(),
        # SQLite's server default for created_at has only second precision.
        Job.created_at.desc(), Job.finished_at.desc(), Job.id.desc(),
    ).limit(1))
    return _status(job) if job else None


async def pending_target(session: AsyncSession) -> Setting | None:
    return await session.scalar(select(Setting).where(Setting.scope == _SCOPE, Setting.key == _TARGET))


async def confirm(
    session: AsyncSession, user_id: str, body: ResetConfirmation, queue: JobQueue, *, engine_manager,
) -> ResetStatus:
    try:
        claims = jwt.decode(body.confirmation_token, settings.secret_key, algorithms=["HS256"], audience=_AUDIENCE,
                            options={"require": ["exp", "sub", "jti", "inventory", "target", "scope", "images"]})
    except jwt.InvalidTokenError:
        raise ConflictError("确认已过期或无效，请重新测试连接") from None
    if claims["sub"] != user_id:
        raise ConflictError("确认凭据与当前用户不符")
    if claims["scope"] != body.scope:
        raise ConflictError("重建范围已变化，请重新预览")
    patch, target = _reset_target(body.scope, body.target)
    if not hmac.compare_digest(claims["target"], _target_signature(target)):
        raise ConflictError("目标连接已变化，请重新测试连接")
    # A successful full reset replaces the generation recorded in its own preview.
    previous = await session.get(Job, claims["jti"])
    if previous is not None:
        return _status(previous)
    if claims.get("generation") != settings.active_vector_generation:
        raise ConflictError("活动向量代已变化，请重新预览")
    if await repair_pending(session):
        raise ConflictError("正在初始化空索引，请稍后重试。")
    await check_reset_scope(session, target, body.scope)
    inventory = await _inventory(session)
    if inventory.signature != claims["inventory"]:
        raise ConflictError("知识库内容已变化，请重新预览重置范围")
    generation = target.active_vector_generation if body.scope == "images_only" else claims["jti"]
    images = await plan_images(session, engine_manager, inventory.sources, target, generation)
    if images.signature(include_pending=True) != claims["images"]:
        raise ConflictError("待重建图片已变化，请重新预览")
    job = Job(id=claims["jti"], type=JobType.RESET_EMBEDDINGS, status=JobStatus.QUEUED, progress=0.0, payload={
        "scope": body.scope, "generation": target.active_vector_generation, "images": claims["images"],
        "image_manifest": images.signature(include_pending=False), **images.summary.model_dump(),
        "stage": "queued", "target": EmbeddingModel.model_validate(configured_embedding_identity(target)).model_dump(),
        "target_signature": claims["target"], "inventory": inventory.signature,
        "source_count": len(inventory.sources), "document_count": inventory.document_count,
    })
    # This unique settings row admits one global reset, including simultaneous confirmations in different processes.
    session.add_all([job, Setting(scope=_SCOPE, key=_TARGET, value={
        "job_id": job.id, "settings": patch,
    })])
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        active = await pending_target(session)
        existing = await session.get(Job, active.value["job_id"] if active else claims["jti"])
        if (
            existing and existing.payload.get("target_signature") == claims["target"]
            and existing.payload.get("scope", "all") == body.scope
            and existing.payload.get("inventory") == claims["inventory"]
            and existing.payload.get("images") == claims["images"]
        ):
            return _status(existing)
        raise ConflictError("已有其他向量重置任务正在运行") from None
    await queue.enqueue_durably(job.id)
    return _status(job)


async def _discard(session, engine_manager, generation: str | None) -> None:
    label = generation or "default"
    try:
        await wait_for_vector_readers(SessionLocal, label)
        sources = list((await session.scalars(select(Source))).all())
        await engine_manager.discard_vector_generation(generation, sources)
    except Exception as exc:
        log.warning("向量索引清理失败 generation=%s error_type=%s", label, type(exc).__name__)


async def _build_corpus(engine_manager, target: Settings, inventory: Inventory, job: Job, checkpoint) -> None:
    from sag_api.sag.vector_reset import vector_count

    sources, job_id = inventory.sources, job.id
    total = 0
    for source in sources:
        total += await engine_manager.count_source_vectors(source, inventory.inputs[source.id])
    await checkpoint(stage="building", total_vectors=total)
    finished = job.payload.get("completed_sources", 0)
    if not sources:
        await engine_manager.rebuild_source_vectors(None, [], target, job_id, {}, None)
    for index, source in enumerate(sources[finished:], start=finished):
        completed_before = job.payload.get("finished_source_vectors", 0)
        await checkpoint(current_source=source.name)

        async def record_batch(state, base=completed_before):
            await checkpoint(source_checkpoint=state, completed_vectors=base + state["completed_vectors"])

        counts = await engine_manager.rebuild_source_vectors(
            source, inventory.inputs[source.id], target, job_id,
            job.payload.get("source_checkpoint") or {}, record_batch,
        )
        completed = completed_before + vector_count(counts)
        await checkpoint(
            completed_sources=index + 1,
            finished_source_vectors=completed,
            completed_vectors=completed,
            source_checkpoint={},
        )
    if job.payload.get("completed_vectors", 0) != total:
        raise ConflictError("已完成的向量数与预计数量不一致，请重试")


async def run_reset(session: AsyncSession, job: Job, *, engine_manager, job_queue=None) -> None:
    """Build against immutable publications; persist the index pointer and model records together."""
    from sag_api.jobs.control import JobYielded
    from sag_api.jobs.scheduling import SOURCE_BUSY

    images_only = job.payload.get("scope") == "images_only"

    async with AsyncExitStack() as stack:
        try:
            lost = await stack.enter_async_context(acquire_operation_lease(
                SessionLocal, [INDEX_LEASE], owner=f"embedding-reset:{job.id}",
            ))
        except ConflictError as error:
            raise JobYielded(SOURCE_BUSY) from error
        job_id, claim_revision = job.id, job.claim_revision
        try:
            async def checkpoint(**changes):
                if lost.is_set():
                    raise JobYielded(SOURCE_BUSY)
                job.payload = {**job.payload, **changes}
                total = job.payload.get("total_vectors", 0) + job.payload.get("image_total", 0)
                if total:
                    covered = (
                        job.payload.get("completed_vectors", 0) + job.payload.get("image_reused", 0)
                        + job.payload.get("image_indexed", 0)
                    )
                    job.progress = min(0.99, covered / total)
                elif images_only and job.payload["document_count"]:
                    job.progress = min(0.99, job.payload.get("completed_documents", 0) / job.payload["document_count"])
                await session.commit()

            await checkpoint(stage="waiting")
            await settings_service.wait_for_embedding_writers(SessionLocal)
            await checkpoint(stage="preparing")
            pending = await pending_target(session)
            if pending is None or pending.value.get("job_id") != job_id:
                raise ConflictError("重置任务的目标配置已失效，请重新测试连接")
            patch = pending.value["settings"]
            inventory = await _inventory(session)
            sources = inventory.sources
            frozen = job.payload.get("build_inventory")
            if inventory.signature != (frozen or job.payload["inventory"]):
                raise ConflictError("知识库内容已变化，请重新预览重建范围")
            generation = job.payload.get("generation", settings.active_vector_generation)

            def checked_target() -> Settings:
                candidate = _target_settings(patch)
                if (
                    generation != settings.active_vector_generation
                    or generation != engine_manager.settings.active_vector_generation
                    or _target_signature(candidate) != job.payload["target_signature"]
                ):
                    raise ConflictError("活动向量代或目标连接已变化，请重新预览")
                return candidate

            target = checked_target()
            if images_only and (patch or not is_image_embedding_enabled(target)):
                raise ConflictError("当前配置已不支持仅补建图片向量")
            image_generation = generation if images_only else job_id
            if frozen and not images_only:
                await asyncio.to_thread(resume_image_generation, target, job_id)
            if is_image_embedding_enabled(target):
                await checkpoint(stage="scanning")
            images = await plan_images(session, engine_manager, sources, target, image_generation)
            manifest = images.signature(include_pending=False)
            if job.payload.get("image_manifest", manifest) != manifest:
                raise ConflictError("待重建图片已变化，请重新预览")
            approved = job.payload.get("images")
            if not frozen and approved and approved != images.signature(include_pending=True):
                raise ConflictError("待重建图片已变化，请重新预览")
            await checkpoint(build_inventory=inventory.signature, source_count=len(sources),
                             document_count=inventory.document_count, image_manifest=manifest)
            if not images_only:
                if images.summary.image_failures:
                    raise ConflictError("图片提取不完整，已保留原有向量，请检查图片资源后重试")
                await _build_corpus(engine_manager, target, inventory, job, checkpoint)
                await asyncio.to_thread(register_image_generation, target, job_id)

            if images.documents:
                checked_target()
                # A crash can occur after the image store commits and before the batch checkpoint.
                # The original reusable count distinguishes these writes from pre-existing rows.
                newly_indexed = images.summary.image_reused - job.payload.get("image_reused", 0)
                if newly_indexed < 0:
                    raise ConflictError("可复用的图片向量已变化，请重新预览")
                await rebuild_images(
                    session, engine_manager, target, image_generation, images, checkpoint=checkpoint,
                    repair_only=images_only, previously_indexed=newly_indexed, lease_lost=lost,
                )
                if not images_only and images.summary.image_failures:
                    raise ConflictError("图片向量重建不完整，已保留原有向量，请检查失败记录后重试")
            await checkpoint(stage="verifying", current_source=None)
            verified = await _inventory(session)
            if not verified.covered_by(inventory):
                raise ConflictError("已发布的知识库已变化，请重新预览重建范围")
            verified_plans = {}
            if images.documents:
                checked = await plan_images(session, engine_manager, verified.sources, target, image_generation)
                if checked.signature(include_pending=False) != manifest:
                    raise ConflictError("图片清单已变化，请重新预览重建范围")
                failed = {failure.document_id for failure in images.summary.image_failures}
                for entry in checked.documents:
                    if entry.document.id in failed:
                        continue
                    if not entry.complete or not entry.plan or not entry.plan.scan.complete or entry.plan.pending:
                        raise ConflictError("图片向量回读校验不完整，请重试")
                    verified_plans[entry.document.id] = entry.plan

            async def complete(current: Inventory):
                from sag_api.services.document_images import reconcile_rebuilt_images

                checked_target()
                if (
                    not images_only and is_image_embedding_enabled(target)
                    and current.publications.keys() - verified_plans.keys()
                ):
                    raise ConflictError("图片向量回读校验不完整，请重试")
                # Only an exact, verified publication can advance its original document job.
                # The same transaction also commits the generation pointer for a full reset.
                await reconcile_rebuilt_images(
                    session, target=target.model_copy(update={"active_vector_generation": image_generation}),
                    publications=current.publications,
                    plans={key: plan for key, plan in verified_plans.items() if key in current.publications},
                    full_reset=not images_only,
                )
                if lost.is_set():
                    raise JobYielded(SOURCE_BUSY)
                await session.delete(pending)
                job.payload = {**job.payload, "stage": "completed"}
                job.status, job.progress, job.error = JobStatus.SUCCEEDED, 1.0, None
                job.finished_at = datetime.now(UTC)

            if images_only:
                await complete(verified)
                await session.commit()
                return
            # Release the source snapshot before storage verification and the configuration publication barriers.
            await session.commit()
            for source in verified.sources:
                if source.id not in inventory.inputs:
                    # A source created during this rebuild has no published vectors yet.
                    continue
                await engine_manager.verify_source_vectors(source, verified.inputs[source.id], target, job_id)
            await checkpoint(stage="publishing")
            old_generation = engine_manager.settings.active_vector_generation

            async def prepare_publication():
                current = await _inventory(session)
                if not current.covered_by(verified):
                    raise ConflictError("已发布的知识库已变化，请重新预览重置范围")
                identity = configured_embedding_identity(target)
                for source in current.sources:
                    await session.execute(
                        update(Document).where(Document.source_id == source.id, Document.has_publication)
                        .values(vector_identity=identity)
                    )
                    await refresh_source_vector_identity(session, source)
                    await touch_source_revision(session, source.id)
                published_ids = (select(Document.id).join(Source, Source.id == Document.source_id)
                                 .where(Document.has_publication, Source.is_deleting.is_(False)))
                await session.execute(
                    update(OctxDocumentBinding).where(OctxDocumentBinding.document_id.in_(published_ids))
                    .values(content_revision=OctxDocumentBinding.content_revision + 1)
                )
                await complete(current)

            await settings_service.publish_embedding_reset(
                session, engine_manager, patch, job_id, prepare=prepare_publication,
            )
            await _discard(session, engine_manager, old_generation)
        except JobYielded:
            raise
        except Exception as error:
            # Provider errors may contain the draft endpoint, request body or credentials.
            # Record and clean up only a failed candidate; the publication transaction can already be committed.
            await session.rollback()
            persisted = await session.get(Job, job_id, populate_existing=True)
            if persisted and (persisted.claim_revision != claim_revision or persisted.status == JobStatus.SUCCEEDED):
                return
            if lost.is_set():
                raise JobYielded(SOURCE_BUSY) from error
            if persisted is None:
                raise
            transient = isinstance(error, (TimeoutError, ConnectionError, OperationalError))
            if getattr(error, "retryable", transient) and persisted.attempts < settings.job_max_attempts:
                # Keep the private target and its checkpoint for the queue's bounded retry.
                raise ServiceUnavailableError("向量服务暂时不可用，将从已完成的批次继续重试") from None
            pending = await pending_target(session)
            if pending and pending.value.get("job_id") == job_id:
                await session.delete(pending)
            persisted.status = JobStatus.FAILED
            persisted.error = (
                error.message if isinstance(error, ConflictError) else "向量重置失败，请检查模型连接和存储后重试"
            )
            persisted.finished_at = datetime.now(UTC)
            persisted.payload = {**persisted.payload, "failed_stage": persisted.payload.get("stage"), "stage": "failed"}
            await session.commit()
            log.warning("向量重置失败 job=%s error_type=%s", job_id, type(error).__name__)
            if not images_only:
                await _discard(session, engine_manager, job_id)
