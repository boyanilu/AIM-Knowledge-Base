"""全局搜索只公开快速/精确两档，并始终保持信源 fan-out 边界。"""

import asyncio
import time
import uuid
from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import delete


async def _register(client: httpx.AsyncClient) -> dict[str, str]:
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "search-strategy@t.com", "password": "password123"},
    )
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def test_ranked_candidates_are_opt_in_on_native_search_requests() -> None:
    from sag_api.schemas.search import EvalCompareRequest, GlobalSearchRequest, SearchRequest

    assert SearchRequest(query="q").include_ranked_candidates is False
    assert GlobalSearchRequest(query="q").include_ranked_candidates is False
    assert EvalCompareRequest(query="q", strategies=["vector", "multi"]).include_ranked_candidates is False
    assert GlobalSearchRequest(
        query="q",
        include_ranked_candidates=True,
    ).include_ranked_candidates is True


@pytest.mark.asyncio
async def test_global_search_forwards_validated_strategy(published_inputs):
    from sag_api.core.deps import get_engine_manager
    from sag_api.main import app
    from sag_api.sag.dto import (
        EntityInfo,
        GraphAssociationInfo,
        GraphEventInfo,
        RetrievedSection,
        SearchOutcome,
        SourceGraphInfo,
    )

    class RecordingEngine:
        strategy: str | None = None
        top_k: int | None = None
        event_top_k: int | None = None
        include_ranked_candidates = False

        def __init__(self):
            self.started: set[str] = set()
            self.parallel_gate = asyncio.Event()

        async def _meet_parallel_gate(self, channel: str) -> None:
            self.started.add(channel)
            if len(self.started) == 2:
                self.parallel_gate.set()
            await asyncio.wait_for(self.parallel_gate.wait(), timeout=1)

        async def provision(self, *_args):
            return None

        async def search_many(
            self,
            targets,
            query,
            *,
            strategy=None,
            top_k=None,
            include_ranked_candidates=False,
            source_ids_by_config=None,
        ):
            await self._meet_parallel_gate("chunks")
            self.strategy = strategy
            self.top_k = top_k
            self.include_ranked_candidates = include_ranked_candidates
            source_config_id = targets[0][0]
            assert source_ids_by_config == {source_config_id: ("document-1",)}
            return SearchOutcome(
                query=query,
                sections=[
                    RetrievedSection(
                        chunk_id="chunk-1",
                        heading="原始分块标题",
                        content="原始分块正文",
                        score=0.82,
                        source_config_id=source_config_id,
                        source_id='document-1',
                    )
                ],
                stats={
                    "strategy": strategy,
                    "ranked_candidates": [
                        {
                            "rank": 1,
                            "chunk_id": "candidate-1",
                            "title": "候选标题",
                            "score": 0.91,
                            "recall_channels": ["event_vector"],
                            "source_config_id": source_config_id,
                        }
                    ],
                },
            )

        async def search_event_scores(self, query, sources_by_config, *, limit=None, source_ids_by_config=None):
            await self._meet_parallel_gate("events")
            self.event_top_k = limit
            source_config_id = next(iter(sources_by_config))
            assert source_ids_by_config == {source_config_id: ("document-1",)}
            # The directly recalled event belongs to another chunk. This is the
            # sparse-event case that chunk-only graph mapping used to lose.
            return {(source_config_id, "event-1"): 0.94}

        async def graph_for_sections(self, sections, sources_by_config, **kwargs):
            source_config_id = sections[0].source_config_id
            assert kwargs["event_scores"] == {(source_config_id, "event-1"): 0.94}
            return SourceGraphInfo(
                events=[
                    GraphEventInfo(
                        id="event-1",
                        source_config_id=source_config_id,
                        source_id="document-1",
                        chunk_id="event-chunk-not-in-section-results",
                        title="外卖骑手收入变化",
                        summary="报告分析了工作时长、技能与收入之间的关系。",
                        category="劳动研究",
                        score=0.94,
                    )
                ],
                entities=[
                    EntityInfo(
                        id="entity-1",
                        name="外卖骑手",
                        type="职业",
                        description="平台配送劳动者",
                        heat=1,
                    )
                ],
                associations=[
                    GraphAssociationInfo(event_id="event-1", entity_id="entity-1")
                ],
            )

    engine = RecordingEngine()
    app.dependency_overrides[get_engine_manager] = lambda: engine
    try:
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                headers = await _register(client)
                source = await client.post(
                    "/api/v1/sources",
                    headers=headers,
                    json={"name": "检索策略测试源"},
                )
                assert source.status_code == 201, source.text
                await published_inputs(source.json()["id"], 'document-1')

                response = await client.post(
                    "/api/v1/search",
                    headers=headers,
                    json={
                        "query": "策略测试",
                        "source_ids": [source.json()["id"]],
                        "strategy": "multi",
                        "top_k": 7,
                        "include_ranked_candidates": True,
                    },
                )
                assert response.status_code == 200, response.text
                assert engine.strategy == "multi"
                # 对外仍返回 7 条；内部有界扩大候选池，之后统一重排与过滤。
                assert engine.top_k == 21
                assert engine.event_top_k == 7
                assert engine.include_ranked_candidates is True
                assert engine.started == {"chunks", "events"}
                assert response.json()["stats"]["strategy"] == "multi"
                result = response.json()
                assert result["stats"]["requested_top_k"] == 7
                assert result["stats"]["candidate_top_k"] == 21
                assert result["stats"]["event_candidates"] == 1
                assert result["stats"]["event_hits"] == 1
                assert result["stats"]["event_recall"] == "vector+chunk"
                assert result["stats"]["ranked_candidates"][0]["chunk_id"] == "candidate-1"
                assert "[1]" in result["summary"]
                assert result["events"][0]["title"] == "外卖骑手收入变化"
                assert result["events"][0]["chunk_id"] == "event-chunk-not-in-section-results"
                assert result["events"][0]["summary"].startswith("报告分析")
                assert result["events"][0]["source_id"] == source.json()["id"]
                assert result["entities"][0]["name"] == "外卖骑手"
                assert result["relations"][0]["kind"] == "mentions"

                deprecated = await client.post(
                    "/api/v1/search",
                    headers=headers,
                    json={"query": "策略测试", "strategy": "atomic"},
                )
                assert deprecated.status_code == 422

                invalid = await client.post(
                    "/api/v1/search",
                    headers=headers,
                    json={"query": "策略测试", "strategy": "unknown"},
                )
                assert invalid.status_code == 422
    finally:
        app.dependency_overrides.pop(get_engine_manager, None)


