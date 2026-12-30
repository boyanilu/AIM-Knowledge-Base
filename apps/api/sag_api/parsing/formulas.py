"""Match a displayed equation to its MinerU crop without relying on filenames."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from pathlib import Path

from sag_api.core.paths import checked_image_stat, long_path
from sag_api.parsing.mineru_artifacts import (
    _IMAGE_EXAMPLE,
    CONTENT_LIST_FILE,
    MIDDLE_JSON_FILE,
    STRUCTURED_CONTENT_FILE,
)

_DISPLAY = re.compile(r"(?<!\\)\$\$(.+?)(?<!\\)\$\$", re.DOTALL)
_TAG = re.compile(r"\\tag\*?\s*\{([^{}]{1,60})\}")
_MAX_SIDECAR_BYTES = 32 * 1024 * 1024


def _display_spans(text: str) -> Iterator[tuple[int, int, str]]:
    if "$$" not in text:
        return
    # Keep offsets in the original text even when a preceding example contains math.
    body = _IMAGE_EXAMPLE.sub(lambda m: " " * len(m[0]), text)
    for match in _DISPLAY.finditer(body):
        if value := match[1].strip():
            yield match.start(), match.end(), value


def display_formulas(text: str) -> list[str]:
    """Number only display math in the cited chunk, including joined $$...$$$$...$$."""
    return [value for _, _, value in _display_spans(text)]


def formula_excerpt(text: str, start: int, end: int) -> tuple[str, tuple[int | None, ...]]:
    """Map each complete display in a window to its position in the published chunk."""
    window = text[start:end]
    if "$$" not in window:
        return window, ()
    indices = {}
    for index, (left, right, _) in enumerate(_display_spans(text), 1):
        # A clipped closing delimiter must not pair with the next equation's opener.
        if left < start < right:
            start = right
        if left < end < right:
            end = left
        indices[left, right] = index
    if start >= end:
        return window, ()
    excerpt = text[start:end]
    # Clipping surrounding Markdown (e.g. an opening fence) may expose examples.
    # Only an exact span in both views can authorize a read, even for repeated OCR.
    return excerpt, tuple(indices.get((start + left, start + right)) for left, right, _ in _display_spans(excerpt))


def formula_labels(text: str) -> list[str]:
    """Cheap labels for the reader. Do not touch parser files until a reader selects one."""
    return [
        tag[1] if (tag := _TAG.search(value)) else " ".join(value.split())[:64]
        for value in display_formulas(text)
    ]


def _blocks(data: object) -> Iterator[dict]:
    if isinstance(data, list):  # content_list.json
        yield from (item for item in data if isinstance(item, dict))
    elif isinstance(data, dict):
        pages = data.get("pages", data.get("pdf_info"))
        for page in pages if isinstance(pages, list) else ():
            if isinstance(page, dict):
                blocks = page.get("blocks", page.get("para_blocks"))
                if isinstance(blocks, list):
                    yield from (item for item in blocks if isinstance(item, dict))


def _equations(path: Path) -> list[tuple[str, str]]:
    try:
        info = checked_image_stat(path)
        if not 0 < info.st_size <= _MAX_SIDECAR_BYTES:
            return []
        with long_path(path).open("rb") as stream:
            current = os.fstat(stream.fileno())
            if current.st_nlink != 1 or not os.path.samestat(info, current):
                return []
            data = stream.read(info.st_size + 1)
        if len(data) != info.st_size:
            return []
        parsed = json.loads(data)
    except (OSError, ValueError, RecursionError):
        return []
    result = []
    for block in _blocks(parsed):
        if block.get("type") not in ("equation", "interline_equation"):
            continue
        # Legacy middle.json puts the OCR text and image on an equation span.
        # A multi-span block cannot safely be represented by just one crop.
        if not isinstance(block.get("content", block.get("text")), str):
            match block.get("lines"):
                case [{"spans": [{"type": "interline_equation" | "equation"} as span]}]:
                    block = span
                case _:
                    continue
        value = block.get("content", block.get("text"))
        image = block.get("image_source") or block.get("image_path") or block.get("img_path")
        if not isinstance(value, str):
            continue
        value = value.strip()
        if value.startswith("$$") and value.endswith("$$"):
            value = value[2:-2].strip()
        # Retain missing images in the sequence. A repeated OCR string may
        # correspond to different originals on different pages.
        result.append((value, image if isinstance(image, str) else ""))
    return result


def formula_image_path(directory: Path, formulas: list[str], index: int) -> str | None:
    """Return an image relative to this sidecar's images/ directory, never an absolute path."""
    if not 1 <= index <= len(formulas):
        return None
    target = formulas[index - 1]
    repeated = formulas.count(target) > 1
    for name in (STRUCTURED_CONTENT_FILE, CONTENT_LIST_FILE, MIDDLE_JSON_FILE):
        entries = _equations(directory / name)
        texts = [text for text, _ in entries]
        hits = [i for i, text in enumerate(texts) if text == target]
        if not hits:
            continue
        repeated = repeated or len(hits) > 1
        if repeated:
            # Only use the order of an exact, unique run. Never take the first
            # repeated formula or guess an image by its page/block number.
            hits = [
                i for i in hits
                if i >= index - 1 and texts[i + 1 - index:i + 1 - index + len(formulas)] == formulas
            ]
            if len(hits) != 1:
                return None  # An incomplete fallback file could hide the other occurrence.
        image = entries[hits[0]][1].removeprefix("./").removeprefix("images/")
        if image.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            return image
    return None
