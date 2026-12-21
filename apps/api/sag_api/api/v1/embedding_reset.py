from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.api.v1.chatbot import SecretSafeRoute
from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user, get_engine_manager, get_job_queue
from sag_api.db.models import User
from sag_api.jobs.queue import JobQueue
from sag_api.sag import EngineManager
from sag_api.schemas.embedding_reset import ResetConfirmation, ResetPreview, ResetPreviewRequest, ResetStatus
from sag_api.services import embedding_reset

router = APIRouter(prefix="/system/model-config/embedding/reset", tags=["system"], route_class=SecretSafeRoute)
Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]
Manager = Annotated[EngineManager, Depends(get_engine_manager)]


@router.post("/preview", response_model=ResetPreview)
async def preview(body: ResetPreviewRequest, user: CurrentUser, session: Session, manager: Manager):
    return await embedding_reset.preview(session, user.id, body.target, scope=body.scope, engine_manager=manager)


@router.post("", response_model=ResetStatus, status_code=202)
async def confirm(
    body: ResetConfirmation, user: CurrentUser, session: Session, manager: Manager,
    queue: Annotated[JobQueue, Depends(get_job_queue)],
):
    return await embedding_reset.confirm(session, user.id, body, queue, engine_manager=manager)


@router.get("", response_model=ResetStatus | None)
async def latest(_user: CurrentUser, session: Session):
    return await embedding_reset.latest_status(session)
