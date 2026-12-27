from fastapi import APIRouter, Depends, Response
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user
from sag_api.schemas.pcd import PcdIndexRequest, PcdIndexResponse, PcdSearchRequest, PcdSearchResponse
from sag_api.services.pcd_service import index_pcd_batch, pcd_page, search_pcd

router = APIRouter(prefix="/manufacturing/pcd", tags=["pcd"], dependencies=[Depends(get_current_user)])


@router.post("/index")
async def index(body: PcdIndexRequest, session: AsyncSession = Depends(get_session)) -> PcdIndexResponse:
    return await index_pcd_batch(session, body)


@router.post("/search")
async def search(body: PcdSearchRequest, session: AsyncSession = Depends(get_session)) -> PcdSearchResponse:
    return await search_pcd(session, body)


@router.get("/{source_id}/{index_id}/page")
async def page(source_id: str, index_id: str, session: AsyncSession = Depends(get_session)) -> Response:
    content = await pcd_page(session, source_id, index_id)
    return Response(content, media_type="image/png", headers={"Cache-Control": "private, no-store"})
