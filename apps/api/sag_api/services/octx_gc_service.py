from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, and_, delete, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from sag_api.core.config import Settings, settings
from sag_api.core.errors import ConflictError, NotFoundError
from sag_api.core.paths import long_path, resolved_path, source_location, storage_id
from sag_api.db.models import Document, Job, OctxInstallation, OctxTransfer, Source
from sag_api.db.models.octx import transition_installation
from sag_api.enums import JobStatus, JobType, OctxInstallationStatus, OctxTransferDirection, OctxTransferStatus
from sag_api.octx.storage import OctxStorage
from sag_api.services.deletion_cleanup import remove_path_strict

_VECTOR_INDEXES = (
    "source_chunks",
    "event_vectors_wide",
    "event_entity_vectors",
    "entity_vectors",
)

logger = logging.getLogger(__name__)
_TERMINAL_TRANSFER_STATUSES = {
    OctxTransferStatus.READY,
    OctxTransferStatus.FAILED,
    OctxTransferStatus.CANCELLED,
    OctxTransferStatus.EXPIRED,
}


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


async def _delete_vector_partition(
    client: Any, index: str, source_config_id: str
) -> None:
    """按 data_source_id 删除一个分区:优先 0.8.2 VectorStore(query+delete),
    兼容测试/遗留客户端形态(_open_table / delete_by_query / _engine)。"""
    from zleap.sag.core.adapters.models import Filter, VectorQuery

    if callable(getattr(client, "query", None)):
        hits = await client.query(
            index,
            VectorQuery(filters=Filter.eq("data_source_id", source_config_id), limit=100_000),
        )
        if hits:
            await client.delete(index, tuple(str(hit.id) for hit in hits))
        return

    open_table = getattr(client, "_open_table", None)
    if callable(open_table):
        table = await open_table(index)
        if table is not None:
            await table.delete(f"data_source_id = {_literal(source_config_id)}")
        return

    raw_client = getattr(client, "client", client)
    delete_by_query = getattr(raw_client, "delete_by_query", None)
    if callable(delete_by_query):
        await delete_by_query(
            index=index,
            query={"term": {"data_source_id": source_config_id}},
            conflicts="proceed",
            refresh=True,
        )
        return

    engine_factory = getattr(client, "_engine", None)
    if callable(engine_factory):
        quote = "`" if client.__class__.__name__ == "OceanBaseVectorStore" else '"'
        statement = text(
            f"DELETE FROM {quote}{index}{quote} "
            "WHERE data_source_id = :data_source_id"
        )
        async with engine_factory().begin() as connection:
            await connection.execute(
                statement, {"data_source_id": source_config_id}
            )
        return

    raise RuntimeError(
        f"vector backend cannot delete OCTX partition from index {index}"
    )


async def delete_source_partition(
    source_config_id: str,
    *,
    sag_session_factory: Any = None,
    vector_client: Any = None,
) -> None:
    """Idempotently delete one exact zleap-sag relational/vector partition."""
    if sag_session_factory is None or vector_client is None:
        raise RuntimeError(
            "0.8.2 无全局会话工厂/向量客户端:delete_source_partition 必须注入引擎级资源"
        )

    for index in _VECTOR_INDEXES:
        await _delete_vector_partition(vector_client, index, source_config_id)

    from zleap.sag.db.models import DataSource

    async with sag_session_factory() as sag_session:
        await sag_session.execute(
            delete(DataSource).where(DataSource.id == source_config_id)
        )
        await sag_session.commit()


def _controlled_document_path(
    raw_path: str, *, upload_root: Path, source_id: str
) -> Path | None:
    try:
        root, path = source_location(upload_root, source_id, raw_path)
    except ValueError:
        return None
    if path == root or path.is_relative_to(root / ".versions") or resolved_path(path) != path:
        return None
    return path


