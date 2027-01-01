from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypedDict

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from sag_api.core.attachments import MAX_UPLOAD_MB, attachment_path, media_type_for_extension
from sag_api.core.config import Settings, settings
from sag_api.core.db import SessionLocal, get_session
from sag_api.core.deps import (
    get_current_user,
    get_current_user_or_connector,
    get_engine_manager,
    get_llm,
)
from sag_api.core.error_taxonomy import ErrorCode
from sag_api.core.errors import ApiError, ForbiddenError, PayloadTooLargeError, ValidationError
from sag_api.core.logging import get_logger
from sag_api.db.models import Source, User
from sag_api.generation import LLMClient
from sag_api.sag import EngineManager, RetrievedSection, SearchOutcome
from sag_api.sag.image_vectors import is_image_embedding_enabled
from sag_api.sag.query_adapters import share_query_embedding
from sag_api.schemas.insight import EntityOut, GraphRelationOut
from sag_api.schemas.search import (
    ConnectorImageSearchRequest,
    EvalCompareRequest,
    EvalCompareResponse,
    EvalJudgeOut,
    EvalStrategyResultOut,
    GlobalSearchRequest,
    ImageHitOut,
    SearchEventOut,
    SearchRequest,
    SearchResponse,
    SearchSourceHitOut,
    SectionOut,
)
from sag_api.services import chat_image_retrieval, image_retrieval
from sag_api.services.citation_preview import attach_citations
from sag_api.services.eval.llm_judge import judge_pairwise
from sag_api.services.image_retrieval import ImageQuery, ImageRecall, recall_images
from sag_api.services.retrieval_service import (
    DocumentSourceScope,
    EventScoreMap,
    PublicationCheck,
    PublicationSnapshot,
    event_scores_from_evidence,
    filter_images_by_publication,
    publication_snapshot,
    published_document_inputs,
    recall_event_scores,
    retrieve_relevant_sections,
    stream_synthesize_search_answer,
    synthesize_search_answer,
)
from sag_api.services.source_service import get_source, search_source_candidates

router = APIRouter(prefix="/sources/{source_id}/search", tags=["search"])
global_router = APIRouter(prefix="/search", tags=["search"])
log = get_logger("search")


class _EventGraphFields(TypedDict):
    events: list[SearchEventOut]
    entities: list[EntityOut]
    relations: list[GraphRelationOut]


def _source_hits(events: list[SearchEventOut]) -> list[SearchSourceHitOut]:
    def utc(value: datetime) -> datetime:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    grouped: dict[str, dict] = {}
    seen: set[tuple[str, str]] = set()
    for event in events:
        if not event.source_id:
            continue
        key = (event.source_id, event.id)
        if key in seen:
            continue
        seen.add(key)
        item = grouped.setdefault(
            event.source_id,
            {
                "source_id": event.source_id,
                "source_name": event.source_name,
                "event_hits": 0,
                "max_score": 0.0,
                "latest_event_time": None,
            },
        )
        item["event_hits"] += 1
        item["max_score"] = max(float(item["max_score"]), float(event.score or 0.0))
        if event.start_time is not None:
            event_time = utc(event.start_time)
            if item["latest_event_time"] is None or event_time > item["latest_event_time"]:
                item["latest_event_time"] = event_time
    ranked = sorted(
        grouped.values(),
        key=lambda item: (
            -int(item["event_hits"]),
            -float(item["max_score"]),
            -(item["latest_event_time"].timestamp() if item["latest_event_time"] else 0.0),
            str(item["source_id"]),
        ),
    )
    return [SearchSourceHitOut(**item) for item in ranked]


