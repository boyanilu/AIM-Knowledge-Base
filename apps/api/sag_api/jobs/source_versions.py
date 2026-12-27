"""Save and switch local source versions without modifying the live partition in place."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from sag_api.core.async_io import finish_io
from sag_api.core.config import settings
from sag_api.core.errors import ConflictError, IncompleteImageIndexError, ValidationError
from sag_api.core.paths import long_path
from sag_api.db.base import new_id
from sag_api.db.models import (
    Document,
    Job,
    OctxOperationLease,
    OctxSourceBinding,
    SnapshotResource,
    Source,
    SourceSnapshot,
)
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.jobs.control import JobYielded
from sag_api.jobs.scheduling import SOURCE_BUSY
from sag_api.sag import source_version as engine
from sag_api.sag.document_vector_identity import refresh_source_vector_identity
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.services import source_version_files as files
from sag_api.services.source_snapshots import (
    BUSY,
    CHANGED,
    EXCLUDED,
    get_snapshot,
    reusable,
    same_vector_space,
    version_gate,
    version_source,
)
from sag_api.services.source_version_cleanup import (
    collect_staging,
    retire_partition,
    schedule_snapshot_cleanup,
)

log = logging.getLogger(__name__)
# Keep at most two other installations per source. The archive remains authoritative.
_MAX_PARKED = 2
_FIELDS = (
    "filename", "content_type", "size_bytes", "chunk_count", "event_count", "token_usage", "extraction_model",
    "parser_provider", "mineru_provider", "mineru_model", "parser_status", "fallback_from", "fallback_reason",
)


def _metadata(doc: Document) -> dict:
    return {
        **{key: getattr(doc, key) for key in _FIELDS},
        "id": doc.id, "origin": doc.snapshot_origin_id or doc.id,
        "publication": doc.published_operation_id or doc.sag_source_id,
        "input": doc.sag_source_id, "created_at": doc.created_at.isoformat(),
    }


async def _jobs(session, documents):
    return list(await session.scalars(select(Job).where(
        Job.document_id.in_([doc.id for doc in documents]),
        Job.type == JobType.PROCESS_DOCUMENT, Job.status == JobStatus.SUCCEEDED,
    )))


async def _progress(session, job, value):
    result = await session.execute(
        update(Job).where(Job.id == job.id, Job.status == JobStatus.RUNNING, Job.claim_revision == job.claim_revision)
        .values(progress=value)
    )
    if result.rowcount != 1:
        raise ConflictError(CHANGED)
    await session.commit()


async def _parallel_io(*operations):
    """Drain every writer before propagating an error or cancellation to cleanup."""
    results = await finish_io(asyncio.gather(*operations, return_exceptions=True))
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


async def _capture(session, source, job, current, manager):
    from sag_api.sag.source_version_images import capture_images

    selected = [doc for doc in current if doc.status == DocumentStatus.READY and doc.has_publication]
    if not selected:
        raise ConflictError(CHANGED)
    excluded = len(current) - len(selected)
    snapshot_id = job.payload["snapshot_id"]
    resource = SnapshotResource(source_id=source.id, archive_id=snapshot_id, job_id=job.id)
    session.add(resource)
    await _progress(session, job, 0.1)
    root = files.snapshot_dir(source.id, snapshot_id)
    long_path(root / "engine").mkdir(parents=True, exist_ok=False, mode=0o700)
    identities = [doc.vector_identity for doc in selected]
    identity = identities[0] if all(item == identities[0] for item in identities) else None
    jobs = await _jobs(session, selected)
    stored, inventory = await _parallel_io(
        engine.capture(
            manager, source, selected, root / "engine",
            include_vectors=bool(job.payload["include_vectors"] and identity),
        ),
        asyncio.to_thread(files.capture_files, root, source.id, selected, jobs),
    )
    await _progress(session, job, 0.8)
    has_images = await finish_io(capture_images(root, source.id, selected, include_vectors=stored))
    size, digest = await finish_io(asyncio.to_thread(files.seal, root))
    row = SourceSnapshot(
        id=snapshot_id, source_id=source.id, name=job.payload["name"], note=job.payload["note"],
        size_bytes=size, digest=digest, created_at=datetime.now(UTC),
        summary={
            "document_count": len(selected),
            "chunk_count": sum(doc.chunk_count for doc in selected),
            "event_count": sum(doc.event_count for doc in selected),
            "excluded_count": excluded,
            "extraction_models": sorted({
                doc.extraction_model["model"] for doc in selected if (doc.extraction_model or {}).get("model")
            }),
            "includes_vectors": stored,
            "identity": identity,
            "embedding_model": (identity or {}).get("model"),
            "embedding_dimensions": (identity or {}).get("dimensions"),
        },
        manifest={
            "documents": [_metadata(doc) for doc in selected], "has_images": has_images,
            **files.file_manifest(inventory),
        },
    )
    return row, resource


def _restored_document(source_id, item, doc_id, input_id, artifact, markdown_only):
    metadata = {key: item[key] for key in _FIELDS}
    metadata["size_bytes"] = artifact["size_bytes"]
    if markdown_only:
        metadata["filename"] = Path(item["filename"]).with_suffix(".md").name[:512]
        metadata["content_type"] = "text/markdown"
    return Document(
        **metadata, id=doc_id, source_id=source_id, snapshot_origin_id=item["origin"],
        status=DocumentStatus.READY, progress=100, processing_stage="ready",
        processed_chunks=item["chunk_count"], total_chunks=item["chunk_count"],
        storage_path=artifact["storage_path"], created_at=datetime.fromisoformat(item["created_at"]),
        sag_source_id=input_id, published_operation_id=item["publication"],
        is_active=True, vector_identity=configured_embedding_identity(settings),
    )


def _artifact_job(doc, parsed_path, snapshot_id):
    now = datetime.now(UTC)
    return Job(
        source_id=doc.source_id, document_id=doc.id, type=JobType.PROCESS_DOCUMENT,
        status=JobStatus.SUCCEEDED, progress=1.0, started_at=now, finished_at=now,
        payload={
            "restored_snapshot_id": snapshot_id,
            "process_request": {"context": {"operation_id": doc.published_operation_id}},
            "parsed_artifact": {"path": parsed_path},
            "artifact_paths": [doc.storage_path, parsed_path],
        },
    )


async def _cached(session, source, snapshot, manager, inventory, *, legacy):
    from sag_api.sag.source_version_images import restore_images, verify_cached_images

    cache = await session.scalar(select(SnapshotResource).where(
        SnapshotResource.source_id == source.id, SnapshotResource.cache_for == snapshot.id,
    ))
    if not cache:
        return None
    if cache.generation == settings.active_vector_generation:
        docs = list(await session.scalars(select(Document).where(
            Document.source_id == source.id, Document.is_active.is_(False),
            Document.id.in_(list(cache.documents.values())),
        )))
        current = configured_embedding_identity(settings)
        if not docs or not all(same_vector_space(doc.vector_identity, current) for doc in docs):
            cache.cache_for = None
            await session.commit()
            return None
        try:
            root = files.snapshot_dir(source.id, snapshot.id)
            jobs = await _jobs(session, docs)
            inputs = {doc.sag_source_id: (doc.chunk_count, doc.event_count) for doc in docs}
            parsed, _ = await _parallel_io(
                asyncio.to_thread(
                    files.verify_cached_files, source.id, inventory, cache.documents, docs, jobs, legacy=legacy,
                ),
                engine.verify_partition(manager, source, cache.partition_id, inputs, directory=root / "engine"),
            )
        except Exception:
            log.warning("版本缓存不可用，改从快照恢复 snapshot=%s", snapshot.id, exc_info=True)
        else:
            # An incomplete image index can be repaired without rematerializing the text partition.
            await finish_io(restore_images(
                root, source.id, cache.documents, docs, parsed,
                reuse_vectors=reusable(snapshot), verify_cache=partial(files.verify, root, snapshot.digest),
            ))
            await finish_io(asyncio.to_thread(
                verify_cached_images, root, source.id, docs, document_ids=cache.documents,
                required=snapshot.manifest.get("has_images", False),
            ))
            return cache
    cache.cache_for = None
    await session.commit()
    return None


async def _prepare(session, source, snapshot, job, manager):
    from sag_api.sag.source_version_images import restore_images

    manifest = snapshot.manifest
    inventory, legacy = files.read_file_manifest(manifest)
    cached = await _cached(session, source, snapshot, manager, inventory, legacy=legacy)
    if cached:
        return cached, [], {}
    root = files.snapshot_dir(source.id, snapshot.id)
    await finish_io(asyncio.to_thread(files.verify, root, snapshot.digest))
    mapping = {item["id"]: new_id() for item in manifest["documents"]}
    staging = SnapshotResource(
        source_id=source.id, partition_id=new_id(), documents=mapping, job_id=job.id,
    )
    session.add(staging)
    await _progress(session, job, 0.15)
    reuse = reusable(snapshot)
    inputs, artifacts = await _parallel_io(
        engine.materialize(manager, source, root / "engine", staging.partition_id, reuse_vectors=reuse),
        asyncio.to_thread(files.restore_files, root, source.id, inventory, mapping),
    )
    if set(inputs) != {item["input"] for item in manifest["documents"]} or len(inputs) != len(mapping):
        raise ValidationError("快照的文档和索引不匹配")
    await _progress(session, job, 0.85)
    docs, parsed = [], {}
    for item in manifest["documents"]:
        saved_id = item["id"]
        artifact = artifacts[saved_id]
        doc = _restored_document(
            source.id, item, mapping[saved_id], inputs[item["input"]], artifact,
            manifest["files"][saved_id]["markdown_only"],
        )
        docs.append(doc)
        if artifact["parsed_path"]:
            parsed[doc.id] = artifact["parsed_path"]
    await finish_io(restore_images(root, source.id, mapping, docs, parsed, reuse_vectors=reuse))
    return staging, docs, parsed


async def _retire_current(session, source, current):
    from sag_api.services.octx_transfer_service import retire_active_installation

    unfinished = [doc.id for doc in current if doc.has_incomplete_image_index]
    if unfinished:
        # Retire paused image work in the same transaction as the version switch.
        # On rollback the user can still continue it on the original publication.
        await session.execute(
            update(Job).where(
                Job.source_id == source.id, Job.document_id.in_(unfinished),
                Job.type == JobType.PROCESS_DOCUMENT,
                Job.status.in_([JobStatus.PAUSED, JobStatus.QUEUED, JobStatus.RUNNING]),
                Job.image_checkpoint["phase"].as_string() == "image_indexing",
            ).values(
                status=JobStatus.FAILED, error="信源已切换版本，原图片索引任务已停止", finished_at=datetime.now(UTC),
            )
        )
    installation = await retire_active_installation(session, source)
    if installation:
        local = [doc for doc in current if not doc.octx_installation_id]
        if local:
            retire_partition(session, source.id, None, local)
        return

    resource = retire_partition(session, source.id, source.sag_source_config_id, current)
    if not source.active_snapshot_id or unfinished:
        return
    # A vector-free archive can still have a complete local installation. Park
    # the installed index, never infer its model from an older archive.
    identity = configured_embedding_identity(settings)
    if not all(same_vector_space(doc.vector_identity, identity) for doc in current):
        return
    previous = await get_snapshot(session, source.id, source.active_snapshot_id, detail=True)
    by_origin = {doc.snapshot_origin_id or doc.id: doc.id for doc in current}
    saved = previous.manifest["documents"]
    if len(current) != len(saved) or set(by_origin) != {item["origin"] for item in saved}:
        return
    resource.documents = {item["id"]: by_origin[item["origin"]] for item in saved}
    resource.cache_for = previous.id
    resource.generation = settings.active_vector_generation
    older = await session.scalars(
        select(SnapshotResource).where(
            SnapshotResource.source_id == source.id, SnapshotResource.cache_for.is_not(None),
            SnapshotResource.partition_id != resource.partition_id,
        ).order_by(SnapshotResource.created_at.desc(), SnapshotResource.id.desc()).offset(_MAX_PARKED - 1)
    )
    for expired in older:
        expired.cache_for = None


async def _switch(session, source, current, snapshot, prepared):
    partition, documents, parsed = prepared
    await session.delete(partition)
    await _retire_current(session, source, current)
    await session.execute(
        update(Document).where(Document.source_id == source.id, Document.is_active.is_(True))
        .values(is_active=False).execution_options(synchronize_session=False)
    )
    if partition.cache_for:
        activated = await session.execute(
            update(Document).where(
                Document.source_id == source.id, Document.is_active.is_(False),
                Document.id.in_(list(partition.documents.values())),
            ).values(is_active=True).execution_options(synchronize_session=False)
        )
        if activated.rowcount != snapshot.summary["document_count"]:
            raise ConflictError(CHANGED)
    else:
        session.add_all(documents)
        await session.flush()
        session.add_all([
            _artifact_job(doc, parsed[doc.id], snapshot.id) for doc in documents if doc.id in parsed
        ])
    source.sag_source_config_id = partition.partition_id
    source.document_count = snapshot.summary["document_count"]
    source.chunk_count = snapshot.summary["chunk_count"]
    source.event_count = snapshot.summary["event_count"]
    await session.execute(
        update(OctxSourceBinding).where(OctxSourceBinding.source_id == source.id)
        .values(content_revision=OctxSourceBinding.content_revision + 1)
    )
    await refresh_source_vector_identity(session, source)


async def _publish(session, source, job, current, snapshot, owner, lost, *, captured=None, prepared=None):
    """Commit visibility, resource ownership and the task receipt together, fenced by the lease and revision."""
    claimed = await session.execute(
        update(Source).where(
            Source.id == source.id, Source.is_deleting.is_(False), Source.snapshot_job_id == job.id,
            Source.snapshot_revision == job.payload["revision"],
            Source.sag_source_config_id == job.payload["partition"],
            exists(select(OctxOperationLease.resource_key).where(
                OctxOperationLease.resource_key == f"source:{source.id}",
                OctxOperationLease.owner_token.startswith(owner + ":"),
                OctxOperationLease.expires_at > datetime.now(UTC),
            )),
        ).values(snapshot_revision=Source.snapshot_revision + 1)
    )
    if claimed.rowcount != 1 or lost.is_set():
        raise ConflictError(CHANGED)

    if captured:
        session.add(snapshot)
        await session.delete(captured)
        if not snapshot.summary["excluded_count"]:
            source.active_snapshot_id = snapshot.id
    else:
        await _switch(session, source, current, snapshot, prepared)
        source.active_snapshot_id = snapshot.id

    finished = await session.execute(
        update(Job).where(Job.id == job.id, Job.status == JobStatus.RUNNING, Job.claim_revision == job.claim_revision)
        .values(status=JobStatus.SUCCEEDED, progress=1.0, finished_at=datetime.now(UTC), error=None)
    )
    if finished.rowcount != 1 or lost.is_set():
        raise ConflictError(CHANGED)


async def _execute(session, job, manager, owner, lost):
    from sag_api.services.universe_service import universe_refresh_transaction

    source = await version_source(session, job.source_id)
    if source.snapshot_job_id != job.id or source.snapshot_revision != job.payload["revision"]:
        raise ConflictError(CHANGED)
    # A restart can leave a private partition or an unpublished directory.
    await collect_staging(session, source, job.id, manager)
    current = list(await session.scalars(
        select(Document).where(Document.source_id == source.id, Document.is_active.is_(True))
        .options(undefer(Document.has_incomplete_image_index))
        .order_by(Document.created_at, Document.id)
        .execution_options(populate_existing=True)
    ))
    if job.payload["kind"] == "create":
        pending_images = [doc.filename for doc in current if doc.has_incomplete_image_index]
        if pending_images:
            raise IncompleteImageIndexError("、".join(pending_images))
    if any(doc.status not in (*EXCLUDED, DocumentStatus.READY) for doc in current):
        raise ConflictError(BUSY)
    if job.payload["kind"] == "create":
        snapshot, resource = await _capture(session, source, job, current, manager)
        await _publish(session, source, job, current, snapshot, owner, lost, captured=resource)
        await session.commit()
        return []
    else:
        snapshot = await get_snapshot(session, source.id, job.payload["snapshot_id"], detail=True)
        profile = (configured_embedding_identity(settings), settings.active_vector_generation)
        prepared = await _prepare(session, source, snapshot, job, manager)
        if profile != (configured_embedding_identity(settings), settings.active_vector_generation):
            raise ConflictError("向量配置已变化，请重新切换")
        # A restart immediately after switching must not leave a "ready" graph
        # pointing at the old partition, even if both versions have the same counts.
        async with universe_refresh_transaction(
            session, source_id=source.id, reason="snapshot_restored",
        ) as (_, created):
            await _publish(session, source, job, current, snapshot, owner, lost, prepared=prepared)
        return [refresh.id for refresh in created]


async def _after_commit(session, source_id, queue, refresh_jobs):
    for job_id in refresh_jobs:
        try:
            await queue.enqueue_durably(job_id)
        except Exception:
            log.exception("知识宇宙刷新任务已保存，等待重新派发 job=%s", job_id)
    try:
        cleanup = await schedule_snapshot_cleanup(session)
        await session.commit()
        for job_id in cleanup:
            await queue.enqueue_durably(job_id)
    except Exception:
        await session.rollback()
        log.exception("切换已提交，清理调度失败 source=%s", source_id)


async def run_snapshot(session: AsyncSession, job: Job, *, engine_manager, job_queue) -> None:
    source_id, job_id, claim_revision = job.source_id, job.id, job.claim_revision
    restore = job.payload["kind"] == "restore"
    owner = f"snapshot:{new_id()}"
    entered = False
    refresh_jobs = None
    try:
        async with version_gate(session, source_id, owner) as lost:
            entered = True
            try:
                refresh_jobs = await _execute(session, job, engine_manager, owner, lost)
            except BaseException:
                await session.rollback()
                # Keep the pending resource on any compensation failure for automatic retry.
                if not lost.is_set():
                    try:
                        source = await version_source(session, source_id)
                        await collect_staging(session, source, job_id, engine_manager)
                    except Exception:
                        log.exception("快照补偿清理待重试 job=%s", job_id)
                        await session.rollback()
                raise
    except Exception as error:
        if not entered and isinstance(error, ConflictError):
            raise JobYielded(SOURCE_BUSY) from error
        await session.rollback()
        log.exception("快照任务失败 job=%s", job_id)
        message = (
            "切换失败，原信源保持不变，请检查快照、磁盘和向量模型" if restore
            else "保存失败，请检查信源文件和磁盘空间"
        )
        if isinstance(error, IncompleteImageIndexError) or (
            isinstance(error, (ValidationError, ConflictError)) and error.message in (BUSY, CHANGED)
        ):
            message = error.message
        # A late exception after a successful commit cannot change the receipt.
        await session.execute(
            update(Job).where(Job.id == job_id, Job.status == JobStatus.RUNNING, Job.claim_revision == claim_revision)
            .values(status=JobStatus.FAILED, error=message, finished_at=datetime.now(UTC))
        )
        await session.commit()
    finally:
        if restore and refresh_jobs is not None:
            await _after_commit(session, source_id, job_queue, refresh_jobs)