async def gc_installation(
    session: AsyncSession,
    installation_id: str,
    *,
    sag_session_factory: Any = None,
    vector_client: Any = None,
    engine_manager: Any = None,
    upload_root: Path | None = None,
) -> dict[str, int]:
    """Collect an expired retained/failed installation, never the live partition."""
    installation = await session.get(OctxInstallation, installation_id)
    if installation is None:
        raise NotFoundError("OCTX installation not found")
    if installation.status not in {
        OctxInstallationStatus.RETAINED,
        OctxInstallationStatus.FAILED,
    }:
        raise ConflictError("only retained or failed OCTX installations can be collected")
    source = await session.get(Source, installation.source_id)
    if source is not None and source.sag_source_config_id == installation.sag_source_config_id:
        raise ConflictError("current source partition cannot be collected")
    now = datetime.now(UTC)
    if (
        installation.status is OctxInstallationStatus.RETAINED
        and (installation.retain_until is None or installation.retain_until > now)
    ):
        raise ConflictError("OCTX installation rollback retention has not expired")

    documents = (
        (
            await session.execute(
                select(Document).where(
                    Document.octx_installation_id == installation.id,
                    Document.is_active.is_(False),
                )
            )
        )
        .scalars()
        .all()
    )
    if await session.scalar(
        select(Document.id).where(
            Document.octx_installation_id == installation.id,
            Document.is_active.is_(True),
        ).limit(1)
    ):
        raise ConflictError("installation still owns active documents")

    if sag_session_factory is None and engine_manager is not None:
        sag_session_factory = await engine_manager.get_sag_session_factory(
            installation.sag_source_config_id
        )
    if vector_client is None and engine_manager is not None:
        vector_client = await engine_manager._vector_store(installation.sag_source_config_id)
    await delete_source_partition(
        installation.sag_source_config_id,
        sag_session_factory=sag_session_factory,
        vector_client=vector_client,
    )
    if engine_manager is not None:
        await engine_manager.release(installation.sag_source_config_id)

    controlled_root = Path(upload_root or settings.upload_dir)
    for document in documents:
        controlled = _controlled_document_path(
            document.storage_path,
            upload_root=controlled_root,
            source_id=installation.source_id,
        )
        if controlled is not None:
            long_path(controlled).unlink(missing_ok=True)
        await session.delete(document)
    transition_installation(installation, OctxInstallationStatus.GC)
    await session.commit()
    return {"documents": len(documents), "partitions": 1}


def _expired_transfer(now: datetime) -> ColumnElement[bool]:
    # Decision tokens can expire well before the general transfer TTL.
    return and_(
        OctxTransfer.status.in_(_TERMINAL_TRANSFER_STATUSES),
        or_(OctxTransfer.status == OctxTransferStatus.EXPIRED, OctxTransfer.expires_at <= now),
    )


def _unpublished_bundle() -> ColumnElement[bool]:
    from sag_api.services.knowledge_bundle_export import TRANSFER_KIND

    # Older sweeps could clear staging_key without noticing a moved ZIP.
    return and_(
        OctxTransfer.direction == OctxTransferDirection.EXPORT,
        OctxTransfer.status != OctxTransferStatus.READY,
        OctxTransfer.artifact_key.is_(None),
        OctxTransfer.checkpoint["transfer_kind"].as_string() == TRANSFER_KIND,
        OctxTransfer.checkpoint["artifact_gc_complete"].as_boolean().is_not(True),
    )


def _discarded_bundle_documents() -> ColumnElement[bool]:
    from sag_api.services.knowledge_bundle_export import TRANSFER_KIND

    return and_(
        OctxTransfer.direction == OctxTransferDirection.IMPORT,
        OctxTransfer.checkpoint["transfer_kind"].as_string() == TRANSFER_KIND,
        or_(
            and_(
                OctxTransfer.status == OctxTransferStatus.READY,
                OctxTransfer.checkpoint["retired_image_documents"][0].as_string().is_not(None),
            ),
            and_(
                or_(OctxTransfer.status == OctxTransferStatus.CANCELLED, OctxTransfer.cancellation_requested.is_(True)),
                OctxTransfer.checkpoint["files_staged"].as_boolean().is_(True),
                OctxTransfer.checkpoint["resumed_by"].as_string().is_(None),
            ),
        ),
    )


def _remove_bundle_documents(config: Settings, ids: list[str], targets: list[dict]) -> None:
    from sag_api.sag.image_vectors import delete_by_documents
    from sag_api.services.deletion_cleanup import remove_documents_upload_prefix_files
    from sag_api.services.source_version_files import source_upload_dir

    delete_by_documents(config.effective_data_dir, ids, all_generations=True, strict=True)
    for target in targets:
        source_id = target["target_source_id"]
        root = source_upload_dir(source_id, upload_dir=config.upload_dir)
        staged = list(target["document_ids"].values())
        for doc_id in staged:
            # The importer generates these IDs locally. Never use an archive path for deletion.
            if not re.fullmatch(r"[0-9a-f]{32}", doc_id):
                raise ValueError("invalid staged document id")
            remove_path_strict(long_path(root / storage_id(doc_id)))
        remove_documents_upload_prefix_files(config.upload_dir, source_id, staged)


async def collect_bundle_documents(session: AsyncSession, transfer: OctxTransfer, config: Settings) -> None:
    """Retire only replaced or explicitly discarded documents. Keep the receipt for a failed sweep."""
    saved = transfer.checkpoint
    if transfer.status is OctxTransferStatus.READY:
        targets = []
        ids = saved.get("retired_image_documents") or []
    elif (
        saved.get("files_staged") and not saved.get("resumed_by")
        and (transfer.status is OctxTransferStatus.CANCELLED or transfer.cancellation_requested)
    ):
        targets = saved["restore_targets"]
        ids = [doc_id for target in targets for doc_id in target["document_ids"].values()]
    else:
        return
    if not ids:
        return
    if await session.scalar(select(Document.id).where(Document.id.in_(ids)).limit(1)):
        logger.warning("refusing to remove referenced bundle documents for transfer=%s", transfer.id)
        return
    try:
        await asyncio.to_thread(_remove_bundle_documents, config, ids, targets)
    except Exception:
        logger.warning("failed to remove bundle documents for transfer=%s", transfer.id, exc_info=True)
        return
    transfer.checkpoint = {**saved, "retired_image_documents": None, "files_staged": False}