async def _event_graph_fields(
    engine_manager: EngineManager,
    sections: list[RetrievedSection],
    sources_by_config: dict[str, Source],
    *,
    event_scores: EventScoreMap | None = None,
    evidence_events_only: bool = False,
) -> _EventGraphFields:
    event_scores = event_scores or {}
    if not sections and not event_scores:
        return {"events": [], "entities": [], "relations": []}
    published = await published_document_inputs(list(sources_by_config.values()))
    graph = await engine_manager.graph_for_sections(
        [] if evidence_events_only else sections,
        sources_by_config,
        source_ids_by_config=published,
        event_limit=max(1, len(sections), len(event_scores)),
        event_scores=event_scores,
    )
    current = await published_document_inputs(list(sources_by_config.values()))
    if published != current and any(
        event.source_id not in current.get(event.source_config_id, ()) for event in graph.events
    ):
        return {"events": [], "entities": [], "relations": []}
    if evidence_events_only:
        # Different scoring channels are not comparable. Follow the evidence
        # order instead of letting graph hydration sort their numeric scores.
        event_order = {key: index for index, key in enumerate(event_scores)}
        graph.events.sort(key=lambda event: event_order[(event.source_config_id, event.id)])
    events = []
    for event in graph.events:
        source = sources_by_config.get(event.source_config_id)
        events.append(
            SearchEventOut(
                id=event.id,
                publication_id=event.source_id,
                source_id=source.id if source else None,
                source_name=source.name if source else None,
                title=event.title,
                summary=event.summary,
                category=event.category,
                rank=event.rank,
                parent_id=event.parent_id,
                chunk_id=event.chunk_id,
                start_time=event.start_time,
                score=event.score,
            )
        )
    return {
        "events": events,
        "entities": [EntityOut(**entity.model_dump()) for entity in graph.entities],
        "relations": [
            GraphRelationOut(
                source_id=association.event_id,
                source_kind="event",
                target_id=association.entity_id,
                target_kind="entity",
                kind="mentions",
                weight=association.weight,
                description=association.description,
            )
            for association in graph.associations
        ],
    }


async def _recall_images(
    engine_manager: EngineManager,
    sources: list[Source],
    *,
    query: str,
    image_attachment_id: str | None,
    top_k: int,
    publications: DocumentSourceScope,
    image_file: str | None = None,
) -> ImageRecall | None:
    """独立图片召回通道（不与文本分数混排）；同时支持纯文搜图、图搜图与图文融合。"""
    configuration = getattr(engine_manager, "settings", settings)
    if image_attachment_id or image_file:
        if not is_image_embedding_enabled(configuration):
            raise ValidationError("当前 Embedding 模型不支持以图搜图/图搜文，请配置 qwen3-vl-embedding")
        if image_attachment_id:
            image_file = attachment_path(image_attachment_id.strip())
        if image_file is None:
            raise ValidationError("图片附件不存在或已失效")
    elif top_k <= 0 or not is_image_embedding_enabled(configuration):
        return None

    request = ImageQuery(
        text=query,
        image_path=image_file,
        publications_by_source={s.id: publications.get(s.sag_source_config_id, ()) for s in sources},
        top_k=max(6, top_k) if image_file and top_k else top_k,
        generation=getattr(configuration, "active_vector_generation", None),
    )
    if image_file and not any(request.publications_by_source.values()):
        return ImageRecall(request, error="no_publications")
    result = await recall_images(configuration, request, strict=image_file is not None)
    result.hits = filter_images_by_publication(result.hits, sources, publications)
    return result


async def _search_images(
    engine_manager: EngineManager, sources: list[Source], published: DocumentSourceScope,
    sections: list[RetrievedSection], result: ImageRecall, limit: int,
) -> list[ImageHitOut]:
    """Keep the text-only side channel cheap. Verify uploaded images before truncating."""
    hits = result.hits
    evidence = {}
    if result.query.image_path:
        recall = chat_image_retrieval.combine_image_routes(
            replace(result.query, top_k=limit), [(result, 0)], for_chat=False,
        )
        items = await chat_image_retrieval.resolve_image_candidates(
            engine_manager, sources, recall, sections, published=published, limit=limit, for_chat=False,
        )
        evidence = {item.hit: item for item in items}
        hits = list(evidence)
    names = {source.id: source.name for source in sources}
    images = []
    for hit in hits[:limit]:
        item = evidence.get(hit)
        section = item.section if item and item.status == "chunk" else None
        # Search cards also use the heading as a label when the caption is empty.
        disputed = item and (item.caption.conflicts or item.status == "ambiguous")
        images.append(ImageHitOut(
            id=hit.id, source_id=hit.source_id, source_name=names.get(hit.source_id),
            document_id=hit.document_id, publication_id=hit.publication_id, image_url=hit.image_url,
            caption=f"{item.caption.title} {item.caption.panel}".strip() if item else hit.caption,
            heading="" if disputed else hit.heading or (section.heading if section else ""), score=hit.score,
            chunk_id=section.chunk_id if section else None, match_kind=item.match_kind if item else None,
            context_status=item.status if item else None, reason=item.reason if item else None,
        ))
    return images


