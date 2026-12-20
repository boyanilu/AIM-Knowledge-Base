"""Verify and locate a bounded set of image hits. Keep per-turn state out of the search API."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from sag_api.core.config import settings as default_settings
from sag_api.core.embedding_policy import is_qwen_vl_embedding
from sag_api.sag.image_vectors import DEFAULT_IMAGE_TOP_K, ImageSearchHit, is_image_embedding_enabled
from sag_api.services import image_evidence, image_identity
from sag_api.services.image_retrieval import (
    MAX_CHAT_IMAGE_CANDIDATES,
    VISUAL_MATCHES,
    ImageQuery,
    ImageRank,
    ImageRecall,
    image_index_problem,
    recall_images,
)
from sag_api.services.retrieval_service import PublicationSnapshot, filter_images_by_publication

if TYPE_CHECKING:
    from sag_api.core.config import Settings
    from sag_api.db.models import Source
    from sag_api.sag import EngineManager, RetrievedSection
    from sag_api.services.image_evidence import ImageEvidence, ImageLocation
    from sag_api.services.image_identity import PixelMatches
    from sag_api.services.retrieval_service import DocumentSourceScope

# Calibrated only as visibility floors for this encoder, never as proof of identity.
_QWEN_FLOORS = {"image_only": 0.46, "image_text": 0.42}
_LOOKUP_LIMIT = 2 * DEFAULT_IMAGE_TOP_K
_PRIORITY = {"exact": 0, "near_duplicate": 1, "partial_match": 2, "similar": 3, "unverified": 4}


@dataclass(frozen=True)
class ImageSelection:
    hits: tuple[ImageSearchHit, ...]
    kinds: dict[ImageSearchHit, str]
    reasons: dict[ImageSearchHit, str]
    filtered: int
    assets_dirs: dict[str, str]


@dataclass
class ChatImageRecall:
    query: ImageQuery
    vector: list[float] | None = field(repr=False)
    hits: list[ImageSearchHit]
    ranks: dict[ImageSearchHit, tuple[ImageRank, ...]]
    routes: dict[str, dict[str, Any]]
    error: str | None = None
    results: list[tuple[ImageRecall, int]] = field(default_factory=list, repr=False)
    locations: tuple[ImageLocation, ...] = field(default=(), repr=False)
    selection: ImageSelection | None = field(default=None, repr=False)
    retried: bool = False

    @property
    def needs_retry(self) -> bool:
        if self.retried or not any(r.retryable for r, _ in self.results):
            return False
        return not (self.selection and any(
            loc.chunk_id and self.selection.kinds.get(loc.hit) == "exact" for loc in self.locations
        ))

    def select(
        self, visible: list[ImageSearchHit], pixels: PixelMatches, *, model: str, mode: str = "legacy",
        limit: int | None = None, for_chat: bool = True,
    ) -> tuple[list[ImageSearchHit], int]:
        """Check the entire shortlist before truncation. Web search may browse weaker neighbours."""
        floors = _QWEN_FLOORS if for_chat and is_qwen_vl_embedding(model) else {}
        admitted = [
            hit for hit in visible
            if hit not in pixels.invalid and (hit in pixels.exact or any(
                entry.mode != "fingerprint" and entry.score >= floors.get(entry.mode, -math.inf)
                for entry in self.ranks[hit]
            ))
        ]

        def order(hit: ImageSearchHit):
            if hit in pixels.exact:
                return (0, False, 0.0)
            duplicate = hit in pixels.duplicate_neighbours
            if mode in {"rank", "graded"}:
                kind = pixels.kinds.get(hit, "similar")
                return (_PRIORITY.get(kind, 3), duplicate, -pixels.scores.get(hit, 0.0))
            return (1, duplicate, 0.0)

        admitted.sort(key=order)
        return admitted[:self.query.top_k if limit is None else limit], len(visible) - len(admitted)


def combine_image_routes(
    query: ImageQuery, results: list[tuple[ImageRecall, int]], *, for_chat: bool = True,
) -> ChatImageRecall:
    """Interleave ranks, never scores. Preserve all sources of an identical figure."""
    routes = {}
    candidates = {}
    ranks: dict[ImageSearchHit, list[ImageRank]] = {}
    for result, elapsed in results:
        mode = "image_text" if result.query.text else "image_only"
        cap = _LOOKUP_LIMIT if for_chat else MAX_CHAT_IMAGE_CANDIDATES
        hits = [h for h in result.hits[:cap] if math.isfinite(h.score)]
        routes[mode] = {
            "elapsed_ms": elapsed, "count": len(hits), "error": result.error,
            "top_gap": round(hits[0].score - hits[1].score, 4) if len(hits) > 1 else None,
        }
        supplemental = 0
        for rank, hit in enumerate(hits, 1):
            chosen = candidates.setdefault(hit.asset_key, hit)
            entries = ranks.setdefault(chosen, [])
            origin = mode
            if hit.recall_origin == "fingerprint":
                supplemental += 1
                origin, rank = "fingerprint", supplemental
            if not any(e.mode == origin for e in entries):
                entries.append(ImageRank(origin, rank, hit.score))
        if supplemental:
            routes[mode]["fingerprint_count"] = supplemental

    # Stable ties favour the original user-text route. Check both six-element lists in full.
    ordered = sorted(ranks, key=lambda h: min(e.rank for e in ranks[h]))
    hits = ordered[:MAX_CHAT_IMAGE_CANDIDATES]
    vector = next((r.vector for r, _ in results if r.vector is not None), None)
    error = results[0][0].error if results and all(r.error for r, _ in results) else None
    return ChatImageRecall(query, vector, hits, {h: tuple(ranks[h]) for h in hits}, routes, error, results)


async def recall_chat_images(
    settings: Settings, query: ImageQuery, *, dual: bool, lookup_limit: int = _LOOKUP_LIMIT,
    previous: ChatImageRecall | None = None, waves: int = 1,
) -> ChatImageRecall:
    """A necessary follow-up can retry only an unfinished route, at most once."""
    requests = [replace(query, top_k=lookup_limit)]
    if dual and query.text:
        requests.append(replace(requests[0], text=""))

    async def run(i: int, request: ImageQuery) -> tuple[ImageRecall, int]:
        vector = None
        if previous:
            old, elapsed = previous.results[i]
            if not old.retryable:
                return old, elapsed
            vector = old.vector
        start = time.monotonic()
        result = await recall_images(
            settings, request, vector=vector, timeout=settings.agent_tool_timeout_seconds / (2 * waves),
        )
        return result, round((time.monotonic() - start) * 1000)

    results = await asyncio.gather(*(run(i, q) for i, q in enumerate(requests)))
    combined = combine_image_routes(query, results)
    if previous:
        combined.retried = True
        combined.locations = previous.locations
        if previous.hits == combined.hits and previous.ranks == combined.ranks:
            combined.selection = previous.selection
    return combined


@dataclass
class ImageTurn:
    """Only reuse computations under the same original input, model, scope and publication."""

    key: tuple = field(default=(), repr=False)
    scope: PublicationSnapshot | None = field(default=None, repr=False)
    recalls: dict[str, ChatImageRecall] = field(default_factory=dict, repr=False)
    features: dict = field(default_factory=dict, repr=False)
    queries: set[tuple] = field(default_factory=set, repr=False)
    seen: set[tuple] = field(default_factory=set, repr=False)
    unchanged: int = 0

    def clear(self) -> None:
        self.key = ()
        self.scope = None
        self.recalls.clear()
        self.features.clear()
        self.queries.clear()
        self.seen.clear()
        self.unchanged = 0

    def record(self, query_key: tuple, sections: list[RetrievedSection], evidence: list[ImageEvidence]) -> None:
        keys = {(s.source_config_id, s.source_id, s.chunk_id) for s in sections}
        keys.update(
            (item.input_index, item.hit.asset_key, item.match_kind, item.status,
             item.section.chunk_id if item.section else None) for item in evidence
        )
        self.unchanged = 0 if keys - self.seen else self.unchanged + 1
        self.seen.update(keys)
        self.queries.add(query_key)


async def _resolve(
    manager: EngineManager, sources: list[Source], recalls: dict[str, ChatImageRecall],
    sections: list[RetrievedSection], *, published: DocumentSourceScope, limit: int, for_chat: bool,
    cache: dict, stats: dict,
) -> dict[str, list[ImageEvidence]]:
    """Evaluate each input separately and locate a shared published figure only once."""
    settings = getattr(manager, "settings", getattr(manager, "_settings", default_settings))
    mode = settings.chat_image_verification
    stats["image_verification"] = mode
    selected = {}
    documents = {}
    directories = {}
    by_asset = {}
    locations = {}
    for path, recall in recalls.items():
        visible = filter_images_by_publication(recall.hits, sources, published)
        if not visible:
            continue
        selection = recall.selection
        if selection and all(hit in visible for hit in selection.hits):
            stats["image_pixel_cache_hit"] = True
        else:
            pixels = await image_identity.compare_image_pixels(
                manager, sources, visible, path, upload_dir=settings.upload_dir,
                mode=mode, cache=cache, timeout_seconds=min(1.5, settings.agent_tool_timeout_seconds / 4),
            )
            # An identical copy may be locatable only in the parsed file. Check the
            # other exact copies in this bounded shortlist before applying the card limit.
            hits, filtered = recall.select(
                visible, pixels, model=settings.embedding_model, limit=max(limit, len(pixels.exact)),
                mode=mode, for_chat=for_chat,
            )
            kinds = {h: "exact" if h in pixels.exact else pixels.kinds.get(h, "similar") for h in hits}
            selection = ImageSelection(tuple(hits), kinds, pixels.reasons, filtered, pixels.assets_dirs)
            recall.selection = selection if pixels.complete else None
            documents.update(pixels.documents or {})
            if pixels.comparisons:
                stats.setdefault("image_comparisons", []).append([
                    {"rank": i, "whole": round(c.whole, 4), "local": round(c.local, 4), "window": c.window,
                     "coverage": round(c.coverage, 4), "margin": round(c.margin, 4),
                     **({"veto": c.veto} if c.veto else {})}
                    for i, h in enumerate(visible, 1) if (c := pixels.comparisons.get(h))
                ])
        stats["image_filtered_count"] = stats.get("image_filtered_count", 0) + selection.filtered
        for reason in selection.reasons.values():
            counts = stats.setdefault("image_verification_errors", {})
            counts[reason] = counts.get(reason, 0) + 1
        directories.update(selection.assets_dirs)
        selected[path] = selection
        for hit in selection.hits:
            by_asset.setdefault(hit.asset_key, hit)
        locations.update((loc.hit.asset_key, loc) for loc in recall.locations)

    if not by_asset:
        return {}
    stats["image_evidence_cache_hit"] = bool(locations.keys() & by_asset.keys())
    fresh = await image_evidence.resolve_image_evidence(
        manager, sources, list(by_asset.values()), sections, upload_dir=settings.upload_dir,
        locations=tuple(locations.values()), assets_dirs=directories,
        documents=documents if all(h.document_id in documents for h in by_asset.values()) else None,
    )
    located = {item.hit.asset_key: item for item in fresh}
    result = {}
    for path, selection in selected.items():
        recall = recalls[path]
        items = [
            replace(item, hit=hit, routes=recall.ranks[hit], match_kind=selection.kinds[hit],
                    reason=selection.reasons.get(hit) or item.reason)
            for hit in selection.hits if (item := located.get(hit.asset_key))
        ]
        if len(items) < len(selection.hits):
            recall.selection = None
        if for_chat:
            recall.locations = image_evidence.snapshot_image_locations(items, sources)
        items.sort(key=lambda item: not (item.match_kind == "exact" and item.status == "chunk"))
        result[path] = items[:limit]
    return result


async def resolve_image_candidates(
    manager: EngineManager, sources: list[Source], recall: ChatImageRecall, sections: list[RetrievedSection], *,
    published: DocumentSourceScope, limit: int, for_chat: bool = False,
) -> list[ImageEvidence]:
    """Shared selection and publication lookup for a single uploaded search image."""
    path = recall.query.image_path
    if not path or limit <= 0:
        return []
    result = await _resolve(
        manager, sources, {path: recall}, sections, published=published, limit=limit, for_chat=for_chat,
        cache={}, stats={},
    )
    return result.get(path, [])


@dataclass
class ChatImages:
    """One tool call. Paths, vectors and unnumbered citation drafts stay private."""

    turn: ImageTurn
    inputs: dict[int, str | None]
    request: ImageQuery
    dual: bool
    first: bool
    error: str | None = None
    degraded: bool = False
    compact: bool = False
    groups: list[dict] = field(default_factory=list)
    stats: dict = field(default_factory=lambda: {
        "image_cache_hit": False, "image_pixel_cache_hit": False, "image_evidence_cache_hit": False,
        "image_route_calls": 0, "image_filtered_count": 0, "image_evidence_ms": 0,
    })

    @classmethod
    def prepare(
        cls, turn: ImageTurn, settings: Settings, inputs: dict[int, str | None],
        original: str, sources: list[Source], publications: DocumentSourceScope, scope: PublicationSnapshot,
    ) -> ChatImages:
        text = original.strip()
        dual = bool(text and len(inputs) == 1 and settings.chat_image_dual_recall)
        query = ImageQuery(text, None, publications, settings.active_vector_generation)
        enabled = is_image_embedding_enabled(settings)
        key = (
            tuple(inputs.items()), query, dual, settings.embedding_model, settings.chat_image_verification,
            tuple((s.id, s.sag_source_config_id) for s in sources), enabled,
        )
        first = key != turn.key or scope != turn.scope
        if first:
            turn.clear()
            turn.key = key
            turn.scope = scope
        result = cls(turn, inputs, query, dual, first)
        if not any(publications.values()):
            result.error = "no_publications"
        elif not enabled:
            result.error = "disabled"
        elif not any(inputs.values()):
            result.error = "attachment_unavailable"
        return result

    @property
    def mode(self) -> str:
        return "image_text" if self.request.text else "image_only"

    @property
    def vectors(self) -> list[list[float]]:
        return [r.vector for r in self.turn.recalls.values() if r.vector is not None]

    @property
    def multi(self) -> bool:
        return len(self.inputs) > 1

    def needs_evidence(self) -> bool:
        return self.turn.unchanged < 2 and any(
            r.needs_retry or (r.hits and (not r.selection or len(r.locations) != len(r.selection.hits)))
            for r in self.turn.recalls.values()
        )

    async def recall(self, settings: Settings) -> None:
        if self.error or self.turn.unchanged >= 2:
            return
        lookup_limit = min(_LOOKUP_LIMIT, MAX_CHAT_IMAGE_CANDIDATES // len(self.inputs))
        workers = asyncio.Semaphore(2)

        async def search(path: str) -> ChatImageRecall:
            previous = self.turn.recalls.get(path)
            if previous and not previous.needs_retry:
                return previous
            self.stats["image_route_calls"] += (
                sum(result.retryable for result, _ in previous.results) if previous else (2 if self.dual else 1)
            )
            async with workers:
                return await recall_chat_images(
                    settings, replace(self.request, image_path=path), dual=self.dual,
                    lookup_limit=lookup_limit, previous=previous, waves=math.ceil(len(paths) / 2),
                )

        paths = dict.fromkeys(path for path in self.inputs.values() if path)
        results = await asyncio.gather(*(search(path) for path in paths))
        self.turn.recalls.update(zip(paths, results, strict=True))
        self.stats["image_cache_hit"] = self.stats["image_route_calls"] == 0
        self.stats["image_candidate_count"] = sum(len(r.hits) for r in results)
        self.stats["image_vector_routes"] = [
            next(("image_text" if x.query.text else "image_only" for x, _ in r.results if x.vector is not None), None)
            for r in results
        ]
        if len(results) == 1:
            self.stats["image_routes"] = results[0].routes

    async def resolve(
        self, manager: EngineManager, sources: list[Source], sections: list[RetrievedSection],
        published: DocumentSourceScope, settings: Settings,
    ) -> list[ImageEvidence]:
        started = time.monotonic()
        recalls = self.turn.recalls
        previous = [r.locations for r in recalls.values()]
        by_path = await _resolve(
            manager, sources, recalls, sections, published=published,
            limit=1 if self.multi else DEFAULT_IMAGE_TOP_K, for_chat=True,
            cache=self.turn.features, stats=self.stats,
        )
        problem = self.error
        unconfirmed = {
            path for path, recall in recalls.items()
            if not recall.error and not any(i.match_kind in VISUAL_MATCHES for i in by_path.get(path, ()))
        }

        if not problem and unconfirmed:
            problem = await image_index_problem(
                settings, self.request.publications_by_source, has_hits=any(r.hits for r in recalls.values()),
            )
        evidence = []
        for index, path in self.inputs.items():
            recall = recalls.get(path)
            items = by_path.get(path, [])
            error = self.error or (recall.error if recall else "attachment_unavailable")
            if not error and path in unconfirmed:
                error = problem
            self.groups.append({
                "input_index": index, "count": len(items), "error": error, "routes": recall.routes if recall else {},
            })
            for item in items:
                evidence.append(replace(item, input_index=index) if self.multi else item)
        if all(g["error"] for g in self.groups):
            self.error = self.groups[0]["error"]
        self.degraded = not self.error and (
            self.stats.get("image_to_text_failures", 0) > 0 or any(g["error"] for g in self.groups)
            or any(r["error"] for recall in recalls.values() for r in recall.routes.values())
        )
        self.compact = self.stats["image_pixel_cache_hit"] and self.stats["image_evidence_cache_hit"] and (
            previous == [r.locations for r in recalls.values()]
        )
        self.stats["image_evidence_ms"] = round((time.monotonic() - started) * 1000)
        self.stats["image_degraded"] = self.degraded
        return evidence

    def format(
        self, evidence: list[ImageEvidence], sections: list[RetrievedSection], sources: list[Source], offset: int,
    ) -> tuple[str, dict]:
        content, details = image_evidence.format_image_evidence(
            evidence, sections, offset=offset, mode=self.mode, error=self.error,
            degraded=self.degraded, filtered=self.stats["image_filtered_count"], compact=self.compact,
        )
        if self.multi:
            details["image_inputs"] = self.groups
            for group in self.groups:
                if not group["count"]:
                    problem = image_evidence.image_error_message(group["error"]) if group["error"] else "未确认匹配"
                    content += f"\n用户第 {group['input_index']} 张图，{problem}。"
        elif self.groups:
            details["image_routes"] = self.groups[0]["routes"]
        if self.stats.get("image_to_text_failures"):
            content += "\n部分以图搜文请求失败，不能据此认定没有相关正文。"
        if evidence:
            content += (
                "\n只查出处时，给出匹配程度、书名、已核实的位置和图题或子图、该图的一个链接即可。"
                "不要附带背景、署名或其他图。同图优先选择能定位到正文的副本。"
            )
        details["image_degraded"] = self.degraded
        details["_image_sources"] = image_evidence.image_source_records(evidence, sources)
        self.stats["image_card_characters"] = len(content)
        return content, details
