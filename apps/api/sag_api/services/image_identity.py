"""Confirm exact image matches locally, only within the selected publications."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from sag_api.core.db import SessionLocal
from sag_api.core.logging import get_logger
from sag_api.sag.image_candidates import read_image_bytes
from sag_api.sag.image_vectors import ImageSearchHit
from sag_api.services.chat_image_retrieval import MAX_CHAT_IMAGE_CANDIDATES
from sag_api.services.document_image_artifacts import published_asset_image
from sag_api.services.image_evidence import _published_documents

if TYPE_CHECKING:
    from sag_api.db.models import Source
    from sag_api.sag import EngineManager

log = get_logger("image_identity")
_MAX_PIXELS = 8 * 1024 * 1024  # At most 32 MiB of RGBA samples per frame.


@dataclass
class PixelMatches:
    exact: set[ImageSearchHit] = field(default_factory=set)
    duplicate_neighbours: set[ImageSearchHit] = field(default_factory=set)
    invalid: set[ImageSearchHit] = field(default_factory=set)
    complete: bool = True


def _pixels(path: str) -> tuple[tuple[int, int], bytes] | None:
    """Compare displayed orientation and transparency without resizing or lossy matching."""
    from PIL import Image, ImageOps

    data = read_image_bytes(str(Path(path).absolute()))
    with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP", "GIF", "BMP")) as image:
        if image.width * image.height > _MAX_PIXELS or getattr(image, "is_animated", False):
            return None
        # Converting high-depth integer samples to 8 bits could hide differences.
        if image.mode not in {"1", "L", "LA", "P", "RGB", "RGBA", "CMYK"}:
            return None
        ImageOps.exif_transpose(image, in_place=True)
        return image.size, hashlib.sha256(image.convert("RGBA").tobytes()).digest()


async def compare_image_pixels(
    manager: EngineManager, sources: list[Source], hits: list[ImageSearchHit], image_path: str, *, upload_dir: str,
) -> PixelMatches:
    """Check the two bounded candidate lists. Unverified hits remain similarity candidates."""
    result = PixelMatches()
    if not image_path or not hits or not sources:
        return result
    candidates = hits[:MAX_CHAT_IMAGE_CANDIDATES]
    try:
        docs = await _published_documents(sources, {hit.document_id for hit in candidates})
        for hit in candidates:
            doc = docs.get(hit.document_id)
            if not hit.id or not hit.publication_id or doc is None or (
                doc.source_id, doc.sag_source_id
            ) != (hit.source_id, hit.publication_id):
                result.invalid.add(hit)
        query = await asyncio.to_thread(_pixels, image_path)
        if query is None:
            result.complete = False
            return result
    except Exception:  # Optional decoder, unreadable attachment or unavailable publication metadata.
        log.debug("无法核对上传图片，保留相似候选")
        result.complete = False
        return result

    by_source = {source.id: source for source in sources}
    seen = set()
    for hit in candidates:
        if hit in result.invalid:
            continue
        try:
            async with SessionLocal() as session:
                path = await published_asset_image(
                    session, by_source[hit.source_id], hit.publication_id, hit.assets_dir, hit.image_path,
                    upload_dir=upload_dir, engine_manager=manager,
                )
            pixels = await asyncio.to_thread(_pixels, path) if path else None
            if pixels is None:
                result.complete = False
            elif pixels == query:
                result.exact.add(hit)
            elif pixels in seen:
                result.duplicate_neighbours.add(hit)
            else:
                seen.add(pixels)
        except Exception:  # A single unavailable or malformed asset must not hide later hits.
            result.complete = False
            log.debug("无法核对候选图片，保留为相似候选")
    return result