async def _multimodal_search_outcome(
    engine_manager: EngineManager,
    sources: list[Source],
    body: SearchRequest | ConnectorImageSearchRequest,
    query_vector: list[float],
    published: dict[str, tuple[str, ...]],
    strategy: str,
) -> SearchOutcome:
    configuration = getattr(engine_manager, "settings", settings)
    outcome = await engine_manager.search_chunk_vectors_by_vector(
        [(source.sag_source_config_id, source) for source in sources],
        query_vector,
        query_label=body.query,
        top_k=body.top_k or configuration.search_top_k,
        requested_sources=len(sources),
        source_ids_by_config=published,
    )
    return outcome.model_copy(update={"stats": {
        **outcome.stats,
        "requested_strategy": strategy,
        "effective_strategy": "multimodal-vector",
        "multimodal_fallback_used": False,
    }})


async def _retrieve_search_evidence(
    engine_manager: EngineManager,
    sources: list[Source],
    body: SearchRequest | ConnectorImageSearchRequest,
    *,
    multimodal_vector: list[float] | None = None,
) -> tuple[SearchOutcome, EventScoreMap, bool]:
    configuration = getattr(engine_manager, "settings", settings)
    strategy = body.strategy or configuration.search_strategy

    if not body.query.strip():
        if multimodal_vector is not None:
            published = await published_document_inputs(sources)
            outcome = await _multimodal_search_outcome(
                engine_manager, sources, body, multimodal_vector, published, strategy,
            )
        else:
            outcome = SearchOutcome(query="", sections=[], stats={
                "candidates": 0,
                "requested_strategy": strategy,
                "effective_strategy": "multimodal-vector",
                "multimodal_fallback_used": False,
            })
        return outcome, {}, False

    retrieval = retrieve_relevant_sections(
        engine_manager,
        sources,
        body.query,
        strategy=strategy,
        top_k=body.top_k,
        include_ranked_candidates=isinstance(body, SearchRequest) and body.include_ranked_candidates,
    )
    if strategy == "multi_jev":
        outcome = await retrieval
        event_scores = event_scores_from_evidence(outcome.sections)
        is_jev = True
    else:
        with share_query_embedding(body.query, enabled=strategy in {"vector", "multi_es_fast"}):
            outcome, event_scores = await asyncio.gather(
                retrieval,
                recall_event_scores(
                    engine_manager,
                    body.query,
                    {source.sag_source_config_id: source for source in sources},
                    limit=body.top_k,
                ),
            )
        is_jev = False

    if multimodal_vector is not None and not outcome.sections:
        published = await published_document_inputs(sources)
        fallback = await _multimodal_search_outcome(
            engine_manager, sources, body, multimodal_vector, published, strategy,
        )
        if fallback.sections:
            return fallback.model_copy(update={"stats": {
                **fallback.stats,
                "multimodal_fallback_used": True,
                "chunk_recall": "multimodal-vector-fallback",
            }}), event_scores, False
    return outcome, event_scores, is_jev


@dataclass(frozen=True, slots=True)
class _SearchScope:
    configuration: Settings
    generation: str | None
    published: PublicationSnapshot
    include_hidden: bool
    has_image: bool

    async def image_problem(self, sections: list[RetrievedSection], response: SearchResponse) -> str | None:
        # The snapshot already checks every component of the citation revision,
        # including partition and publish operation. Resolve descriptors only once.
        hits = (*response.sections, *response.images)
        if any(hit.citation is None for hit in hits):
            async with SessionLocal() as session:
                await attach_citations(session, sections, response)
            if any(hit.citation is None for hit in hits):
                return "publication_changed"
        if self.generation != self.configuration.active_vector_generation:
            return "generation_changed"
        return None


