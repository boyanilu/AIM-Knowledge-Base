"""Shared bounded retrieval, reranking, and evidence-grounded search answers."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import settings
from sag_api.core.logging import get_logger
from sag_api.enums import normalize_search_strategy
from sag_api.sag import RetrievedSection, SearchOutcome
from sag_api.sag.dto import table_location
from sag_api.sag.search_reader import merge_llm_selections, minimum_similarity
from sag_api.services.answer_images import valid_citation_numbers
from sag_api.services.query_analysis import (
    QueryAnalysis,
    analyze_query,
    normalize_lexical_text,
)

log = get_logger("retrieval")


class SearchSource(Protocol):
    id: str
    name: str
    sag_source_config_id: str


EventScoreMap = dict[tuple[str, str], float]
DocumentSourceScope = dict[str, tuple[str, ...]]
PublicationCheck = Callable[[], Awaitable[bool]]
# Owner, publication, engine partition, local document, publish operation.
_PublicationRevisions = frozenset[tuple[str, str, str, str, str | None]]


def event_scores_from_evidence(sections: list[RetrievedSection]) -> EventScoreMap:
    """Keep selected event IDs in evidence order, excluding unscored chunk fallback."""
    scores: EventScoreMap = {}
    for section in sections:
        if not section.source_config_id or section.metadata.get("score_source") == "query_chunk_fallback":
            continue
        for event_id in section.metadata.get("event_ids") or []:
            if isinstance(event_id, str) and event_id.strip():
                # Hydrated chunks expose aggregate scores, not raw event scores.
                scores.setdefault((section.source_config_id, event_id.strip()), section.score)
    return scores


@dataclass(frozen=True)
class PublicationSnapshot:
    inputs: DocumentSourceScope
    # A re-publish may retain the original engine publication ID.
    revisions: _PublicationRevisions

    def _evidence_revisions(self, sections: list[RetrievedSection]) -> _PublicationRevisions | None:
        keys = {(section.source_config_id, section.source_id) for section in sections}
        expected = frozenset(row for row in self.revisions if (row[2], row[1]) in keys)
        return expected if {(r[2], r[1]) for r in expected} == keys else None

    async def evidence_filenames(self, sections: list[RetrievedSection]) -> dict[tuple[str, str], str]:
        """Resolve names only for the exact publications behind the returned evidence."""
        from sag_api.core.db import SessionLocal
        from sag_api.db.models import Document

        expected = self._evidence_revisions(sections)
        if not expected:
            return {}
        statement = _publication_query(revisions=True, include_hidden=True).add_columns(Document.filename).where(
            Document.id.in_([row[3] for row in expected]), Document.has_publication,
        )
        async with SessionLocal() as session:
            rows = await session.execute(statement)
            return {(row[2], row[1]): row.filename for row in rows if tuple(row[:-1]) in expected}

    async def lock_evidence(
        self, session: AsyncSession, sections: list[RetrievedSection], *, include_hidden: bool,
    ) -> bool:
        """Revalidate the saved references inside the exploration write transaction."""
        from sqlalchemy import tuple_

        from sag_api.db.models import Document

        expected = self._evidence_revisions(sections)
        if not expected:
            return not sections
        # SQLite already holds the write lock after flushing the exploration.
        # On PostgreSQL protect its sources and documents until commit.
        owners = {(r[0], r[1]) for r in expected}
        statement = _publication_query(revisions=True, include_hidden=include_hidden).where(
            Document.has_publication.is_(True),
            tuple_(Document.source_id, Document.sag_source_id).in_(owners),
        ).with_for_update(read=True)
        rows = await session.execute(statement)
        return frozenset(tuple(row) for row in rows) == expected

    def stream_check(self, sections: list[RetrievedSection], *, include_hidden: bool) -> PublicationCheck | None:
        """Prepare one bounded query for the lifetime of this summary stream."""
        from sqlalchemy import union_all

        from sag_api.core.db import SessionLocal
        from sag_api.db.models import Document

        expected = self._evidence_revisions(sections)
        if not expected or len(expected) > 50:
            return None  # Incomplete or oversized metadata needs the full scope check.
        # Point lookups stay indexed even when a cached plan predates a bulk
        # import. Compare the complete revision, including its owner and partition.
        base = _publication_query(revisions=True, include_hidden=include_hidden).where(Document.has_publication)
        statement = union_all(*(base.where(Document.id == row[3]) for row in expected))

        async def check() -> bool:
            async with SessionLocal() as session:
                rows = await session.execute(statement)
                return frozenset(tuple(row) for row in rows) == expected

        return check

    def remains_current(self, current: PublicationSnapshot) -> bool:
        """A fixed set of inputs survives additions, including during a long summary."""
        return self.unchanged_inputs(current) == self.inputs

    def text_evidence_current(
        self, current: PublicationSnapshot, sections: list[RetrievedSection],
        event_inputs: set[tuple[str | None, str | None]],
    ) -> bool:
        """When scope changed, require a known, unchanged owner for every returned text hit."""
        inputs = event_inputs.union((section.source_config_id, section.source_id) for section in sections)
        unchanged = self.unchanged_inputs(current)
        return bool(inputs) and all(config and pub and pub in unchanged.get(config, ()) for config, pub in inputs)

    def unchanged_inputs(self, current: PublicationSnapshot) -> DocumentSourceScope:
        """A change to one publication must not discard independent hits from another."""
        if self == current:
            return self.inputs
        visible = {config: set(pubs) for config, pubs in current.inputs.items()}
        for _, pub, config, *_ in self.revisions ^ current.revisions:
            if config in visible:
                visible[config].discard(pub)
        return {
            config: tuple(pub for pub in pubs if pub in visible.get(config, ()))
            for config, pubs in self.inputs.items()
        }


def _publication_query(*, revisions: bool, include_hidden: bool):
    from sqlalchemy import select

    from sag_api.db.models import Document, Source

    fields = [Document.source_id, Document.sag_source_id, Source.sag_source_config_id]
    if revisions:
        fields.extend((Document.id, Document.published_operation_id))
    statement = select(*fields).join(Source, Document.source_id == Source.id).where(Source.is_deleting.is_(False))
    if not include_hidden:
        statement = statement.where(Source.hidden.is_(False))
    return statement


async def publication_snapshot(
    sources: list[SearchSource], *, revisions: bool = True, include_hidden: bool = True,
    document_id: str | None = None,
) -> PublicationSnapshot:
    """Read current publications only in the selected partitions, optionally with document revisions."""
    from sag_api.core.db import SessionLocal
    from sag_api.db.models import Document

    by_source = {source.id: source.sag_source_config_id for source in sources}
    values: dict[str, set[str]] = {source.sag_source_config_id: set() for source in sources}
    if not by_source:
        return PublicationSnapshot({}, frozenset())
    statement = _publication_query(revisions=revisions, include_hidden=include_hidden).where(
        Document.source_id.in_(by_source), Document.has_publication,
    )
    if document_id is not None:
        statement = statement.where(Document.id == document_id)
    async with SessionLocal() as session:
        rows = (await session.execute(statement)).all()
    for row in rows:
        config = by_source[row.source_id]
        if row.sag_source_id and row.sag_source_config_id == config:
            values[config].add(row.sag_source_id)
    return PublicationSnapshot(
        {scid: tuple(sorted(ids)) for scid, ids in values.items()},
        frozenset(tuple(row) for row in rows) if revisions else frozenset(),
    )


async def published_document_inputs(sources: list[SearchSource]) -> DocumentSourceScope:
    """Resolve only current qualified publication pointers, including paused candidates."""
    return (await publication_snapshot(sources, revisions=False)).inputs


def filter_images_by_publication(
    hits: list[Any],
    sources: list[SearchSource],
    published: DocumentSourceScope,
) -> list[Any]:
    config_by_source = {source.id: source.sag_source_config_id for source in sources}
    return [
        hit for hit in hits
        if hit.publication_id in published.get(config_by_source.get(hit.source_id, ""), ())
    ]


async def grep_published_chunks(
    engine_manager, source: SearchSource, pattern: str, *, limit: int, include_hidden: bool = True,
) -> list[dict]:
    """Apply current publication pointers before LIMIT and recheck before returning evidence."""
    published = await publication_snapshot([source], include_hidden=include_hidden)
    input_ids = published.inputs.get(source.sag_source_config_id, ())
    if not input_ids:
        return []
    rows = await engine_manager.grep_chunks(
        source.sag_source_config_id,
        pattern,
        source=source,
        limit=limit,
        source_ids=input_ids,
    )
    current = await publication_snapshot([source], include_hidden=include_hidden)
    visible = published.unchanged_inputs(current).get(source.sag_source_config_id, ())
    return [row for row in rows if row["source_id"] in visible]


async def get_published_chunk(engine_manager, source: SearchSource, chunk_id: str, *, include_hidden: bool = True):
    published = await publication_snapshot([source], include_hidden=include_hidden)
    input_ids = published.inputs.get(source.sag_source_config_id, ())
    if not input_ids:
        return None
    chunk = await engine_manager.get_chunk(
        source.sag_source_config_id,
        chunk_id,
        source=source,
        source_ids=input_ids,
    )
    current = await publication_snapshot([source], include_hidden=include_hidden)
    if publication_id := getattr(chunk, "publication_id", None):
        visible = published.unchanged_inputs(current).get(source.sag_source_config_id, ())
        return chunk if publication_id in visible else None
    # Older readers may not tell us which publication owned this chunk.
    return chunk if published.remains_current(current) else None


_BOILERPLATE = (
    "新浪首页",
    "权利保护声明",
    "阅读排行榜",
    "评论排行榜",
    "点击加载更多",
    "免责声明",
)
_EXCERPT_NUMBER = re.compile(
    r"[+-]?\d+(?:\.\d+)*(?:[eE][+-]?\d+)?(?:\s?(?:[a-zA-Zµμ°%‰℃Ω²³/]+|毫米|厘米|千米|千克|公斤|毫升))?"
)


def _section_key(section: RetrievedSection) -> tuple[str, str]:
    source = (section.source_config_id or section.source_id or "").strip()
    chunk = (section.chunk_id or "").strip()
    if chunk:
        return source, chunk
    fingerprint = normalize_lexical_text(f"{section.heading}\n{section.content}")[:240]
    return source, fingerprint


def _lexical_relevance(
    query: str,
    section: RetrievedSection,
    *,
    analysis: QueryAnalysis | None = None,
) -> float:
    effective = analysis or analyze_query(
        query,
        segmentation_enabled=settings.search_chinese_segmentation_enabled,
    )
    heading = normalize_lexical_text(section.heading)
    content = normalize_lexical_text(section.content)
    text = f"{heading}{content}"
    if not text:
        return 0.0

    terms = [normalize_lexical_text(term) for term in effective.scoring_terms]
    terms = [term for term in terms if term]
    phrase = effective.normalized_phrase

    score = 0.0
    if phrase and len(phrase) >= 2 and phrase in text:
        score += 0.55
        if phrase in heading:
            score += 0.2
    if terms:
        matched = sum(term in text for term in terms)
        heading_matched = sum(term in heading for term in terms)
        score += 0.35 * matched / len(terms)
        score += 0.15 * heading_matched / len(terms)
    return min(1.0, score)


def _is_boilerplate(section: RetrievedSection) -> bool:
    text = f"{section.heading}\n{section.content}"
    return sum(marker in text for marker in _BOILERPLATE) >= 2


@dataclass(frozen=True, slots=True)
class RerankResult:
    sections: list[RetrievedSection]
    candidate_count: int
    relevant_count: int
    filtered_count: int
    lexical_count: int


def rerank_sections(
    query: str,
    semantic: list[RetrievedSection],
    *,
    lexical: list[RetrievedSection] | None = None,
    exact_lexical_keys: set[tuple[str, str]] | None = None,
    limit: int,
    analysis: QueryAnalysis | None = None,
) -> RerankResult:
    """Hybrid rerank with an explicit relevance gate before anything reaches an answer."""

    effective = analysis or analyze_query(
        query,
        segmentation_enabled=settings.search_chinese_segmentation_enabled,
    )
    semantic_keys = {_section_key(section) for section in semantic}
    lexical = lexical or []
    lexical_keys = {_section_key(section) for section in lexical}
    exact_keys = lexical_keys if exact_lexical_keys is None else lexical_keys.intersection(exact_lexical_keys)
    merged: dict[tuple[str, str], tuple[RetrievedSection, int, float]] = {}
    for index, section in enumerate([*semantic, *lexical]):
        key = _section_key(section)
        if not key[1]:
            continue
        previous = merged.get(key)
        if previous is None:
            merged[key] = (section, index, section.relevance_score)
            continue
        previous_section, previous_index, previous_score = previous
        chosen = section if len(section.content.strip()) > len(previous_section.content.strip()) else previous_section
        # A longer lexical snippet can replace the text. Keep the model's
        # selection and coordinates only for the same published chunk.
        other = previous_section if chosen is section else section
        if chosen.source_id and chosen.source_id == other.source_id:
            if other.llm_selected:
                chosen = chosen.model_copy(update={"metadata": {**chosen.metadata, **other.metadata}})
            elif location := table_location(other.metadata):
                chosen = chosen.model_copy(update={"metadata": {**location, **chosen.metadata}})
        merged[key] = (chosen, previous_index, max(previous_score, section.relevance_score))

    candidates = list(merged.items())
    if not candidates:
        return RerankResult([], 0, 0, 0, len(lexical))

    top_raw = max(score for _, _, score in merged.values())
    semantic_floor = minimum_similarity(top_raw)
    denominator = max(1, len(candidates) - 1)
    lexical_scores = {
        key: _lexical_relevance(query, section, analysis=effective) for key, (section, _, _) in candidates
    }
    has_lexical_signal = any(key in lexical_keys or score >= 0.2 for key, score in lexical_scores.items())
    has_strong_lexical_signal = any(score >= 0.35 for score in lexical_scores.values())
    ranked: list[tuple[float, float, int, RetrievedSection]] = []

    for position, (key, (section, original_index, similarity)) in enumerate(candidates):
        raw = max(0.0, min(1.0, similarity))
        lexical_score = lexical_scores[key]
        exact = key in exact_keys
        lexical_match = key in lexical_keys
        if _is_boilerplate(section) and not lexical_match and lexical_score < 0.35:
            continue
        rank_score = 1.0 - position / denominator
        combined = min(
            1.0,
            raw * 0.5 + rank_score * 0.2 + lexical_score * 0.3 + (0.15 if exact else 0.0),
        )
        if has_lexical_signal:
            relevant = lexical_match or lexical_score >= 0.2 or (
                not has_strong_lexical_signal and key in semantic_keys
                and raw >= max(0.8, semantic_floor) and not _is_boilerplate(section)
            )
        else:
            relevant = raw >= semantic_floor
        if not relevant:
            continue
        ranked.append((combined, raw, original_index, section))

    if any(section.llm_selected for _, _, _, section in ranked):
        # The relevance gate above has already removed unqualified selections.
        ordered = merge_llm_selections(
            [(score, section) for score, _, _, section in ranked], limit=max(1, limit), floor=0.0,
        )
    else:
        ranked.sort(key=lambda item: (-item[0], -item[1], item[2], _section_key(item[3])))
        ordered = [(score, section) for score, _, _, section in ranked[: max(1, limit)]]
    selected = [
        section.model_copy(update={"score": round(score, 6), "rank": index})
        for index, (score, section) in enumerate(ordered)
    ]
    return RerankResult(
        sections=selected,
        candidate_count=len(candidates),
        relevant_count=len(ranked),
        filtered_count=len(candidates) - len(ranked),
        lexical_count=len(lexical),
    )


async def _lexical_sections(
    engine_manager: Any,
    sources: list[SearchSource],
    *,
    analysis: QueryAnalysis,
    source_ids_by_config: DocumentSourceScope,
) -> tuple[list[RetrievedSection], set[tuple[str, str]]]:
    grep_chunks = getattr(engine_manager, "grep_chunks", None)
    terms = analysis.lookup_terms
    if not callable(grep_chunks) or not terms:
        return [], set()

    semaphore = asyncio.Semaphore(max(1, settings.search_source_concurrency))
    expanded_keys = {normalize_lexical_text(term) for term in analysis.expanded_terms}

    async def one(
        source: SearchSource,
        term: str,
    ) -> tuple[list[RetrievedSection], bool]:
        async with semaphore:
            try:
                options: dict[str, Any] = {
                    "source": source,
                    "limit": 2,
                }
                options["source_ids"] = source_ids_by_config[source.sag_source_config_id]
                rows = await grep_chunks(
                    source.sag_source_config_id,
                    term,
                    **options,
                )
            except Exception:  # noqa: BLE001
                return [], False
        sections = [
            RetrievedSection(
                chunk_id=row.get("chunk_id"),
                heading=row.get("heading") or "精确匹配",
                content=row.get("snippet") or "",
                score=max(0.8, 1.0 - index * 0.02),
                rank=index,
                source_id=row.get("source_id"),
                source_config_id=source.sag_source_config_id,
                metadata=table_location(row.get("metadata")),
            )
            for index, row in enumerate(rows)
        ]
        return sections, normalize_lexical_text(term) not in expanded_keys

    groups = await asyncio.gather(*(one(source, term) for source in sources for term in terms))
    sections = [section for group, _strong in groups for section in group]
    exact_keys = {_section_key(section) for group, strong in groups if strong for section in group}
    return sections, exact_keys


async def retrieve_relevant_sections(
    engine_manager: Any,
    sources: list[SearchSource],
    query: str,
    *,
    strategy: str | None = None,
    top_k: int | None = None,
    include_ranked_candidates: bool = False,
) -> SearchOutcome:
    """One retrieval contract for search UI and the Agent's search_context tool."""

    total_start = time.perf_counter()
    configuration = getattr(engine_manager, "settings", settings)
    requested_strategy = strategy or configuration.search_strategy
    mode = normalize_search_strategy(requested_strategy)
    if mode == "multi_jev":
        # The profile owns recall and final scoring. Adding application lexical
        # hits afterwards would mix unscored evidence into the ranked list.
        requested_limit = max(1, min(int(top_k or configuration.search_top_k), 50))
        # The engine truncates before we can check publication visibility.
        candidate_limit = min(requested_limit + 1, 50)
        published = await published_document_inputs(sources)
        visible_sources = [source for source in sources if published.get(source.sag_source_config_id)]
        options: dict[str, Any] = {
            "strategy": mode,
            "top_k": candidate_limit,
            "source_ids_by_config": published,
        }
        if include_ranked_candidates:
            options["include_ranked_candidates"] = True
        engine_start = time.perf_counter()
        outcome = await engine_manager.search_many(
            [(source.sag_source_config_id, source) for source in visible_sources], query, **options,
        )
        current = await published_document_inputs(visible_sources)
        visible_sections = [
            section for section in outcome.sections
            if section.source_id and section.source_id in current.get(section.source_config_id or "", ())
        ]
        return SearchOutcome(query=outcome.query or query, sections=visible_sections[:requested_limit], stats={
            **outcome.stats,
            "requested_strategy": requested_strategy,
            "requested_top_k": requested_limit,
            "candidate_top_k": candidate_limit,
            "candidates": len(outcome.sections),
            "relevant": len(visible_sections),
            "filtered_irrelevant": 0,
            "lexical_candidates": 0,
            "has_more": requested_limit < 50 and len(visible_sections) > requested_limit,
            "publication_filtered": len(outcome.sections) - len(visible_sections),
            "latency_engine_ms": round((time.perf_counter() - engine_start) * 1000, 2),
            "latency_rerank_ms": 0.0,
            "latency_total_ms": round((time.perf_counter() - total_start) * 1000, 2),
        })

    analysis = analyze_query(
        query,
        segmentation_enabled=settings.search_chinese_segmentation_enabled,
    )
    requested_limit = max(1, min(int(top_k or settings.search_top_k), 50))
    candidate_limit = min(50, max(requested_limit * 3, requested_limit + 8))
    published = await published_document_inputs(sources)
    sources = [source for source in sources if published.get(source.sag_source_config_id)]
    targets = [(source.sag_source_config_id, source) for source in sources]
    engine_start = time.perf_counter()
    search_options: dict[str, Any] = {
        "strategy": mode,
        "top_k": candidate_limit,
    }
    if include_ranked_candidates:
        search_options["include_ranked_candidates"] = True
    search_options["source_ids_by_config"] = published
    outcome, lexical_recall = await asyncio.gather(
        engine_manager.search_many(targets, query, **search_options),
        _lexical_sections(
            engine_manager,
            sources,
            analysis=analysis,
            source_ids_by_config=published,
        ),
    )
    lexical, exact_lexical_keys = lexical_recall
    # A publication switch or delete can commit while recall is in flight.
    # Recheck current pointers before returning evidence.
    current = await published_document_inputs(sources)
    engine_latency_ms = round((time.perf_counter() - engine_start) * 1000, 2)

    def visible(section: RetrievedSection) -> bool:
        return bool(section.source_id) and section.source_id in current.get(section.source_config_id or "", ())

    semantic_sections = [section for section in outcome.sections if visible(section)]
    lexical_sections = [section for section in lexical if visible(section)]
    hidden_count = len(outcome.sections) + len(lexical) - len(semantic_sections) - len(lexical_sections)
    rerank_start = time.perf_counter()
    reranked = rerank_sections(
        query,
        semantic_sections,
        lexical=lexical_sections,
        exact_lexical_keys=exact_lexical_keys,
        limit=requested_limit,
        analysis=analysis,
    )
    rerank_latency_ms = round((time.perf_counter() - rerank_start) * 1000, 2)
    total_latency_ms = round((time.perf_counter() - total_start) * 1000, 2)
    stats = {
        **outcome.stats,
        "requested_strategy": requested_strategy,
        "requested_top_k": requested_limit,
        "candidate_top_k": candidate_limit,
        "candidates": reranked.candidate_count,
        "relevant": reranked.relevant_count,
        "filtered_irrelevant": reranked.filtered_count,
        "lexical_candidates": reranked.lexical_count,
        "chinese_segmentation_used": analysis.chinese_segmentation_used,
        "lexical_term_count": len(analysis.lookup_terms),
        "has_more": reranked.relevant_count > len(reranked.sections),
        "publication_filtered": hidden_count,
        "latency_engine_ms": engine_latency_ms,
        "latency_rerank_ms": rerank_latency_ms,
        "latency_total_ms": total_latency_ms,
    }
    return SearchOutcome(
        query=outcome.query or query,
        sections=reranked.sections,
        stats=stats,
    )


