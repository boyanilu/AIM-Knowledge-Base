from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user, get_current_user_or_connector
from sag_api.core.errors import ValidationError
from sag_api.schemas.pcd import PcdIndexRequest, PcdIndexResponse, PcdSearchRequest, PcdSearchResponse
from sag_api.services.pcd_service import index_pcd_batch, pcd_page, search_pcd

router = APIRouter(prefix="/manufacturing/pcd", tags=["pcd"])


@router.post("/index", dependencies=[Depends(get_current_user)])
async def index(body: PcdIndexRequest, session: AsyncSession = Depends(get_session)) -> PcdIndexResponse:
    return await index_pcd_batch(session, body)


@router.post("/search", dependencies=[Depends(get_current_user_or_connector)])
async def search(
    request: Request, body: PcdSearchRequest, session: AsyncSession = Depends(get_session)
) -> PcdSearchResponse:
    # Only a signed-in Web user may explicitly select a hidden source.
    interactive = request.state.auth_kind == "jwt"
    if not interactive and not body.source_ids:
        raise ValidationError("PCD 检索必须指定至少一个可见信源。")
    return await search_pcd(session, body, include_hidden=interactive)


@router.get("/{source_id}/{index_id}/page", dependencies=[Depends(get_current_user)])
async def page(source_id: str, index_id: str, session: AsyncSession = Depends(get_session)) -> Response:
    content = await pcd_page(session, source_id, index_id)
    return Response(content, media_type="image/png", headers={"Cache-Control": "private, no-store"})
