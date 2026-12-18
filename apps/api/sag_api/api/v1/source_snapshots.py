from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user, get_engine_manager, get_job_queue
from sag_api.jobs import JobQueue
from sag_api.sag import EngineManager
from sag_api.schemas.source_snapshot import (
    SnapshotCreate,
    SnapshotDetail,
    SnapshotEdit,
    SnapshotList,
    SnapshotOperation,
    SnapshotOut,
    SnapshotRestore,
)
from sag_api.services import source_snapshots

router = APIRouter(
    prefix="/sources/{source_id}/snapshots", tags=["source-snapshots"], dependencies=[Depends(get_current_user)],
)


@router.get("")
async def history(source_id: str, session: AsyncSession = Depends(get_session)) -> SnapshotList:
    return await source_snapshots.list_snapshots(session, source_id)


@router.get("/{snapshot_id}")
async def detail(source_id: str, snapshot_id: str, session: AsyncSession = Depends(get_session)) -> SnapshotDetail:
    return await source_snapshots.snapshot_detail(session, source_id, snapshot_id)


@router.post("", status_code=202)
async def create(
    source_id: str, body: SnapshotCreate,
    session: AsyncSession = Depends(get_session), queue: JobQueue = Depends(get_job_queue),
) -> SnapshotOperation:
    return await source_snapshots.queue_snapshot(session, source_id, body, queue)


@router.post("/{snapshot_id}/restore", status_code=202)
async def restore(
    source_id: str, snapshot_id: str, body: SnapshotRestore,
    session: AsyncSession = Depends(get_session), queue: JobQueue = Depends(get_job_queue),
) -> SnapshotOperation:
    return await source_snapshots.queue_snapshot(session, source_id, body, queue, snapshot_id=snapshot_id)


@router.patch("/{snapshot_id}")
async def edit(
    source_id: str, snapshot_id: str, body: SnapshotEdit, session: AsyncSession = Depends(get_session),
) -> SnapshotOut:
    return await source_snapshots.edit_snapshot(session, source_id, snapshot_id, body)


@router.delete("/{snapshot_id}", status_code=204)
async def delete(
    source_id: str, snapshot_id: str, session: AsyncSession = Depends(get_session),
    manager: EngineManager = Depends(get_engine_manager),
) -> Response:
    await source_snapshots.delete_snapshot(session, source_id, snapshot_id, manager)
    return Response(status_code=204)