@dataclass(slots=True)
class _PreparedGlobalSearch:
    sources: list[Source]
    outcome: SearchOutcome
    response: SearchResponse
    scope: _SearchScope | None = None

    @property
    def summary_query(self) -> str:
        image_result = self.response.stats.get("image_error") or (self.scope and self.response.images)
        if not self.outcome.sections and image_result:
            return ""
        return self.outcome.query

    async def recheck(
        self, *, initial: bool = False, check: PublicationCheck | None = None, writer: AsyncSession | None = None,
    ) -> bool:
        if self.scope is None:
            return True
        if not self.sources:
            return False
        if writer is not None:
            valid = await self.scope.published.lock_evidence(
                writer, self.outcome.sections, include_hidden=self.scope.include_hidden,
            )
        elif check is not None:
            valid = await check()
        else:
            current = await publication_snapshot(self.sources, include_hidden=self.scope.include_hidden)
            original = self.scope.published
            # Retrieval combines independent reads. Once their result is fixed,
            # publishing a new document cannot invalidate the existing evidence.
            valid = original == current if initial else original.remains_current(current)
            text_only = not (
                self.scope.has_image or self.response.images or self.response.stats.get("ranked_candidates")
            )
            if not valid and text_only:
                by_source = {source.id: source.sag_source_config_id for source in self.sources}
                valid = original.text_evidence_current(
                    current, self.outcome.sections,
                    {(by_source.get(event.source_id or ""), event.publication_id) for event in self.response.events},
                )
        reason = None
        if not valid:
            reason = "publication_changed"
        elif self.scope.has_image:
            reason = await self.scope.image_problem(self.outcome.sections, self.response)
        if not reason:
            return True
        self.sources = []
        self.outcome = SearchOutcome(query=self.response.query, sections=[])
        stats = {"image_error": reason} if self.scope.has_image else {}
        self.response = SearchResponse(query=self.response.query, sections=[], stats=stats)
        return False


async def _prepare_global_search(
    session: AsyncSession,
    engine_manager: EngineManager,
    body: GlobalSearchRequest | ConnectorImageSearchRequest,
    *,
    image_file: str | None = None,
) -> _PreparedGlobalSearch:
    sources = await search_source_candidates(session, body.source_ids)
    return await _prepare_search(session, engine_manager, body, sources, image_file=image_file)


