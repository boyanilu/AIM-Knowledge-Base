from __future__ import annotations

import logging
from contextlib import AsyncExitStack

from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import settings
from sag_api.core.db import SessionLocal
from sag_api.core.errors import ConflictError, NotFoundError
from sag_api.db.models import Job, OctxTransfer
from sag_api.db.models.octx import transition_transfer
from sag_api.enums import OctxTransferDirection, OctxTransferStatus
from sag_api.jobs.control import JobYielded
from sag_api.jobs.scheduling import SOURCE_BUSY
from sag_api.octx.runner import OctxRunner
from sag_api.services.knowledge_bundle_errors import import_failure
from sag_api.services.knowledge_bundle_export import is_knowledge_bundle_transfer
from sag_api.services.octx_diagnostics_service import append_octx_trace
from sag_api.services.octx_gc_service import gc_expired_transfers, gc_installation
from sag_api.services.octx_transfer_common import _ensure_transfer_active
from sag_api.services.octx_transfer_service import (
    default_octx_storage,
    execute_export,
    execute_import,
    preflight_import,
)
from sag_api.services.source_operation_service import acquire_source_exclusive_lease, acquire_transfer_operation_lease

log = logging.getLogger(__name__)


async def _record_transfer_error(
    session: AsyncSession,
    transfer_id: str,
    error: Exception,
    *,
    retry_status: OctxTransferStatus,
    job_id: str | None = None,
    exhausted: bool = False,
) -> None:
    await session.rollback()
    transfer = await session.get(OctxTransfer, transfer_id, populate_existing=True)
    if transfer is None:
        return
    cancelled = transfer.cancellation_requested or transfer.status is OctxTransferStatus.CANCELLED
    bundle_import = transfer.direction is OctxTransferDirection.IMPORT and is_knowledge_bundle_transfer(transfer)
    if bundle_import:
        from sag_api.jobs.inproc import _is_retryable

        # Publication and preflight commit before refresh, cleanup and lease release.
        # A late exception must never rewind an already committed stage.
        if transfer.status == OctxTransferStatus.READY or (
            retry_status == OctxTransferStatus.VALIDATING and transfer.status != OctxTransferStatus.VALIDATING
        ):
            return
        retryable = not cancelled and not exhausted and _is_retryable(error)
    else:
        retryable = not cancelled and not exhausted and bool(getattr(error, "retryable", False))
    if cancelled:
        transfer.status = OctxTransferStatus.CANCELLED
    elif retryable:
        transfer.status = retry_status
    elif transfer.status not in {
        OctxTransferStatus.READY,
        OctxTransferStatus.FAILED,
        OctxTransferStatus.CANCELLED,
        OctxTransferStatus.EXPIRED,
    }:
        transition_transfer(transfer, OctxTransferStatus.FAILED)
    if bundle_import:
        error_payload = import_failure(
            error, validating=retry_status == OctxTransferStatus.VALIDATING, retryable=retryable, job_id=job_id,
        )
        stage = error_payload.get("stage")
    else:
        error_payload = {
            "code": str(getattr(error, "code", "internal_error")),
            "message": str(getattr(error, "message", None) or error),
            "retryable": retryable,
        }
        details = getattr(error, "details", None)
        layer = getattr(error, "layer", None)
        stage = getattr(error, "stage", None)
        if isinstance(details, dict):
            error_payload["layer"] = str(getattr(layer, "value", layer))
            error_payload["stage"] = str(getattr(stage, "value", stage))
            error_payload["details"] = details
    transfer.error = error_payload
    progress_detail = dict((transfer.checkpoint or {}).get("progress_detail") or {})
    trace_stage = str(
        (str(getattr(stage, "value", stage)) if stage is not None else "")
        or progress_detail.get("kind")
        or progress_detail.get("phase")
        or "octx_task"
    )
    append_octx_trace(
        transfer,
        stage=trace_stage,
        state="cancelled" if cancelled else "retrying" if retryable else "failed",
        details={
            "job_id": job_id,
            "source_id": transfer.target_source_id,
            "code": error_payload["code"],
            "error_type": error.__class__.__name__,
        },
    )
    await session.commit()


async def _preflight_knowledge_bundle(session: AsyncSession, job: Job, transfer: OctxTransfer) -> None:
    from sag_api.services.knowledge_bundle_export import default_knowledge_bundle_storage
    from sag_api.services.knowledge_bundle_import import preflight_import

    transfer_id, job_id, attempt = transfer.id, job.id, max(1, job.attempts)
    try:
        await preflight_import(
            session,
            transfer,
            storage=default_knowledge_bundle_storage(),
            runner=OctxRunner(settings),
        )
    except Exception as error:
        await _record_transfer_error(
            session,
            transfer_id,
            error,
            retry_status=OctxTransferStatus.VALIDATING,
            job_id=job_id,
            exhausted=attempt >= settings.job_max_attempts,
        )
        if transfer.status in {OctxTransferStatus.DECISION_REQUIRED, OctxTransferStatus.READY}:
            return
        log.error("knowledge bundle preflight failed transfer=%s job=%s", transfer_id, job_id)
        raise
    job.progress = 1.0


