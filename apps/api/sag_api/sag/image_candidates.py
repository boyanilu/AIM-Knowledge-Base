"""Extract publishable document images and report incomplete local image references."""

from __future__ import annotations

import os
import re
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from aimlab.sag.multimodal import IMAGE_MIME_TYPES

from sag_api.core.paths import checked_image_stat, long_path
from sag_api.parsing.mineru_artifacts import (
    _IMAGE_EXAMPLE,
    MARKDOWN_LINK_LABEL,
    iter_asset_image_references,
    legacy_asset_name,
    source_asset_image_path,
)

_MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10MB
_RASTER_EXTENSIONS = tuple(IMAGE_MIME_TYPES)
_SKIP_FILENAME_TOKENS = ("equation", "formula")
_MIN_SIDE_PX = 80
_MIN_AREA_PX = 12_000
_MAX_ASPECT_RATIO = 8.0

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$")
_IMAGE_OR_TABLE_RE = re.compile(rf"!\[{MARKDOWN_LINK_LABEL}\]\(|</?(?:img|table|tbody|thead|tr|td|th)\b", re.IGNORECASE)
_CAPTION_PREFIX_RE = re.compile(r"^(?:图|表|Figure|Fig\.?|Table)\s*[\d一二三四五六七八九十]", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class DocumentImageCandidate:
    assets_dir: str
    image_path: str
    file_path: str
    image_url: str
    caption: str
    heading: str

    def read_bytes(self) -> bytes:
        """Verify a scan result again when preparing its embedding payload."""
        return read_image_bytes(self.file_path)


def read_image_bytes(file_path: str) -> bytes:
    """Recheck a confined image at open time and bound the bytes read."""
    path = Path(file_path)
    original = checked_image_stat(path)
    if not 0 < original.st_size <= _MAX_IMAGE_BYTES:
        raise OSError("图片文件大小异常")
    with long_path(path).open("rb") as fp:
        current = os.fstat(fp.fileno())
        if not os.path.samestat(original, current) or current.st_nlink != 1:
            raise OSError("读取期间图片文件已被替换")
        data = fp.read(_MAX_IMAGE_BYTES + 1)
    if not data or len(data) > _MAX_IMAGE_BYTES:
        raise OSError("图片文件大小异常")
    return data


@dataclass(slots=True)
class ImageScan:
    candidates: list[DocumentImageCandidate] = field(default_factory=list)
    references_found: int = 0
    filtered: int = 0
    duplicates: int = 0
    missing_files: int = 0
    invalid_paths: int = 0
    # Keep the publication-bound keys even if a referenced file disappears.
    referenced_urls: dict[tuple[str, str], str] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return not (self.missing_files or self.invalid_paths)


def _read_image_dimensions(file_path: str) -> tuple[int, int] | None:
    """读取常见位图尺寸；优先 Pillow，缺省时用轻量头解析，绝不因缺库报错。"""
    try:
        from PIL import Image

        with Image.open(file_path) as img:
            width, height = img.size
            if width > 0 and height > 0:
                return int(width), int(height)
    except Exception:  # noqa: BLE001
        pass

    try:
        with open(file_path, "rb") as fp:
            head = fp.read(65536)
    except OSError:
        return None

    # PNG
    if len(head) >= 24 and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        width, height = struct.unpack(">II", head[16:24])
        return (width, height) if width > 0 and height > 0 else None
    # GIF
    if len(head) >= 10 and head[:6] in (b"GIF87a", b"GIF89a"):
        width, height = struct.unpack("<HH", head[6:10])
        return (width, height) if width > 0 and height > 0 else None
    # BMP
    if len(head) >= 26 and head[:2] == b"BM":
        width, height = struct.unpack("<ii", head[18:26])
        height = abs(height)
        return (width, height) if width > 0 and height > 0 else None
    # JPEG (scan SOF markers)
    if len(head) >= 4 and head[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(head):
            if head[index] != 0xFF:
                index += 1
                continue
            while index < len(head) and head[index] == 0xFF:
                index += 1
            if index >= len(head):
                break
            marker = head[index]
            index += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if index + 2 > len(head):
                break
            seg_len = struct.unpack(">H", head[index : index + 2])[0]
            if seg_len < 2:
                break
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if index + 7 <= len(head):
                    height, width = struct.unpack(">HH", head[index + 3 : index + 7])
                    return (width, height) if width > 0 and height > 0 else None
                break
            index += seg_len
    return None


def _image_eligibility(
    file_path: str,
    image_name: str,
    *,
    min_side: int = _MIN_SIDE_PX,
    min_area: int = _MIN_AREA_PX,
    max_aspect_ratio: float = _MAX_ASPECT_RATIO,
) -> bool | None:
    """None denotes an unreadable image. A policy exclusion is a successful scan."""
    lower_name = os.path.basename(image_name).lower()
    if any(token in lower_name for token in _SKIP_FILENAME_TOKENS):
        return False
    if not lower_name.endswith(_RASTER_EXTENSIONS):
        return False
    try:
        size = long_path(file_path).stat().st_size
    except OSError:
        return None
    if size > _MAX_IMAGE_BYTES:
        return False
    dims = _read_image_dimensions(str(long_path(file_path)))
    if dims is None:
        return None
    width, height = dims
    return (
        min(width, height) >= min_side
        and width * height >= min_area
        and max(width / height, height / width) <= max_aspect_ratio
    )


def should_index_image(
    file_path: str,
    image_name: str,
    *,
    min_side: int = _MIN_SIDE_PX,
    min_area: int = _MIN_AREA_PX,
    max_aspect_ratio: float = _MAX_ASPECT_RATIO,
) -> bool:
    """过滤公式切片、非位图、超大文件及宽高过小的装饰图。"""
    return bool(_image_eligibility(
        file_path, image_name, min_side=min_side, min_area=min_area, max_aspect_ratio=max_aspect_ratio,
    ))


def _context_lines(markdown: str) -> list[str | None]:
    """Preserve image line numbers, skipping entire code fences during context lookup."""
    lines: list[str | None] = markdown.split("\n")
    offset = line = 0
    for example in _IMAGE_EXAMPLE.finditer(markdown):
        if example["fence"]:
            line += markdown.count("\n", offset, example.start())
            offset = example.end()
            end = line + markdown.count("\n", example.start(), offset)
            lines[line:end + 1] = [None] * (end + 1 - line)
            line = end
    return lines


def _adjacent_caption(lines: list[str | None], index: int, alt: str) -> str:
    """取图片紧邻下一行（或上一行）的图注；若无则退回 alt 文本。"""
    after = (lines[i] for i in range(index + 1, len(lines)) if lines[i] is not None)
    before = (lines[i] for i in range(index - 1, -1, -1) if lines[i] is not None)
    for offset, line in enumerate((next(after, ""), next(after, ""), next(before, "")), 1):
        candidate = (line or "").strip()
        if not candidate or candidate.startswith("#") or _IMAGE_OR_TABLE_RE.search(candidate):
            continue
        if _CAPTION_PREFIX_RE.match(candidate) and len(candidate) <= 200:
            return candidate
        if offset == 1 and len(candidate) <= 80:
            return candidate
    return alt.strip()[:200]


def scan_document_images(
    markdown: str,
    *,
    upload_dir: str,
    source_id: str,
    publication_id: str | None = None,
    published_parent: os.PathLike[str] | None = None,
    expected_assets_dir: str | None = None,
    native_markdown: bool = False,
    allow_missing_native_images: bool = False,
    resolve_asset: Callable[[str, str], str | None] | None = None,
) -> ImageScan:
    """Scan a single publication. Only its committed sidecar can satisfy a legacy alias."""
    scan = ImageScan()
    lines = _context_lines(markdown)
    heading = ""
    next_line = 0
    allowed = {expected_assets_dir, legacy_asset_name(expected_assets_dir)} if expected_assets_dir is not None else None
    encoded_source = quote(source_id, safe="")
    pub_query = f"?publication={quote(publication_id, safe='')}" if publication_id else ""

    for ref in iter_asset_image_references(markdown, include_unrewritten=allowed is not None):
        scan.references_found += 1
        if native_markdown and ref.local_path and published_parent:
            # A native images/ link belongs to the original, outside the published sidecar.
            # Verify the attachment but never publish it or send it to the embedding provider.
            try:
                checked_image_stat(Path(published_parent) / ref.local_path)
            except FileNotFoundError:
                if ref.html or allow_missing_native_images:
                    scan.filtered += 1
                else:
                    scan.missing_files += 1
            except (OSError, ValueError):
                scan.invalid_paths += 1
            else:
                scan.filtered += 1
            continue
        if ref.parts is None or (allowed is not None and ref.parts[0] not in allowed):
            scan.invalid_paths += 1
            continue
        assets_dir, image_path = ref.parts
        if expected_assets_dir is not None:
            assets_dir = expected_assets_dir
        key = (assets_dir, image_path)
        if key in scan.referenced_urls:
            scan.duplicates += 1
            continue
        image_url = (
            f"/api/v1/sources/{encoded_source}/assets/"
            f"{quote(assets_dir, safe='')}/images/{quote(image_path, safe='/')}{pub_query}"
        )
        scan.referenced_urls[key] = image_url
        # A verified ZIP stores the directory under the document ID, while its
        # Markdown retains the original name. Apply the same selection rules to both.
        path = resolve_asset(assets_dir, image_path) if resolve_asset else source_asset_image_path(
            upload_dir, source_id, assets_dir, image_path, published_parent=published_parent,
        )
        if path is None:
            scan.invalid_paths += 1
            continue
        eligible = _image_eligibility(path, image_path)
        if eligible is None:
            if long_path(path).is_file():
                scan.invalid_paths += 1
            else:
                scan.missing_files += 1
            continue
        if not eligible:
            scan.filtered += 1
            continue
        for line in lines[next_line:ref.line_index + 1]:
            if line and (match := _HEADING_RE.match(line)):
                heading = match[1].strip()
        next_line = ref.line_index + 1
        scan.candidates.append(
            DocumentImageCandidate(
                assets_dir=assets_dir,
                image_path=image_path,
                file_path=path,
                image_url=image_url,
                caption=_adjacent_caption(lines, ref.line_index, ref.alt),
                heading=heading,
            )
        )
    return scan


def extract_document_images(
    markdown: str,
    *,
    upload_dir: str,
    source_id: str,
    publication_id: str | None = None,
    published_parent: os.PathLike[str] | None = None,
    expected_assets_dir: str | None = None,
) -> list[DocumentImageCandidate]:
    """从解析后的 Markdown 中提取可入库的图片、所属标题与图注（已过滤公式/小图）。"""
    return scan_document_images(
        markdown,
        upload_dir=upload_dir,
        source_id=source_id,
        publication_id=publication_id,
        published_parent=published_parent,
        expected_assets_dir=expected_assets_dir,
    ).candidates
