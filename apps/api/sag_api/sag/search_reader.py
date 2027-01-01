"""检索读侧 —— 从 `EngineManager` 拆出的召回路径。

含单源检索（`search`，带精确→快速回退）、多源并发检索（`search_many`）、
跨源分块向量召回（`_search_chunk_vectors`）与事件向量召回（`search_event_scores`）。
策略判定（门面名 -> 引擎名、能力回退）仍由 `EngineManager` 持有，经
`EngineAccess` 注入，避免把配置耦合带进检索实现。
"""

from __future__ import annotations

import asyncio
import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Literal

from aimlab.sag.pipeline import (
    RankingOptions,
    SearchOptions,
    SearchOutputOptions,
    SearchRequest,
    SearchScope,
    VectorRecallResult,
)

from sag_api.core.chatbot_runtime import query_operation
from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ApiError, ConfigurationError, ServiceUnavailableError
from sag_api.core.logging import get_logger
from sag_api.enums import normalize_search_strategy
from sag_api.sag.dto import RetrievedSection, SearchOutcome, table_location
from sag_api.sag.errors import map_sag_errors
from sag_api.sag.query_adapters import share_query_embedding

if TYPE_CHECKING:
    from sag_api.core.config import Settings
    from sag_api.db.models import Source
    from sag_api.sag.engine_access import EngineAccess

log = get_logger("sag")


def search_source_timeout_seconds(settings: Settings, strategy: str | None) -> float:
    """One source's lock, recall and ranking budget; excludes fan-out queueing."""
    timeout = max(1.0, settings.search_source_timeout)
    if (strategy or settings.search_strategy) == "multi_jev":
        timeout += settings.jev_ranking_timeout_seconds
    return timeout


def _jev_sort_key(section: RetrievedSection) -> tuple[int, float]:
    """Only compare scores within a scoring channel; JEV evidence comes first."""
    channel = section.metadata.get("score_source")
    priority = {"jev": 0, "event_score": 1, "query_chunk_fallback": 2}.get(channel, 3)
    return priority, -section.score if priority < 3 else 0.0


def minimum_similarity(strongest: float) -> float:
    return max(0.35, strongest * 0.68)


def merge_llm_selections(
    candidates: list[tuple[float, RetrievedSection]], *, limit: int, floor: float,
) -> list[tuple[float, RetrievedSection]]:
    """Respect each model's local order. Compare only the next eligible hit from each source."""
    groups: dict[str, list[tuple[float, RetrievedSection]]] = {}
    for score, hit in candidates:
        groups.setdefault(hit.source_config_id or "", []).append((score, hit))

    def local_key(item: tuple[float, RetrievedSection]) -> tuple[int, float]:
        score, hit = item
        # A weak selection must not displace stronger evidence before the final
        # relevance check. Keep it available for a possible lexical match.
        if hit.llm_selected and hit.relevance_score >= floor:
            return (0, 0.0)
        return (1, -score)

    for group in groups.values():
        group.sort(key=local_key)
    merged = []
    while groups and len(merged) < limit:
        source = min(groups, key=lambda key: (-groups[key][0][0], key))
        merged.append(groups[source].pop(0))
        if not groups[source]:
            del groups[source]
    return merged


def _source_failure(error: Exception) -> dict[str, str]:
    if isinstance(error, ApiError):
        reason = error.code
    else:
        reason = "timeout" if isinstance(error, TimeoutError) else "search_error"
    return {"status": "failed", "error_code": reason}


def _execution(strategy: str, requested: str, reason: str | None = None) -> dict[str, Any]:
    if reason is None and strategy != normalize_search_strategy(requested):
        reason = "unsupported_strategy"
    return {"effective_strategy": strategy, "fallback_used": bool(reason), "fallback_reason": reason}


