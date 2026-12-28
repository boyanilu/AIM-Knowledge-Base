"""Independent image recall shared by search and the conversation tool."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from sag_api.core.db import SessionLocal
from sag_api.core.logging import get_logger
from sag_api.db.models import Document
from sag_api.sag import image_vectors

if TYPE_CHECKING:
    from sag_api.core.config import Settings
    from sag_api.sag.image_vectors import ImageSearchHit

log = get_logger("image_retrieval")
MAX_CHAT_IMAGE_CANDIDATES = 4 * image_vectors.DEFAULT_IMAGE_TOP_K
VISUAL_MATCHES = frozenset({"exact", "near_duplicate", "partial_match"})


@dataclass(frozen=True)
class ImageRank:
    mode: str
    rank: int
    score: float


@dataclass(frozen=True)
class ImageQuery:
    text: str
    image_path: str | None = field(repr=False)
    publications_by_source: dict[str, tuple[str, ...]]
    generation: str | None
    top_k: int = image_vectors.DEFAULT_IMAGE_TOP_K


@dataclass
class ImageRecall:
    query: ImageQuery
    vector: list[float] | None = field(default=None, repr=False)
    hits: list[ImageSearchHit] = field(default_factory=list)
    error: str | None = None
    retryable: bool = False


async def image_index_problem(
    settings: Settings, publications_by_source: dict[str, tuple[str, ...]], *, has_hits: bool = False,
) -> str | None:
    """Distinguish an incomplete index from an empty or unconfirmed match."""
    if not any(publications_by_source.values()):
        return "no_publications"
    try:
        async with SessionLocal() as session:
            pending = await session.execute(
                select(Document.source_id, Document.sag_source_id).where(
                    Document.source_id.in_(publications_by_source),
                    Document.has_publication, Document.has_incomplete_image_index,
                )
            )
            if any(pub in publications_by_source[source] for source, pub in pending):
                return "index_incomplete"
        if has_hits or await asyncio.to_thread(
            image_vectors.image_index_available,
            settings.effective_data_dir, settings.active_vector_generation, settings,
        ):
            return None
    except Exception:  # The index may also have been replaced during the check.
        log.warning("无法确认图片索引状态")
    return "index_unavailable"


async def recall_images(
    settings: Settings, query: ImageQuery, *, strict: bool = False, vector: list[float] | None = None,
    timeout: float | None = None,
) -> ImageRecall:
    """Keep the vector available for chunk lookup even when the image index fails."""
    result = ImageRecall(query, vector=vector)
    stage = "embedding"
    try:
        async with asyncio.timeout(timeout):
            if query.generation != getattr(settings, "active_vector_generation", None):
                return ImageRecall(query, error="index", retryable=True)
            if result.vector is None:
                result.vector = await image_vectors.embed_query_vector(
                    settings, text=query.text, image_path=query.image_path,
                )
            if query.generation != getattr(settings, "active_vector_generation", None):
                return ImageRecall(query, error="index", retryable=True)
            if result.vector is None:
                result.error = stage
            elif query.top_k > 0:
                stage = "index"
                result.hits = await image_vectors.search_images(
                    settings.effective_data_dir,
                    result.vector,
                    publications_by_source=query.publications_by_source,
                    top_k=query.top_k,
                    generation=query.generation,
                    settings=settings, image_path=query.image_path,
                )
                if query.generation != getattr(settings, "active_vector_generation", None):
                    return ImageRecall(query, error="index", retryable=True)
    except Exception as exc:  # optional channel; an explicit search-page request propagates errors
        if strict:
            raise
        log.warning("图片检索失败，阶段 %s，类型 %s", stage, type(exc).__name__)
        result.error = "timeout" if isinstance(exc, TimeoutError) else stage
        if stage == "embedding" and isinstance(exc, (FileNotFoundError, PermissionError)):
            result.error = "attachment_unavailable"
        retryable = getattr(exc, "retryable", None)
        if not isinstance(retryable, bool):
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
            retryable = status is None or status in {408, 429} or isinstance(status, int) and status >= 500
        result.retryable = (
            retryable and result.error != "attachment_unavailable" and not isinstance(exc, (TypeError, ValueError))
        )
    return result