async def _export_knowledge_bundle(session: AsyncSession, job: Job, transfer: OctxTransfer, *, engine_manager) -> None:
    from sag_api.services.knowledge_bundle_export import (
        default_knowledge_bundle_storage,
        execute_export,
    )

    # Rollback expires ORM attributes, including identifiers needed by the error handler.
    transfer_id, job_id, attempt = transfer.id, job.id, max(1, job.attempts)
    source_ids = [str(item["source_id"]) for item in (transfer.checkpoint or {}).get("sources") or []]
    try:
        source_lease = acquire_transfer_operation_lease(
            SessionLocal,
            [f"source:{source_id}" for source_id in source_ids],
            owner=f"{transfer_id}:{job_id}",
            drain_source_ids=source_ids,
            check_active=lambda: _ensure_transfer_active(session, transfer, stage="waiting_for_sources"),
        )
        await execute_export(
            session,
            transfer,
            storage=default_knowledge_bundle_storage(),
            runner=OctxRunner(settings),
            engine_manager=engine_manager,
            source_lease=source_lease,
            attempt=attempt,
        )
    except Exception as error:
        await _record_transfer_error(
            session,
            transfer_id,
            error,
            retry_status=OctxTransferStatus.QUEUED,
            job_id=job_id,
            exhausted=attempt >= settings.job_max_attempts,
        )
        if transfer.status is OctxTransferStatus.CANCELLED:
            return
        log.exception("knowledge bundle export failed transfer=%s job=%s", transfer_id, job_id)
        raise
    job.progress = 1.0


async def _import_knowledge_bundle(
    session: AsyncSession, job: Job, transfer: OctxTransfer, *, engine_manager, job_queue=None,
) -> None:
    from sag_api.services.knowledge_bundle_export import default_knowledge_bundle_storage
    from sag_api.services.knowledge_bundle_import import execute_import

    if transfer.status == OctxTransferStatus.READY:
        return
    transfer_id, job_id, attempt = transfer.id, job.id, max(1, job.attempts)
    target_ids = [str(item["target_source_id"]) for item in (transfer.checkpoint or {}).get("restore_targets") or []]
    try:
        async with acquire_transfer_operation_lease(
            SessionLocal,
            [f"knowledge-bundle:{transfer.id}", *(f"source:{source_id}" for source_id in target_ids)],
            owner=f"{transfer.id}:{job.id}",
            drain_source_ids=target_ids,
        ):
            await execute_import(
                session,
                transfer,
                storage=default_knowledge_bundle_storage(),
                engine_manager=engine_manager,
                job_queue=job_queue,
                attempt=attempt,
            )
    except Exception as error:
        await _record_transfer_error(
            session,
            transfer_id,
            error,
            retry_status=OctxTransferStatus.QUEUED,
            job_id=job_id,
            exhausted=attempt >= settings.job_max_attempts,
        )
        if transfer.status == OctxTransferStatus.READY:
            log.warning("knowledge bundle post-publication error transfer=%s job=%s type=%s",
                        transfer_id, job_id, type(error).__name__)
            return
        log.error("knowledge bundle import failed transfer=%s job=%s", transfer_id, job_id)
        raise
    job.progress = 1.0


async def preflight_octx(session: AsyncSession, job: Job, *, engine_manager=None, job_queue=None) -> None:
    transfer_id = str((job.payload or {}).get("transfer_id") or "")
    transfer = await session.get(OctxTransfer, transfer_id) if transfer_id else None
    if transfer is None:
        raise NotFoundError("OCTX transfer not found")
    if is_knowledge_bundle_transfer(transfer):
        await _preflight_knowledge_bundle(session, job, transfer)
        return
    if job_queue is None:
        raise RuntimeError("OCTX preflight requires a job queue")
    try:
        await preflight_import(
            session,
            transfer,
            storage=default_octx_storage(),
            runner=OctxRunner(settings),
            job_queue=job_queue,
        )
    except Exception as error:
        await _record_transfer_error(
            session,
            transfer.id,
            error,
            retry_status=OctxTransferStatus.VALIDATING,
            job_id=job.id,
        )
        log.exception(
            "OCTX preflight failed transfer=%s job=%s source=%s stage=%s code=%s",
            transfer.id,
            job.id,
            transfer.target_source_id,
            getattr(getattr(error, "stage", None), "value", "preflight"),
            getattr(error, "code", "internal_error"),
        )
        raise
    job.progress = 1.0


