"""Confirm image identity locally, only within the selected publications."""

from __future__ import annotations

import asyncio
import hashlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import cached_property
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from sag_api.core.db import SessionLocal
from sag_api.core.logging import get_logger
from sag_api.core.paths import long_path
from sag_api.sag import image_candidates
from sag_api.sag.image_vectors import ImageSearchHit
from sag_api.services.document_image_artifacts import published_image_assets, resolve_published_asset_path
from sag_api.services.image_evidence import _published_documents
from sag_api.services.image_retrieval import MAX_CHAT_IMAGE_CANDIDATES

if TYPE_CHECKING:
    from PIL import Image

    from sag_api.db.models import Document, Source
    from sag_api.sag import EngineManager
    from sag_api.services.image_similarity import VisualImage, VisualMatch

log = get_logger("image_identity")
_MAX_PIXELS = 8 * 1024 * 1024
# Cancelling an asyncio waiter cannot kill a decoder. Bound actual running workers,
# including any finishing a cancelled job, and submit at most one job per caller.
_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="image-check")


@dataclass
class PixelMatches:
    exact: set[ImageSearchHit] = field(default_factory=set)
    duplicate_neighbours: set[ImageSearchHit] = field(default_factory=set)
    invalid: set[ImageSearchHit] = field(default_factory=set)
    complete: bool = True
    kinds: dict[ImageSearchHit, str] = field(default_factory=dict)
    scores: dict[ImageSearchHit, float] = field(default_factory=dict)
    reasons: dict[ImageSearchHit, str] = field(default_factory=dict)
    comparisons: dict[ImageSearchHit, VisualMatch] = field(default_factory=dict)
    documents: dict[str, Document] | None = field(default=None, repr=False)
    assets_dirs: dict[str, str] = field(default_factory=dict)

    def _failed(self, hit: ImageSearchHit, reason: str, *, invalid: bool = False) -> None:
        if invalid:
            self.invalid.add(hit)
        else:
            self.complete = False
        self.kinds[hit] = "unverified"
        self.reasons[hit] = reason


@dataclass
class _Frame:
    identity: tuple[tuple[int, int], bytes]
    thumbnail: Image.Image | None = field(default=None, repr=False)

    @cached_property
    def visual(self) -> VisualImage:
        from sag_api.services.image_similarity import VisualImage

        return VisualImage(self.thumbnail, self.identity[0])


class _ImageError(Exception):
    """Only stable application codes may leave the image reader."""


def _pixels(path: str, visual: bool = False) -> _Frame:
    """Hash oriented RGBA before any normalization. Never retain full-resolution pixels."""
    from PIL import Image, ImageOps

    try:
        absolute = Path(path).absolute()
        if long_path(absolute).stat().st_size > image_candidates._MAX_IMAGE_BYTES:
            raise _ImageError("byte_limit")
        data = image_candidates.read_image_bytes(str(absolute))
    except OSError as error:
        raise _ImageError("read_error") from error
    try:
        with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP", "GIF", "BMP")) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise _ImageError("pixel_limit")
            if getattr(image, "is_animated", False):
                raise _ImageError("animated")
            if image.mode not in {"1", "L", "LA", "P", "RGB", "RGBA", "CMYK"}:
                raise _ImageError("unsupported_depth")
            ImageOps.exif_transpose(image, in_place=True)
            rgba = image.convert("RGBA")
            frame = _Frame((image.size, hashlib.sha256(rgba.tobytes()).digest()))
            if visual:
                rgba.thumbnail((512, 512), Image.Resampling.BILINEAR)
                frame.thumbnail = Image.new("RGB", rgba.size, "white")
                frame.thumbnail.paste(rgba, mask=rgba.getchannel("A"))
            return frame
    except Image.DecompressionBombError as error:
        raise _ImageError("pixel_limit") from error
    except (OSError, ValueError, SyntaxError, EOFError) as error:
        raise _ImageError("decode_error") from error


async def _once(cache: dict, key: tuple, fn, *args):
    # Multiple input images may share a candidate. Only cache a completed result.
    if key not in cache:
        async with cache.setdefault(("lock", key), asyncio.Lock()):
            if key not in cache:
                cache[key] = await asyncio.get_running_loop().run_in_executor(_POOL, fn, *args)
    return cache[key]


def _compare(query: _Frame, candidate: _Frame) -> VisualMatch:
    return candidate.visual.compare(query.visual)


