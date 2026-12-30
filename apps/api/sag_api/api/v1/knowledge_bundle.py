from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user, get_engine_manager, get_job_queue
from sag_api.core.errors import ConflictError, NotFoundError
from sag_api.db.models import OctxTransfer, User
from sag_api.enums import OctxTransferDirection, OctxTransferStatus
from sag_api.jobs import JobQueue
from sag_api.schemas.knowledge_bundle import (
    FailedImportOut,
    KnowledgeBundleExportCreate,
    KnowledgeBundleImportDecision,
    KnowledgeBundleTransferOut,
)
from sag_api.services.knowledge_bundle_export import (
    cancel_export_transfer,
    create_export_transfer,
    default_knowledge_bundle_storage,
    is_knowledge_bundle_transfer,
)
from sag_api.services.knowledge_bundle_import import (
    create_import_transfer,
    require_import_owner,
    submit_import_decision,
)
from sag_api.services.octx_gc_service import discard_failed_import, failed_imports

router = APIRouter(prefix="/knowledge-bundle", tags=["knowledge-bundle"])

# 上传体上限中间件按完整挂载路径匹配（与 ``api_router`` 的前缀保持一致）。
KNOWLEDGE_BUNDLE_IMPORT_PATH = "/api/v1/knowledge-bundle/imports"


async def _transfer(session: AsyncSession, transfer_id: str) -> OctxTransfer:
    transfer = await session.get(OctxTransfer, transfer_id)
    if transfer is None or not is_knowledge_bundle_transfer(transfer):
        raise NotFoundError("knowledge bundle transfer not found")
    return transfer


@router.post("/exports", response_model=KnowledgeBundleTransferOut, status_code=202)
async def create_export(
    body: KnowledgeBundleExportCreate,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    job_queue: JobQueue = Depends(get_job_queue),
) -> KnowledgeBundleTransferOut:
    transfer = await create_export_transfer(
        session,
        source_ids=body.source_ids,
        all_sources=body.all_sources,
        include_originals=body.include_originals,
        include_vectors=body.include_vectors,
        job_queue=job_queue,
        requested_by_user_id=user.id,
    )
    return KnowledgeBundleTransferOut.from_transfer(transfer)


@router.get("/transfers/{transfer_id}", response_model=KnowledgeBundleTransferOut)
async def get_transfer(
    transfer_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> KnowledgeBundleTransferOut:
    transfer = await _transfer(session, transfer_id)
    if transfer.direction is OctxTransferDirection.IMPORT:
        require_import_owner(transfer, user.id)
    return KnowledgeBundleTransferOut.from_transfer(transfer)


@router.delete("/exports/{transfer_id}", response_model=KnowledgeBundleTransferOut)
async def cancel_export(
    transfer_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> KnowledgeBundleTransferOut:
    transfer = await _transfer(session, transfer_id)
    cancelled = await cancel_export_transfer(session, transfer, user_id=user.id)
    return KnowledgeBundleTransferOut.from_transfer(cancelled)


@router.get("/exports/{transfer_id}/artifact")
async def download_artifact(
    transfer_id: str,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> FileResponse:
    transfer = await _transfer(session, transfer_id)
    if transfer.direction is not OctxTransferDirection.EXPORT or transfer.status is not OctxTransferStatus.READY:
        raise ConflictError("knowledge bundle artifact is not ready")
    if transfer.expires_at is not None:
        expires_at = transfer.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= datetime.now(UTC):
            raise NotFoundError("knowledge bundle artifact has expired")
    if not transfer.artifact_key:
        raise NotFoundError("knowledge bundle artifact is missing")
    path = default_knowledge_bundle_storage().resolve_key(transfer.artifact_key)
    if not path.is_file():
        raise NotFoundError("knowledge bundle artifact is missing")
    return FileResponse(
        path,
        media_type="application/zip",
        filename=f"knowledge-bundle-{transfer.id}.zip",
        headers={"ETag": f'"{transfer.package_digest or ""}"'},
    )


@router.post("/imports", response_model=KnowledgeBundleTransferOut, status_code=202)
async def create_import(
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    job_queue: JobQueue = Depends(get_job_queue),
) -> KnowledgeBundleTransferOut:
    transfer = await create_import_transfer(
        session,
        file,
        storage=default_knowledge_bundle_storage(),
        job_queue=job_queue,
        requested_by_user_id=user.id,
    )
    return KnowledgeBundleTransferOut.from_transfer(transfer)


@router.get("/imports/failed", response_model=list[FailedImportOut])
async def list_failed_imports(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    return await failed_imports(session, user.id)


@router.delete("/imports/{transfer_id}", status_code=204)
async def discard_import(
    transfer_id: str,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    engine_manager=Depends(get_engine_manager),
) -> None:
    transfer = await _transfer(session, transfer_id)
    require_import_owner(transfer, user.id)
    await discard_failed_import(session, transfer, user.id, engine_manager, default_knowledge_bundle_storage())


@router.post("/imports/{transfer_id}/decision", response_model=KnowledgeBundleTransferOut)
async def decide_import(
    transfer_id: str,
    body: KnowledgeBundleImportDecision,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    job_queue: JobQueue = Depends(get_job_queue),
) -> KnowledgeBundleTransferOut:
    transfer = await submit_import_decision(
        session,
        transfer_id,
        action=body.action,
        decision_token=body.decision_token,
        target_source_ids=body.target_source_ids,
        reset_vectors=body.reset_vectors,
        resume=body.resume,
        requested_by_user_id=user.id,
        job_queue=job_queue,
    )
    return KnowledgeBundleTransferOut.from_transfer(transfer)
