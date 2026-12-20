"""Bounded conversation-only image recall. Search-page and text queries use recall_images directly."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from sag_api.core.embedding_policy import is_qwen_vl_embedding
from sag_api.sag.image_vectors import DEFAULT_IMAGE_TOP_K, ImageSearchHit
from sag_api.services.image_retrieval import ImageQuery, ImageRecall, recall_images

if TYPE_CHECKING:
    from sag_api.core.config import Settings
    from sag_api.services.image_evidence import ImageLocation
    from sag_api.services.image_identity import PixelMatches

# A small multi-document sample separated unrelated controls from retrievable
# figures at these floors. Same-domain distractors overlap positives. The floors
# govern visibility only, never identity, and only for the sampled encoder.
_QWEN_FLOORS = {"image_only": 0.46, "image_text": 0.42}
_LOOKUP_LIMIT = 2 * DEFAULT_IMAGE_TOP_K
MAX_CHAT_IMAGE_CANDIDATES = 2 * _LOOKUP_LIMIT


@dataclass(frozen=True)
class ImageRank:
    mode: str
    rank: int
    score: float


@dataclass(frozen=True)
class ImageSelection:
    hits: tuple[ImageSearchHit, ...]
    exact: frozenset[ImageSearchHit]
    filtered: int


@dataclass
class ChatImageRecall:
    query: ImageQuery
    vector: list[float] | None = field(repr=False)
    hits: list[ImageSearchHit]
    ranks: dict[ImageSearchHit, tuple[ImageRank, ...]]
    routes: dict[str, dict[str, Any]]
    error: str | None = None
    # One object per user turn. Never cache an answer, a ranking score for a
    # text passage, a mutable RetrievedSection or a previous tool's numbers.
    locations: tuple[ImageLocation, ...] = field(default=(), repr=False)
    selection: ImageSelection | None = field(default=None, repr=False)

    def select(
        self, visible: list[ImageSearchHit], pixels: PixelMatches, *, model: str,
    ) -> tuple[list[ImageSearchHit], int]:
        """Verify before filtering or truncating. A rank or a gap cannot confirm a figure."""
        floors = _QWEN_FLOORS if is_qwen_vl_embedding(model) else {}
        admitted = [
            hit for hit in visible
            if hit not in pixels.invalid and (hit in pixels.exact or any(
                entry.score >= floors.get(entry.mode, -math.inf) for entry in self.ranks[hit]
            ))
        ]
        # Keep legitimate sources for an exact figure. A repeated distractor
        # should not push a visually different candidate out of the three slots.
        admitted.sort(key=lambda h: (h not in pixels.exact, h in pixels.duplicate_neighbours))
        return admitted[:self.query.top_k], len(visible) - len(admitted)


def combine_image_routes(query: ImageQuery, results: list[tuple[ImageRecall, int]]) -> ChatImageRecall:
    """Interleave ranks, never scores. Keep distinct published copies as valid sources."""
    routes = {}
    candidates = {}
    ranks: dict[ImageSearchHit, list[ImageRank]] = {}
    for result, elapsed in results:
        mode = "image_text" if result.query.text else "image_only"
        hits = [h for h in result.hits[:_LOOKUP_LIMIT] if math.isfinite(h.score)]
        routes[mode] = {
            "elapsed_ms": elapsed, "count": len(hits), "error": result.error,
            "top_gap": round(hits[0].score - hits[1].score, 4) if len(hits) > 1 else None,
        }
        # The hit's score differs by route. Coalesce only the same published asset.
        for rank, hit in enumerate(hits, 1):
            key = (hit.source_id, hit.document_id, hit.publication_id, hit.assets_dir, hit.image_path, hit.id)
            chosen = candidates.setdefault(key, hit)
            entries = ranks.setdefault(chosen, [])
            if not any(e.mode == mode for e in entries):
                entries.append(ImageRank(mode, rank, hit.score))

    # Python's stable sort keeps the original user-text route first on ties.
    ordered = sorted(ranks, key=lambda h: min(e.rank for e in ranks[h]))
    # Verify both shortlists before truncating. With disjoint rankings an
    # interleaved top six would lose the fourth hit of *both* routes.
    hits = ordered[:MAX_CHAT_IMAGE_CANDIDATES]
    vector = next((r.vector for r, _ in results if r.vector is not None), None)
    error = results[0][0].error if all(r.error for r, _ in results) else None
    return ChatImageRecall(query, vector, hits, {h: tuple(ranks[h]) for h in hits}, routes, error)


async def recall_chat_images(settings: Settings, query: ImageQuery, *, dual: bool) -> ChatImageRecall:
    """Use the user's actual text. A second image-only query is opt-in for mixed input."""
    requests = [replace(query, top_k=_LOOKUP_LIMIT)]
    if dual and query.text:
        requests.append(replace(requests[0], text=""))

    async def run(request: ImageQuery) -> tuple[ImageRecall, int]:
        start = time.monotonic()
        try:
            # Leave time for ordinary text retrieval even if an embedding call stalls.
            async with asyncio.timeout(settings.agent_tool_timeout_seconds / 2):
                result = await recall_images(settings, request)
        except TimeoutError:
            result = ImageRecall(request, error="timeout")
        return result, round((time.monotonic() - start) * 1000)

    return combine_image_routes(query, await asyncio.gather(*(run(q) for q in requests)))