async def recall_event_scores(
    engine_manager: Any,
    query: str,
    sources_by_config: dict[str, SearchSource],
    *,
    limit: int | None = None,
) -> EventScoreMap:
    """Best-effort direct event recall shared by Search and the Agent.

    Chunks remain the traceable evidence path.  Event recall supplies the
    semantic result layer (title + summary) so a long document does not lose
    its extracted events merely because the best matching chunks are located
    elsewhere in the document.
    """

    search = getattr(engine_manager, "search_event_scores", None)
    if not callable(search):
        return {}
    published = await publication_snapshot(list(sources_by_config.values()))
    sources_by_config = {scid: source for scid, source in sources_by_config.items() if published.inputs.get(scid)}
    if not sources_by_config:
        return {}

    async def recall(inputs: DocumentSourceScope) -> EventScoreMap:
        selected = {scid: sources_by_config[scid] for scid in inputs}
        try:
            result = await search(query, selected, limit=limit, source_ids_by_config=inputs)
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            log.warning("事项向量召回失败，继续使用原文块结果：%s", error)
            return {}
        scores: EventScoreMap = {}
        if not isinstance(result, dict):
            return scores
        for raw_key, raw_score in result.items():
            if not isinstance(raw_key, tuple) or len(raw_key) != 2:
                continue
            source_config_id = str(raw_key[0] or "").strip()
            event_id = str(raw_key[1] or "").strip()
            if source_config_id not in selected or not event_id:
                continue
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            scores[(source_config_id, event_id)] = max(0.0, min(1.0, score))
        return scores

    inputs = {scid: published.inputs[scid] for scid in sources_by_config}
    scores = await recall(inputs)
    if not scores:
        return {}
    sources = list(sources_by_config.values())
    unchanged = published.unchanged_inputs(await publication_snapshot(sources))
    # Event keys lack a publication ID. Retry only affected partitions, once,
    # restricted to their surviving original inputs. Additions need no retry.
    changed = {scid for scid, _ in scores if inputs[scid] != unchanged[scid]}
    retry = {scid: unchanged[scid] for scid in changed if unchanged[scid]}
    if retry:
        refreshed = await recall(retry)
        inputs.update(retry)
        unchanged = published.unchanged_inputs(await publication_snapshot(sources))
    else:
        refreshed = {}
    return {
        key: refreshed[key] if key[0] in changed else score
        for key, score in scores.items()
        if inputs[key[0]] == unchanged[key[0]] and (key[0] not in changed or key in refreshed)
    }