async def schedule_transfer_gc(session: AsyncSession) -> Job | None:
    """Queue at most one sweep, without running startup recovery on live jobs."""
    from sag_api.services.knowledge_bundle_export import ARTIFACT_PREFIX

    now = datetime.now(UTC)
    await session.execute(
        update(OctxTransfer)
        .where(
            OctxTransfer.status == OctxTransferStatus.DECISION_REQUIRED,
            OctxTransfer.decision_expires_at <= now,
        )
        .values(status=OctxTransferStatus.EXPIRED)
    )
    expired = await session.scalar(
        select(OctxTransfer.id).where(
            _expired_transfer(now),
            or_(
                OctxTransfer.staging_key.is_not(None),
                OctxTransfer.artifact_key.like(f"{ARTIFACT_PREFIX}%"),
                _unpublished_bundle(),
                _discarded_bundle_documents(),
            ),
        ).limit(1)
    )
    if expired is None or await session.scalar(
        select(Job.id).where(
            Job.type == JobType.OCTX_GC_TRANSFER,
            Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
        ).limit(1)
    ):
        return None
    job = Job(type=JobType.OCTX_GC_TRANSFER, status=JobStatus.QUEUED, payload={})
    session.add(job)
    await session.flush()
    return job


async def remove_transfer_staging(root: Path, directory: Path) -> bool | None:
    """Return None on failure so the transfer stays eligible for another sweep."""
    try:
        if directory.parent != root / "staging" or resolved_path(directory) != directory:
            raise ValueError("unexpected redirect in transfer staging path")
        return await asyncio.to_thread(remove_path_strict, long_path(directory))
    except (OSError, ValueError, RuntimeError):
        logger.warning("failed to remove transfer staging %s", directory.name, exc_info=True)
        return None


async def gc_expired_transfers(
    session: AsyncSession,
    *,
    storage: OctxStorage,
) -> dict[str, int]:
    """Remove staging and knowledge bundle artifacts for expired transfers."""
    from sag_api.services.knowledge_bundle_export import artifact_key_for

    now = datetime.now(UTC)
    transfers = await session.execute(
        select(OctxTransfer, _unpublished_bundle(), _discarded_bundle_documents())
        .options(
            load_only(
                OctxTransfer.id, OctxTransfer.direction, OctxTransfer.staging_key,
                OctxTransfer.input_signature, OctxTransfer.artifact_key,
            )
        )
        .where(_expired_transfer(now))
    )
    removed = 0
    artifacts = 0
    for transfer, unpublished, discarded in transfers:
        try:
            directory = storage.staging_dir(transfer.id)
        except ValueError:
            logger.warning("invalid staging path for transfer=%s", transfer.id, exc_info=True)
            continue
        result = await remove_transfer_staging(storage.root, directory)
        if result is None:
            # Older export rows only tracked the ZIP. Keep the failed directory
            # discoverable even if its ZIP can be deleted in this sweep.
            transfer.staging_key = transfer.staging_key or f"staging/{transfer.id}"
        else:
            removed += int(result)
            transfer.staging_key = None
            transfer.input_signature = None
        if discarded:
            await session.refresh(transfer, attribute_names=["checkpoint", "status", "cancellation_requested"])
            await collect_bundle_documents(session, transfer, settings)
        if transfer.direction is not OctxTransferDirection.EXPORT:
            continue
        # A move can survive a rolled-back READY transaction. Only a bundle
        # export owns this exact path, never an imported or shared release.
        artifact_key = artifact_key_for(transfer.id)
        if transfer.artifact_key != artifact_key and not unpublished:
            continue
        try:
            artifact = storage.resolve_key(artifact_key)
            if artifact != storage.root / artifact_key or long_path(artifact).is_dir():
                raise ValueError("unexpected knowledge bundle artifact path")
            deleted = await asyncio.to_thread(remove_path_strict, long_path(artifact))
        except (OSError, ValueError, RuntimeError):
            logger.warning(
                "failed to remove knowledge bundle artifact transfer=%s", transfer.id, exc_info=True
            )
            continue
        try:
            long_path(artifact.parent).rmdir()
        except OSError:
            pass
        transfer.artifact_key = None
        if unpublished:
            await session.refresh(transfer, attribute_names=["checkpoint"])
            checkpoint = dict(transfer.checkpoint)
            checkpoint.pop("pending_publication", None)
            transfer.checkpoint = {**checkpoint, "artifact_gc_complete": True}
        artifacts += int(deleted)
    await session.commit()
    return {"transfers": removed, "artifacts": artifacts}