class SearchReader:
    """检索召回路径。"""

    def __init__(self, access: EngineAccess) -> None:
        self._access = access

    @query_operation
    async def _search_raw(
        self,
        source_config_id: str,
        query: str,
        *,
        source: Source | None,
        strategy: str,
        top_k: int,
        source_ids: tuple[str, ...] | None = None,
        include_ranked_candidates: bool = False,
    ) -> SearchOutcome:
        """单次检索（带每源时限）。超时抛 asyncio.TimeoutError。

        strategy 是门面名；进入引擎前翻译成引擎名。
        """
        timeout = search_source_timeout_seconds(self._access.settings, strategy)
        if source_ids is not None and not source_ids:
            return SearchOutcome(query=query, sections=[], stats={"candidates": 0})
        engine_strategy = self._access.engine_strategy(strategy)
        ranking_options = {}
        if strategy == "multi_jev":
            ranking_options["ranking"] = RankingOptions(
                timeout_seconds=self._access.settings.jev_ranking_timeout_seconds,
                on_timeout=self._access.settings.jev_failure_policy,
            )

        async def run() -> Any:
            # The timeout must include waiting for the per-source lock. Otherwise
            # concurrent searches can queue forever before the timed region starts.
            with map_sag_errors(stage=ErrorStage.RETRIEVE, search_strategy=strategy):
                async with self._access.read(source_config_id, source) as engine:
                    return await engine.search(
                        SearchRequest(
                            query=query,
                            scope=SearchScope(data_source_ids=(source_config_id,), source_ids=source_ids or ()),
                            options=SearchOptions(
                                strategy=engine_strategy,
                                top_k=top_k,
                                return_type="chunk",
                                output=SearchOutputOptions(
                                    include_ranked_candidates=include_ranked_candidates,
                                ),
                                **ranking_options,
                            ),
                        )
                    )

        try:
            result = await asyncio.wait_for(run(), timeout)
        except TimeoutError as error:
            if strategy == "multi_jev":
                raise ServiceUnavailableError(
                    "JEV 检索超时，请稍后重试", layer=ErrorLayer.ENGINE, stage=ErrorStage.RETRIEVE,
                ) from error
            raise
        outcome = SearchOutcome.from_result(result)
        if strategy == "multi_jev":
            ranking = outcome.stats.get("ranking") or {}
            ranked = ranking.get("method") == "jev" and not ranking.get("fallback_reason")
            for section in outcome.sections:
                if section.metadata.get("recall_channel") == "query_chunk_fallback":
                    section.metadata["score_source"] = "query_chunk_fallback"
                elif section.metadata.get("event_ids"):
                    section.metadata["score_source"] = "jev" if ranked else "event_score"
                else:
                    section.metadata["score_source"] = "unknown"
        return outcome

    @query_operation
    async def search(
        self,
        source_config_id: str,
        query: str,
        *,
        source: Source | None = None,
        strategy: str | None = None,
        top_k: int | None = None,
        source_ids: tuple[str, ...] | None = None,
        include_ranked_candidates: bool = False,
    ) -> SearchOutcome:
        """检索（韧性版）：精确模式超时/失败/空结果时回退快速模式。

        精确模式的查询侧含 LLM 实体抽取（慢且可能失败重试）；事件向量层缺失的源也会空转。
        回退把这类退化收敛为一次快速向量检索，可经 `search_fallback_vector=false` 关闭。
        """
        requested_strategy = strategy or self._access.settings.search_strategy
        target = (source_config_id, source) if source_ids is None or source_ids else None
        strategy = await self._access.effective_search_strategy(strategy, target)
        top_k = top_k or self._access.settings.search_top_k
        search_options: dict[str, Any] = {
            "source": source,
            "top_k": top_k,
        }
        if include_ranked_candidates:
            search_options["include_ranked_candidates"] = True
        if source_ids is not None:
            if not source_ids:
                return SearchOutcome(query=query, sections=[], stats={"candidates": 0})
            search_options["source_ids"] = source_ids
        try:
            outcome = await self._access.search_raw(
                source_config_id,
                query,
                strategy=strategy,
                **search_options,
            )
            if strategy == "multi_jev":
                ranking = outcome.stats.get("ranking") or {"method": "jev", "fallback_reason": None}
                return outcome.model_copy(update={"stats": {
                    **outcome.stats,
                    "requested_strategy": requested_strategy,
                    "effective_strategy": strategy,
                    "fallback_used": bool(ranking.get("fallback_reason")),
                    "ranking": ranking,
                }})
            if outcome.sections or strategy == "vector" or not self._access.settings.search_fallback_vector:
                stats = dict(outcome.stats)
                ranking = stats.get("ranking") or {}
                reason = None
                if strategy == "multi" and ranking.get("fallback_reason"):
                    # full_expand keeps its hits on a ranking failure. Forward the
                    # category without passing model diagnostics to other sources.
                    reason = ranking["fallback_reason"].partition(":")[0]
                    stats["ranking"] = {**ranking, "fallback_reason": reason}
                return SearchOutcome(
                    query=outcome.query,
                    sections=outcome.sections,
                    stats={
                        **stats,
                        "requested_strategy": requested_strategy,
                        **_execution(strategy, requested_strategy, reason),
                    },
                )
            fallback_reason = "empty_results"
            log.info("精确检索空结果，回退快速检索 source_config_id=%s", source_config_id)
        except ConfigurationError:
            raise
        except TimeoutError:
            if strategy in {"vector", "multi_jev"} or not self._access.settings.search_fallback_vector:
                raise
            fallback_reason = "timeout"
            log.warning(
                "检索超时(%.0fs) 回退 vector source_config_id=%s strategy=%s",
                self._access.settings.search_source_timeout,
                source_config_id,
                strategy,
            )
        except Exception as e:  # noqa: BLE001
            if strategy in {"vector", "multi_jev"} or not self._access.settings.search_fallback_vector:
                raise
            fallback_reason = "search_error"
            log.warning(
                "检索失败回退 vector source_config_id=%s strategy=%s err=%s",
                source_config_id,
                strategy,
                getattr(e, "message", None) or e,
            )
        outcome = await self._access.search_raw(
            source_config_id,
            query,
            strategy="vector",
            **search_options,
        )
        return SearchOutcome(
            query=outcome.query,
            sections=outcome.sections,
            stats={
                **outcome.stats,
                "requested_strategy": requested_strategy,
                **_execution("vector", requested_strategy, fallback_reason),
            },
        )

    @query_operation
    async def search_many(
        self,
        targets: list[tuple[str, Source | None]],
        query: str,
        *,
        strategy: str | None = None,
        top_k: int | None = None,
        source_ids_by_config: dict[str, tuple[str, ...]] | None = None,
        include_ranked_candidates: bool = False,
    ) -> SearchOutcome:
        """有界并发检索；JEV 任一源失败则取消其他源并报告整次失败。"""
        requested_strategy = strategy or self._access.settings.search_strategy
        top_k = top_k or self._access.settings.search_top_k
        per_source_k = max(top_k, 4)
        requested_sources = len(targets)
        targets = targets[: self._access.settings.search_source_candidate_limit]
        if source_ids_by_config is not None:
            targets = [(scid, source) for scid, source in targets if source_ids_by_config.get(scid)]
        strategy = await self._access.effective_search_strategy(strategy, targets[0] if targets else None)

        if strategy == "vector" and not include_ranked_candidates and targets:
            try:
                batch = await self._access.search_chunk_vectors(
                    targets,
                    query,
                    top_k=top_k,
                    requested_sources=requested_sources,
                    source_ids_by_config=source_ids_by_config,
                )
                execution = _execution(strategy, requested_strategy)
                return batch.model_copy(update={"stats": {
                    **batch.stats,
                    "requested_strategy": requested_strategy,
                    **execution,
                    "source_stats": {scid: {"status": "ok", **execution} for scid, _ in targets},
                }})
            except (asyncio.CancelledError, ConfigurationError):
                raise
            except TimeoutError as error:
                log.warning("批量块向量召回超时，保留并行词法结果")
                return SearchOutcome(
                    query=query,
                    sections=[],
                    stats={
                        "sources": len(targets),
                        "sources_requested": requested_sources,
                        "source_limit_applied": requested_sources > len(targets),
                        "candidates": 0,
                        "chunk_recall": "batch-vector-timeout",
                        "requested_strategy": requested_strategy,
                        **_execution(strategy, requested_strategy),
                        "partial": True,
                        "source_stats": {scid: _source_failure(error) for scid, _ in targets},
                    },
                )
            except Exception as error:  # noqa: BLE001 - use the same scope in per-range fallback
                log.warning("批量块向量召回失败，回退逐范围检索：%s", error)

        semaphore = asyncio.Semaphore(self._access.settings.search_source_concurrency)

        async def _one(scid: str, source: Source | None) -> SearchOutcome | Exception:
            async with semaphore:
                try:
                    options = {
                        "source": source,
                        "strategy": requested_strategy,
                        "top_k": per_source_k,
                        "include_ranked_candidates": include_ranked_candidates,
                    }
                    if source_ids_by_config is not None:
                        options["source_ids"] = source_ids_by_config[scid]
                    return await self._access.search(scid, query, **options)
                except ConfigurationError:
                    raise
                except Exception as e:  # noqa: BLE001
                    if strategy == "multi_jev":
                        raise
                    log.warning("fan-out 检索失败 %s：%s", scid, getattr(e, "message", None) or e)
                    return e

        fast = strategy == "multi_es_fast"
        concurrency = min(len(targets), self._access.settings.search_source_concurrency)
        if fast and concurrency > 1 and self._access.settings.sag_vector_provider == "oceanbase":
            from aimlab.sag.storage import batch_oceanbase_entity_queries

            entity_queries = batch_oceanbase_entity_queries(concurrency=concurrency)
        else:
            entity_queries = nullcontext()
        with entity_queries, share_query_embedding(query, enabled=fast):
            tasks = [asyncio.create_task(_one(scid, src)) for scid, src in targets]
            try:
                results = await asyncio.gather(*tasks)
            except BaseException:
                # An all-or-error JEV request must not leave sibling scorers running.
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        failures: dict[str, Exception] = {}
        outcomes: dict[str, SearchOutcome] = {}
        for (scid, _), result in zip(targets, results, strict=True):
            if isinstance(result, Exception):
                failures[scid] = result
            else:
                outcomes[scid] = result
        if failures and not outcomes:
            error = failures[min(failures)]
            if isinstance(error, ApiError):
                raise error
            raise ServiceUnavailableError(
                "信源检索失败，请稍后重试", layer=ErrorLayer.ENGINE, stage=ErrorStage.RETRIEVE,
            ) from error

        best: dict[tuple[str, str], RetrievedSection] = {}
        loose: list[RetrievedSection] = []
        for scid, outcome in outcomes.items():
            for sec in outcome.sections:
                # 部分向量后端不会回填来源；跨源聚合时补齐，供 MCP/UI 正确标注。
                if not sec.source_config_id:
                    sec.source_config_id = scid
                if sec.chunk_id:
                    key = (sec.source_config_id, sec.chunk_id)
                    prev = best.get(key)
                    if prev is None or (
                        _jev_sort_key(sec) < _jev_sort_key(prev)
                        if strategy == "multi_jev" else sec.relevance_score > prev.relevance_score
                    ):
                        best[key] = sec
                else:
                    loose.append(sec)
        candidates = [*best.values(), *loose]
        if strategy == "multi_jev":
            merged = sorted(candidates, key=_jev_sort_key)[:top_k]
        elif strategy == "multi" and any(sec.llm_selected for sec in candidates):
            scored = [(sec.relevance_score, sec) for sec in candidates]
            floor = minimum_similarity(max(score for score, _ in scored))
            merged = [sec for _, sec in merge_llm_selections(scored, limit=top_k, floor=floor)]
        else:
            # Preserve the engine's ranking within RRF. When vector hits join
            # the pool, compare their similarities, using RRF only to break ties.
            all_rrf = all(sec.metadata.get("score_source") == "rrf" for sec in candidates)
            merged = sorted(candidates, key=lambda sec: (
                -sec.score if all_rrf else -sec.relevance_score,
                -sec.score if sec.metadata.get("score_source") == "rrf" else 0.0,
                sec.source_config_id or "", sec.chunk_id or "",
            ))[:top_k]
        ranked_candidates: list[dict[str, Any]] = []
        if include_ranked_candidates:
            for scid, outcome in outcomes.items():
                for item in outcome.stats.get("ranked_candidates", []):
                    candidate = dict(item)
                    candidate.setdefault("source_config_id", scid)
                    ranked_candidates.append(candidate)
        source_stats = {
            scid: {
                "status": "ok",
                "effective_strategy": outcome.stats.get("effective_strategy", strategy),
                "fallback_used": bool(outcome.stats.get("fallback_used")),
                "fallback_reason": outcome.stats.get("fallback_reason"),
            }
            for scid, outcome in outcomes.items()
        }
        contributing = {sec.source_config_id for sec in merged}
        modes = {
            info["effective_strategy"] for scid, info in source_stats.items()
            if not contributing or scid in contributing
        }
        stats: dict[str, Any] = {
            "sources": len(targets),
            "sources_requested": requested_sources,
            "source_limit_applied": requested_sources > len(targets),
            "candidates": len(best) + len(loose),
            "requested_strategy": requested_strategy,
            "effective_strategy": strategy if strategy in modes else min(modes, default=strategy),
            "fallback_used": any(info["fallback_used"] for info in source_stats.values()),
            "source_stats": source_stats,
        }
        if failures:
            stats["partial"] = True
            source_stats.update({scid: _source_failure(error) for scid, error in failures.items()})
        if strategy == "multi":
            reasons = sorted({
                reason for outcome in outcomes.values()
                if (reason := (outcome.stats.get("ranking") or {}).get("fallback_reason"))
            })
            if reasons:
                stats["ranking"] = {"method": "llm", "fallback_reason": "; ".join(reasons)}
        if strategy == "multi_jev":
            source_stats = {scid: outcome.stats for scid, outcome in outcomes.items()}
            reasons = sorted({
                reason
                for value in source_stats.values()
                if (reason := (value.get("ranking") or {}).get("fallback_reason"))
            })
            stats.update(
                source_stats=source_stats,
                ranking={"method": "jev", "fallback_reason": "; ".join(reasons) or None},
                effective_strategy="multi_jev",
                fallback_used=bool(reasons),
            )
        if include_ranked_candidates:
            stats["ranked_candidates"] = ranked_candidates
        return SearchOutcome(
            query=query,
            sections=merged,
            stats=stats,
        )

    async def _recall_vectors(
        self,
        query: str | list[float],
        sources_by_config: dict[str, Source | None],
        source_ids_by_config: dict[str, tuple[str, ...]] | None,
        *,
        top_k: int,
        return_type: Literal["chunk", "event"],
    ) -> VectorRecallResult:
        groups = self._access.read_groups(sources_by_config) if len(sources_by_config) > 1 else [sources_by_config]
        results = []
        async with asyncio.timeout(max(1.0, self._access.settings.search_source_timeout)):
            for group in groups:
                # Each store sees only its own partitions and their published inputs.
                scope = {
                    scid: None if source_ids_by_config is None else source_ids_by_config.get(scid, ())
                    for scid in group
                }
                async with self._access.read_batch(group) as engine:
                    with map_sag_errors(stage=ErrorStage.RETRIEVE):
                        result = await engine.recall_vectors(query, sources=scope, return_type=return_type, top_k=top_k)
                if len(groups) == 1:
                    return result
                results.append(result)
        # The caller applies one global ranking and limit across the stores.
        return VectorRecallResult(
            content=tuple(hit for result in results for hit in result.content),
            title=tuple(hit for result in results for hit in result.title),
            embedding_ms=sum(result.embedding_ms for result in results),
            search_ms=sum(result.search_ms for result in results),
        )

    @query_operation
    async def _search_chunk_vectors(
        self,
        targets: list[tuple[str, Source | None]],
        query: str,
        *,
        top_k: int,
        requested_sources: int,
        source_ids_by_config: dict[str, tuple[str, ...]] | None = None,
    ) -> SearchOutcome:
        """Recall chunks across all selected sources with one query embedding."""
        return await self._recall_chunks(
            targets, query, top_k=top_k, requested_sources=requested_sources, source_ids_by_config=source_ids_by_config,
        )

    @query_operation
    async def search_chunk_vectors_by_vector(
        self,
        targets: list[tuple[str, Source | None]],
        query_vector: list[float],
        *,
        query_label: str = "",
        top_k: int,
        requested_sources: int,
        source_ids_by_config: dict[str, tuple[str, ...]] | None = None,
    ) -> SearchOutcome:
        """Recall text chunks directly from a multimodal query vector."""
        return await self._recall_chunks(
            targets, query_vector, query_label=query_label, top_k=top_k,
            requested_sources=requested_sources, source_ids_by_config=source_ids_by_config,
        )

    async def _recall_chunks(
        self,
        targets: list[tuple[str, Source | None]],
        query: str | list[float],
        *,
        query_label: str = "",
        top_k: int,
        requested_sources: int,
        source_ids_by_config: dict[str, tuple[str, ...]] | None,
    ) -> SearchOutcome:
        if isinstance(query, str):
            query_label = query
        sources_by_config = {
            scid: source for scid, source in targets
            if source_ids_by_config is None or source_ids_by_config.get(scid)
        }
        if not sources_by_config:
            return SearchOutcome(query=query_label, sections=[], stats={"candidates": 0})
        started = time.perf_counter()
        result = await self._recall_vectors(
            query, sources_by_config, source_ids_by_config, top_k=top_k, return_type="chunk",
        )
        timings = {
            "vector.embedding": round(result.embedding_ms, 2),
            "vector.search": round(result.search_ms, 2),
            "vector.total": round((time.perf_counter() - started) * 1000, 2),
        }
        sections: dict[tuple[str, str], RetrievedSection] = {}
        for hit in result.content:
            payload = hit.payload
            source_config_id = payload["data_source_id"]
            section = RetrievedSection(
                chunk_id=hit.id,
                heading=str(payload.get("heading") or "").strip(),
                content=str(payload.get("content") or "").strip(),
                score=max(0.0, min(1.0, hit.score)),
                rank=int(payload.get("rank") or 0),
                source_id=payload["source_id"],
                source_config_id=source_config_id,
                metadata=table_location(payload.get("extra_data")),
            )
            key = (source_config_id, hit.id)
            previous = sections.get(key)
            if previous is None or section.score > previous.score:
                sections[key] = section

        merged = sorted(
            sections.values(),
            key=lambda section: (-section.score, section.source_config_id or "", section.chunk_id or ""),
        )[:top_k]
        text_query = isinstance(query, str)
        return SearchOutcome(
            query=query_label,
            sections=merged,
            stats={
                "sources": len(targets),
                "sources_requested": requested_sources,
                "source_limit_applied": requested_sources > len(targets),
                "candidates": len(sections),
                "chunk_recall": "batch-vector" if text_query else "multimodal-vector",
                **({"engine_timings": timings} if text_query else {}),
            },
        )

    @query_operation
    async def search_event_scores(
        self,
        query: str,
        sources_by_config: dict[str, Source | None],
        *,
        limit: int | None = None,
        source_ids_by_config: dict[str, tuple[str, ...]] | None = None,
    ) -> dict[tuple[str, str], float]:
        """Recall extracted events directly from their title/content vectors.

        Chunk retrieval remains the evidence path used by answers and citations. This
        independent event path prevents long documents with sparse event-bearing
        chunks from degrading into chunk-only search results.
        """

        sources_by_config = {
            scid: sources_by_config[scid] for scid in sorted(sources_by_config)
            if scid.strip() and (source_ids_by_config is None or source_ids_by_config.get(scid))
        }
        query = query.strip()
        if not query or not sources_by_config:
            return {}

        bounded_limit = max(
            1,
            min(int(limit or self._access.settings.search_top_k), 50),
        )
        candidate_limit = min(200, max(bounded_limit * 4, 24))

        result = await self._recall_vectors(
            query, sources_by_config, source_ids_by_config, top_k=candidate_limit, return_type="event",
        )
        scores: dict[tuple[str, str], float] = {}
        channels: dict[tuple[str, str], int] = {}
        for channel, weight, hits in ((1, 1.0, result.title), (2, 0.95, result.content)):
            for hit in hits:
                key = (hit.payload["data_source_id"], hit.id)
                score = max(0.0, min(1.0, hit.score)) * weight
                scores[key] = max(scores.get(key, 0.0), score)
                channels[key] = channels.get(key, 0) | channel

        if not scores:
            return {}

        # Agreement between title and content vectors is a small confidence signal,
        # while the raw cosine score remains the dominant ordering factor.
        for key, channel_mask in channels.items():
            if channel_mask == 3:
                scores[key] = min(1.0, scores[key] + 0.03)

        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        strongest = ranked[0][1]
        relevance_floor = max(0.20, strongest * 0.55)
        return {key: round(score, 6) for key, score in ranked[:bounded_limit] if score >= relevance_floor}
