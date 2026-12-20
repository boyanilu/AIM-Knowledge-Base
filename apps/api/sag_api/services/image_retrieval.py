"""Independent image recall shared by search and the conversation tool."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sag_api.core.logging import get_logger
from sag_api.sag import image_vectors

if TYPE_CHECKING:
    from sag_api.core.config import Settings
    from sag_api.sag.image_vectors import ImageSearchHit

log = get_logger("image_retrieval")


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


async def recall_images(settings: Settings, query: ImageQuery, *, strict: bool = False) -> ImageRecall:
    """Keep the vector available for chunk lookup even when the image index fails."""
    result = ImageRecall(query)
    stage = "embedding"
    try:
        result.vector = await image_vectors.embed_query_vector(
            settings, text=query.text, image_path=query.image_path,
        )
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
            )
    except Exception:  # noqa: BLE001 - optional channel; an explicit search-page request propagates errors
        if strict:
            raise
        log.warning("图片检索失败，阶段 %s", stage, exc_info=True)
        result.error = stage
    return result