async def export_octx(session: AsyncSession, job: Job, *, engine_manager=None, job_queue=None) -> None:
    transfer_id = str((job.payload or {}).get("transfer_id") or "")
    transfer = await session.get(OctxTransfer, transfer_id) if transfer_id else None
    if transfer is None:
        raise NotFoundError("OCTX transfer not found")
    if transfer.cancellation_requested or transfer.status is OctxTransferStatus.CANCELLED:
        job.progress = 1.0
        return
    if is_knowledge_bundle_transfer(transfer):
        await _export_knowledge_bundle(session, job, transfer, engine_manager=engine_manager)
        return
    if not transfer.target_source_id:
        raise RuntimeError("OCTX export has no source")
    try:
        append_octx_trace(
            transfer,
            stage="queued",
            state="started",
            details={"job_id": job.id, "source_id": transfer.target_source_id},
        )
        await session.commit()
        async with acquire_transfer_operation_lease(
            SessionLocal,
            [f"source:{transfer.target_source_id}"],
            owner=f"{transfer.id}:{job.id}",
            drain_source_ids=[transfer.target_source_id],
        ):
            await execute_export(
                session,
                transfer,
                storage=default_octx_storage(),
                runner=OctxRunner(settings),
                engine_manager=engine_manager,
                attempt=max(1, job.attempts),
            )
    except Exception as error:
        await _record_transfer_error(
            session,
            transfer_id,
            error,
            retry_status=OctxTransferStatus.QUEUED,
            job_id=job.id,
        )
        log.exception(
            "OCTX export failed transfer=%s job=%s source=%s stage=%s code=%s",
            transfer_id,
            job.id,
            transfer.target_source_id,
            getattr(getattr(error, "stage", None), "value", "export"),
            getattr(error, "code", "internal_error"),
        )
        raise
    job.progress = 1.0


async def import_octx(session: AsyncSession, job: Job, *, engine_manager=None, job_queue=None) -> None:
    transfer_id = str((job.payload or {}).get("transfer_id") or "")
    transfer = await session.get(OctxTransfer, transfer_id) if transfer_id else None
    if transfer is None:
        raise NotFoundError("OCTX transfer not found")
    if transfer.cancellation_requested or transfer.status is OctxTransferStatus.CANCELLED:
        job.progress = 1.0
        return
    if is_knowledge_bundle_transfer(transfer):
        await _import_knowledge_bundle(session, job, transfer, engine_manager=engine_manager, job_queue=job_queue)
        return
    resources = [f"asset:{transfer.asset_id}"]
    if transfer.target_source_id:
        resources.append(f"source:{transfer.target_source_id}")
    try:
        append_octx_trace(
            transfer,
            stage="queued",
            state="started",
            details={"job_id": job.id, "source_id": transfer.target_source_id},
        )
        await session.commit()
        async with acquire_transfer_operation_lease(
            SessionLocal,
            resources,
            owner=f"{transfer.id}:{job.id}",
            drain_source_ids=([transfer.target_source_id] if transfer.target_source_id else []),
        ):
            await execute_import(
                session,
                transfer,
                storage=default_octx_storage(),
                engine_manager=engine_manager,
                attempt=max(1, job.attempts),
            )
    except Exception as error:
        await _record_transfer_error(
            session,
            transfer_id,
            error,
            retry_status=OctxTransferStatus.QUEUED,
            job_id=job.id,
        )
        log.exception(
            "OCTX import failed transfer=%s job=%s source=%s stage=%s code=%s",
            transfer_id,
            job.id,
            transfer.target_source_id,
            getattr(getattr(error, "stage", None), "value", "import"),
            getattr(error, "code", "internal_error"),
        )
        raise
    job.progress = 1.0


async def gc_octx_installation(session: AsyncSession, job: Job, *, engine_manager=None, job_queue=None) -> None:
    installation_id = str((job.payload or {}).get("installation_id") or "")
    if not installation_id or not job.source_id:
        raise NotFoundError("OCTX installation not found")
    async with AsyncExitStack() as admission:
        try:
            await admission.enter_async_context(
                acquire_source_exclusive_lease(SessionLocal, job.source_id, f"octx-gc:{job.id}")
            )
        except ConflictError as error:
            raise JobYielded(SOURCE_BUSY) from error
        await gc_installation(session, installation_id, engine_manager=engine_manager, source_id=job.source_id)
    job.progress = 1.0


async def gc_octx_transfers(session: AsyncSession, job: Job, *, engine_manager=None, job_queue=None) -> None:
    await gc_expired_transfers(session, storage=default_octx_storage())
    job.progress = 1.0