def _best_excerpt(
    query: str,
    section: RetrievedSection,
    limit: int = 260,
    *,
    analysis: QueryAnalysis | None = None,
) -> str:
    effective = analysis or analyze_query(
        query,
        segmentation_enabled=settings.search_chinese_segmentation_enabled,
    )
    content = re.sub(r"\s+", " ", section.content).strip()
    if not content:
        return section.heading.strip()
    sentences = [part.strip() for part in re.split(r"(?<=[。！？!?])|(?<=\.)(?!\d)", content) if part.strip()]
    terms = [normalize_lexical_text(term) for term in effective.scoring_terms]
    best = max(
        sentences or [content],
        key=lambda sentence: sum(term in normalize_lexical_text(sentence) for term in terms),
    )
    if len(best) <= limit:
        return best
    for number in _EXCERPT_NUMBER.finditer(best):
        if number.start() >= limit:
            break
        if limit < number.end():
            # Finish short measurements, but never copy an unbounded token.
            limit = number.end() if number.end() <= limit + 32 else number.start()
            break
    return best[:limit].rstrip() + ("…" if len(best) > limit else "")


def fallback_search_answer(query: str, sections: list[RetrievedSection]) -> str:
    if not sections:
        return ""
    analysis = analyze_query(
        query,
        segmentation_enabled=settings.search_chinese_segmentation_enabled,
    )
    lines = [
        f"- {_best_excerpt(query, section, analysis=analysis)} [{index}]"
        for index, section in enumerate(sections[:4], 1)
    ]
    return "根据与问题直接相关的证据：\n" + "\n".join(lines)


