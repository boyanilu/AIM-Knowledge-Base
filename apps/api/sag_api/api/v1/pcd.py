from typing import Literal

from fastapi import APIRouter, Depends, Path, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user, get_current_user_or_connector, get_engine_manager
from sag_api.core.errors import ValidationError
from sag_api.sag import EngineManager
from sag_api.schemas.pcd import PcdIndexRequest, PcdIndexResponse, PcdSearchRequest, PcdSearchResponse
from sag_api.services.pcd_service import index_pcd_batch, pcd_document, pcd_page, search_pcd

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
    content = await pcd_page(session, source_id, index_id, include_hidden=True)
    return Response(content, media_type="image/png", headers={"Cache-Control": "private, no-store"})


@router.get("/{source_id}/{index_id}/rows/{row_no}/preview", dependencies=[Depends(get_current_user_or_connector)])
async def preview_row(
    request: Request, source_id: str, index_id: str, row_no: int = Path(ge=1, le=999),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Resolve the cited row against its original index, including on repeat visits."""
    content = await pcd_page(
        session, source_id, index_id, row_no=row_no, include_hidden=request.state.auth_kind == "jwt",
    )
    return Response(content, media_type="image/png", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })


@router.get("/{source_id}/{index_id}/rows/{row_no}/document/{view}", dependencies=[Depends(get_current_user)])
async def cited_document(
    source_id: str, index_id: str, view: Literal["pdf", "markdown"], row_no: int = Path(ge=1, le=999),
    session: AsyncSession = Depends(get_session), engine_manager: EngineManager = Depends(get_engine_manager),
) -> Response:
    content = await pcd_document(session, source_id, index_id, row_no, view, engine_manager)
    return Response(content, media_type="application/pdf" if view == "pdf" else "text/markdown", headers={
        "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
    })