async def _prepare_search(
    session: AsyncSession, engine_manager: EngineManager, body: SearchRequest | ConnectorImageSearchRequest,
    sources: list[Source], *, image_file: str | None = None,
) -> _PreparedGlobalSearch:
    # Retrieval and answer generation can be long-running. End the read-only
    # transaction as soon as source identity has been materialized so an SSE
    # request never occupies a pooled database connection while waiting on the
    # engine or model. SessionLocal uses expire_on_commit=False.
    await session.commit()
    attachment_id = body.image_attachment_id if isinstance(body, SearchRequest) else None
    has_image = bool(attachment_id or image_file)
    if not sources:
        outcome = SearchOutcome(query=body.query, sections=[], stats={"sources": 0})
        if has_image:
            outcome.stats["image_error"] = "no_publications"
        return _PreparedGlobalSearch(
            sources=[],
            outcome=outcome,
            response=SearchResponse(query=body.query, sections=[], stats=outcome.stats),
        )

    refs = {source.sag_source_config_id: source for source in sources}
    snapshot = await publication_snapshot(sources)
    published = snapshot.inputs
    configuration = getattr(engine_manager, "settings", settings)
    single_source = not isinstance(body, (GlobalSearchRequest, ConnectorImageSearchRequest))
    scope = _SearchScope(
        configuration, getattr(configuration, "active_vector_generation", None), snapshot,
        include_hidden=single_source or bool(body.source_ids), has_image=has_image,
    )
    images = _recall_images(
        engine_manager, sources, query=body.query, image_attachment_id=attachment_id,
        top_k=body.image_top_k, publications=published, image_file=image_file,
    )
    if has_image:
        result = await images
        outcome, event_scores, is_jev = await _retrieve_search_evidence(
            engine_manager, sources, body, multimodal_vector=result.vector if result else None,
        )
    else:
        (outcome, event_scores, is_jev), result = await asyncio.gather(
            _retrieve_search_evidence(engine_manager, sources, body), images,
        )
    if single_source:
        for section in outcome.sections:
            section.source_config_id = section.source_config_id or sources[0].sag_source_config_id
    graph_fields = await _event_graph_fields(
        engine_manager,
        outcome.sections,
        refs,
        event_scores=event_scores,
        evidence_events_only=is_jev,
    )
    image_hits = []
    if result and result.hits and body.image_top_k:
        image_hits = await _search_images(
            engine_manager, sources, published, outcome.sections, result, body.image_top_k,
        )
    stats = {
        **outcome.stats,
        "event_candidates": len(event_scores),
        "event_hits": len(graph_fields["events"]),
        "event_recall": "ranked_evidence" if is_jev else "vector+chunk" if event_scores else "chunk",
    }
    if has_image and result:
        error = result.error
        if not error and body.image_top_k and not any(
            hit.match_kind in image_retrieval.VISUAL_MATCHES for hit in image_hits
        ):
            error = await image_retrieval.image_index_problem(
                configuration, result.query.publications_by_source, has_hits=bool(result.hits),
            )
        if error:
            stats["image_error"] = error

    from sag_api.parsing.mineru_artifacts import rewrite_api_image_links

    rewritten_sections = []
    section_outputs = []
    for section in outcome.sections:
        source = refs.get(section.source_config_id or "")
        rewritten = (
            section.model_copy(
                update={"content": rewrite_api_image_links(section.content, source.id, section.source_id)}
            )
            if source and section.content
            else section
        )
        rewritten_sections.append(rewritten)
        section_outputs.append(
            SectionOut(
                **{
                    **rewritten.model_dump(),
                    "source_id": source.id if source else None,
                },
                source_name=source.name if source else None,
            )
        )
    outcome = outcome.model_copy(update={"sections": rewritten_sections})

    prepared = _PreparedGlobalSearch(
        sources=sources,
        outcome=outcome,
        scope=scope,
        response=SearchResponse(
            query=outcome.query,
            sections=section_outputs,
            images=image_hits,
            **graph_fields,
            source_hits=_source_hits(graph_fields["events"]),
            stats=stats,
        ),
    )
    await prepared.recheck(initial=True)
    return prepared


async def _complete_global_search(
    session: AsyncSession,
    user: User,
    body: GlobalSearchRequest,
    prepared: _PreparedGlobalSearch,
    summary: str,
) -> SearchResponse:
    if not await prepared.recheck():
        return prepared.response
    exploration_id = None
    if body.save_exploration and prepared.sources:
        from sag_api.services.universe_service import save_exploration

        response = prepared.response
        section_refs = [
            {
                "n": index,
                "chunk_id": item.chunk_id,
                "heading": item.heading,
                "score": item.score,
                "source_id": item.source_id,
                "source_name": item.source_name,
            }
            for index, item in enumerate(response.sections, 1)
        ]
        saved = await save_exploration(
            session,
            user_id=user.id,
            query=prepared.outcome.query,
            source_ids=[source.id for source in prepared.sources],
            summary=summary,
            events=[item.model_dump(mode="json") for item in response.events],
            entities=[item.model_dump(mode="json") for item in response.entities],
            relations=[item.model_dump(mode="json") for item in response.relations],
            evidence=section_refs,
            validate=lambda: prepared.recheck(writer=session),
        )
        if saved is None:
            return prepared.response
        exploration_id = saved[0].id
        # save_exploration refreshes its rows after committing. Release that read
        # transaction before rechecking the publication in a fresh session.
        await session.commit()
        if not await prepared.recheck():
            return prepared.response

    return prepared.response.model_copy(update={"summary": summary, "exploration_id": exploration_id})


def _sse(event: str, payload: dict) -> dict[str, str]:
    return {"event": event, "data": json.dumps(payload, ensure_ascii=False)}


@router.post("", response_model=SearchResponse)
async def search(
    source_id: str,
    body: SearchRequest,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
    llm: LLMClient = Depends(get_llm),
) -> SearchResponse:
    source = await get_source(session, source_id)
    prepared = await _prepare_search(session, engine_manager, body, [source])
    summary = await synthesize_search_answer(prepared.summary_query, prepared.outcome.sections, llm=llm)
    if not await prepared.recheck():
        return prepared.response
    return prepared.response.model_copy(update={"summary": summary})


