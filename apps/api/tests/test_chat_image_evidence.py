"""Keep user-provided image queries and their publication evidence independent of model rewrites."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aimlab.sag.db.models import SourceChunk
from aimlab.sag.exceptions import AIAuthError, AIInvalidRequestError, AITransientError

from sag_agent import ModelChunk, ToolCall
from sag_api.core.db import SessionLocal
from sag_api.db.models import Document
from sag_api.parsing.formulas import display_formulas
from sag_api.parsing.image_captions import FigureCaption, image_captions
from sag_api.sag import RetrievedSection, SearchOutcome, image_vectors
from sag_api.services import agent_service, chat_image_retrieval, image_evidence, image_identity
from sag_api.services.agent_domain import AskPlan
from sag_api.services.agent_tooling import _adapt_tool, _finalize_answer_citations
from sag_api.services.document_image_artifacts import DocumentImageArtifacts
from sag_api.services.image_identity import PixelMatches
from sag_api.services.image_retrieval import ImageQuery, ImageRecall
from sag_api.tools import ToolContext, builtin, registry
from tests.test_document_published_content import publication_body as publication_body

_ASSETS = "test book.assets"
_PATH = "chapter/panel_1.png"
_IMAGE = "![](test%20book.assets/images/chapter/panel_1.png)"
_SECOND = "![](test%20book.assets/images/chapter/panel_2.png)"
_GROUP = f"{_IMAGE}\n\n(a)\n\n{_SECOND}\n\n图 2-1 两类样品\n\n(a) 蓝色样品；(b) 黄色样品"
_RUNTIME = SimpleNamespace(cancellation=SimpleNamespace(raise_if_cancelled=lambda: None))


def test_panel_needs_a_unique_local_marker_and_legend():
    def read(text):
        return image_captions(text, _ASSETS, _PATH)

    assert read(_GROUP) == [FigureCaption("图 2-1 两类样品", "(a) 蓝色样品")]
    assert read(_GROUP.replace("；", " ")) == read(_GROUP)
    assert read(_GROUP.replace("(a) 蓝色", "(b) 蓝色")) == [FigureCaption()]
    assert read(f"{_IMAGE}\n(a)\n{_SECOND}\n图 3-1 单独成图") == [FigureCaption()]
    assert read(_GROUP + "；(a) 绿色样品") == [FigureCaption("图 2-1 两类样品")]
    assert read(_GROUP.replace("(a)\n", "## 另一章\n")) == [FigureCaption()]
    assert read(_GROUP.replace("(a)\n", "无关正文\n")) == [FigureCaption()]
    assert read(_GROUP.replace("chapter/", "another/")) == []
    assert read(_GROUP.replace("book.assets", "different.assets")) == []


async def _switch_embedding(manager, **updates):
    # publication_body already opened a runtime. Use the same reset as a model or generation change in settings.
    await manager.apply_settings(manager.settings.model_copy(update=updates), reset_engines=True)


@pytest.fixture
async def picture(publication_body, monkeypatch):
    manager, source, doc = publication_body
    await _switch_embedding(
        manager, embedding_model="qwen3-vl-embedding", embedding_base_url="https://embedding.invalid/v1",
    )
    hit = image_vectors.ImageSearchHit(
        id="image", source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
        assets_dir=_ASSETS, image_path=_PATH, caption="", heading="样品说明", score=0.81,
        image_url=f"/api/v1/sources/{source.id}/assets/test%20book.assets/images/{_PATH}?publication={doc.sag_source_id}",
    )
    monkeypatch.setattr(image_vectors, "embed_query_vector", AsyncMock(return_value=[1.0, 0.0]))
    monkeypatch.setattr(image_vectors, "search_images", AsyncMock(return_value=[hit]))
    monkeypatch.setattr(image_vectors, "image_index_available", lambda *args: True)

    async def pixels(manager, sources, hits, *args, **kwargs):
        # This fixture supplies index rows, not real files. Keep actual publication validation.
        docs = await image_evidence._published_documents(sources, {h.document_id for h in hits})
        return PixelMatches(invalid={h for h in hits if h.document_id not in docs}, documents=docs)

    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(side_effect=pixels))
    empty = SearchOutcome(query="", sections=[])
    monkeypatch.setattr(manager._search, "search_chunk_vectors_by_vector", AsyncMock(return_value=empty))
    monkeypatch.setattr(builtin, "retrieve_relevant_sections", AsyncMock(return_value=empty))
    monkeypatch.setattr(builtin, "recall_event_scores", AsyncMock(return_value={}))
    ctx = ToolContext(
        engine_manager=manager, sources=[source], original_query="",
        attachments=[{"path": "/private/query.png", "media_type": "image/png"}],
    )
    return ctx, doc, hit


async def _add_chunks(ctx, doc):
    source = ctx.sources[0]
    factory = await ctx.engine_manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as session:
        for rank, (publication, body) in enumerate((
            ("inactive", _GROUP.replace("蓝色", "未发布")),
            (doc.sag_source_id, _GROUP.replace("book.assets", "other.assets").replace("蓝色", "错误")),
            (doc.sag_source_id, _GROUP),
        )):
            session.add(SourceChunk(
                id=f"chunk-{rank}", source_type="ARTICLE", source_id=publication,
                data_source_id=source.sag_source_config_id, content=body, rank=rank,
            ))
        await session.commit()


@pytest.mark.parametrize("change", [None, "hidden", "generation"])
async def test_image_only_first_lookup_ignores_model_guess_and_reuses_original(picture, monkeypatch, change):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({hit})))
    visible = AsyncMock(return_value=ctx.sources)
    monkeypatch.setattr(agent_service, "resolve_sources", visible)
    unrelated = RetrievedSection(
        source_config_id=ctx.sources[0].sag_source_config_id, source_id=doc.sag_source_id,
        chunk_id="neighbour", content="无关章节的相似插图", score=0.75,
    )
    ctx.engine_manager._search.search_chunk_vectors_by_vector.return_value = SearchOutcome(
        query="", sections=[unrelated],
    )
    requests = []

    class Model:
        async def stream_turn(self, request, cancellation):
            requests.append(request)
            if len(requests) <= 2:
                query = "无依据的猜测" if len(requests) == 1 else "样品"
                yield ModelChunk(
                    tool_calls=(ToolCall(id=f"c{len(requests)}", name="search_context", arguments={"query": query}),),
                    finish_reason="tool_calls",
                )
            else:
                if change == "hidden":
                    visible.return_value = []
                elif change == "generation":
                    await _switch_embedding(ctx.engine_manager, active_vector_generation="b" * 32)
                yield ModelChunk(text_delta="蓝色样品 [1]", finish_reason="stop")

    events = [event async for event in agent_service.generate_stream(
        SessionLocal, plan=AskPlan(attachments=ctx.attachments, messages=[{"role": "user", "content": ""}]),
        agent=SimpleNamespace(id="agent", name="Assistant", persona={}, is_default=True), thread_id=None,
        engine_manager=ctx.engine_manager, llm=Model(), tool_registry=registry, knowledge_only=True,
    )]
    assert requests[0].tool_choice == {"type": "function", "function": {"name": "search_context"}}
    assert "解读图片" in requests[0].messages[0].content
    assert "只问出处" not in requests[0].messages[0].content
    image_vectors.embed_query_vector.assert_awaited_once_with(
        ctx.engine_manager.settings, text="", image_path=ctx.image_path,
    )
    image_vectors.search_images.assert_awaited_once()
    assert [call.args[2] for call in builtin.retrieve_relevant_sections.await_args_list] == ["样品"]
    first = requests[1].messages[-1].content
    assert "不要附带背景" not in first and "只给出处" not in first
    assert "](#fig-1)" in first and hit.image_url not in first
    assert "图 2-1 两类样品" in first and "(a) 蓝色样品" in first
    assert not any(text in first for text in ("未发布", "错误", "无相关资料", "无关章节"))
    details = [e.data["payload"]["details"] for e in events if e.type == "tool.completed"]
    # The supplemental search keeps its vector fallback in slot 2, before the image reference.
    assert [d["image_matches"][0]["n"] for d in details] == [1, 3]
    assert [d["retrieval_stats"]["image_evidence_cache_hit"] for d in details] == [False, True]
    assert "score_source" not in details[1]["matches"][0]
    assert details[1]["matches"][1]["score_source"] == "image_reference"
    assert "对应正文 [3]" in requests[2].messages[-1].content
    image_identity.compare_image_pixels.assert_awaited_once()
    assert details[1]["retrieval_stats"]["multimodal_fallback_used"]
    assert [m["chunk_id"] for m in details[1]["matches"]] == ["neighbour", "chunk-2"]
    assert all(d["image_mode"] == "image_only" and d["image_count"] == 1 for d in details)
    assert details[0]["count"] == 1
    assert details[0]["image_matches"][0]["context_status"] == "chunk"
    assert ctx.image_path not in str(details)
    answer = events[-1].data["payload"]
    if change:
        assert "失效" in answer["output"] and not answer["citations"]
        assert answer["image_sources_invalidated"] and not answer["prompt_preview"]
    else:
        citation, = answer["citations"]
        assert citation["score_source"] == "image_reference"
        assert (citation["n"], citation["source_id"], citation["chunk_id"]) == (1, hit.source_id, "chunk-2")


@pytest.mark.parametrize(("query", "interpret"), [
    ("", True), ("只查原图出处", False), ("解释图中的标注，并给出出处", True),
])
async def test_partial_match_supplies_context_for_reading_but_never_confirms_the_origin(
    picture, monkeypatch, query, interpret,
):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    ctx.original_query = query
    pixels = PixelMatches(kinds={hit: "partial_match"})
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=pixels))
    result = await builtin.SearchContextTool().invoke({"query": "改写"}, ctx)

    assert [c["chunk_id"] for c in result.citations] == (["chunk-2"] if interpret else [])
    assert "仅局部匹配" in result.content and "候选图源" in result.content


@pytest.mark.parametrize("strategy", ["vector", "multi_jev"])
async def test_mixed_query_preserves_user_text_and_order(picture, monkeypatch, strategy):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({hit})))
    ctx.original_query = "原始问题"
    assert "解读图片" not in "".join(agent_service._image_guidance(ctx, image_search=True))
    ctx.persona = {"search_strategy": strategy}
    ranked = RetrievedSection(
        chunk_id="ranked", source_id=doc.sag_source_id, source_config_id=ctx.sources[0].sag_source_config_id,
        content="已排序的文字证据", score=0.78,
    )
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="改写", sections=[ranked])
    result = await builtin.SearchContextTool().invoke({"query": "改写", "top_k": 1}, ctx)
    assert image_vectors.embed_query_vector.await_args.kwargs["text"] == "原始问题"
    assert builtin.retrieve_relevant_sections.await_args.args[2] == "改写"
    assert builtin.recall_event_scores.await_count == int(strategy != "multi_jev")
    assert result.data["image_mode"] == "image_text"
    assert [c["chunk_id"] for c in result.citations] == ["ranked", "chunk-2"]
    assert [c["score"] for c in result.citations] == [0.78, 0.0]
    assert result.citations[1]["score_source"] == "image_reference"
    assert result.data["image_matches"][0]["score"] == hit.score
    assert result.content.index("对应正文 [2]") < result.content.index("已排序的文字证据")


async def test_cached_locations_rebuild_passages_scores_and_numbers_per_call(picture, monkeypatch):
    ctx, doc, hit = picture
    ctx.original_query = "找图和原文"
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({hit})))
    config = ctx.sources[0].sag_source_config_id
    ranked = RetrievedSection(
        chunk_id="ranked", source_id=doc.sag_source_id, source_config_id=config, heading="图例",
        content=_GROUP + "\n相邻原文", score=0.91, metadata={"event_ids": ["event"]},
    )
    tool = builtin.SearchContextTool()
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="图例", sections=[ranked])
    first = await tool.invoke({"query": "图例"}, ctx)
    assert first.citations[0]["score"] == 0.91 and "score_source" not in first.citations[0]
    first.data["sections"][0].content = "不得缓存可变对象"
    first.data["image_matches"][0]["caption"] = "篡改图题"
    ctx.citation_offset = 7
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="补查", sections=[])
    second = await tool.invoke({"query": "补查"}, ctx)
    assert second.data["retrieval_stats"]["image_evidence_cache_hit"]
    assert "对应正文 [8]" in second.content and "相邻原文" in second.content
    assert "篡改图题" not in second.content and "不得缓存" not in second.content
    assert second.citations[0]["score"] == 0 and second.citations[0]["score_source"] == "image_reference"
    assert second.data["sections"][0].metadata == {"score_source": "image_reference"}
    assert len(second.content) < len(first.content)

    ctx.citation_offset = 8
    refreshed = ranked.model_copy(update={"score": 0.6, "content": _GROUP + "\n本轮更新"})
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="再次查找", sections=[refreshed])
    third = await tool.invoke({"query": "再次查找"}, ctx)
    assert third.data["sections"] == [refreshed]
    assert third.data["image_matches"][0]["n"] == 9 and "本轮更新" in third.content
    assert third.citations[0]["score"] == 0.6 and "score_source" not in third.citations[0]
    assert image_vectors.embed_query_vector.await_count == image_identity.compare_image_pixels.await_count == 1


async def test_new_conflicting_reference_invalidates_cached_location(picture, monkeypatch):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({hit})))
    tool = builtin.SearchContextTool()
    first = await tool.invoke({"query": ""}, ctx)
    assert first.data["image_matches"][0]["n"] == 1 and ctx.image_turn.recalls[ctx.image_path].locations
    other = RetrievedSection(
        chunk_id="another", source_id=doc.sag_source_id, source_config_id=ctx.sources[0].sag_source_config_id,
        content=_GROUP.replace("蓝色", "另一种"), score=0.9,
    )
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="补查", sections=[other])
    second = await tool.invoke({"query": "补查"}, ctx)
    match, = second.data["image_matches"]
    assert match["context_status"] == "ambiguous" and match["n"] is None
    assert not ctx.image_turn.recalls[ctx.image_path].locations and "蓝色" not in second.content
    assert "缺少可唯一核对" in second.content


async def test_permission_revoked_before_reuse_drops_locations_and_skips_retrieval(picture):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    tool = builtin.SearchContextTool()
    await tool.invoke({"query": ""}, ctx)
    assert ctx.image_turn.recalls[ctx.image_path].locations
    ctx.resolve_visible_sources = AsyncMock(return_value=[])
    result = await tool.invoke({"query": "换个关键词"}, ctx)
    assert not ctx.image_turn.recalls and not result.citations and not result.data["image_matches"]
    assert hit.image_url not in result.content and result.data["image_error"] == "publication_changed"
    builtin.retrieve_relevant_sections.assert_not_awaited()
    image_vectors.embed_query_vector.assert_awaited_once()


@pytest.mark.parametrize("change", ["hidden", "replaced", "republished", "generation"])
async def test_terminal_rechecks_image_to_text_even_when_all_pictures_filtered(picture, monkeypatch, change):
    ctx, doc, hit = picture
    visible = AsyncMock(return_value=ctx.sources)
    monkeypatch.setattr(agent_service, "resolve_sources", visible)
    image_vectors.search_images.return_value = [replace(hit, score=0.01)]
    sections = [
        RetrievedSection(
            chunk_id=f"neighbour-{i}", source_id=doc.sag_source_id,
            source_config_id=ctx.sources[0].sag_source_config_id, content="旧来源", score=0.8,
        ) for i in range(8)
    ]
    ctx.engine_manager._search.search_chunk_vectors_by_vector.return_value = SearchOutcome(query="", sections=sections)

    class Model:
        calls = 0

        async def stream_turn(self, request, cancellation):
            self.calls += 1
            if self.calls == 1:
                yield ModelChunk(
                    tool_calls=(ToolCall(id="c1", name="search_context", arguments={"query": ""}),),
                    finish_reason="tool_calls",
                )
                return
            assert "旧来源" in request.messages[-1].content
            if change == "hidden":
                visible.return_value = []
            elif change == "generation":
                await _switch_embedding(ctx.engine_manager, active_vector_generation="c" * 32)
            else:
                async with SessionLocal() as session:
                    current = await session.get(Document, doc.id)
                    if change == "republished":
                        current.published_operation_id = "new-operation"
                    else:
                        current.sag_source_id = "replaced"
                    await session.commit()
            yield ModelChunk(text_delta="旧来源 [8]", finish_reason="stop")

    events = [event async for event in agent_service.generate_stream(
        SessionLocal, plan=AskPlan(attachments=ctx.attachments, messages=[{"role": "user", "content": ""}]),
        agent=SimpleNamespace(id="agent", name="Assistant", persona={}, is_default=True), thread_id=None,
        engine_manager=ctx.engine_manager, llm=Model(), tool_registry=registry, knowledge_only=True,
    )]
    details, = [e.data["payload"]["details"] for e in events if e.type == "tool.completed"]
    assert not details["image_matches"] and details["count"] == 8
    answer = events[-1].data["payload"]
    assert answer["image_sources_invalidated"] and not answer["citations"] and not answer["prompt_preview"]
    assert "失效" in answer["output"] and "旧来源" not in answer["output"]


async def test_partial_cache_retries_only_missing_figure_without_losing_the_original(picture, monkeypatch):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    second_hit = replace(hit, id="unbound", image_path="other.png", image_url="/other.png")
    image_vectors.search_images.return_value = [hit, second_hit]
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({hit})))
    monkeypatch.setattr(
        image_evidence, "resolve_document_image_artifacts", AsyncMock(return_value=DocumentImageArtifacts()),
    )
    locate = AsyncMock(wraps=ctx.engine_manager.image_reference_chunks)
    monkeypatch.setattr(ctx.engine_manager, "image_reference_chunks", locate)
    tool = builtin.SearchContextTool()
    first = await tool.invoke({"query": ""}, ctx)
    assert len(ctx.image_turn.recalls[ctx.image_path].locations) == 1
    second = await tool.invoke({"query": "补查"}, ctx)
    assert first.data["image_count"] == second.data["image_count"] == 2
    assert second.data["retrieval_stats"]["image_evidence_cache_hit"]
    assert second.data["retrieval_stats"]["image_pixel_cache_hit"]
    assert [h["context_status"] for h in second.data["image_matches"]] == ["chunk", "unmatched"]
    assert locate.await_args.args[2] == [f"{_ASSETS}/images/other.png"]
    image_identity.compare_image_pixels.assert_awaited_once()


async def test_invalid_documents_do_not_consume_visible_image_slots(picture):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    image_vectors.search_images.return_value = [
        *(replace(hit, id=f"invalid-{i}", document_id=f"stale-{i}") for i in range(3)), hit,
    ]
    result = await builtin.SearchContextTool().invoke({"query": ""}, ctx)
    match, = result.data["image_matches"]
    assert match["document_id"] == doc.id and match["routes"][0]["rank"] == 4


async def test_unresolved_image_retries_binding_on_supplemental_lookup(picture, monkeypatch):
    ctx, doc, _ = picture
    monkeypatch.setattr(
        image_evidence, "resolve_document_image_artifacts", AsyncMock(return_value=DocumentImageArtifacts()),
    )
    tool = builtin.SearchContextTool()
    await tool.invoke({"query": ""}, ctx)
    assert not ctx.image_turn.recalls[ctx.image_path].locations
    await _add_chunks(ctx, doc)
    result = await tool.invoke({"query": "查图号"}, ctx)
    assert result.data["retrieval_stats"]["image_cache_hit"]
    assert not result.data["retrieval_stats"]["image_evidence_cache_hit"]
    assert "蓝色样品" in result.content and ctx.image_turn.recalls[ctx.image_path].locations


@pytest.mark.parametrize("score", [0.01, 0.46, 0.99])
async def test_caption_does_not_prove_identity_or_suppress_image_to_text(picture, score):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    image_vectors.search_images.return_value = [replace(hit, score=score)]
    ctx.engine_manager._search.search_chunk_vectors_by_vector.return_value = SearchOutcome(
        query="", sections=[RetrievedSection(
            chunk_id="kept", source_id=doc.sag_source_id, source_config_id=ctx.sources[0].sag_source_config_id,
            content="独立召回的正文", score=0.72,
        )],
    )
    result = await builtin.SearchContextTool().invoke({"query": "猜测"}, ctx)
    assert [s.chunk_id for s in result.data["sections"]] == ["kept"]
    assert not result.data["retrieval_stats"]["image_only_focused"]
    assert "独立召回的正文" in result.content
    if score == 0.01:
        assert not result.data["image_matches"] and hit.image_url not in result.content
        assert result.data["retrieval_stats"]["image_filtered_count"] == 1
        assert "足够相似" in result.content and not result.data["image_error"]
    else:
        assert result.data["image_matches"][0]["match_kind"] == "similar"
        assert "图 2-1" in result.content and "仅作相似" in result.content


@pytest.mark.parametrize("original", ["", "这张图出自哪里？"])
async def test_verify_six_before_showing_three_without_extra_embedding(picture, monkeypatch, original):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    ctx.original_query = original
    query_results = [replace(hit, id=str(i), image_path=f"{i}.png") for i in range(5)]
    target = replace(hit, score=0.1)
    image_vectors.search_images.return_value = [*query_results, target]
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({target})))
    result = await builtin.SearchContextTool().invoke({"query": "改写"}, ctx)
    image_vectors.embed_query_vector.assert_awaited_once_with(
        ctx.engine_manager.settings, text=original, image_path=ctx.image_path,
    )
    assert image_vectors.search_images.await_args.kwargs["top_k"] == 6
    assert len(image_identity.compare_image_pixels.await_args.args[2]) == 6
    matches = result.data["image_matches"]
    assert len(matches) == 3 and matches[0]["match_kind"] == "exact"
    assert matches[0]["rank"] == 1 and matches[0]["routes"][0]["rank"] == 6
    assert matches[0]["n"] == 1 and "蓝色样品" in result.content


async def test_exact_copies_prefer_a_citable_block_even_with_one_card(picture, monkeypatch):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    copy = replace(hit, id="copy", image_path="copy.png", image_url=hit.image_url.replace(_PATH, "copy.png"))
    artifact = DocumentImageArtifacts("![](test%20book.assets/images/copy.png)", expected_assets_dir=_ASSETS)
    monkeypatch.setattr(image_evidence, "resolve_document_image_artifacts", AsyncMock(return_value=artifact))
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({copy, hit})))
    query = ImageQuery("", ctx.image_path, {hit.source_id: (doc.sag_source_id,)}, None)
    published = {ctx.sources[0].sag_source_config_id: (doc.sag_source_id,)}
    for limit in (1, 2):
        recall = chat_image_retrieval.combine_image_routes(query, [(ImageRecall(query, hits=[copy, hit]), 1)])
        items = await chat_image_retrieval.resolve_image_candidates(
            ctx.engine_manager, ctx.sources, recall, [], published=published, limit=limit,
        )
        assert [(item.hit.id, item.status) for item in items] == [("image", "chunk"), ("copy", "artifact")][:limit]
        assert items[0].routes[0].rank == 2


async def test_dual_routes_keep_user_text_and_provenance_without_mixing_scores(picture, monkeypatch):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    ctx.engine_manager.settings.chat_image_dual_recall = True
    ctx.original_query = "图号是什么？"
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({hit})))
    image_vectors.embed_query_vector.side_effect = [[1.0], [2.0]]
    other = replace(hit, id="other", image_path="different.png", score=0.60)
    copy = replace(hit, id="copy", image_path="copy.png", score=0.42)
    image_vectors.search_images.side_effect = [[other, copy], [hit, replace(other, score=0.98)]]
    tool = builtin.SearchContextTool()
    first = await tool.invoke({"query": "改写"}, ctx)
    second = await tool.invoke({"query": "补查"}, ctx)
    assert [c.kwargs["text"] for c in image_vectors.embed_query_vector.await_args_list] == [ctx.original_query, ""]
    assert [c.args[2] for c in builtin.retrieve_relevant_sections.await_args_list] == ["改写", "补查"]
    assert ctx.engine_manager._search.search_chunk_vectors_by_vector.await_args.args[1] == [1.0]
    a, b, c = first.data["image_matches"]
    assert a["match_kind"] == "exact" and a["routes"] == [{"mode": "image_only", "rank": 1, "score": 0.81}]
    assert b["score"] == 0.60 and b["routes"] == [
        {"mode": "image_text", "rank": 1, "score": 0.60}, {"mode": "image_only", "rank": 2, "score": 0.98},
    ]
    assert c["score"] == 0.42
    assert "相似度" not in first.content and "0.9800" not in first.content
    assert first.data["retrieval_stats"]["image_route_calls"] == 2
    assert second.data["retrieval_stats"]["image_route_calls"] == 0
    assert second.data["retrieval_stats"]["image_cache_hit"]
    assert second.data["retrieval_stats"]["image_routes"]["image_only"]["count"] == 2


async def test_duplicate_neighbours_yield_slots_but_verified_sources_remain(picture):
    ctx, _, hit = picture
    query = ImageQuery("", ctx.image_path, {}, None)
    hits = [replace(hit, id=str(i), document_id=str(i), score=0.77 - i * 0.01) for i in range(6)]
    result = chat_image_retrieval.combine_image_routes(query, [(ImageRecall(query, hits=hits), 2)])
    pixels = PixelMatches(duplicate_neighbours=set(hits[1::2]))
    selected, filtered = result.select(hits, pixels, model="qwen3-vl-embedding")
    assert selected == hits[::2] and filtered == 0
    # A second copy of the actual original must keep its own source and rank.
    pixels = PixelMatches(exact=set(hits[4:]), duplicate_neighbours={hits[1], hits[3]})
    selected, _ = result.select(hits, pixels, model="qwen3-vl-embedding")
    assert selected == [hits[4], hits[5], hits[0]]
    assert [result.ranks[h][0].rank for h in selected] == [5, 6, 1]


async def test_image_visibility_floors_are_model_and_route_specific(picture):
    ctx, _, hit = picture
    query = ImageQuery("图号", ctx.image_path, {}, None)
    low = replace(hit, score=0.1)
    fused = ImageRecall(query, hits=[low, replace(hit, id="invalid", score=float("nan"))])
    result = chat_image_retrieval.combine_image_routes(query, [(fused, 1)])
    assert result.hits == [low]
    assert result.select(result.hits, PixelMatches(), model="unknown") == ([low], 0)
    assert result.select(result.hits, PixelMatches(), model="qwen3-vl-embedding") == ([], 1)
    pure = ImageRecall(replace(query, text=""), hits=[replace(low, score=0.46)])
    result = chat_image_retrieval.combine_image_routes(query, [(fused, 1), (pure, 2)])
    assert result.select(result.hits, PixelMatches(), model="qwen3-vl-embedding") == ([low], 0)
    assert [entry.score for entry in result.ranks[low]] == [0.1, 0.46]


async def test_dual_mode_never_discards_either_routes_sixth_hit_before_verification(picture):
    ctx, _, hit = picture
    query = ImageQuery("核对图片", ctx.image_path, {}, None)
    hits = [replace(hit, id=str(i), document_id=str(i), score=0.77 - i * 0.01) for i in range(12)]
    fused = ImageRecall(query, hits=hits[:6])
    pure = ImageRecall(replace(query, text=""), hits=hits[6:])
    result = chat_image_retrieval.combine_image_routes(query, [(fused, 2), (pure, 3)])
    assert len(result.hits) == 12
    for target in (hits[5], hits[11]):
        selected, _ = result.select(result.hits, PixelMatches({target}), model="qwen3-vl-embedding")
        assert len(selected) == 3 and selected[0] == target


@pytest.mark.parametrize("failures", [{"image_text"}, {"image_only"}, {"image_only", "image_text"}])
async def test_dual_route_failures_keep_other_images_and_text(picture, failures):
    ctx, doc, hit = picture
    ctx.original_query = "原始问题"
    ctx.engine_manager.settings.chat_image_dual_recall = True

    async def vector(settings, *, text, image_path):
        if ("image_text" if text else "image_only") in failures:
            raise OSError("private")
        return [1.0]

    image_vectors.embed_query_vector.side_effect = vector
    text_hit = RetrievedSection(
        chunk_id="ranked", source_id=doc.sag_source_id, source_config_id=ctx.sources[0].sag_source_config_id,
        content="文字检索独立命中", score=0.8,
    )
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="改写", sections=[text_hit])
    result = await builtin.SearchContextTool().invoke({"query": "改写"}, ctx)
    assert "文字检索独立命中" in result.content and "private" not in result.content
    stats = result.data["retrieval_stats"]
    assert {k for k, v in stats["image_routes"].items() if v["error"]} == failures
    if len(failures) == 2:
        assert not result.data["image_matches"] and result.data["image_error"] == "embedding"
        assert ctx.image_turn.recalls[ctx.image_path].error == "embedding"
    else:
        assert stats["image_degraded"] and not result.data["image_error"]
        assert "部分图片检索未完成" in result.content and hit.image_url in result.content


async def test_optional_channel_timeout_does_not_swallow_cancellation(monkeypatch):
    query = ImageQuery("用户提问", "upload.png", {}, None)
    settings = SimpleNamespace(agent_tool_timeout_seconds=0.05, effective_data_dir="")

    async def embed(settings, *, text, image_path):
        if not text:
            await asyncio.Event().wait()
        return [1.0]

    monkeypatch.setattr(image_vectors, "embed_query_vector", embed)
    monkeypatch.setattr(image_vectors, "search_images", AsyncMock(return_value=[]))
    result = await chat_image_retrieval.recall_chat_images(settings, query, dual=True)
    assert not result.error and result.routes["image_only"]["error"] == "timeout"
    task = asyncio.create_task(chat_image_retrieval.recall_chat_images(settings, replace(query, text=""), dual=True))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cached_figure_formula_ordinals_are_bound_to_the_displayed_excerpt(picture, monkeypatch):
    from sag_api.services.citation_preview import FormulaImage

    ctx, doc, hit = picture
    ctx.original_query = "找图和原文"
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({hit})))
    config = ctx.sources[0].sag_source_config_id
    body = "$$x=1$$\n" + "正文" * 550 + f"\n{_IMAGE}\n图 1 分析\n$$y=2$$"
    full = RetrievedSection(chunk_id="one", source_id=doc.sag_source_id, source_config_id=config, content=body)
    lookup = _adapt_tool(builtin.SearchContextTool(), ctx, [])
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="完整", sections=[full])
    first = await lookup.execute({"query": "完整"}, _RUNTIME)
    assert display_formulas(first.content) == ["x=1", "y=2"]
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="补查", sections=[])
    cached = await lookup.execute({"query": "补查"}, _RUNTIME)
    assert cached.details["retrieval_stats"]["image_evidence_cache_hit"]
    assert display_formulas(cached.content) == ["y=2"]

    async def read(session, source, manager, chunk_id, index, *, publication):
        assert publication == doc.sag_source_id and chunk_id == "one"
        ocr = display_formulas(body)[index - 1]
        return FormulaImage(ocr.encode(), "image/png", (source.id, publication, config, doc.id, None), ocr)

    reader = AsyncMock(side_effect=read)
    monkeypatch.setattr("sag_api.services.citation_preview.read_formula_image", reader)
    tool = builtin.ReadFormulaImageTool()
    cropped = await tool.invoke({"citation": 2, "formula_index": 1}, ctx)
    assert cropped.data["formula_ocr"] == "y=2"
    original = await tool.invoke({"citation": 1, "formula_index": 1}, ctx)
    assert original.data["formula_ocr"] == "x=1"
    again = await tool.invoke({"citation": 1, "formula_index": 2}, ctx)
    assert "已读取的 [2] 第 1 个公式" in again.content
    hidden = await tool.invoke({"citation": 2, "formula_index": 2}, ctx)
    assert not hidden.data and reader.await_count == 2
    assert set(ctx.formula_images) == {(2, 1), (1, 1)}


async def test_figure_budget_preserves_order_duplicate_numbers_and_nearby_prose(picture):
    ctx, doc, hit = picture

    def section(i):
        return RetrievedSection(
            chunk_id=str(i), source_id=doc.sag_source_id, source_config_id=ctx.sources[0].sag_source_config_id,
            content="开头" * 650 + "\n" + _GROUP + "\n这里是需要的分析说明。" + "末尾" * 500, score=i / 20,
        )

    ranked = [section(i) for i in range(8)]
    evidence = [
        image_evidence.ImageEvidence(hit, "source", "file", status="chunk", section=s, match_kind="exact")
        for s in [ranked[-1], section(8), section(9), section(10)]
    ]
    result = image_evidence.include_image_sections(ranked, evidence)
    assert result[:8] == ranked and [s.chunk_id for s in result[8:]] == ["8", "9"]
    assert all(len(s.content) <= 1000 and "分析说明" in s.content for s in result[8:])
    _, details = image_evidence.format_image_evidence(evidence, result, offset=3, mode="image_text", error=None)
    assert [m["n"] for m in details["image_matches"]] == [11, 12, 13, None]


async def test_navigation_hints_never_become_a_figure_legend(picture):
    _, _, hit = picture
    hit = replace(hit, heading="较近的\n小标题", caption="索引中的\n说明")
    item = image_evidence.ImageEvidence(hit, "书库", "讲义 (修订版)\n第二章.pdf", match_kind="exact")
    for compact in (False, True):
        text, details = image_evidence.format_image_evidence(
            [item], [], offset=0, mode="image_only", error=None, compact=compact,
        )
        assert "文件名（仅供定位）：讲义 (修订版) 第二章.pdf" in text
        assert "附近标题（层级未核实）：较近的 小标题" in text
        assert f"![知识库图片]({hit.image_url})" in text and "请勿推测图名" in text
        assert "原文图题" not in text
        match, = details["image_matches"]
        assert (match["filename"], match["heading"], match["caption"]) == (item.filename, hit.heading, hit.caption)


def test_displayed_image_keeps_its_source_beyond_the_uncited_top_three():
    url = "/api/v1/sources/book/assets/chapter.assets/images/p.jpg?publication=p"
    refs = [{"n": i, "source_id": "book", "chunk_id": str(i)} for i in range(1, 10)]
    image = {
        "source_id": "book", "source_config_id": "cfg", "publication_id": "p", "chunk_id": "9",
        "image_url": url, "context_status": "chunk", "match_kind": "similar", "citation": refs[-1],
    }
    answer = f"![样品]({url})"

    def finalize(text, sources):
        return _finalize_answer_citations(
            text, refs, image_sources=sources, image_section_numbers={("cfg", "p", "9"): [9]},
        )

    canonical, citations = finalize(answer + " [1]", [image])
    assert canonical == answer
    assert [(c["n"], c["mapped"]) for c in citations] == [(9, False)]
    assert citations[0]["image_refs"] == [{"image_url": url, "match_kind": "similar"}]
    _, citations = finalize("样品说明 [9]。\n" + answer, [image])
    assert [(c["n"], c["mapped"]) for c in citations] == [(9, True)]
    conflict = {**image, "chunk_id": None, "context_status": "ambiguous"}
    assert finalize(answer, [image, conflict])[1] == []
    _, citations = finalize(answer + "\n说明 [1]", [image, conflict])
    assert [citation["n"] for citation in citations] == [1]


@pytest.mark.parametrize("change", ["switch", "hidden"])
async def test_artifact_only_hit_has_no_invented_citation_and_is_rechecked(picture, monkeypatch, change):
    ctx, doc, hit = picture
    resolver = AsyncMock(return_value=DocumentImageArtifacts(_GROUP, None, _ASSETS, True, "parsed"))
    monkeypatch.setattr(image_evidence, "resolve_document_image_artifacts", resolver)
    image_vectors.search_images.return_value = [
        replace(hit, document_id="different"), replace(hit, publication_id="inactive"), hit,
    ]
    result = await builtin.SearchContextTool().invoke({"query": "猜测"}, ctx)
    assert result.data["image_count"] == 1 and result.data["section_count"] == 0
    assert doc.filename in result.content and "(a) 蓝色样品" in result.content and hit.image_url in result.content
    assert "无相关资料" not in result.content and not result.citations
    match, = result.data["image_matches"]
    assert match["n"] is None and match["context_status"] == "artifact"
    resolver.assert_awaited_once()

    class SwitchAfterLookup(builtin.SearchContextTool):
        async def invoke(self, args, context):
            if change == "hidden":
                context.resolve_visible_sources = AsyncMock(return_value=[])
            else:
                async with SessionLocal() as session:
                    current = await session.get(Document, doc.id)
                    current.sag_source_id = "replaced"
                    await session.commit()
            return result

    stale = await _adapt_tool(SwitchAfterLookup(), ctx, []).execute({"query": ""}, _RUNTIME)
    assert hit.image_url not in stale.content and not stale.artifacts.get("image_references")
    assert stale.details["image_error"] == "publication_changed" and not stale.details["image_matches"]


async def test_empty_failed_and_unconfirmed_searches_remain_distinct(picture, monkeypatch):
    ctx, _, hit = picture
    tool = builtin.SearchContextTool()
    image_vectors.search_images.side_effect = [OSError("private"), [], [hit]]
    monkeypatch.setattr(
        image_evidence, "resolve_document_image_artifacts", AsyncMock(return_value=DocumentImageArtifacts()),
    )
    failed = await tool.invoke({"query": "猜测"}, ctx)
    assert failed.data["image_error"] == "index" and "private" not in failed.content
    empty = await tool.invoke({"query": ""}, ctx)
    assert not empty.data["image_error"] and "没有命中" in empty.content
    ctx.attachments[0]["path"] = "/private/other.png"
    candidate = await tool.invoke({"query": ""}, ctx)
    assert candidate.data["image_matches"][0]["context_status"] == "unmatched"
    assert "仅作相似图片候选" in candidate.content and not candidate.citations


async def test_text_only_keeps_original_sidecar_and_text_routing(picture):
    ctx, _, hit = picture
    ctx.attachments = []
    ctx.original_query = "原文"
    result = await builtin.SearchContextTool().invoke({"query": "改写"}, ctx)
    assert builtin.retrieve_relevant_sections.await_args.args[2] == "改写"
    assert image_vectors.embed_query_vector.await_args.kwargs == {"text": "改写", "image_path": None}
    assert "image_mode" not in result.data and ctx.image_turn is None
    assert result.content == (
        f"（无相关资料）\n\n【相关知识库图片（多模态检索）】\n- ![样品说明]({hit.image_url})"
        f"（来源：{ctx.sources[0].name}）"
    )


async def test_primary_lookup_resets_when_publication_or_generation_changes(picture):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    tool = builtin.SearchContextTool()
    first = await tool.invoke({"query": "猜测"}, ctx)
    assert first.data["image_count"] == 1
    await _switch_embedding(ctx.engine_manager, active_vector_generation="a" * 32)
    second = await tool.invoke({"query": "改写"}, ctx)
    assert image_vectors.search_images.await_args.kwargs["generation"] == "a" * 32
    assert second.data["image_count"] == 1
    async with SessionLocal() as session:
        current = await session.get(Document, doc.id)
        current.sag_source_id = "new-publication"
        await session.commit()
    last = await tool.invoke({"query": "再次改写"}, ctx)
    assert image_vectors.embed_query_vector.await_count == 3
    assert all(call.kwargs["text"] == "" for call in image_vectors.embed_query_vector.await_args_list)
    assert not last.citations and not last.data["image_count"] and hit.image_url not in last.content


@pytest.mark.parametrize("reason", ["disabled", "attachment_unavailable", "no_publications"])
async def test_missing_image_capability_never_replaces_image_only_with_a_guess(picture, reason):
    ctx, _, _ = picture
    if reason == "disabled":
        await _switch_embedding(ctx.engine_manager, embedding_model="text-only")
    elif reason == "attachment_unavailable":
        ctx.attachments[0].pop("path")
    else:
        ctx.sources = []
    tool = builtin.SearchContextTool()
    result = await tool.invoke({"query": "猜测是某型号"}, ctx)
    assert result.data["image_error"] == reason and not result.citations
    await tool.invoke({"query": "换一个猜测"}, ctx)
    builtin.retrieve_relevant_sections.assert_not_awaited()
    image_vectors.embed_query_vector.assert_not_awaited()
    if ctx.sources:
        ctx.original_query = "说明应力的单位"
        result = await tool.invoke({"query": "无关猜测"}, ctx)
        assert result.data["image_error"] == reason
        assert builtin.retrieve_relevant_sections.await_args.args[2] == ctx.original_query


async def test_dual_retry_reuses_success_and_vector_and_merges_by_asset(picture):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    ctx.original_query = "核对图源"
    ctx.engine_manager.settings.chat_image_dual_recall = True
    image_vectors.embed_query_vector.side_effect = [[1.0], [2.0]]
    other_row = replace(hit, id="different-row", score=0.85)
    image_vectors.search_images.side_effect = [[hit], OSError("temporary"), [other_row]]
    tool = builtin.SearchContextTool()
    first = await tool.invoke({"query": "样品"}, ctx)
    assert first.data["image_degraded"] and not first.data["image_error"]
    second = await tool.invoke({"query": "图题"}, ctx)
    assert not second.data["image_degraded"] and second.data["retrieval_stats"]["image_route_calls"] == 1
    match, = second.data["image_matches"]
    assert [r["score"] for r in match["routes"]] == [0.81, 0.85]
    third = await tool.invoke({"query": "图号"}, ctx)
    assert third.data["retrieval_stats"]["image_route_calls"] == 0
    assert image_vectors.embed_query_vector.await_count == 2
    assert [call.args[1] for call in image_vectors.search_images.await_args_list] == [[1.0], [2.0], [2.0]]


@pytest.mark.parametrize(
    "failure,expected",
    [
        (OSError(), 2), (FileNotFoundError(), 1), (ValueError(), 1),
        (AIInvalidRequestError(details={"status_code": 400}), 1),
        (AIAuthError(details={"status_code": 401}), 1),
        (AIAuthError(details={"status_code": 403}), 1),
        (AITransientError(details={"status_code": 429}), 2),
        (AITransientError(details={"status_code": 503}), 2),
    ],
)
async def test_failed_initial_image_does_not_allow_guesses_or_unbounded_retries(picture, failure, expected):
    ctx, _, _ = picture
    image_vectors.embed_query_vector.side_effect = failure
    for text in ("猜词", "另一个猜测", "再次搜索"):
        result = await builtin.SearchContextTool().invoke({"query": text}, ctx)
        assert not result.citations
    assert image_vectors.embed_query_vector.await_count == expected
    builtin.retrieve_relevant_sections.assert_not_awaited()
    image_vectors.search_images.assert_not_awaited()


async def test_partial_route_failure_does_not_repeat_a_verified_lookup(picture, monkeypatch):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    ctx.original_query = "核对"
    ctx.engine_manager.settings.chat_image_dual_recall = True
    image_vectors.embed_query_vector.side_effect = [[1.0], OSError()]
    monkeypatch.setattr(image_identity, "compare_image_pixels", AsyncMock(return_value=PixelMatches({hit})))
    for text in ("原图", "图题"):
        result = await builtin.SearchContextTool().invoke({"query": text}, ctx)
        assert result.data["image_degraded"]
    assert image_vectors.embed_query_vector.await_count == 2
    image_vectors.search_images.assert_awaited_once()


async def test_image_index_diagnostics_check_the_published_scope(picture, monkeypatch):
    ctx, doc, hit = picture
    image_vectors.search_images.return_value = []
    monkeypatch.setattr(image_vectors, "image_index_available", lambda *args: False)
    result = await builtin.SearchContextTool().invoke({"query": ""}, ctx)
    assert result.data["image_error"] == "index_unavailable" and "没有命中" not in result.content
    async with SessionLocal() as session:
        current = await session.get(Document, doc.id)
        current.processing_stage = "image_indexing"
        await session.commit()
    ctx.original_query = "查图"
    result = await builtin.SearchContextTool().invoke({"query": ""}, ctx)
    assert result.data["image_error"] == "index_incomplete" and "尚未建完" in result.content
    ctx.original_query = "当前相似图"
    image_vectors.search_images.return_value = [hit]
    weak = await builtin.SearchContextTool().invoke({"query": ""}, ctx)
    assert weak.data["image_error"] == "index_incomplete" and weak.data["image_count"] == 1
    assert "候选仅限已入库" in weak.content


async def test_image_to_text_failure_preserves_the_other_input_and_figure(picture):
    ctx, doc, _ = picture
    await _add_chunks(ctx, doc)
    ctx.attachments.append({"media_type": "image/png", "path": "/private/2.png"})
    passage = RetrievedSection(
        source_config_id=ctx.sources[0].sag_source_config_id, source_id=doc.sag_source_id,
        chunk_id="independent", content="独立段落", score=0.91,
    )
    ctx.engine_manager._search.search_chunk_vectors_by_vector.side_effect = [
        TimeoutError(), SearchOutcome(query="", sections=[passage]),
    ]
    result = await builtin.SearchContextTool().invoke({"query": ""}, ctx)
    assert result.data["image_degraded"] and result.data["retrieval_stats"]["image_to_text_failures"] == 1
    assert "以图搜文请求失败" in result.content and "独立段落" in result.content
    assert [m["input_index"] for m in result.data["image_matches"]] == [1, 2]


async def test_four_inputs_are_bounded_and_share_location_but_keep_their_own_results(picture, monkeypatch):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    ctx.attachments = [{"media_type": "image/png", "path": f"/private/{i}"} for i in range(4)]
    ctx.engine_manager.settings.chat_image_dual_recall = True
    active = maximum = 0
    locate = AsyncMock(wraps=ctx.engine_manager.image_reference_chunks)
    monkeypatch.setattr(ctx.engine_manager, "image_reference_chunks", locate)

    async def vector(settings, *, image_path, text):
        nonlocal active, maximum
        assert text == ""
        active += 1
        maximum = max(active, maximum)
        await asyncio.sleep(0.01)
        active -= 1
        return [float(image_path[-1])]

    async def by_vector(directory, vector, **kwargs):
        assert kwargs["top_k"] == 3
        return [replace(hit, id=str(vector), score=0.75 + vector[0] / 20)]

    async def passages(targets, vector, *, top_k, **kwargs):
        assert top_k == 2
        return SearchOutcome(query="", sections=[
            RetrievedSection(
                chunk_id=f"{int(vector[0])}-{i}", content="普通段落", source_id=doc.sag_source_id,
                source_config_id=ctx.sources[0].sag_source_config_id, score=0.7,
            ) for i in range(top_k)
        ])

    image_vectors.embed_query_vector.side_effect = vector
    image_vectors.search_images.side_effect = by_vector
    ctx.engine_manager._search.search_chunk_vectors_by_vector.side_effect = passages
    result = await builtin.SearchContextTool().invoke({"query": "模型猜词", "top_k": 7}, ctx)
    assert maximum == 2 and image_vectors.embed_query_vector.await_count == 4
    assert [s.chunk_id for s in result.data["sections"]] == ["0-0", "1-0", "2-0", "3-0", "0-1", "1-1", "2-1"]
    assert [g["input_index"] for g in result.data["image_inputs"]] == [1, 2, 3, 4]
    assert [m["input_index"] for m in result.data["image_matches"]] == [1, 2, 3, 4]
    assert [s["chunk_id"] for s in result.data["_image_sources"]] == ["chunk-2"] * 4
    assert result.data["image_count"] == 4 and "/private" not in result.content
    locate.assert_awaited_once()


async def test_duplicate_image_input_reuses_work_without_hiding_failed_input(picture):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    ctx.attachments = [*ctx.attachments, {"media_type": "image/png"}, *ctx.attachments]
    ctx.original_query = "比较图例"
    ctx.engine_manager.settings.chat_image_dual_recall = True
    result = await builtin.SearchContextTool().invoke({"query": "图例"}, ctx)
    image_vectors.embed_query_vector.assert_awaited_once()
    image_identity.compare_image_pixels.assert_awaited_once()
    assert image_vectors.search_images.await_args.kwargs["top_k"] == 4
    assert [g["error"] for g in result.data["image_inputs"]] == [None, "attachment_unavailable", None]
    assert result.data["image_degraded"] and "第 2 张图" in result.content
    assert [m["input_index"] for m in result.data["image_matches"]] == [1, 3]
    _, refs = _finalize_answer_citations(
        f"[查看图源]({hit.image_url}#source)", result.citations, image_sources=result.data["_image_sources"],
    )
    assert [m["input_index"] for m in refs[0]["image_refs"]] == [1, 3]


async def test_repeated_image_lookup_does_not_consume_new_numbers_or_block_text(picture):
    ctx, doc, _ = picture
    await _add_chunks(ctx, doc)
    ctx.original_query = "核对图题"
    tool = builtin.SearchContextTool()
    await tool.invoke({"query": "F  标记"}, ctx)
    same = await tool.invoke({"query": " f 标记 "}, ctx)
    assert same.data["retrieval_stats"]["repeated_query"] and not same.citations
    builtin.retrieve_relevant_sections.assert_awaited_once()
    for text in ("补查一", "补查二"):
        await tool.invoke({"query": text}, ctx)
    builtin.retrieve_relevant_sections.return_value = SearchOutcome(query="公式", sections=[
        RetrievedSection(
            chunk_id="extra", source_config_id=ctx.sources[0].sag_source_config_id, source_id=doc.sag_source_id,
            content="补充的公式", score=0.95,
        ),
    ])
    new = await tool.invoke({"query": "公式"}, ctx)
    assert new.data["retrieval_stats"]["image_search_stopped"] and "补充的公式" in new.content
    assert new.data["image_mode"] == "image_text" and not new.data["image_matches"]
    image_vectors.embed_query_vector.assert_awaited_once()
    image_identity.compare_image_pixels.assert_awaited_once()