def _grade(result: PixelMatches, frames: dict[ImageSearchHit, _Frame], mode: str) -> None:
    """Compute margins across different pixel groups, including any exact match."""
    for hit, comparison in result.comparisons.items():
        other = max(
            (value for peer, value in result.scores.items() if frames[peer].identity != frames[hit].identity),
            default=0.0,
        )
        graded = replace(comparison, margin=comparison.score - other)
        result.comparisons[hit] = graded
        if mode == "graded" and result.complete:
            result.kinds[hit] = graded.kind


async def _candidate_paths(
    manager: EngineManager, sources: list[Source], candidates: list[ImageSearchHit],
    upload_dir: str, result: PixelMatches,
) -> dict[ImageSearchHit, str]:
    """Validate files before touching the query, even if its decoder later fails."""
    docs = await _published_documents(sources, {hit.document_id for hit in candidates})
    result.documents = docs
    by_source = {source.id: source for source in sources}
    directories = {}
    paths = {}
    for hit in candidates:
        doc = docs.get(hit.document_id)
        if not hit.id or not hit.publication_id or doc is None or (
            doc.source_id, doc.sag_source_id
        ) != (hit.source_id, hit.publication_id):
            result._failed(hit, "invalid_publication", invalid=True)
            continue
        try:
            source = by_source[hit.source_id]
            if doc.id not in directories:
                async with SessionLocal() as session:
                    directories[doc.id] = await published_image_assets(
                        session, source, hit.publication_id, upload_dir=upload_dir, engine_manager=manager,
                    )
            path = resolve_published_asset_path(
                directories[doc.id], source, hit.assets_dir, hit.image_path, upload_dir=upload_dir,
            )
            if not path:
                result._failed(hit, "asset_missing", invalid=True)
                continue
            result.assets_dirs[doc.id] = directories[doc.id].expected_assets_dir
            paths[hit] = path
        except Exception:
            result.complete = False
            result._failed(hit, "asset_unavailable", invalid=True)
    return paths


async def _check_candidates(
    paths: dict[ImageSearchHit, str], image_path: str, mode: str, cache: dict, result: PixelMatches,
) -> None:
    visual = mode in {"shadow", "rank", "graded"}
    query = await _once(cache, ("query", image_path, visual), _pixels, image_path, visual)
    frames = {}
    seen = set()
    for hit, path in paths.items():
        try:
            key = ("asset", hit.source_id, hit.document_id, hit.publication_id, path, visual)
            frame = await _once(cache, key, _pixels, path, visual)
            frames[hit] = frame
            if frame.identity == query.identity:
                result.exact.add(hit)
                result.kinds[hit], result.scores[hit] = "exact", 1.0
                continue
            if frame.identity in seen:
                result.duplicate_neighbours.add(hit)
            seen.add(frame.identity)
            if visual:
                comparison = await _once(cache, ("match", query.identity, frame.identity), _compare, query, frame)
                result.comparisons[hit] = comparison
                result.scores[hit] = comparison.score
            result.kinds[hit] = "similar"
        except _ImageError as error:
            reason = str(error)
            result._failed(hit, reason, invalid=reason in {"read_error", "decode_error"})
        except Exception:  # A bad candidate must not hide a later hit.
            log.debug("候选图片核验未完成")
            result._failed(hit, "comparison_unavailable")
    _grade(result, frames, mode)


async def compare_image_pixels(
    manager: EngineManager, sources: list[Source], hits: list[ImageSearchHit], image_path: str, *,
    upload_dir: str, mode: str = "legacy", cache: dict | None = None, timeout_seconds: float = 1.5,
) -> PixelMatches:
    """Validate publication membership on every call. Only features belong in a turn-local cache."""
    result = PixelMatches()
    if not image_path or not hits or not sources:
        return result
    candidates = hits[:MAX_CHAT_IMAGE_CANDIDATES]
    paths = {}
    try:
        async with asyncio.timeout(timeout_seconds):
            paths = await _candidate_paths(manager, sources, candidates, upload_dir, result)
            if paths:
                await _check_candidates(paths, image_path, mode, cache if cache is not None else {}, result)
        return result
    except _ImageError as error:
        reason = f"query_{error}"
    except TimeoutError:
        reason = "timeout"
    except ImportError:
        reason = "decoder_unavailable"
    except Exception:  # Unavailable publication metadata or optional decoder.
        log.debug("图片核验未完成")
        reason = "comparison_unavailable"
    result.complete = False
    for hit in candidates:
        if hit not in result.kinds:
            result._failed(hit, reason, invalid=hit not in paths)
    return result
