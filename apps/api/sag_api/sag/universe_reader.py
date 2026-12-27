"""知识宇宙（universe）读侧 —— 从 `EngineManager` 拆出的聚合查询。

承接概览统计、时间轴、邻域展开与节点详情。这些方法彼此协作（时间轴与展开
复用 `_universe_event_bundles` / `_universe_entity_event_counts`），但与引擎
生命周期无关，只经由 `_EngineAccess` 取引擎槽与会话工厂。

游标编解码复用 `sag.universe_cursor`，与写侧共用同一套签名协议。
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from aimlab.sag.readers import EventQueries

from sag_api.sag.dto import (
    UniverseExpansionInfo,
    UniverseSourceStatsInfo,
    UniverseTimeBucketInfo,
    UniverseTimelineBundleInfo,
    UniverseTimelineInfo,
)
from sag_api.sag.universe_cursor import (
    cursor_datetime,
    cursor_float,
    cursor_int,
    database_time,
    decode_universe_cursor,
    encode_universe_cursor,
    universe_cursor_scope,
    utc_time,
    weight,
)

if TYPE_CHECKING:
    from sag_api.db.models import Source
    from sag_api.sag.engine_access import EngineAccess


class UniverseReader:
    """知识宇宙的只读聚合视图。"""

    def __init__(self, access: EngineAccess) -> None:
        self._access = access

    async def universe_overview_stats(
        self,
        source_config_id: str,
        *,
        source_ids: tuple[str, ...],
        source: Source | None = None,
        bucket_count: int = 8,
        category_limit: int = 8,
    ) -> UniverseSourceStatsInfo:
        """Return aggregate-only statistics; never materialize event/entity rows."""
        await self._access.slot(source_config_id, source)

        buckets = max(1, min(int(bucket_count), 24))
        categories = max(0, min(int(category_limit), 16))
        sf = await self._access.relational_session_factory(source_config_id)
        async with sf() as session:
            stats = await EventQueries(session, {source_config_id: source_ids}).overview(
                buckets=buckets, categories=categories, empty_category="未分类",
            )
        return UniverseSourceStatsInfo(
            event_count=stats.event_count,
            entity_count=stats.entity_count,
            relation_count=stats.relation_count,
            category_counts=stats.category_counts,
            time_buckets=[
                UniverseTimeBucketInfo(start=b.start, end=b.end, count=b.count)
                for b in stats.time_buckets
            ],
        )

    async def _universe_entity_event_counts(
        self,
        session: Any,
        source_config_id: str,
        entity_ids: list[str],
        *,
        source_ids: tuple[str, ...],
        as_of_db: datetime,
    ) -> dict[str, int]:
        """Count factual source events for a batch of entities at one snapshot."""
        return await EventQueries(session, {source_config_id: source_ids}).entity_event_counts(
            entity_ids, as_of=as_of_db,
        )

    async def _universe_event_bundles(
        self,
        session: Any,
        source_config_id: str,
        events: list[dict[str, Any]],
        *,
        source_ids: tuple[str, ...],
        as_of_db: datetime,
        entity_limit: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Hydrate event rows and their factual entity relations without N+1 reads."""
        event_ids = [str(event["id"]) for event in events]
        if not event_ids:
            return [], []

        bounded_entities = max(4, min(int(entity_limit), 8))
        relation_rows = await EventQueries(session, {source_config_id: source_ids}).entity_links(
            event_ids, as_of=as_of_db, per_event=bounded_entities,
        )

        entity_ids = sorted({str(row.entity_id) for row in relation_rows})
        entity_counts = await self._access.universe_entity_event_counts(
            session,
            source_config_id,
            entity_ids,
            source_ids=source_ids,
            as_of_db=as_of_db,
        )

        event_counts: dict[str, int] = {}
        entity_nodes: dict[str, dict[str, Any]] = {}
        relations: list[dict[str, Any]] = []
        for row in relation_rows:
            event_id = str(row.event_id)
            entity_id = str(row.entity_id)
            event_counts[event_id] = int(row.relation_total or 0)
            entity_nodes.setdefault(
                entity_id,
                {
                    "id": entity_id,
                    "kind": "entity",
                    "label": row.name or "未命名实体",
                    "description": str(row.entity_description or "")[:800],
                    "category": row.type or "实体",
                    "chunk_id": None,
                    "start_time": None,
                    "importance": max(
                        0.3,
                        min(1.0, 0.42 + weight(row.weight) * 0.08),
                    ),
                    "related_count": entity_counts.get(entity_id, 0),
                    "state": "active",
                },
            )
            relations.append(
                {
                    "from_id": event_id,
                    "to_id": entity_id,
                    "kind": "mentions",
                    "weight": weight(row.weight),
                    "description": str(row.relation_description or "")[:240],
                }
            )

        event_nodes = [
            {
                "id": str(event["id"]),
                "kind": "event",
                "label": event.get("title") or "未命名事件",
                "description": str(event.get("summary") or "")[:800],
                "category": event.get("category") or "事件",
                "chunk_id": event.get("chunk_id"),
                "start_time": utc_time(event.get("start_time") or event.get("event_time")),
                "importance": max(
                    0.4,
                    min(
                        1.0,
                        0.5 + math.log1p(event_counts.get(str(event["id"]), 0)) * 0.08,
                    ),
                ),
                "related_count": event_counts.get(str(event["id"]), 0),
                "state": "active",
            }
            for event in events
        ]
        return [*event_nodes, *entity_nodes.values()], relations

    async def universe_timeline(
        self,
        source_config_id: str,
        *,
        source_ids: tuple[str, ...],
        source_revision: str,
        source: Source | None = None,
        limit: int = 6,
        entity_limit: int = 8,
        direction: str = "older",
        cursor: str | None = None,
        snapshot_id: str | None = None,
    ) -> UniverseTimelineInfo:
        """Return a bidirectional, snapshot-stable event-time page.

        Results always use canonical newest-to-oldest order. ``direction`` only
        selects which adjacent page to read from the supplied boundary cursor.
        """
        await self._access.slot(source_config_id, source)

        bounded_limit = max(1, min(int(limit), 24))
        bounded_entities = max(4, min(int(entity_limit), 8))
        if direction not in {"older", "newer"}:
            raise ValueError("invalid universe timeline direction")
        if direction == "newer" and cursor is None:
            raise ValueError("newer universe timeline reads require a cursor")
        if not source_revision:
            raise ValueError("universe source revision is required")
        cursor_payload = decode_universe_cursor(cursor, self._access.settings.secret_key) if cursor else None
        snapshot_payload = (
            decode_universe_cursor(snapshot_id, self._access.settings.secret_key) if snapshot_id else None
        )
        if cursor_payload and snapshot_payload is None:
            raise ValueError("universe timeline cursor requires a snapshot")
        if cursor_payload and (
            cursor_payload.get("scope") != universe_cursor_scope(source_config_id)
            or cursor_payload.get("kind") != "source-timeline"
        ):
            raise ValueError("universe cursor does not match its source timeline")
        if snapshot_payload and (
            snapshot_payload.get("scope") != universe_cursor_scope(source_config_id)
            or snapshot_payload.get("kind") != "source-read-snapshot"
        ):
            raise ValueError("universe snapshot does not match its source")
        if cursor_payload and cursor_payload.get("revision") != source_revision:
            raise ValueError("universe timeline revision changed")
        if snapshot_payload and snapshot_payload.get("revision") != source_revision:
            raise ValueError("universe timeline revision changed")

        if cursor_payload:
            as_of = cursor_datetime(cursor_payload, "as_of")
        elif snapshot_payload:
            as_of = cursor_datetime(snapshot_payload, "as_of")
        else:
            as_of = datetime.now(UTC)
        if snapshot_payload and cursor_datetime(snapshot_payload, "as_of") != as_of:
            raise ValueError("universe cursor does not belong to this snapshot")
        stable_snapshot_id = snapshot_id or encode_universe_cursor(
            {
                "v": 2,
                "scope": universe_cursor_scope(source_config_id),
                "kind": "source-read-snapshot",
                "as_of": utc_time(as_of).isoformat(),
                "revision": source_revision,
            },
            self._access.settings.secret_key,
        )
        as_of_db = database_time(as_of)
        boundary = None
        if cursor_payload:
            boundary_time = database_time(cursor_datetime(cursor_payload, "time"))
            boundary_rank = cursor_int(cursor_payload, "rank")
            boundary_id = str(cursor_payload.get("id") or "")
            if boundary_time is None or not boundary_id:
                raise ValueError("invalid universe cursor")
            boundary = (boundary_rank, boundary_id)

        sf = await self._access.relational_session_factory(source_config_id)
        async with sf() as session:
            result = await EventQueries(session, {source_config_id: source_ids}).timeline(
                as_of=as_of_db, limit=bounded_limit, older=direction == "older", boundary=boundary,
            )
            page = result.rows
            total_events = result.total
            first_ordinal = result.first_ordinal
            has_directional_more = result.has_more

            bundle_nodes, bundle_relations = await self._access.universe_event_bundles(
                session,
                source_config_id,
                [
                    {
                        "id": str(row.id),
                        "title": row.title,
                        "summary": row.summary,
                        "category": row.category,
                        "chunk_id": row.chunk_id,
                        "start_time": row.start_time,
                        "event_time": row.event_time,
                    }
                    for row in page
                ],
                source_ids=source_ids,
                as_of_db=as_of_db,
                entity_limit=bounded_entities,
            )

        nodes_by_key = {(str(node.get("kind") or ""), str(node.get("id") or "")): node for node in bundle_nodes}
        relations_by_event: dict[str, list[dict[str, Any]]] = {}
        for relation in bundle_relations:
            relations_by_event.setdefault(str(relation.get("from_id") or ""), []).append(relation)

        def boundary_cursor(row: Any) -> str:
            return encode_universe_cursor(
                {
                    "v": 2,
                    "scope": universe_cursor_scope(source_config_id),
                    "kind": "source-timeline",
                    "as_of": utc_time(as_of).isoformat(),
                    "revision": source_revision,
                    "time": utc_time(row.event_time).isoformat(),
                    "rank": int(row.rank or 0),
                    "id": row.id,
                },
                self._access.settings.secret_key,
            )

        has_newer = has_directional_more if direction == "newer" else cursor is not None
        has_older = has_directional_more if direction == "older" else cursor is not None
        bundles: list[UniverseTimelineBundleInfo] = []
        for index, row in enumerate(page):
            event_id = str(row.id)
            event_node = nodes_by_key.get(("event", event_id))
            if event_node is None:
                continue
            relations = relations_by_event.get(event_id, [])
            seen_entity_ids: set[str] = set()
            entity_nodes: list[dict[str, Any]] = []
            for relation in relations:
                entity_id = str(relation.get("to_id") or "")
                if not entity_id or entity_id in seen_entity_ids:
                    continue
                entity_node = nodes_by_key.get(("entity", entity_id))
                if entity_node is None:
                    continue
                seen_entity_ids.add(entity_id)
                entity_nodes.append(entity_node)
            row_cursor = boundary_cursor(row)
            cursor_before = row_cursor if index > 0 or has_newer else None
            cursor_after = row_cursor if index < len(page) - 1 or has_older else None
            neighbor_total = max(0, int(event_node.get("related_count") or 0))
            neighbor_complete = len(entity_nodes) == neighbor_total
            neighbor_next_cursor = None
            if not neighbor_complete and relations:
                last_relation = relations[-1]
                neighbor_next_cursor = encode_universe_cursor(
                    {
                        "v": 2,
                        "scope": universe_cursor_scope(source_config_id),
                        "kind": "source-expand",
                        "node_kind": "event",
                        "node": event_id,
                        "as_of": utc_time(as_of).isoformat(),
                        "revision": source_revision,
                        "weight": format(
                            weight(last_relation.get("weight")),
                            ".17g",
                        ),
                        "id": str(last_relation.get("to_id") or ""),
                    },
                    self._access.settings.secret_key,
                )
            bundles.append(
                UniverseTimelineBundleInfo(
                    bundle_id=f"event:{event_id}",
                    ordinal=first_ordinal + index,
                    event=event_node,
                    nodes=entity_nodes,
                    relations=relations,
                    neighbor_total=neighbor_total,
                    neighbor_returned=len(entity_nodes),
                    complete=neighbor_complete,
                    neighbor_next_cursor=neighbor_next_cursor,
                    cursor_before=cursor_before,
                    cursor_after=cursor_after,
                )
            )

        newer_cursor = bundles[0].cursor_before if bundles else cursor if direction == "older" else None
        older_cursor = bundles[-1].cursor_after if bundles else cursor if direction == "newer" else None
        next_cursor = older_cursor if direction == "older" else newer_cursor

        return UniverseTimelineInfo(
            bundles=bundles,
            total_events=total_events,
            snapshot_id=stable_snapshot_id,
            direction=direction,
            has_newer=newer_cursor is not None,
            newer_cursor=newer_cursor,
            has_older=older_cursor is not None,
            older_cursor=older_cursor,
            has_more=next_cursor is not None,
            next_cursor=next_cursor,
            as_of=utc_time(as_of),
        )

    async def universe_expand(
        self,
        source_config_id: str,
        node_kind: str,
        node_id: str,
        *,
        source_ids: tuple[str, ...],
        source_revision: str,
        source: Source | None = None,
        limit: int = 4,
        cursor: str | None = None,
        snapshot_id: str | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
    ) -> UniverseExpansionInfo | None:
        """Read one explicit hop with a hard cap and stable keyset cursor."""
        await self._access.slot(source_config_id, source)

        hard_limit = 8 if node_kind == "event" else 4
        bounded_limit = max(1, min(int(limit), hard_limit))
        if not source_revision:
            raise ValueError("universe source revision is required")
        cursor_payload = decode_universe_cursor(cursor, self._access.settings.secret_key) if cursor else None
        snapshot_payload = (
            decode_universe_cursor(snapshot_id, self._access.settings.secret_key) if snapshot_id else None
        )
        if cursor_payload and snapshot_payload is None:
            raise ValueError("universe expansion cursor requires a snapshot")
        if cursor_payload and (
            cursor_payload.get("scope") != universe_cursor_scope(source_config_id)
            or cursor_payload.get("kind") != "source-expand"
            or cursor_payload.get("node_kind") != node_kind
            or cursor_payload.get("node") != node_id
        ):
            raise ValueError("universe cursor does not match its anchor")
        if snapshot_payload and (
            snapshot_payload.get("scope") != universe_cursor_scope(source_config_id)
            or snapshot_payload.get("kind") != "source-read-snapshot"
        ):
            raise ValueError("universe snapshot does not match its source")
        if cursor_payload and cursor_payload.get("revision") != source_revision:
            raise ValueError("universe expansion revision changed")
        if snapshot_payload and snapshot_payload.get("revision") != source_revision:
            raise ValueError("universe expansion revision changed")

        if snapshot_payload:
            as_of = cursor_datetime(snapshot_payload, "as_of")
        elif cursor_payload:
            as_of = cursor_datetime(cursor_payload, "as_of")
        else:
            as_of = datetime.now(UTC)
        if cursor_payload and cursor_datetime(cursor_payload, "as_of") != as_of:
            raise ValueError("universe cursor does not belong to this snapshot")
        stable_snapshot_id = snapshot_id or encode_universe_cursor(
            {
                "v": 2,
                "scope": universe_cursor_scope(source_config_id),
                "kind": "source-read-snapshot",
                "as_of": utc_time(as_of).isoformat(),
                "revision": source_revision,
            },
            self._access.settings.secret_key,
        )

        sf = await self._access.relational_session_factory(source_config_id)
        async with sf() as session:
            as_of_db = database_time(as_of)
            queries = EventQueries(session, {source_config_id: source_ids})
            if node_kind == "event":
                anchor = await queries.event(node_id, as_of=as_of_db)
                if anchor is None:
                    return None
                boundary = None
                if cursor_payload:
                    last_weight = cursor_float(cursor_payload, "weight")
                    last_id = str(cursor_payload.get("id") or "")
                    if not last_id:
                        raise ValueError("invalid universe cursor")
                    boundary = (last_weight, last_id)
                rows = await queries.entity_links(
                    [node_id], as_of=as_of_db, per_event=bounded_limit + 1, boundary=boundary,
                )
                related_count = rows[0].relation_total if rows else 0
                has_more = len(rows) > bounded_limit
                page = rows[:bounded_limit]
                entity_counts = await self._access.universe_entity_event_counts(
                    session,
                    source_config_id,
                    [str(row.entity_id) for row in page],
                    source_ids=source_ids,
                    as_of_db=as_of_db,
                )
                next_cursor = None
                if has_more and page:
                    next_cursor = encode_universe_cursor(
                        {
                            "v": 2,
                            "scope": universe_cursor_scope(source_config_id),
                            "kind": "source-expand",
                            "node_kind": node_kind,
                            "node": node_id,
                            "as_of": as_of.isoformat(),
                            "revision": source_revision,
                            "weight": format(weight(page[-1].weight), ".17g"),
                            "id": page[-1].entity_id,
                        },
                        self._access.settings.secret_key,
                    )
                return UniverseExpansionInfo(
                    anchor={
                        "id": anchor.id,
                        "kind": "event",
                        "label": anchor.title or "未命名事件",
                        "description": str(anchor.summary or "")[:800],
                        "category": anchor.category or "事件",
                        "chunk_id": anchor.chunk_id,
                        "start_time": anchor.start_time,
                        "related_count": related_count,
                    },
                    neighbors=[
                        {
                            "id": row.entity_id,
                            "kind": "entity",
                            "label": row.name or "未命名实体",
                            "description": str(row.entity_description or "")[:800],
                            "category": row.type or "实体",
                            "weight": weight(row.weight),
                            "related_count": entity_counts.get(str(row.entity_id), 0),
                            "relation_description": str(row.relation_description or "")[:240],
                        }
                        for row in page
                    ],
                    relations=[
                        {
                            "from_id": str(anchor.id),
                            "to_id": str(row.entity_id),
                            "kind": "mentions",
                            "weight": weight(row.weight),
                            "description": str(row.relation_description or "")[:240],
                        }
                        for row in page
                    ],
                    returned=len(page),
                    has_more=has_more,
                    next_cursor=next_cursor,
                    snapshot_id=stable_snapshot_id,
                    as_of=as_of,
                )

            if node_kind != "entity":
                return None
            anchor = await queries.entity(node_id, as_of=as_of_db)
            if anchor is None:
                return None

            after_db = database_time(after)
            before_db = database_time(before)
            expected_after = after_db.isoformat() if after_db is not None else None
            expected_before = before_db.isoformat() if before_db is not None else None
            if cursor_payload and (
                cursor_payload.get("after") != expected_after or cursor_payload.get("before") != expected_before
            ):
                raise ValueError("universe cursor does not match its time range")
            boundary = None
            if cursor_payload:
                cursor_datetime(cursor_payload, "time")
                last_weight = cursor_float(cursor_payload, "weight")
                last_id = str(cursor_payload.get("id") or "")
                if not last_id:
                    raise ValueError("invalid universe cursor")
                boundary = (last_weight, last_id)
            related_count, rows = await queries.events_for_entity(
                node_id, as_of=as_of_db, limit=bounded_limit + 1, after=after_db, before=before_db,
                boundary=boundary,
            )
            has_more = len(rows) > bounded_limit
            page = rows[:bounded_limit]
            next_cursor = None
            if has_more and page:
                next_cursor = encode_universe_cursor(
                    {
                        "v": 2,
                        "scope": universe_cursor_scope(source_config_id),
                        "kind": "source-expand",
                        "node_kind": node_kind,
                        "node": node_id,
                        "as_of": as_of.isoformat(),
                        "revision": source_revision,
                        "after": expected_after,
                        "before": expected_before,
                        "time": page[-1].event_time.isoformat(),
                        "weight": format(weight(page[-1].weight), ".17g"),
                        "id": page[-1].event_id,
                    },
                    self._access.settings.secret_key,
                )
            bundle_nodes, bundle_relations = await self._access.universe_event_bundles(
                session,
                source_config_id,
                [
                    {
                        "id": str(row.event_id),
                        "title": row.title,
                        "summary": row.summary,
                        "category": row.category,
                        "chunk_id": row.chunk_id,
                        "start_time": row.start_time,
                        "event_time": row.event_time,
                    }
                    for row in page
                ],
                source_ids=source_ids,
                as_of_db=as_of_db,
                entity_limit=self._access.settings.universe_event_entity_limit,
            )
            direct_event_ids = {
                str(relation.get("from_id") or "")
                for relation in bundle_relations
                if str(relation.get("to_id") or "") == node_id
            }
            for row in page:
                event_id = str(row.event_id)
                if event_id in direct_event_ids:
                    continue
                bundle_relations.append(
                    {
                        "from_id": event_id,
                        "to_id": node_id,
                        "kind": "mentions",
                        "weight": weight(row.weight),
                        "description": str(row.relation_description or "")[:240],
                    }
                )
            return UniverseExpansionInfo(
                anchor={
                    "id": anchor.id,
                    "kind": "entity",
                    "label": anchor.name or "未命名实体",
                    "description": str(anchor.description or "")[:800],
                    "category": anchor.type or "实体",
                    "related_count": related_count,
                },
                neighbors=[
                    node for node in bundle_nodes if not (node.get("kind") == "entity" and node.get("id") == node_id)
                ],
                relations=bundle_relations,
                returned=len(page),
                has_more=has_more,
                next_cursor=next_cursor,
                snapshot_id=stable_snapshot_id,
                as_of=as_of,
            )

    async def universe_node_detail(
        self,
        source_config_id: str,
        node_kind: str,
        node_id: str,
        *,
        source_ids: tuple[str, ...],
        source: Source | None = None,
    ) -> dict[str, Any] | None:
        """Read node metadata only; graph neighborhoods are served by universe_expand."""
        await self._access.slot(source_config_id, source)

        sf = await self._access.relational_session_factory(source_config_id)
        async with sf() as session:
            queries = EventQueries(session, {source_config_id: source_ids})
            if node_kind == "event":
                event = await queries.event(node_id)
                if event is None:
                    return None
                summary = str(event.summary or "").strip()
                content = str(event.content or "").strip()
                return {
                    "id": event.id,
                    "kind": "event",
                    "source_ref_id": event.source_id,
                    "label": event.title or "未命名事件",
                    # summary is the compact graph-card copy; content is the
                    # extracted event detail shown after opening the node.
                    "description": (content or summary)[:4000],
                    "category": event.category or "",
                    "chunk_id": event.chunk_id,
                    "start_time": event.start_time,
                }

            if node_kind != "entity":
                return None
            entity = await queries.entity(node_id)
            if entity is None:
                return None
            return {
                "id": entity.id,
                "kind": "entity",
                "label": entity.name or "未命名实体",
                "description": str(entity.description or "")[:4000],
                "category": entity.type or "实体",
            }
