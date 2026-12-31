from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.connectors import registry
from sag_api.core.db import get_session
from sag_api.core.deps import (
    get_current_user,
    get_current_user_or_connector,
    get_engine_manager,
    get_job_queue,
)
from sag_api.core.errors import ForbiddenError, NotFoundError
from sag_api.core.paths import long_path
from sag_api.db.models import Document, Job, Source, SourceSnapshot, User
from sag_api.enums import JobStatus, JobType
from sag_api.jobs import JobQueue
from sag_api.mcp.server import MCP_TOOL_DETAILS, MCP_TOOL_NAMES
from sag_api.parsing.formulas import formula_labels
from sag_api.parsing.mineru_artifacts import rewrite_api_image_links
from sag_api.sag import EngineManager
from sag_api.sag.image_candidates import IMAGE_MIME_TYPES
from sag_api.schemas.chunk import CitationPreview
from sag_api.schemas.job import JobOut
from sag_api.schemas.source import ConnectorOut, SourceCreate, SourceEmbeddingOut, SourceOut, SourceUpdate
from sag_api.services.citation_preview import (
    PreviewView,
    citation_chunk,
    citation_preview,
    image_chunk_content,
    read_formula_image,
)
from sag_api.services.source_service import (
    create_source,
    delete_source,
    get_source,
    sync_source,
    update_source,
)

router = APIRouter(prefix="/sources", tags=["sources"])
_ASSET_MIME_TYPES = {**IMAGE_MIME_TYPES, ".svg": "image/svg+xml"}


async def _source_outputs(session: AsyncSession, source_id: str | None = None) -> list[SourceOut]:
    # A refresh racing publication should either keep polling or observe the new
    # version. Read the source, count and live job together, preserving list order.
    count = select(func.count()).select_from(SourceSnapshot).where(
        SourceSnapshot.source_id == Source.id,
    ).scalar_subquery()
    query = select(Source, count, Job.id).outerjoin(
        Job, (Job.id == Source.snapshot_job_id) & Job.status.in_([JobStatus.QUEUED, JobStatus.RUNNING]),
    ).order_by(Source.created_at.desc()).execution_options(populate_existing=True)
    if source_id is not None:
        query = query.where(Source.id == source_id)
    rows = (await session.execute(query)).all()
    if not rows:
        if source_id is not None:
            raise NotFoundError("信源不存在")
        return []
    source_ids = [source.id for source, _, _ in rows]
    jobs = await session.scalars(select(Job).where(
        Job.type == JobType.DELETE_SOURCE, Job.source_id.in_(source_ids),
    ).order_by(Job.created_at, Job.id))
    by_source = {job.source_id: job for job in jobs}
    models = await session.execute(
        select(
            Document.source_id,
            Document.extraction_model["model"].as_string(),
            Document.vector_identity["model"].as_string(),
            Document.vector_identity["dimensions"].as_integer(),
        ).where(Document.source_id.in_(source_ids), Document.has_publication).distinct()
    )
    extraction_models = {source_id: set() for source_id in source_ids}
    embedding_models: dict[str, set[tuple[str, int | None]]] = {source_id: set() for source_id in source_ids}
    for source_id, extraction, embedding, dimensions in models:
        if extraction:
            extraction_models[source_id].add(extraction)
        if embedding:
            dims = dimensions if type(dimensions) is int and dimensions > 0 else None
            embedding_models[source_id].add((embedding, dims))
    return [SourceOut.model_validate(source).model_copy(update={
        "snapshot_count": total,
        "snapshot_operation_id": pending_id,
        "deletion_job": JobOut.model_validate(by_source[source.id]) if source.id in by_source else None,
        "extraction_models": sorted(extraction_models[source.id]),
        "embedding_models": [
            SourceEmbeddingOut(model=model, dimensions=dimensions)
            for model, dimensions in sorted(
                embedding_models[source.id], key=lambda item: (item[0], item[1] is not None, item[1] or 0),
            )
        ],
    }) for source, total, pending_id in rows]