@pytest.mark.asyncio
async def test_search_many_caps_candidates_and_concurrency(monkeypatch):
    from sag_api.core.config import settings
    from sag_api.sag.dto import SearchOutcome
    from sag_api.sag.engine_manager import EngineManager

    monkeypatch.setattr(settings, "search_source_candidate_limit", 2)
    monkeypatch.setattr(settings, "search_source_concurrency", 1)
    manager = EngineManager(settings)
    active = 0
    peak = 0
    calls: list[str] = []

    async def fake_search(source_config_id, query, **_kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        calls.append(source_config_id)
        await asyncio.sleep(0)
        active -= 1
        return SearchOutcome(query=query, sections=[])

    monkeypatch.setattr(manager, "search", fake_search)
    outcome = await manager.search_many(
        [(f"source-{index}", None) for index in range(5)],
        "有界检索",
        strategy="multi",
    )

    assert calls == ["source-0", "source-1"]
    assert peak == 1
    assert outcome.stats == {
        "sources": 2,
        "sources_requested": 5,
        "source_limit_applied": True,
        "candidates": 0,
        "requested_strategy": "multi",
        "effective_strategy": "multi",
        "fallback_used": False,
        "source_stats": {
            scid: {"status": "ok", "effective_strategy": "multi", "fallback_used": False, "fallback_reason": None}
            for scid in calls
        },
    }


@pytest.mark.parametrize(("reason", "category"), [
    ("ranking_timeout", "ranking_timeout"),
    ("invalid_model_output: diagnostic", "invalid_model_output"),
])
async def test_multi_reports_coarse_ranking_with_hits_without_retry(monkeypatch, reason, category):
    from sag_api.core.config import Settings
    from sag_api.sag import EngineManager, RetrievedSection, SearchOutcome

    manager = EngineManager(Settings(_env_file=None, search_fallback_vector=True))

    async def raw(scid, query, *, strategy, **kwargs):
        assert strategy == "multi"
        hit = RetrievedSection(chunk_id=scid, score=0.8)
        ranking = {"method": "llm", "fallback_reason": reason if scid == "coarse" else None}
        return SearchOutcome(query=query, sections=[hit], stats={"ranking": ranking})

    monkeypatch.setattr(manager, "_search_raw", raw)
    single = await manager.search("coarse", "q", strategy="multi")
    assert single.stats["effective_strategy"] == "multi" and single.stats["fallback_used"]
    assert single.stats["fallback_reason"] == single.stats["ranking"]["fallback_reason"] == category

    targets = [("ranked", None), ("coarse", None)]
    first, second = [
        await manager.search_many(order, "q", strategy="multi") for order in (targets, targets[::-1])
    ]
    assert first == second
    assert {hit.chunk_id for hit in first.sections} == {"ranked", "coarse"}
    assert first.stats["effective_strategy"] == "multi" and first.stats["fallback_used"]
    assert first.stats["ranking"] == {"method": "llm", "fallback_reason": category}
    assert first.stats["source_stats"]["coarse"]["fallback_reason"] == category
    assert not first.stats["source_stats"]["ranked"]["fallback_used"]


@pytest.mark.parametrize(("cause", "reason"), [
    (None, "empty_results"), (TimeoutError, "timeout"), (RuntimeError, "search_error"),
])
async def test_search_many_reports_partial_vector_fallback_in_either_order(monkeypatch, cause, reason):
    from sag_api.core.config import Settings
    from sag_api.sag import EngineManager, RetrievedSection, SearchOutcome

    manager = EngineManager(Settings(_env_file=None, search_fallback_vector=True))

    async def raw(scid, query, *, strategy, **kwargs):
        if strategy != "vector" and scid != "fast":
            if cause:
                raise cause("private diagnostic")
            return SearchOutcome(query=query, sections=[])
        hit = RetrievedSection(chunk_id=scid, score=0.8)
        if scid == "fast":
            hit.score = 1 / 61
            hit.metadata = {"score_source": "rrf", "vector_score": 0.97}
        return SearchOutcome(query=query, sections=[hit])

    monkeypatch.setattr(manager, "_search_raw", raw)
    targets = [("fast", None), ("fallback", None)]
    first, second = [
        await manager.search_many(order, "q", strategy="multi_es_fast") for order in (targets, targets[::-1])
    ]
    assert first == second
    assert [hit.chunk_id for hit in first.sections] == ["fast", "fallback"]
    assert first.stats["effective_strategy"] == "multi_es_fast" and first.stats["fallback_used"]
    assert first.stats["source_stats"]["fallback"] == {
        "status": "ok", "effective_strategy": "vector", "fallback_used": True, "fallback_reason": reason,
    }
    one = await manager.search_many(targets[::-1], "q", strategy="multi_es_fast", top_k=1)
    assert [hit.chunk_id for hit in one.sections] == ["fast"]
    all_vector = await manager.search_many(targets[1:], "q", strategy="multi_es_fast")
    assert all_vector.stats["effective_strategy"] == "vector"


@pytest.mark.parametrize("strategy", ["vector", "multi_es_fast", "multi", "multi_jev"])
async def test_search_scope_reaches_engine_with_every_published_input(monkeypatch, strategy):
    from aimlab.sag.pipeline import SearchHit, SearchResult

    from sag_api.core.config import Settings
    from sag_api.sag import EngineManager

    manager = EngineManager(Settings(_env_file=None, jev_endpoint="https://jev.invalid/score"))
    captured = []

    @asynccontextmanager
    async def read(*args, **kwargs):
        class Engine:
            async def search(self, request):
                captured.append(request.scope.source_ids)
                return SearchResult(query=request.query, original_query=request.query, chunks=(
                    SearchHit(id="chunk", score=0.95, data_source_id="cfg", source_id=request.scope.source_ids[-1]),
                ))
        yield Engine()

    monkeypatch.setattr(manager, "read", read)
    for count in (999, 1000, 1001):
        published = tuple(f"pub{i:04d}" for i in range(count))
        result = await manager.search_many(
            [("cfg", None)], "q", strategy=strategy, source_ids_by_config={"cfg": published},
            include_ranked_candidates=True,
        )
        assert captured == [published]
        assert [s.source_id for s in result.sections] == [published[-1]]
        assert not result.stats["fallback_used"]
        captured.clear()


async def test_search_many_surfaces_failed_sources_without_losing_successful_peers(monkeypatch):
    from sag_api.core.config import Settings
    from sag_api.core.errors import UpstreamError
    from sag_api.sag import EngineManager, RetrievedSection, SearchOutcome

    manager = EngineManager(Settings(_env_file=None))

    async def raw(scid, query, *, source_ids, **kwargs):
        if scid == "large":
            assert len(source_ids) == 1001
            raise UpstreamError("SearchScope validation failed")
        return SearchOutcome(query=query, sections=[RetrievedSection(chunk_id="visible", score=0.8)])

    monkeypatch.setattr(manager, "_search_raw", raw)
    targets = [("large", None), ("peer", None)]
    inputs = {"large": tuple(str(i) for i in range(1001)), "peer": ("published",)}
    partial = await manager.search_many(targets, "q", strategy="multi", source_ids_by_config=inputs)
    assert [s.chunk_id for s in partial.sections] == ["visible"]
    assert partial.stats["partial"] is True
    assert partial.stats["source_stats"]["large"] == {"status": "failed", "error_code": "upstream_error"}
    assert "SearchScope" not in str(partial.stats)
    with pytest.raises(UpstreamError, match="SearchScope"):
        await manager.search_many(targets[:1], "q", strategy="multi", source_ids_by_config=inputs)


@pytest.mark.asyncio
async def test_vector_search_many_uses_one_cross_source_embedding(monkeypatch, document_engine_manager):
    from unittest.mock import AsyncMock

    from aimlab.sag.core.adapters import VectorHit

    manager = document_engine_manager
    first = next(iter(manager._slots))
    resources = manager._slots[first].engine.resources
    embed = AsyncMock(return_value=[0.1, 0.2])
    store = AsyncMock(return_value=[
        VectorHit(
            id="chunk-2", score=0.88,
            payload={
                "source_id": "document-2", "data_source_id": "source-2",
                "heading": "跨源命中", "content": "只生成一次查询向量。", "rank": 3,
            },
        ),
    ])
    monkeypatch.setattr(resources.embedding, "generate", embed)
    monkeypatch.setattr(resources.vector, "query", store)

    outcome = await manager.search_many([(first, None), ("source-2", None)], "跨源查询", strategy="vector", top_k=9)

    embed.assert_awaited_once_with("跨源查询")
    store.assert_awaited_once()
    collection, request = store.await_args.args
    assert (collection, request.vector_field, request.limit) == ("source_chunks", "content_vector", 9)
    assert outcome.sections[0].chunk_id == "chunk-2"
    assert outcome.stats["chunk_recall"] == "batch-vector"


@pytest.mark.asyncio
async def test_batch_vector_timeout_does_not_pay_legacy_timeout_again(monkeypatch):
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager

    manager = EngineManager(settings)

    async def timed_out(*_args, **_kwargs):
        raise TimeoutError

    async def legacy_search(*_args, **_kwargs):  # pragma: no cover - regression guard
        raise AssertionError("timed-out batch recall must not enter legacy fan-out")

    monkeypatch.setattr(manager, "_search_chunk_vectors", timed_out)
    monkeypatch.setattr(manager, "search", legacy_search)

    outcome = await manager.search_many(
        [("source-1", None)],
        "超时仍返回",
        strategy="vector",
        top_k=8,
    )

    assert outcome.sections == []
    assert outcome.stats["chunk_recall"] == "batch-vector-timeout"


@pytest.mark.asyncio
async def test_single_source_timeout_includes_lock_queue(monkeypatch):
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager

    monkeypatch.setattr(settings, "search_source_timeout", 1.0)
    manager = EngineManager(settings)

    @asynccontextmanager
    async def blocked_use(*_args, **_kwargs):
        await asyncio.Event().wait()
        yield  # pragma: no cover - timeout must happen before acquisition

    monkeypatch.setattr(manager, "read", blocked_use)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await manager._search_raw(
            "source-queued",
            "排队超时",
            source=None,
            strategy="vector",
            top_k=5,
        )

    assert time.monotonic() - started < 1.5


@pytest.mark.asyncio
async def test_search_source_candidates_use_database_limit_and_explicit_order(monkeypatch):
    from sag_api.core.config import settings
    from sag_api.core.db import SessionLocal
    from sag_api.core.errors import ValidationError
    from sag_api.db.models import Source
    from sag_api.main import app
    from sag_api.services.source_service import search_source_candidates

    monkeypatch.setattr(settings, "search_source_candidate_limit", 2)
    ids = [uuid.uuid4().hex for _ in range(3)]
    async with app.router.lifespan_context(app):
        async with SessionLocal() as session:
            session.add_all(
                [
                    Source(
                        id=source_id,
                        name=f"候选源 {index}",
                        sag_source_config_id=(f"candidate-{source_id}")[:36],
                        chunk_count=10_000 + index,
                        event_count=index,
                    )
                    for index, source_id in enumerate(ids)
                ]
            )
            await session.commit()

            implicit = await search_source_candidates(session)
            explicit = await search_source_candidates(session, [ids[0], ids[2]])
            with pytest.raises(ValidationError) as captured:
                await search_source_candidates(session, ids)

            assert [source.id for source in implicit] == [ids[2], ids[1]]
            assert [source.id for source in explicit] == [ids[0], ids[2]]
            assert captured.value.code == "too_many_search_sources"

            await session.execute(delete(Source).where(Source.id.in_(ids)))
            await session.commit()


@pytest.mark.asyncio
async def test_multi_es_fast_uses_typed_engine_search_contract(monkeypatch):
    """门面 multi_es_fast → 0.8.2 pruned_expand_rff typed SearchRequest。

    这是 vector vs multi_es_fast 评测能真的分出差异的前提:如果翻译层错把 multi_es_fast
    折成 vector,eval-compare 会给出两列相同结果。
    """
    from aimlab.sag.pipeline import SearchHit, SearchRequest, SearchResult

    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager

    monkeypatch.setattr(settings, "sag_vector_provider", "lancedb")
    manager = EngineManager(settings)
    captured_strategies: list[str] = []
    captured_output_flags: list[bool] = []

    @asynccontextmanager
    async def fake_use(*_args, **_kwargs):
        class _Engine:
            async def search(self, request):
                assert isinstance(request, SearchRequest)
                captured_strategies.append(request.options.strategy)
                captured_output_flags.append(request.options.output.include_ranked_candidates)
                assert request.scope.data_source_ids == ("cfg-1",)
                assert request.options.top_k == 6
                assert request.options.return_type == "chunk"
                return SearchResult(
                    query=request.query,
                    original_query=request.query,
                    chunks=(
                        SearchHit(
                            id="c1",
                            chunk_id="c1",
                            title="h",
                            content="body",
                            score=0.5,
                            data_source_id="cfg-1",
                            metadata={"rank": 1},
                        ),
                    ),
                    stats={"chunk_recall": "pruned_expand_rff"},
                )

        yield _Engine()

    monkeypatch.setattr(manager, "read", fake_use)

    outcome = await manager.search(
        "cfg-1",
        "外卖骑手收入",
        strategy="multi_es_fast",
        top_k=6,
        include_ranked_candidates=True,
    )

    assert captured_strategies == ["pruned_expand_rff"]
    assert captured_output_flags == [True]
    assert outcome.sections[0].chunk_id == "c1"
    assert outcome.sections[0].heading == "h"
    assert outcome.sections[0].source_config_id == "cfg-1"
    assert outcome.stats["requested_strategy"] == "multi_es_fast"
    assert outcome.stats["effective_strategy"] == "multi_es_fast"
    assert outcome.stats["fallback_used"] is False


@pytest.mark.asyncio
async def test_search_many_aggregates_ranked_candidates_with_source_provenance(monkeypatch):
    from sag_api.core.config import settings
    from sag_api.sag.dto import SearchOutcome
    from sag_api.sag.engine_manager import EngineManager

    manager = EngineManager(settings)

    async def fake_search(source_config_id, query, **kwargs):
        assert kwargs["include_ranked_candidates"] is True
        return SearchOutcome(
            query=query,
            sections=[],
            stats={
                "ranked_candidates": [
                    {
                        "rank": 1,
                        "chunk_id": f"chunk-{source_config_id}",
                        "score": 0.8,
                        "recall_channels": ["event_vector"],
                    }
                ]
            },
        )

    monkeypatch.setattr(manager, "search", fake_search)
    outcome = await manager.search_many(
        [("source-a", None), ("source-b", None)],
        "归因",
        strategy="multi",
        include_ranked_candidates=True,
    )

    assert [item["source_config_id"] for item in outcome.stats["ranked_candidates"]] == [
        "source-a",
        "source-b",
    ]


@pytest.mark.parametrize("strategy", ["multi", "multi_es_fast", "atomic"])
def test_mixed_search_gated_by_lexical_capability(monkeypatch, strategy):
    """provider 不支持 lexical_search 时,门面策略必须回退到 settings.search_strategy(通常是 vector)。

    Web 端灰置只是提示,后端必须自己拦住,否则会打到不支持 BM25 的向量库。
    """
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager

    monkeypatch.setattr(settings, "sag_vector_provider", "pgvector")
    monkeypatch.setattr(settings, "search_strategy", "multi")
    manager = EngineManager(settings)

    assert manager._effective_search_strategy(strategy) == "vector"
    assert manager._effective_search_strategy(None) == "vector"


def test_strategies_capability_report_marks_mixed_search_disabled_on_pgvector(monkeypatch):
    """capabilities API 直接透传的形状。UI 灰置 + tooltip 靠这里返回的 disabled map。"""
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager

    monkeypatch.setattr(settings, "sag_vector_provider", "pgvector")
    report = EngineManager.strategies_capability_report(settings)

    assert report["enabled"] == ["vector"]
    for strategy in ("multi", "multi_es_fast", "multi_jev"):
        disabled_entry = report["disabled"][strategy]
        assert disabled_entry["reason"] == "vector_provider_lacks_lexical"
        assert "pgvector" in disabled_entry["message"]

    monkeypatch.setattr(settings, "sag_vector_provider", "lancedb")
    ok_report = EngineManager.strategies_capability_report(settings)
    assert set(ok_report["enabled"]) == {"vector", "multi", "multi_es_fast"}
    assert ok_report["disabled"]["multi_jev"]["reason"] == "jev_not_configured"


@pytest.mark.asyncio
async def test_capabilities_endpoint_exposes_disabled_strategies(monkeypatch):
    """Web 端读的 /system/capabilities 必须把 disabled map 透传给前端灰置逻辑。"""
    from sag_api.core.config import settings
    from sag_api.main import app

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        # Preview pgvector capabilities without starting a PostgreSQL deployment.
        monkeypatch.setattr(settings, "sag_vector_provider", "pgvector")
        monkeypatch.setattr(settings, "search_source_candidate_limit", 3)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            response = await client.get("/api/v1/system/capabilities")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["search_source_candidate_limit"] == 3
    assert payload["search_strategies"] == ["vector"]
    assert payload["search_strategies_disabled"]["multi"]["reason"] == "vector_provider_lacks_lexical"
    assert "multi_es_fast" in payload["search_strategies_disabled"]
    assert (
        payload["search_strategies_disabled"]["multi_es_fast"]["reason"]
        == "vector_provider_lacks_lexical"
    )


@pytest.mark.asyncio
async def test_eval_compare_returns_two_strategies_and_skips_judge(monkeypatch, published_inputs):
    """/search/eval-compare 的端到端形状:两列结果 + judge 因 LLM 未配置被跳过。

    模拟 curl POST。真跑要求本地 LLM 已配置,这里只覆盖形状 + 关键字段(strategy 命名、
    stats 保留 requested_strategy、judge_reason 说明未运行原因)。
    """
    from sag_api.core.config import settings
    from sag_api.core.deps import get_engine_manager, get_llm
    from sag_api.main import app
    from sag_api.sag.dto import RetrievedSection, SearchOutcome

    monkeypatch.setattr(settings, "sag_vector_provider", "lancedb")

    class StubEngine:
        async def provision(self, *_args, **_kwargs):
            return None

        async def search_many(
            self,
            targets,
            query,
            *,
            strategy=None,
            top_k=None,
            include_ranked_candidates=False,
            source_ids_by_config=None,
        ):
            assert include_ranked_candidates is False
            source_config_id = targets[0][0] if targets else "cfg-0"
            assert source_ids_by_config == {source_config_id: ("eval-document",)}
            # Vector vs multi_es_fast: 用不同 heading 让两列可视化上真的不一样,
            # 从而证明翻译层能触达 SAG 引擎、而不是折成同一个 pipeline。
            heading = (
                "vector-hit" if strategy == "vector" else "multi_es-hit"
            )
            return SearchOutcome(
                query=query,
                sections=[
                    RetrievedSection(
                        chunk_id=f"chunk-{strategy}",
                        heading=heading,
                        content="片段正文",
                        score=0.8,
                        source_config_id=source_config_id,
                        source_id='eval-document',
                    )
                ],
                stats={
                    "requested_strategy": strategy,
                    "effective_strategy": strategy,
                    "fallback_used": False,
                    "candidates": 1,
                    "relevant": 1,
                },
            )

    class NoLLM:
        configured = False

    app.dependency_overrides[get_engine_manager] = lambda: StubEngine()
    app.dependency_overrides[get_llm] = lambda: NoLLM()

    try:
        transport = httpx.ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                headers = await _register_eval(client)
                source = await client.post(
                    "/api/v1/sources",
                    headers=headers,
                    json={"name": "eval-compare 测试源"},
                )
                assert source.status_code == 201, source.text
                await published_inputs(source.json()["id"], 'eval-document')

                response = await client.post(
                    "/api/v1/search/eval-compare",
                    headers=headers,
                    json={
                        "query": "外卖骑手收入",
                        "strategies": ["vector", "multi_es_fast"],
                        "source_ids": [source.json()["id"]],
                        "top_k": 5,
                        "judge": True,
                    },
                )
    finally:
        app.dependency_overrides.pop(get_engine_manager, None)
        app.dependency_overrides.pop(get_llm, None)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["query"] == "外卖骑手收入"
    assert [row["strategy"] for row in payload["results"]] == ["vector", "multi_es_fast"]
    # 两列各自透传了本策略名,方便 UI 打标签。
    assert payload["results"][0]["stats"]["requested_strategy"] == "vector"
    assert payload["results"][1]["stats"]["requested_strategy"] == "multi_es_fast"
    # 两列结果确实不同(证明翻译层没把 multi_es_fast 折成 vector)。
    assert (
        payload["results"][0]["sections"][0]["heading"]
        != payload["results"][1]["sections"][0]["heading"]
    )
    # LLM 未配置时 judge 被显式禁用,且给出人可读的原因。
    assert payload["judge_enabled"] is False
    assert payload["judges"] == []
    assert payload["judge_reason"] is not None


async def _register_eval(client: httpx.AsyncClient) -> dict[str, str]:
    """独立的注册辅助,避免和主 register 复用同一个邮箱触发唯一约束。"""
    response = await client.post(
        "/api/v1/auth/register",
        json={"email": "eval-compare@t.com", "password": "password123"},
    )
    assert response.status_code == 201, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.mark.asyncio
async def test_vector_search_binds_published_inputs_to_their_ranges_before_top_k(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock

    from aimlab.sag.core.adapters import VectorRecord
    from aimlab.sag.db.models import SAGSourceManifest

    from sag_api.core.config import Settings
    from sag_api.sag.engine_manager import EngineManager

    query = [1.0, 0.0] * 8
    weaker = [0.8, 0.6] * 8
    targets = [("first", None), ("second", None)]
    published = {"first": ("doc",), "second": ("other",)}
    manager = EngineManager(Settings(
        _env_file=None, data_dir=str(tmp_path), embedding_schema_dimensions=len(query),
        llm_model="offline", llm_api_key="test-key", llm_base_url="https://example.invalid/v1",
    ))
    try:
        await manager.provision("first")
        resources = manager._slots["first"].engine.resources
        embed = AsyncMock(return_value=query)
        monkeypatch.setattr(resources.embedding, "generate", embed)
        async with resources.relational.session_factory().begin() as session:
            session.add(SAGSourceManifest(
                data_source_id="first", source_id="doc", source_type="ARTICLE", active_generation_id="now",
                operation_id="test", fence_scope="test", fence_token=1, status="ready",
            ))
        for collection in ("source_chunks", "event_vectors_wide"):
            records = []
            for record_id, partition, generation, vector in (
                ("wrong-document", "second", None, query),
                ("obsolete", "first", "old", query),
                ("visible", "first", "now", weaker),
            ):
                payload = {"data_source_id": partition, "source_id": "doc", "generation_id": generation}
                vectors = {"content_vector": vector}
                if collection == "event_vectors_wide":
                    vectors["title_vector"] = vector
                records.append(VectorRecord(record_id, payload, vectors))
            assert (await resources.vector.upsert(collection, records)).failure_count == 0
        text = await manager.search_many(
            targets, "目标主题", strategy="vector", top_k=1, source_ids_by_config=published,
        )
        image = await manager.search_chunk_vectors_by_vector(
            targets, query, top_k=1, requested_sources=2, source_ids_by_config=published,
        )
        scores = await manager.search_event_scores("目标主题", dict(targets), source_ids_by_config=published)
        assert text.stats["chunk_recall"] == "batch-vector"
        assert image.stats["chunk_recall"] == "multimodal-vector"
        for result in (text, image):
            assert [section.chunk_id for section in result.sections] == ["visible"]
        assert list(scores) == [("first", "visible")]
        assert scores["first", "visible"] == pytest.approx(0.93)
        assert embed.await_count == 2
    finally:
        await manager.aclose_all()


@pytest.mark.asyncio
async def test_grep_scopes_published_document_before_limit():
    from aimlab.sag.db.models import SourceChunk

    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager

    source_config_id = f"grep-{uuid.uuid4().hex}"[:36]
    manager = EngineManager(settings)
    try:
        await manager.provision(source_config_id)
        session_factory = await manager.get_sag_session_factory(source_config_id)
        async with session_factory() as session:
            session.add_all(
                [
                    SourceChunk(
                        id=uuid.uuid4().hex,
                        data_source_id=source_config_id,
                        source_type="ARTICLE",
                        source_id="hidden-document",
                        heading="隐藏文档",
                        content="唯一关键词",
                        rank=0,
                    ),
                    SourceChunk(
                        id=uuid.uuid4().hex,
                        data_source_id=source_config_id,
                        source_type="ARTICLE",
                        source_id="visible-document",
                        heading="健康文档",
                        content="唯一关键词" + "ß" * 800 + "\nStraße\n",
                        rank=1,
                    ),
                ]
            )
            await session.commit()

        rows = await manager.grep_chunks(
            source_config_id,
            "唯一关键词",
            limit=1,
            source_ids=("visible-document",),
        )
        # Both the preceding characters and the match expand under casefold.
        # The excerpt and title must still use the original source positions.
        for query in ("straße", "STRASSE"):
            hit, = await manager.grep_chunks(
                source_config_id, query, limit=1, source_ids=("visible-document",),
            )
            assert hit["heading"] == "Straße" and "Straße" in hit["snippet"]
    finally:
        await manager.aclose_all()

    assert [row["source_id"] for row in rows] == ["visible-document"]


@pytest.mark.asyncio
async def test_semantic_search_preserves_strategy_ranked_results_and_publication_scope(monkeypatch):
    from sag_api.core.config import settings
    from sag_api.sag import RetrievedSection, SearchOutcome
    from sag_api.sag.engine_manager import EngineManager

    manager = EngineManager(settings)

    async def semantic_recall(scid, query, *, strategy, source_ids, include_ranked_candidates, **_kwargs):
        assert strategy == "multi_es_fast"
        assert source_ids == ("visible-document",)
        assert include_ranked_candidates is True
        return SearchOutcome(
            query=query,
            sections=[RetrievedSection(
                chunk_id="visible-chunk", heading="健康文档", content="精确模式保留发布范围。",
                score=0.9, source_id="visible-document", source_config_id=scid,
            )],
            stats={"ranked_candidates": [{"chunk_id": "visible-chunk", "score": 0.9}]},
        )

    monkeypatch.setattr(manager, "_search_raw", semantic_recall)
    outcome = await manager.search_many(
        [("source-1", None)], "目标主题", strategy="multi_es_fast", top_k=8,
        source_ids_by_config={"source-1": ("visible-document",)},
        include_ranked_candidates=True,
    )

    assert [section.chunk_id for section in outcome.sections] == ["visible-chunk"]
    assert outcome.stats["requested_strategy"] == "multi_es_fast"
    assert outcome.stats["effective_strategy"] == "multi_es_fast"
    assert outcome.stats["ranked_candidates"][0]["chunk_id"] == "visible-chunk"


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["vector", "multi"])
async def test_batch_failure_and_semantic_fallback_retain_publication_scope(monkeypatch, strategy):
    from sag_api.core.config import settings
    from sag_api.sag import RetrievedSection, SearchOutcome
    from sag_api.sag.engine_manager import EngineManager

    manager = EngineManager(settings)

    async def broken_batch(*_args, **_kwargs):
        raise RuntimeError("vector backend unavailable")

    async def scoped_recall(scid, query, *, strategy, source_ids, **_kwargs):
        assert source_ids == ("visible-document",)
        if strategy == "multi":
            return SearchOutcome(query=query, sections=[])
        return SearchOutcome(
            query=query,
            sections=[RetrievedSection(
                chunk_id="visible-chunk", heading="健康文档", content="后备查询仍使用发布范围。",
                score=0.9, source_id="visible-document", source_config_id=scid,
            )],
        )

    monkeypatch.setattr(manager, "_search_chunk_vectors", broken_batch)
    monkeypatch.setattr(manager, "_search_raw", scoped_recall)
    outcome = await manager.search_many(
        [("source-1", None)], "目标主题", strategy=strategy, top_k=8,
        source_ids_by_config={"source-1": ("visible-document",)},
    )

    assert [section.chunk_id for section in outcome.sections] == ["visible-chunk"]
    assert outcome.stats["effective_strategy"] == "vector"