def _validated_answer(answer: str, section_count: int) -> str | None:
    text = answer.strip()
    if not text:
        return None
    references = valid_citation_numbers(text)
    if not references or any(value < 1 or value > section_count for value in references):
        return None
    return text


@dataclass(frozen=True, slots=True)
class SearchAnswerUpdate:
    kind: Literal["delta", "completed"]
    text: str


def _search_answer_messages(
    query: str,
    sections: list[RetrievedSection],
) -> tuple[list[dict[str, str]], int]:
    evidence_blocks: list[str] = []
    used = 0
    for index, section in enumerate(sections, 1):
        block = f"[{index}] {section.heading or '相关资料'}\n{section.content.strip()}"
        remaining = 12000 - used
        if remaining <= 0:
            break
        block = block[:remaining]
        evidence_blocks.append(block)
        used += len(block)
    return (
        [
            {
                "role": "system",
                "content": (
                    "你是检索结果回答器。只回答用户提出的具体问题，不要概括候选集合。"
                    "只能使用给定证据；忽略与问题无关的内容。每个事实性结论必须标注"
                    "对应的 [编号]，编号只能来自证据。证据不足时明确说明不足，不得补充"
                    "常识或猜测。回答简洁、直接。"
                ),
            },
            {
                "role": "user",
                "content": (f"问题：{query}\n\n已通过相关性重排的证据：\n" + "\n\n".join(evidence_blocks)),
            },
        ],
        len(evidence_blocks),
    )