# 注意：静态路由须在 /{source_id} 之前声明
@router.get("/connectors", response_model=list[ConnectorOut])
async def list_connectors() -> list[ConnectorOut]:
    return [ConnectorOut(**c.meta.to_public()) for c in registry.all()]


@router.get("", response_model=list[SourceOut])
async def list_(
    _user: User = Depends(get_current_user_or_connector),
    session: AsyncSession = Depends(get_session),
) -> list[SourceOut]:
    return await _source_outputs(session)


@router.post("", response_model=SourceOut, status_code=201)
async def create(
    body: SourceCreate,
    _user: User = Depends(get_current_user_or_connector),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
) -> SourceOut:
    source = await create_source(session, body, engine_manager=engine_manager)
    return SourceOut.model_validate(source)


@router.get("/{source_id}", response_model=SourceOut)
async def get_(
    source_id: str,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> SourceOut:
    return (await _source_outputs(session, source_id))[0]


@router.patch("/{source_id}", response_model=SourceOut)
async def update_(
    source_id: str,
    body: SourceUpdate,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    job_queue: JobQueue = Depends(get_job_queue),
) -> SourceOut:
    source = await update_source(session, source_id, body, job_queue=job_queue)
    return (await _source_outputs(session, source.id))[0]


@router.delete("/{source_id}", response_model=JobOut, status_code=202)
async def delete_(
    source_id: str,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    job_queue: JobQueue = Depends(get_job_queue),
) -> JobOut:
    from sag_api.core.config import settings

    job = await delete_source(session, source_id, upload_dir=settings.upload_dir, job_queue=job_queue)
    return JobOut.model_validate(job)


@router.get("/{source_id}/chunks/{chunk_id}")
async def get_chunk(
    source_id: str,
    chunk_id: str,
    _user: User = Depends(get_current_user_or_connector),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
    request: Request = None,
    image_url: str | None = None,
) -> dict:
    """读取原文分块，可指定本块内同一发布版本的图片。"""
    source = await get_source(session, source_id)
    connector = request is not None and request.state.auth_kind == "connector"
    chunk, target = await citation_chunk(
        session, source, chunk_id, engine_manager, citation_for_formulas_only=not connector and image_url is None,
    )
    payload = chunk.model_dump()
    if connector and target:
        payload["citation"] = target.descriptor().model_dump()
    if image_url is not None:
        payload["content"], payload["image_url"] = await image_chunk_content(
            session, source, engine_manager, chunk, target, image_url,
        )
    else:
        payload["content"] = rewrite_api_image_links(chunk.content, source.id, chunk.publication_id)
        if not connector and target and target.document.has_publication and (labels := formula_labels(chunk.content)):
            payload["formulas"] = {"labels": labels, "revision": target.descriptor().revision}
    return {**payload, "source_id": source.id, "source_name": source.name}


@router.get("/{source_id}/chunks/{chunk_id}/formula-image", response_class=Response)
async def get_formula_image(
    source_id: str, chunk_id: str, index: int = Query(ge=1),
    revision: str | None = Query(default=None, pattern=r"^[a-f0-9]{64}$"),
    _user: User = Depends(get_current_user_or_connector),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
):
    """按原文分块内的独立公式序号（从 1 开始）读取一张 MinerU 截图。"""
    image = await read_formula_image(
        session, await get_source(session, source_id), engine_manager, chunk_id, index, revision=revision,
    )
    return Response(image.data, media_type=image.media_type, headers={
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
    })


async def _connector_only(request: Request, _user: User = Depends(get_current_user_or_connector)) -> None:
    if request.state.auth_kind != "connector":
        raise ForbiddenError("仅 DSH 连接器可访问引用预览")


async def _preview(
    session: AsyncSession, source_id: str, engine: EngineManager, response: Response,
    revision: str, view: PreviewView, *, chunk_id: str | None = None, document_id: str | None = None,
):
    result = await citation_preview(
        session, await get_source(session, source_id), engine, revision=revision, view=view,
        chunk_id=chunk_id, document_id=document_id,
    )
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if isinstance(result, Path):
        return FileResponse(long_path(result), media_type="application/pdf", headers=headers)
    response.headers.update(headers)
    return result


_PREVIEW_RESPONSES = {200: {"content": {"application/pdf": {"schema": {"type": "string", "format": "binary"}}}}}


@router.get(
    "/{source_id}/chunks/{chunk_id}/preview", response_model=CitationPreview, responses=_PREVIEW_RESPONSES,
    dependencies=[Depends(_connector_only)],
)
async def preview_chunk(
    source_id: str, chunk_id: str, response: Response,
    revision: str = Query(pattern=r"^[a-f0-9]{64}$"),
    view: PreviewView = "markdown",
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
):
    """读取引用分块所属版本的全文和位置，或按需查看原始 PDF。"""
    return await _preview(session, source_id, engine_manager, response, revision, view, chunk_id=chunk_id)


@router.get(
    "/{source_id}/documents/{document_id}/citation-preview", response_model=CitationPreview,
    responses=_PREVIEW_RESPONSES, dependencies=[Depends(_connector_only)],
)
async def preview_document_citation(
    source_id: str, document_id: str, response: Response,
    revision: str = Query(pattern=r"^[a-f0-9]{64}$"),
    view: PreviewView = "markdown",
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
):
    """仅命中图片时使用同一发布版本的文档级预览。"""
    return await _preview(session, source_id, engine_manager, response, revision, view, document_id=document_id)


@router.get("/{source_id}/assets/{assets_dir}/images/{image_path:path}")
async def get_source_asset_image(
    source_id: str,
    assets_dir: str,
    image_path: str,
    publication: str | None = None,
    _user: User = Depends(get_current_user_or_connector),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
):
    """读取文档解析缓存目录（*.assets/images/*）中的图片资源。"""
    from sag_api.core.config import settings
    from sag_api.services.document_service import published_asset_image

    source = await get_source(session, source_id)
    path = await published_asset_image(
        session, source, publication, assets_dir, image_path,
        upload_dir=settings.upload_dir, engine_manager=engine_manager,
    )
    if path is None:
        raise NotFoundError("图片资源不存在")
    media_type = _ASSET_MIME_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")
    return FileResponse(
        long_path(path),
        media_type=media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-cache",
        },
    )