@global_router.post("", response_model=SearchResponse)
async def global_search(
    request: Request,
    body: GlobalSearchRequest,
    _user: User = Depends(get_current_user_or_connector),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
    llm: LLMClient = Depends(get_llm),
) -> SearchResponse:
    """全局搜索；connector 只返回结构化证据，JWT 可生成摘要并保存探索。"""
    if request.state.auth_kind == "connector" and body.image_attachment_id:
        raise ForbiddenError("连接器图片搜索只允许本次请求上传的图片")
    prepared = await _prepare_global_search(session, engine_manager, body)
    if request.state.auth_kind == "connector":
        await attach_citations(session, prepared.outcome.sections, prepared.response)
        await session.commit()
        await prepared.recheck()
        return prepared.response.model_copy(
            update={"summary": "", "exploration_id": None},
        )
    summary = await synthesize_search_answer(
        prepared.summary_query,
        prepared.outcome.sections,
        llm=llm,
    )
    return await _complete_global_search(
        session,
        _user,
        body,
        prepared,
        summary,
    )


_IMAGE_BYTES = MAX_UPLOAD_MB * 1024 * 1024
_FORM_BYTES = _IMAGE_BYTES + 128 * 1024


def _validate_connector_image(data: bytes, media_type: str) -> None:
    from PIL import Image

    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF")) as image:
            if Image.MIME.get(image.format) != media_type:
                raise ValidationError("图片格式与声明不一致")
            if image.width * image.height > 8 * 1024 * 1024 or getattr(image, "is_animated", False):
                raise ValidationError("仅支持不超过 8 百万像素的静态图片")
            image.load()
    except (OSError, Image.DecompressionBombError, ValueError, SyntaxError) as error:
        raise ValidationError("无法解码上传的图片") from error


async def _connector_image_form(request: Request) -> tuple[ConnectorImageSearchRequest, str, bytes]:
    # Parse only after authenticating the connector. Bound the stream itself,
    # including chunked uploads, before the multipart parser can spool files.
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
        raise ValidationError("请使用 multipart/form-data 上传一张图片")

    async def bounded_body():
        received = 0
        async for chunk in request.stream():
            received += len(chunk)
            if received > _FORM_BYTES:
                raise PayloadTooLargeError("图片搜索请求过大")
            yield chunk

    parser = MultiPartParser(request.headers, bounded_body(), max_files=1, max_fields=5, max_part_size=64 * 1024)
    parser.spool_max_size = _FORM_BYTES
    try:
        form = await parser.parse()
    except (MultiPartException, ValueError) as error:
        raise ValidationError("图片搜索表单无效") from error
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile) or len(form) != len(form.multi_items()):
            raise ValidationError("请仅上传一张图片，且不要重复传参")
        suffix = Path(file.filename or "").suffix.lower()
        media_type = media_type_for_extension(suffix)
        if not media_type or file.content_type != media_type:
            raise ValidationError("请上传 PNG、JPEG、WebP 或 GIF 图片")
        try:
            body = ConnectorImageSearchRequest.model_validate({k: v for k, v in form.items() if k != "file"})
        except ValueError as error:
            raise ValidationError("图片检索参数无效") from error
        data = await file.read(_IMAGE_BYTES + 1)
        if len(data) > _IMAGE_BYTES:
            raise PayloadTooLargeError(f"图片过大（上限 {MAX_UPLOAD_MB}MB）")
    finally:
        await form.close()
    await asyncio.to_thread(_validate_connector_image, data, media_type)
    return body, suffix, data