async def synthesize_search_answer(
    query: str,
    sections: list[RetrievedSection],
    *,
    llm: Any | None,
) -> str:
    """Answer the actual question from selected evidence; never summarize the raw candidate pool."""

    if not query.strip():
        return ""
    fallback = fallback_search_answer(query, sections)
    if not sections or llm is None or not getattr(llm, "configured", False):
        return fallback

    messages, evidence_count = _search_answer_messages(query, sections)
    try:
        answer = await llm.complete(messages)
    except Exception as error:  # noqa: BLE001
        log.error("搜索答案生成失败，回退证据摘要", extra={"error_code": "search_answer_failed", "failure": error})
        return fallback
    return _validated_answer(answer, evidence_count) or fallback


async def stream_synthesize_search_answer(
    query: str,
    sections: list[RetrievedSection],
    *,
    llm: Any | None,
) -> AsyncIterator[SearchAnswerUpdate]:
    """Yield true provider deltas followed by one citation-validated answer."""

    if not query.strip():
        yield SearchAnswerUpdate(kind="completed", text="")
        return
    fallback = fallback_search_answer(query, sections)
    if not sections or llm is None or not getattr(llm, "configured", False):
        yield SearchAnswerUpdate(kind="completed", text=fallback)
        return

    messages, evidence_count = _search_answer_messages(query, sections)
    parts: list[str] = []
    try:
        async with aclosing(llm.stream_complete(messages)) as stream:
            async for delta in stream:
                if not delta:
                    continue
                parts.append(delta)
                yield SearchAnswerUpdate(kind="delta", text=delta)
    except asyncio.CancelledError:
        raise
    except Exception as error:  # noqa: BLE001
        log.error("搜索答案流生成失败，回退证据摘要", extra={"error_code": "search_answer_failed", "failure": error})
        yield SearchAnswerUpdate(kind="completed", text=fallback)
        return

    answer = _validated_answer("".join(parts), evidence_count) or fallback
    yield SearchAnswerUpdate(kind="completed", text=answer)