@router.get("/{source_id}/mcp")
async def mcp_descriptor(
    source_id: str,
    request: Request,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """信源即 MCP：返回把该信源挂进外部宿主（Claude Desktop / Cursor）的连接信息。"""
    source = await get_source(session, source_id)
    base = str(request.base_url).rstrip("/")
    return {
        "source_id": source.id,
        "source_name": source.name,
        "tools": list(MCP_TOOL_NAMES),
        "tool_details": list(MCP_TOOL_DETAILS),
        "http": {
            "transport": "streamable-http",
            "url": f"{base}/mcp/?source_id={source.id}",
            "headers": {"Authorization": "Bearer <SAG_TOKEN>"},
            "note": (
                "在支持 Streamable HTTP MCP 的宿主中填此 URL；"
                "Dify 配置可使用 transport=streamable_http，并在 Authorization 头携带 Bearer <token>。"
            ),
        },
        "stdio": {
            "command": "python",
            "args": ["-m", "sag_api.mcp.server"],
            "env": {"SAG_MCP_SOURCE_ID": source.id},
            "note": "面向仅支持 stdio 的宿主；需在 apps/api 的 Python 环境下运行。",
        },
    }


@router.post("/{source_id}/sync", response_model=JobOut)
async def sync(
    source_id: str,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    job_queue: JobQueue = Depends(get_job_queue),
) -> JobOut:
    job = await sync_source(session, source_id, job_queue=job_queue)
    return JobOut.model_validate(job)