@global_router.post("/image", response_model=SearchResponse)
async def connector_image_search(
    request: Request,
    _user: User = Depends(get_current_user_or_connector),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
) -> SearchResponse | Response:
    """Search one connector upload without creating an attachment, summary or exploration."""
    if request.state.auth_kind != "connector":
        raise ForbiddenError("仅允许本地连接器使用一次性图片搜索")
    if not is_image_embedding_enabled(getattr(engine_manager, "settings", settings)):
        raise ValidationError("当前模型未启用图片搜索")
    await session.commit()
    try:
        body, suffix, data = await _connector_image_form(request)
    except ClientDisconnect:
        return Response(status_code=499)
    with TemporaryDirectory(prefix="sag-dsh-search-") as folder:
        path = Path(folder) / f"query{suffix}"
        path.write_bytes(data)
        # Plain HTTP handlers are not automatically cancelled on disconnect.
        # Drain the search task before removing its input, also on caller cancellation.
        search_task = asyncio.create_task(_prepare_global_search(session, engine_manager, body, image_file=str(path)))
        disconnect = asyncio.create_task(request.receive())
        try:
            done, _ = await asyncio.wait((search_task, disconnect), return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done and disconnect.result()["type"] == "http.disconnect":
                return Response(status_code=499)
            prepared = await search_task
        finally:
            disconnect.cancel()
            search_task.cancel()
            await asyncio.gather(search_task, disconnect, return_exceptions=True)
    return prepared.response


@global_router.post("/stream")
async def global_search_stream(
    body: GlobalSearchRequest,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
    llm: LLMClient = Depends(get_llm),
) -> EventSourceResponse:
    """Stream a grounded summary after returning the stable retrieval result."""

    async def event_gen():
        try:
            # Run retrieval inside the response task: EventSourceResponse can
            # send keep-alive pings immediately and cancel this work as soon as
            # the browser starts a newer search or disconnects.
            prepared = await _prepare_global_search(session, engine_manager, body)
            yield _sse("result", prepared.response.model_dump(mode="json"))
            if prepared.outcome.sections and not await prepared.recheck():
                yield _sse("completed", prepared.response.model_dump(mode="json"))
                return
            summary = ""
            check = None
            if prepared.scope and prepared.outcome.sections:
                check = prepared.scope.published.stream_check(
                    prepared.outcome.sections, include_hidden=prepared.scope.include_hidden,
                )
            updates = stream_synthesize_search_answer(
                prepared.summary_query,
                prepared.outcome.sections,
                llm=llm,
            )
            async with aclosing(updates):
                async for update in updates:
                    if update.kind == "delta":
                        if not await prepared.recheck(check=check):
                            break
                        yield _sse("summary.delta", {"delta": update.text})
                    else:
                        summary = update.text

            completed = await _complete_global_search(
                session,
                user,
                body,
                prepared,
                summary,
            )
            yield _sse("completed", completed.model_dump(mode="json"))
        except asyncio.CancelledError:
            # Client disconnect/new search cancellation must stop the upstream
            # model stream, not be reported as a failed search.
            raise
        except ApiError as error:
            log.error("搜索流异常终止", extra={"error_code": error.code, "failure": error})
            yield _sse("error", error.to_envelope()["error"])
        except Exception as error:  # noqa: BLE001
            log.exception("搜索流未处理异常：%s", error, extra={"error_code": ErrorCode.STREAM_ERROR})
            yield _sse(
                "error",
                {"code": ErrorCode.STREAM_ERROR, "message": "搜索生成意外中断"},
            )

    return EventSourceResponse(
        event_gen(),
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _run_one_strategy(
    engine_manager: EngineManager,
    sources: list[Source],
    query: str,
    strategy: str,
    top_k: int | None,
    source_refs: dict[str, Source],
    include_ranked_candidates: bool = False,
) -> EvalStrategyResultOut:
    """一次跑一个策略,任何失败都吸掉转成 error 字段,不让 gather 把整个对比搞崩。"""
    try:
        outcome = await retrieve_relevant_sections(
            engine_manager,
            sources,
            query,
            strategy=strategy,
            top_k=top_k,
            include_ranked_candidates=include_ranked_candidates,
        )
    except Exception as error:  # noqa: BLE001
        log.warning("eval-compare 策略 %s 失败:%s", strategy, error)
        return EvalStrategyResultOut(
            strategy=strategy,  # type: ignore[arg-type]
            sections=[],
            stats={},
            error=getattr(error, "message", None) or str(error),
        )
    section_outputs: list[SectionOut] = []
    for section in outcome.sections:
        source = source_refs.get(section.source_config_id or "")
        section_outputs.append(
            SectionOut(
                **{
                    **section.model_dump(),
                    "source_id": source.id if source else section.source_id,
                },
                source_name=source.name if source else None,
            )
        )
    return EvalStrategyResultOut(
        strategy=strategy,  # type: ignore[arg-type]
        sections=section_outputs,
        stats=dict(outcome.stats),
    )


@global_router.post("/eval-compare", response_model=EvalCompareResponse)
async def eval_compare(
    body: EvalCompareRequest,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
    llm: LLMClient = Depends(get_llm),
) -> EvalCompareResponse:
    """把同一 query 在多个策略下各跑一次,可选让 LLM pairwise 打分。

    - 策略里如包含当前 provider 不支持的能力,该策略结果会带 error,不影响其它策略。
    - Judge 只在 settings.eval_llm_judge_enabled 与 body.judge 同时为真且 LLM 已配置时生效。
    """
    # 去重同时保留客户端给的顺序。
    ordered_strategies: list[str] = []
    seen: set[str] = set()
    for strategy in body.strategies:
        if strategy not in seen:
            seen.add(strategy)
            ordered_strategies.append(strategy)
    if len(ordered_strategies) < 2:
        raise ValidationError("eval-compare 至少需要两个不同策略")

    sources = await search_source_candidates(session, body.source_ids)
    await session.commit()  # 释放 DB 连接;检索阶段可能长跑

    source_refs = {source.sag_source_config_id: source for source in sources}
    if not sources:
        empty_results = [
            EvalStrategyResultOut(
                strategy=strategy,  # type: ignore[arg-type]
                sections=[],
                stats={"sources": 0},
            )
            for strategy in ordered_strategies
        ]
        return EvalCompareResponse(
            query=body.query,
            results=empty_results,
            judges=[],
            judge_enabled=False,
            judge_reason="没有可检索的信源",
        )

    results = await asyncio.gather(
        *(
            _run_one_strategy(
                engine_manager,
                sources,
                body.query,
                strategy,
                body.top_k,
                source_refs,
                body.include_ranked_candidates,
            )
            for strategy in ordered_strategies
        )
    )

    # Pairwise judge:两两比,含 error 的一侧直接跳过。
    judge_enabled = bool(
        body.judge and settings.eval_llm_judge_enabled and llm.configured,
    )
    judge_reason: str | None = None
    if not judge_enabled:
        if not body.judge:
            judge_reason = "本次请求关闭了 judge"
        elif not settings.eval_llm_judge_enabled:
            judge_reason = "后台已关闭 eval_llm_judge_enabled"
        elif not llm.configured:
            judge_reason = "LLM 未配置,无法执行 judge"

    judges: list[EvalJudgeOut] = []
    if judge_enabled:
        raw_by_strategy = {result.strategy: result for result in results if result.error is None}
        pairs: list[tuple[str, str]] = []
        for a_index, a in enumerate(ordered_strategies):
            for b in ordered_strategies[a_index + 1 :]:
                if a in raw_by_strategy and b in raw_by_strategy:
                    pairs.append((a, b))

        async def one_pair(a: str, b: str) -> EvalJudgeOut | None:
            a_sections = [RetrievedSection(**section.model_dump()) for section in raw_by_strategy[a].sections]
            b_sections = [RetrievedSection(**section.model_dump()) for section in raw_by_strategy[b].sections]
            verdict = await judge_pairwise(
                llm,
                body.query,
                a,
                a_sections,
                b,
                b_sections,
            )
            if verdict is None:
                return None
            return EvalJudgeOut(
                a_strategy=a,  # type: ignore[arg-type]
                b_strategy=b,  # type: ignore[arg-type]
                winner=verdict.winner,
                reason=verdict.reason,
            )

        pair_verdicts = await asyncio.gather(*(one_pair(a, b) for a, b in pairs))
        judges = [verdict for verdict in pair_verdicts if verdict is not None]
        if pairs and not judges:
            judge_reason = "所有 pairwise judge 都失败,已回退空结果"

    return EvalCompareResponse(
        query=body.query,
        results=list(results),
        judges=judges,
        judge_enabled=judge_enabled,
        judge_reason=judge_reason,
    )
