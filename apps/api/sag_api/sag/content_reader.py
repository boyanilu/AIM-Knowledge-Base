"""图谱与分块读侧 —— 从 `EngineManager` 拆出的查询。

含事件-实体图构建（`graph_for_sections` / `source_graph`）、实体列举与上下文、
以及分块标题、文档 Markdown、分块检索与单块读取。经由 `_EngineAccess` 取引擎
槽与关系会话工厂。只读查询统一尊重已发布世代及删除状态。
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any, NamedTuple

from aimlab.sag.readers import ContentQueries, GraphQueries

from sag_api.sag.dto import (
    ChunkInfo,
    EntityInfo,
    GraphAssociationInfo,
    GraphEventInfo,
    RetrievedSection,
    SourceGraphInfo,
)

if TYPE_CHECKING:
    from sag_api.db.models import Source
    from sag_api.sag.engine_access import EngineAccess

_IMAGE_REFERENCE_LIMIT = 64


def _literal_positions(text: str, folded_pattern: str) -> Iterator[int]:
    """Return original offsets even when Unicode folding expands a character such as ß."""
    if not folded_pattern:
        return
    folded = text.casefold()
    position = folded.find(folded_pattern)
    original = folded_end = 0
    while position >= 0:
        if len(folded) == len(text):
            yield position
        else:
            # Walk the original string once, without a per-character offset table.
            while folded_end <= position:
                folded_end += len(text[original].casefold())
                original += 1
            yield original - 1
        position = folded.find(folded_pattern, position + len(folded_pattern))


class ImageReferenceChunks(NamedTuple):
    chunks: list[ChunkInfo]
    complete: bool


class ContentReader:
    """图谱与分块内容的只读查询。"""

    def __init__(self, access: EngineAccess) -> None:
        self._access = access

    async def graph_for_sections(
        self,
        sections: list[RetrievedSection],
        sources_by_config: dict[str, Source | None],
        *,
        source_ids_by_config: dict[str, tuple[str, ...]],
        event_limit: int = 50,
        entity_limit: int = 48,
        edge_limit: int = 96,
        event_scores: dict[tuple[str, str], float] | None = None,
    ) -> SourceGraphInfo:
        """Build a graph from direct event hits plus events attached to evidence chunks."""
        bounded_event_limit = max(1, min(int(event_limit), 100))
        bounded_entity_limit = max(1, min(int(entity_limit), 100))
        bounded_edge_limit = max(1, min(int(edge_limit), 300))
        allowed = {
            scid: tuple(ids) for scid, ids in source_ids_by_config.items()
            if scid in sources_by_config and scid.strip() and ids
        }
        if not allowed:
            return SourceGraphInfo()
        direct_event_scores: dict[tuple[str, str], float] = {}
        for (source_config_id, event_id), raw_score in (event_scores or {}).items():
            if source_config_id not in allowed or not event_id.strip():
                continue
            try:
                score = float(raw_score)
            except (TypeError, ValueError):
                continue
            if math.isfinite(score):
                direct_event_scores[(source_config_id, event_id)] = max(0.0, min(1.0, score))
        direct_event_ids_by_config: dict[str, set[str]] = {}
        for source_config_id, event_id in direct_event_scores:
            direct_event_ids_by_config.setdefault(source_config_id, set()).add(event_id)
        chunk_scores: dict[tuple[str, str], float] = {}
        chunk_ids_by_config: dict[str, set[str]] = {}
        for section in sections:
            source_config_id = section.source_config_id or ""
            chunk_id = section.chunk_id or ""
            if source_config_id not in allowed or not chunk_id.strip():
                continue
            if section.source_id and section.source_id not in allowed[source_config_id]:
                continue
            key = (source_config_id, chunk_id)
            chunk_scores[key] = max(chunk_scores.get(key, 0.0), section.score)
            chunk_ids_by_config.setdefault(source_config_id, set()).add(chunk_id)

        requested_config_ids = set(chunk_ids_by_config) | set(direct_event_ids_by_config)
        if not requested_config_ids:
            return SourceGraphInfo()

        candidate_limit = min(
            200,
            max(
                bounded_event_limit * 4,
                bounded_event_limit,
                len(direct_event_scores) * 2,
                len(chunk_scores) * 8 + len(direct_event_scores),
            ),
        )
        per_chunk_limit = max(
            1,
            min(8, math.ceil(candidate_limit / max(1, len(chunk_scores)))),
        )
        targets = {scid: sources_by_config[scid] for scid in requested_config_ids}
        async with self._access.relational_groups(targets) as groups:
            event_rows = []
            for group, open_session in groups:
                scope = {scid: allowed[scid] for scid in group}
                async with open_session() as session:
                    rows = await GraphQueries(session, scope).candidates(
                        chunks={scid: chunk_ids_by_config[scid] for scid in group if scid in chunk_ids_by_config},
                        events={
                            scid: direct_event_ids_by_config[scid]
                            for scid in group if scid in direct_event_ids_by_config
                        },
                        limit=candidate_limit,
                        per_chunk=per_chunk_limit,
                    )
                    event_rows.extend(rows)

            events_by_chunk: dict[tuple[str, str], list[Any]] = {}
            for row in event_rows:
                key = (row.data_source_id, row.chunk_id or "")
                events_by_chunk.setdefault(key, []).append(row)
            for rows in events_by_chunk.values():
                rows.sort(key=lambda row: (int(row.rank or 0), row.id))

            direct_rows = sorted(
                (row for row in event_rows if (row.data_source_id, row.id) in direct_event_scores),
                key=lambda row: (
                    -direct_event_scores[(row.data_source_id, row.id)],
                    int(row.rank or 0),
                    row.id,
                ),
            )
            selected_direct_keys = {(row.data_source_id, row.id) for row in direct_rows}

            # 每个高相关分块先贡献一个事件，再进入下一轮，避免单个长分块占满结果。
            ordered_chunk_keys = sorted(
                chunk_scores,
                key=lambda key: (-chunk_scores[key], key[0], key[1]),
            )
            balanced_rows: list[Any] = []
            depth = 0
            while True:
                added = False
                for key in ordered_chunk_keys:
                    rows = events_by_chunk.get(key, [])
                    if depth >= len(rows):
                        continue
                    balanced_rows.append(rows[depth])
                    added = True
                if not added:
                    break
                depth += 1

            # 重复上传或重叠分块会抽取出同名事件；同一信源只保留相关度最高的一条。
            seen_titles: set[tuple[str, str]] = set()
            # The public graph identifies nodes by ID. Keep the highest ranked
            # occurrence if independent stores reused an event ID.
            event_owners: dict[str, str] = {}
            event_rows = []
            for row in [
                *direct_rows,
                *(row for row in balanced_rows if (row.data_source_id, row.id) not in selected_direct_keys),
            ]:
                normalized_title = re.sub(r"\s+", "", str(row.title or "")).casefold()
                title_key = (row.data_source_id, normalized_title or row.id)
                if title_key in seen_titles or row.id in event_owners:
                    continue
                seen_titles.add(title_key)
                event_owners[row.id] = row.data_source_id
                event_rows.append(row)
                if len(event_rows) >= bounded_event_limit:
                    break
            events = [
                GraphEventInfo(
                    id=row.id,
                    source_config_id=row.data_source_id,
                    source_id=row.source_id,
                    title=row.title or "未命名事件",
                    summary=str(row.summary or "")[:800],
                    content=str(row.content or "")[:4000],
                    category=row.category or "",
                    rank=int(row.rank or 0),
                    parent_id=row.parent_id if event_owners.get(row.parent_id) == row.data_source_id else None,
                    chunk_id=row.chunk_id,
                    start_time=row.start_time,
                    score=direct_event_scores.get(
                        (row.data_source_id, row.id),
                        chunk_scores.get(
                            (row.data_source_id, row.chunk_id or ""),
                            0.0,
                        ),
                    ),
                )
                for row in event_rows
            ]
            if not events:
                return SourceGraphInfo(events=events)

            association_limit = min(
                bounded_edge_limit,
                max(bounded_event_limit * 4, bounded_entity_limit * 3),
            )
            association_rows = []
            entity_stores: dict[str, int] = {}
            for index, (group, open_session) in enumerate(groups):
                selected = {key for key, scid in event_owners.items() if scid in group}
                if not selected:
                    continue
                scope = {scid: allowed[scid] for scid in group}
                async with open_session() as session:
                    links = await GraphQueries(session, scope).associations(selected, limit=association_limit)
                for link in links:
                    if entity_stores.setdefault(link.entity_id, index) == index:
                        association_rows.append(link)
            association_rows.sort(key=lambda link: float(link.weight or 0), reverse=True)
            association_rows = association_rows[:association_limit]

        heat: dict[str, int] = {}
        entity_rows: dict[str, tuple[str, str, str]] = {}
        for _event_id, entity_id, _weight, _description, name, kind, description in association_rows:
            heat[entity_id] = heat.get(entity_id, 0) + 1
            entity_rows[entity_id] = (
                str(name or "")[:500],
                str(kind or "")[:50],
                str(description or "")[:500],
            )
        selected_entity_ids = {
            entity_id
            for entity_id, _count in sorted(
                heat.items(),
                key=lambda item: (-item[1], entity_rows[item[0]][0], item[0]),
            )[:bounded_entity_limit]
        }
        entities = [
            EntityInfo(
                id=entity_id,
                name=entity_rows[entity_id][0],
                type=entity_rows[entity_id][1],
                description=entity_rows[entity_id][2],
                heat=heat[entity_id],
            )
            for entity_id in selected_entity_ids
        ]
        entities.sort(key=lambda entity: (-entity.heat, entity.name, entity.id))
        associations = [
            GraphAssociationInfo(
                event_id=event_id,
                entity_id=entity_id,
                weight=1.0 if weight is None else float(weight),
                description=str(description or "")[:240],
            )
            for event_id, entity_id, weight, description, *_rest in association_rows
            if entity_id in selected_entity_ids
        ][:bounded_edge_limit]
        return SourceGraphInfo(
            events=events,
            entities=entities,
            associations=associations,
            total_entities=len(entities),
        )

    async def list_entities(
        self,
        source_config_id: str,
        *,
        source_ids: tuple[str, ...],
        source: Source | None = None,
        types: list[str] | None = None,
        name: str | None = None,
        limit: int = 100,
    ) -> list[EntityInfo]:
        """读取该源的事件—实体图谱，按热度（关联事件数）排序。extract 后才有数据。"""
        if not source_ids:
            return []
        async with self._access.relational_read({source_config_id: source}) as session:
            rows = await GraphQueries(session, {source_config_id: source_ids}).entities(
                types=types, name=name, limit=limit
            )
        return [
            EntityInfo(
                id=e.id,
                name=e.name or "",
                type=e.type or "",
                description=e.description or "",
                heat=int(e.heat or 0),
            )
            for e in rows
        ]

    async def source_graph(
        self,
        source_config_id: str,
        source_ids: list[str],
        *,
        source: Source | None = None,
        event_limit: int = 1_000,
        entity_limit: int = 1_000,
        expected_event_count: int | None = None,
        count_source_ids: list[str] | None = None,
    ) -> SourceGraphInfo:
        """按展示预算读取一个按文档均衡的事件—实体图谱。

        实体总数按完整筛选范围去重，图谱节点只从本次展示文档采样。事件使用窗口排名轮询各文档，
        避免单篇长文占满配额；关联边覆盖优先并限制密度，避免高基数图谱拖垮浏览器。
        保留 expected_event_count 兼容旧调用方。文档计数无法证明已删除事件属于当前世代。
        """
        if not source_ids:
            return SourceGraphInfo()
        async with self._access.relational_read({source_config_id: source}) as session:
            queries = GraphQueries(session, {source_config_id: source_ids})
            total_entities, event_rows = await queries.events_by_input(limit=event_limit)
            if count_source_ids is not None:
                full_scope = GraphQueries(session, {source_config_id: count_source_ids})
                total_entities, _ = await full_scope.events_by_input(limit=0)
            event_ids = {row.id for row in event_rows}
            events = [
                GraphEventInfo(
                    id=row.id,
                    source_config_id=source_config_id,
                    source_id=row.source_id,
                    title=row.title or "未命名事件",
                    summary=str(row.summary or "")[:800],
                    category=row.category or "",
                    rank=int(row.rank or 0),
                    parent_id=row.parent_id if row.parent_id in event_ids else None,
                    chunk_id=row.chunk_id,
                    start_time=row.start_time,
                )
                for row in event_rows
            ]
            if not event_ids:
                return SourceGraphInfo(events=events, total_entities=total_entities)

            relation_limit = min(12_000, max(300, event_limit * 2, entity_limit * 2))
            association_limit = min(24_000, relation_limit * 4)
            association_rows = await queries.associations(event_ids, limit=association_limit)

        # 热度在当前图谱切片中计算；优先保留跨事件出现的实体。
        heat: dict[str, int] = {}
        entity_rows: dict[str, tuple[str, str, str]] = {}
        for _event_id, entity_id, _weight, _description, name, kind, entity_description in association_rows:
            heat[entity_id] = heat.get(entity_id, 0) + 1
            entity_rows[entity_id] = (
                str(name or "")[:500],
                str(kind or "")[:50],
                str(entity_description or "")[:500],
            )
        selected_entity_ids = {
            entity_id
            for entity_id, _count in sorted(
                heat.items(),
                key=lambda item: (-item[1], entity_rows[item[0]][0], item[0]),
            )[:entity_limit]
        }
        entities = [
            EntityInfo(
                id=entity_id,
                name=entity_rows[entity_id][0],
                type=entity_rows[entity_id][1],
                description=entity_rows[entity_id][2],
                heat=heat[entity_id],
            )
            for entity_id in selected_entity_ids
        ]
        entities.sort(key=lambda entity: (-entity.heat, entity.name, entity.id))

        eligible_rows = [row for row in association_rows if row[1] in selected_entity_ids]
        covering_rows = []
        remaining_rows = []
        covered_events: set[str] = set()
        covered_entities: set[str] = set()
        for row in eligible_rows:
            event_id, entity_id = row[0], row[1]
            if event_id not in covered_events or entity_id not in covered_entities:
                covering_rows.append(row)
                covered_events.add(event_id)
                covered_entities.add(entity_id)
            else:
                remaining_rows.append(row)
        selected_rows = [*covering_rows, *remaining_rows][:relation_limit]

        associations = [
            GraphAssociationInfo(
                event_id=event_id,
                entity_id=entity_id,
                weight=1.0 if weight is None else float(weight),
                description=str(description or "")[:240],
            )
            for event_id, entity_id, weight, description, *_rest in selected_rows
        ]
        return SourceGraphInfo(
            events=events,
            entities=entities,
            associations=associations,
            total_entities=total_entities,
        )

    async def entity_context(
        self,
        source_config_id: str,
        entity_id: str,
        *,
        source_ids: tuple[str, ...],
        source: Source | None = None,
        limit: int = 20,
    ) -> list[str]:
        """某实体关联事件的文本片段（用于生成人格）。"""
        if not source_ids:
            return []
        async with self._access.relational_read({source_config_id: source}) as session:
            rows = await GraphQueries(session, {source_config_id: source_ids}).context(entity_id, limit=limit)
        snippets: list[str] = []
        for title, summary, content in rows:
            text = summary or content or title
            if text:
                snippets.append(str(text)[:500])
        return snippets

    async def list_chunk_headings(
        self,
        source_config_id: str,
        *,
        source: Source | None = None,
        doc_sag_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        """按稳定的分块顺序分页读取，默认返回完整大纲。"""
        async with self._access.relational_read({source_config_id: source}) as session:
            ids = (doc_sag_id,) if doc_sag_id else None
            reader = ContentQueries(session, {source_config_id: ids})
            rows = await reader.section_headings(limit=limit)
        return [
            {
                "chunk_id": item.id,
                "heading": (item.heading or "").strip(),
                "rank": int(item.rank or 0),
                "section_id": item.section_id,
                "level": item.level,
            }
            for item in rows
        ]

    async def get_document_markdown(
        self,
        source_config_id: str,
        article_id: str,
        *,
        source: Source | None = None,
    ) -> str | None:
        """读取成功入库时保存的整篇 Markdown；不存在或内容为空时返回 None。"""
        async with self._access.relational_read({source_config_id: source}) as session:
            content = await ContentQueries(session, {source_config_id: (article_id,)}).article(article_id)
        return str(content) if content else None

    async def grep_chunks(
        self,
        source_config_id: str,
        pattern: str,
        *,
        source: Source | None = None,
        limit: int = 20,
        source_ids: tuple[str, ...] | None = None,
    ) -> list[dict]:
        """在原文中定位忽略大小写的字面命中，返回对应标题与摘录。"""
        if source_ids is not None and not source_ids:
            return []
        async with self._access.relational_read({source_config_id: source}) as session:
            rows = await ContentQueries(session, {source_config_id: source_ids}).grep_with_locations(
                pattern, limit=limit,
            )
        out = []
        needle = pattern.casefold()
        for cid, heading, content, document_source_id, location in rows:
            text = content or ""

            def quality(position: int, content: str = text) -> int:
                window = content[max(0, position - 40) : position + 700]
                cjk = sum("\u3400" <= char <= "\u9fff" for char in window)
                return cjk - window.count("http") * 40 - window.count("](") * 15

            best = max(_literal_positions(text, needle), key=quality, default=0)
            prefix_start = max(0, best - 500)
            prefix = text[prefix_start:best]
            dates = list(
                re.finditer(
                    r"20\d{2}(?:年\d{1,2}月\d{1,2}日|[-/]\d{1,2}[-/]\d{1,2})",
                    prefix,
                )
            )
            lo = prefix_start + dates[-1].start() if dates else max(0, best - 80)
            snippet = text[lo : best + 700]
            snippet = re.sub(r"!\[([^]]*)\]\([^)]*\)", r"\1", snippet)
            snippet = re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", snippet)
            snippet = re.sub(r"[ \t]+", " ", snippet).strip()
            display_heading = (heading or "").strip()
            for line in text.splitlines():
                candidate = re.sub(r"!\[[^]]*\]\([^)]*\)", "", line)
                candidate = re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", candidate)
                candidate = candidate.lstrip("#* -").strip()
                if 2 <= len(candidate) <= 160 and needle in candidate.casefold():
                    display_heading = candidate
                    break
            out.append(
                {
                    "chunk_id": cid,
                    "heading": display_heading,
                    "snippet": snippet,
                    "source_id": document_source_id,
                    **({"metadata": location} if location else {}),
                }
            )
        return out

    async def image_reference_chunks(
        self,
        source_config_id: str,
        publication_id: str,
        image_paths: list[str],
        *,
        source: Source,
    ) -> ImageReferenceChunks:
        """Return one bounded page and whether it covers all possible references."""
        paths = {path for path in image_paths if path}
        if not paths or not publication_id:
            return ImageReferenceChunks([], True)
        async with self._access.relational_read({source_config_id: source}) as session:
            rows = await ContentQueries(session, {source_config_id: (publication_id,)}).image_references(
                paths, limit=_IMAGE_REFERENCE_LIMIT + 1,
            )
        chunks = [
            ChunkInfo(
                chunk_id=row.id, publication_id=publication_id, heading=row.heading or "",
                content=row.content or "", raw_content=row.raw_content or "", rank=row.rank or 0,
            )
            for row in rows[:_IMAGE_REFERENCE_LIMIT]
        ]
        return ImageReferenceChunks(chunks, len(rows) <= _IMAGE_REFERENCE_LIMIT)

    async def get_chunk(
        self,
        source_config_id: str,
        chunk_id: str,
        *,
        source_ids: tuple[str, ...] | None = None,
        source: Source | None = None,
    ):
        """读取某分块的完整原文（引用/搜索溯源）。不存在返回 None。"""

        if source_ids is not None and not source_ids:
            return None
        async with self._access.relational_read({source_config_id: source}) as session:
            row = await ContentQueries(session, {source_config_id: source_ids}).chunk(chunk_id)
        if row is None:
            return None
        raw = row.raw_content or ""
        span = None
        # A split table repeats its header. Only the data rows are contiguous
        # in the published Markdown. Keep the original offsets when available.
        rows = []
        for text, extra in row.repeated_header_sections:
            info = extra.get("section_metadata") if isinstance(extra, dict) else None
            if text and isinstance(info, dict) and info.get("role") == "table_row":
                rows.append((text, info))
        if rows:
            raw = "".join(text for text, _ in rows)
            start, end = rows[0][1].get("start_index"), rows[-1][1].get("end_index")
            if type(start) is int and type(end) is int:
                span = (start, end)
        return ChunkInfo(
            chunk_id=row.id,
            publication_id=row.source_id,
            raw_content=raw,
            original_raw_content=row.raw_content if raw != row.raw_content else None,
            source_span=span,
            heading=(row.heading or "").strip(),
            content=(row.content or row.raw_content or "").strip(),
            rank=int(row.rank or 0),
        )
