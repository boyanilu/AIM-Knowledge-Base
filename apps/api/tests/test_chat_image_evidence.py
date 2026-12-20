"""Keep user-provided image queries and their publication evidence independent of model rewrites."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from zleap.sag.db.models import SourceChunk

from sag_agent import ModelChunk, ToolCall
from sag_api.core.db import SessionLocal
from sag_api.db.models import Document
from sag_api.parsing.image_captions import FigureCaption, image_captions
from sag_api.sag import RetrievedSection, SearchOutcome, image_vectors
from sag_api.services import agent_service, image_evidence
from sag_api.services.agent_domain import AskPlan
from sag_api.services.agent_tooling import _adapt_tool, _finalize_answer_citations
from sag_api.services.document_image_artifacts import DocumentImageArtifacts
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


@pytest.fixture
async def picture(publication_body, monkeypatch):
    manager, source, doc = publication_body
    settings = manager.settings
    monkeypatch.setattr(settings, "embedding_model", "qwen3-vl-embedding")
    monkeypatch.setattr(settings, "embedding_base_url", "https://embedding.invalid/v1")
    hit = image_vectors.ImageSearchHit(
        id="image", source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
        assets_dir=_ASSETS, image_path=_PATH, caption="", heading="样品说明", score=0.81,
        image_url=f"/api/v1/sources/{source.id}/assets/test%20book.assets/images/{_PATH}?publication={doc.sag_source_id}",
    )
    monkeypatch.setattr(image_vectors, "embed_query_vector", AsyncMock(return_value=[1.0, 0.0]))
    monkeypatch.setattr(image_vectors, "search_images", AsyncMock(return_value=[hit]))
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


@pytest.mark.parametrize("source_removed", [False, True])
async def test_image_only_first_lookup_ignores_model_guess_and_reuses_original(picture, monkeypatch, source_removed):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    monkeypatch.setattr(builtin, "exact_image_ids", AsyncMock(return_value={hit.id}))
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
                if source_removed:
                    visible.return_value = []
                yield ModelChunk(text_delta="蓝色样品 [1]", finish_reason="stop")

    events = [event async for event in agent_service.generate_stream(
        SessionLocal, plan=AskPlan(attachments=ctx.attachments, messages=[{"role": "user", "content": ""}]),
        agent=SimpleNamespace(id="agent", name="Assistant", persona={}, is_default=True), thread_id=None,
        engine_manager=ctx.engine_manager, llm=Model(), tool_registry=registry, knowledge_only=True,
    )]
    assert requests[0].tool_choice == {"type": "function", "function": {"name": "search_context"}}
    image_vectors.embed_query_vector.assert_awaited_once_with(
        ctx.engine_manager.settings, text="", image_path=ctx.image_path,
    )
    image_vectors.search_images.assert_awaited_once()
    assert [call.args[2] for call in builtin.retrieve_relevant_sections.await_args_list] == ["样品"]
    first = requests[1].messages[-1].content
    assert hit.image_url in first and "图 2-1 两类样品" in first and "(a) 蓝色样品" in first
    assert not any(text in first for text in ("未发布", "错误", "无相关资料", "无关章节"))
    details = [e.data["payload"]["details"] for e in events if e.type == "tool.completed"]
    # The supplemental search keeps its vector fallback in slot 2, before the image reference.
    assert [d["image_matches"][0]["n"] for d in details] == [1, 3]
    assert details[1]["retrieval_stats"]["multimodal_fallback_used"]
    assert [m["chunk_id"] for m in details[1]["matches"]] == ["neighbour", "chunk-2"]
    assert all(d["image_mode"] == "image_only" and d["image_count"] == 1 for d in details)
    assert details[0]["count"] == 1
    assert details[0]["image_matches"][0]["context_status"] == "chunk"
    assert ctx.image_path not in str(details)
    answer = events[-1].data["payload"]
    if source_removed:
        assert "失效" in answer["output"] and not answer["citations"]
        assert answer["image_sources_invalidated"] and not answer["prompt_preview"]
    else:
        citation, = answer["citations"]
        assert (citation["n"], citation["source_id"], citation["chunk_id"]) == (1, hit.source_id, "chunk-2")


@pytest.mark.parametrize("strategy", ["vector", "multi_jev"])
async def test_mixed_query_preserves_user_text_and_order(picture, monkeypatch, strategy):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    monkeypatch.setattr(builtin, "exact_image_ids", AsyncMock(return_value={hit.id}))
    ctx.original_query = "原始问题"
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


async def test_caption_does_not_prove_identity_or_suppress_image_to_text(picture):
    ctx, doc, hit = picture
    await _add_chunks(ctx, doc)
    image_vectors.search_images.return_value = [replace(hit, score=0.01)]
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
    assert result.data["image_matches"][0]["match_kind"] == "similar"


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


def test_displayed_image_keeps_its_source_beyond_the_uncited_top_three():
    url = "/api/v1/sources/book/assets/chapter.assets/images/p.jpg?publication=p"
    refs = [{"n": i, "source_id": "book", "chunk_id": str(i)} for i in range(1, 10)]
    image = {"n": 9, "source_id": "book", "image_url": url}
    answer = f"![样品]({url})"
    _, citations = _finalize_answer_citations(answer, refs, image_matches=[image])
    assert [(c["n"], c["mapped"]) for c in citations] == [(9, False)]
    _, citations = _finalize_answer_citations(answer + " [9]", refs, image_matches=[image])
    assert [(c["n"], c["mapped"]) for c in citations] == [(9, True)]
    _, citations = _finalize_answer_citations(answer, refs, image_matches=[{**image, "n": None}])
    assert not citations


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
    assert "image_mode" not in result.data and ctx.image_recall is None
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
    ctx.engine_manager.settings.active_vector_generation = "a" * 32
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
