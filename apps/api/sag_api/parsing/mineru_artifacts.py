"""MinerU 结果包中的图片与结构化产物（sidecar）。

MinerU 的结果 zip 除 Markdown 外还带有图片和结构化 JSON：

- MinerU ≤3 / 官方 v4：``full.md``、``images/``、``*_content_list.json``、``layout.json``；
- MinerU 4.x V1：``markdown.md``、``images/``、``middle_json.json``、``structured_content.json``。

这里把它们与 Markdown 一起取出，写到解析缓存旁的 ``<缓存名>.assets/`` 目录，
并把 Markdown 里的相对图片路径改写为指向该目录，同时从 content_list /
middle_json 提取标题层级与页码（``headings.json``），供引用显示页码。
"""

from __future__ import annotations

import io
import json
import os
import posixpath
import re
import shutil
import string
import tempfile
import uuid
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html import unescape
from itertools import chain
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import quote, unquote, unquote_plus

from sag_api.core.errors import UpstreamError
from sag_api.core.paths import checked_image_stat, long_path, resolved_path, source_location, storage_id
from sag_api.parsing.document_paths import is_storage_id

ASSETS_SUFFIX = ".assets"
HEADINGS_FILE = "headings.json"
CONTENT_LIST_FILE = "content_list.json"
MIDDLE_JSON_FILE = "middle.json"
STRUCTURED_CONTENT_FILE = "structured_content.json"

_MARKDOWN_NAMES = {"full.md", "full.markdown", "markdown.md"}
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".svg")
_TITLE_BLOCK_TYPES = {"title", "doc_title", "paragraph_title"}
# A label can contain escaped punctuation and bracketed units such as [kN].
MARKDOWN_LINK_LABEL = r"(?:[^\[\]\\\n]|\\[^\n]|\[(?:[^\[\]\\\n]|\\[^\n])*\])*"
# Skip examples before looking for Markdown images and HTML table images.
_IMAGE_EXAMPLE = re.compile(
    r"^ {0,3}(?P<fence>(?P<marker>[`~])(?P=marker){2,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)(?P=marker)*[ \t\r]*$|\Z)"
    r"|(?P<ticks>`+)[^`\n]*?(?P=ticks)|<!--.*?-->|<(?P<code>pre|code|script|style)\b[^>]*>.*?</(?P=code)>",
    re.IGNORECASE | re.MULTILINE | re.DOTALL,
)
_IMAGE_START = re.compile(
    _IMAGE_EXAMPLE.pattern
    + rf"|(?<!\\)!(?P<gap>\s*)\[(?P<alt>{MARKDOWN_LINK_LABEL})\](?P<split>\s*)\((?P<leading>\s*)"
    r"""|(?P<html><img\b(?:[^'">]|"[^"]*"|'[^']*')*>)""",
    _IMAGE_EXAMPLE.flags,
)
_IMAGE_ATTRIBUTE = re.compile(r"""\s(src|alt)\s*=\s*(?:(["'])(.*?)\2|([^\s"'=<>]+))""", re.IGNORECASE | re.DOTALL)
_EXTERNAL_IMAGE = re.compile(r"^(?:[a-z][a-z0-9+.-]*:|//|/api/v1/)", re.IGNORECASE)
_MARKDOWN_ESCAPE = re.compile(r"\\([" + re.escape(string.punctuation) + r"])")
_ANGLE_TARGET = re.compile(r"<([^>\n]+)>")
_MARKDOWN_IMAGE_END = re.compile(r"""(?:\s+(?:"[^"]*"|'[^']*'|\([^)\n]*\)))?[ \t]*\)""")
# Older caches embedded the unescaped directory basename, including unmatched parentheses.
_CACHED_IMAGES_PREFIX = re.compile(r"(?:\./)?(?:(?:(?!\]\()[^/\r\n<>])+\.)?parsed\.[\w.-]+\.assets/images/")
_SPLIT_IMAGE_MARKER = "!\n\n[]("
# Bare destinations already handled by the original writer, including simple paired parentheses.
_PLAIN_CACHE_PATH = re.compile(r"(?:[^()%]|\([^()%]*\))*")


@dataclass(frozen=True, slots=True)
class MinerUResult:
    """一次 MinerU 解析的 Markdown 及其 sidecar（相对路径 → 字节）。"""

    markdown: str
    files: dict[str, bytes] = field(default_factory=dict)


def result_from_zip(content: bytes, size_limit: int) -> MinerUResult:
    """从结果 zip 中取 Markdown、图片与结构化 JSON；总解压体积受 ``size_limit`` 约束。"""
    from sag_api.parsing.mineru import _require_markdown

    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = [info for info in archive.infolist() if not info.is_dir()]
            candidates = [
                info
                for info in entries
                if info.filename.lower().endswith((".md", ".markdown"))
            ]
            if not candidates:
                raise UpstreamError("MinerU 结果压缩包中没有 Markdown 文件")
            candidates.sort(
                key=lambda info: (
                    # MinerU ≤3 / 官方 v4 为 full.md；MinerU 4.x V1 结果包为 markdown.md。
                    os.path.basename(info.filename).lower() not in _MARKDOWN_NAMES,
                    -info.file_size,
                )
            )
            chosen = candidates[0]
            if chosen.file_size > size_limit:
                raise UpstreamError("MinerU Markdown 结果超过允许大小")
            markdown = _require_markdown(archive.read(chosen).decode("utf-8", errors="replace"))
            root = posixpath.dirname(chosen.filename)
            budget = size_limit - chosen.file_size
            files: dict[str, bytes] = {}
            plan_path = posixpath.join(root, "pagination/plan.json")
            plan_info = None
            for info in entries:
                # Windows 上 zipfile 会把 filename 中的反斜杠改成正斜杠，校验原始路径。
                if info.orig_filename != info.filename:
                    continue
                if info.filename == plan_path:
                    plan_info = info
                    continue
                target = _sidecar_name(info.filename, root)
                if target is None or target in files:
                    continue
                if info.file_size > budget:
                    # sidecar 是增强信息：超过体积上限时只保留 Markdown，不让解析失败。
                    continue
                files[target] = archive.read(info)
                budget -= info.file_size
            # 4.4+ 长页映射只用于标题。优先保留常规附件，不解压 pagination/source.pdf。
            plan = None
            if plan_info is not None and plan_info.file_size <= budget and MIDDLE_JSON_FILE in files:
                plan = _load_json(archive.read(plan_info))
    except zipfile.BadZipFile as exc:
        raise UpstreamError("MinerU 返回的结果压缩包已损坏") from exc
    headings = extract_headings(files, plan)
    if headings:
        files[HEADINGS_FILE] = json.dumps(headings, ensure_ascii=False, indent=2).encode()
    return MinerUResult(markdown=markdown, files=files)


def _sidecar_name(name: str, root: str) -> str | None:
    """把 zip 内路径映射为 sidecar 相对路径；与 Markdown 不在同一目录树或不安全的条目忽略。"""
    if "\\" in name or name.startswith("/"):
        return None
    if root:
        if not name.startswith(root + "/"):
            return None
        relative = name[len(root) + 1 :]
    else:
        relative = name
    normalized = posixpath.normpath(relative)
    if normalized.startswith(("../", "/")) or normalized in {".", ".."}:
        return None
    lower = normalized.lower()
    if lower.startswith("images/") and lower.endswith(_IMAGE_EXTENSIONS):
        return normalized
    if "/" in normalized:
        return None
    if lower.endswith("_content_list.json") or lower == "content_list.json":
        return CONTENT_LIST_FILE
    if lower in {"middle_json.json", "layout.json", "middle.json"} or lower.endswith("_middle.json"):
        return MIDDLE_JSON_FILE
    if lower == STRUCTURED_CONTENT_FILE:
        return STRUCTURED_CONTENT_FILE
    return None


def extract_headings(files: dict[str, bytes], plan: Any = None) -> list[dict[str, Any]]:
    """按阅读顺序提取 ``{"title", "level", "page_idx"}``；优先 content_list，其次 middle_json。"""
    content_list = _load_json(files.get(CONTENT_LIST_FILE))
    if isinstance(content_list, list):
        headings = _headings_from_content_list(content_list)
        if headings:
            return headings
    middle = _load_json(files.get(MIDDLE_JSON_FILE))
    if isinstance(middle, dict):
        return _headings_from_middle_json(middle, plan)
    return []


def _headings_from_content_list(items: list[Any]) -> list[dict[str, Any]]:
    headings: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        level = item.get("text_level")
        title = item.get("text")
        if not _valid_level(level) or not isinstance(title, str) or not title.strip():
            continue
        headings.append(_heading(title, level, item.get("page_idx")))
    return headings


def _pdf_source_pages(plan: Any, page_count: int) -> list[int]:
    """MinerU 4.4+ 全文 PDF 的拆分页和原页均从 0 开始，映射不完整时沿用解析页码。"""
    if not isinstance(plan, dict):
        return []
    count = plan.get("source_page_count")
    output_count = plan.get("output_page_count")
    mappings = plan.get("page_mappings")
    if type(count) is not int or count < 1 or not isinstance(mappings, list):
        return []
    if type(output_count) is not int or len(mappings) != output_count or output_count != page_count:
        return []
    pages: list[int] = []
    for index, item in enumerate(mappings):
        if not isinstance(item, dict) or type(item.get("output_page_index")) is not int:
            return []
        source = item.get("source_page_index")
        if item["output_page_index"] != index or type(source) is not int or not 0 <= source < count:
            return []
        if pages and source not in (pages[-1], pages[-1] + 1):
            return []
        pages.append(source)
    return pages if pages and pages[0] == 0 and pages[-1] == count - 1 else []


def _headings_from_middle_json(middle: dict[str, Any], plan: Any) -> list[dict[str, Any]]:
    pages = middle.get("pages") if isinstance(middle.get("pages"), list) else middle.get("pdf_info")
    if not isinstance(pages, list):
        return []
    source_pages = _pdf_source_pages(plan, len(pages))
    headings: list[dict[str, Any]] = []
    for page in pages:
        if not isinstance(page, dict):
            continue
        page_idx = page.get("page_idx")
        if type(page_idx) is int and 0 <= page_idx < len(source_pages):
            page_idx = source_pages[page_idx]
        blocks = page.get("blocks") if "blocks" in page else page.get("para_blocks")
        for block in blocks if isinstance(blocks, list) else []:
            if not isinstance(block, dict) or block.get("type") not in _TITLE_BLOCK_TYPES:
                continue
            title = _block_text(block)
            if not title:
                continue
            level = block.get("level")
            headings.append(_heading(title, level if _valid_level(level) else 1, page_idx))
    return headings


def _block_text(block: dict[str, Any]) -> str:
    """兼容 4.x ``content``（字符串或 inline 片段）与 ≤3 ``lines[].spans[].content``。"""
    content = block.get("content")
    if isinstance(content, str):
        return content.strip()
    parts: list[str] = []
    if isinstance(content, list):
        parts.extend(_inline_text(item) for item in content)
    for line in block.get("lines") or []:
        if isinstance(line, dict):
            parts.extend(_inline_text(span) for span in line.get("spans") or [])
    return " ".join(part for part in parts if part).strip()


def _inline_text(item: Any) -> str:
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("content", "text"):
            value = item.get(key)
            if isinstance(value, str):
                return value.strip()
    return ""


def _valid_level(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 6


def _heading(title: str, level: int, page_idx: Any) -> dict[str, Any]:
    page = page_idx if isinstance(page_idx, int) and not isinstance(page_idx, bool) else None
    return {"title": " ".join(title.split()), "level": level, "page_idx": page}


def _load_json(content: bytes | None) -> Any:
    if not content:
        return None
    try:
        return json.loads(content.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None


def assets_dir_for(cache_path: str) -> str:
    """解析稿与附件目录共用文件名主体，例如 parsed.<key>.md 和 parsed.<key>.assets。"""
    stem, _ = os.path.splitext(cache_path)
    return stem + ASSETS_SUFFIX


@dataclass(frozen=True, slots=True)
class _ImageTarget:
    start: int
    end: int
    alt: str
    complete: bool
    delimiter: str
    split_marker: bool = False


def _image_targets(markdown: str) -> Iterator[_ImageTarget]:
    """Keep incomplete references visible to index diagnostics."""
    position = 0
    while match := _IMAGE_START.search(markdown, position):
        position = match.end()
        if match["html"] is not None:
            attrs = {m[1].lower(): m for m in _IMAGE_ATTRIBUTE.finditer(markdown, match.start(), match.end())}
            if src := attrs.get("src"):
                alt = attrs.get("alt")
                description = unescape(alt[3] if alt[2] else alt[4]) if alt else ""
                yield _ImageTarget(*src.span(3 if src[2] else 4), description, True, src[2] or "=")
            continue
        if match["alt"] is None:  # code or comment
            continue

        if angle := _ANGLE_TARGET.match(markdown, position):
            start, end = angle.span(1)
            suffix = _MARKDOWN_IMAGE_END.match(markdown, angle.end())
        else:
            start = position
            prefix = _CACHED_IMAGES_PREFIX.match(markdown, start)
            end = prefix.end() if prefix else start
            depth = 0
            while end < len(markdown):
                char = markdown[end]
                if char == "\\" and end + 1 < len(markdown) and markdown[end + 1] in "()":
                    end += 2
                    continue
                if char.isspace() or (char == ")" and depth == 0):
                    break
                if char == "(":
                    depth += 1
                elif char == ")":
                    depth -= 1
                end += 1
            suffix = _MARKDOWN_IMAGE_END.match(markdown, end) if not depth and end > start else None
        # Joining old SAG chunks can split the image marker or the destination.
        broken = match["gap"] or match["split"] or "\n" in match["leading"]
        split_marker = (
            match[0] == _SPLIT_IMAGE_MARKER and suffix is not None
            and (match.start() == 0 or markdown[match.start() - 1] == "\n")
            and _CACHED_IMAGES_PREFIX.match(markdown, position) is not None
        )
        yield _ImageTarget(start, end, match["alt"], bool(suffix and not broken), markdown[start - 1], split_marker)
        if suffix:
            position = suffix.end()


def _rewrite_images(
    markdown: str, resolve: Callable[[str, str], str | None], *, join_split_markers: bool = False,
) -> str:
    parts = []
    previous = 0
    for token in _image_targets(markdown):
        if not token.complete and not (join_split_markers and token.split_marker):
            continue
        start, end = token.start, token.end
        replacement = resolve(markdown[start:end], token.delimiter)
        if replacement is not None:
            if token.split_marker:
                # Keep citation line numbers stable and only repair a validated local image.
                start -= len(_SPLIT_IMAGE_MARKER)
                replacement = "\n\n![](" + replacement
            parts.extend((markdown[previous:start], replacement))
            previous = end
    parts.append(markdown[previous:])
    return "".join(parts)


def rewrite_image_links(markdown: str, assets_dirname: str, files: dict[str, bytes]) -> str:
    """把指向已保存图片的相对链接改为 ``<assets 目录名>/images/...``；其余链接原样保留。"""
    images = {name for name in files if name.startswith("images/")}
    if not images:
        return markdown

    def resolve(target: str, delimiter: str) -> str | None:
        if delimiter in {"'", '"', "="}:
            target = unescape(target)
        normalized = posixpath.normpath(target.removeprefix("./"))
        if normalized not in images:
            return None
        path = f"{assets_dirname}/{normalized}"
        if delimiter in {"'", '"', "="}:
            return quote(path, safe="/")
        # The engine opens local Markdown images as filesystem paths, without URL decoding.
        if _PLAIN_CACHE_PATH.fullmatch(path) and not any(c.isspace() for c in normalized):
            return path.replace(" ", "%20")
        literal_path = path.replace("%", r"\%")
        return literal_path if delimiter == "<" else f"<{literal_path}>"

    return _rewrite_images(markdown, resolve)


def _valid_single_segment(value: str) -> bool:
    return bool(value) and value not in {".", ".."} and not any(c in value for c in ("/", "\\", ":", "\x00"))


def _normalize_image_rel_path(image_path: str) -> str | None:
    if not all(_valid_single_segment(segment) for segment in image_path.split("/")):
        return None
    if not image_path.lower().endswith(_IMAGE_EXTENSIONS):
        return None
    return image_path


@dataclass(frozen=True, slots=True)
class MarkdownImagePath:
    reference: str
    relative: Path
    required: bool


def _markdown_image_path(target: str, delimiter: str) -> MarkdownImagePath | None:
    """Preserve the engine's filename for input identity and confine the relative copy."""
    html = delimiter in {"'", '"', "="}
    if html:
        try:
            reference = unquote(unescape(target).partition("#")[0].partition("?")[0], errors="strict")
        except UnicodeDecodeError:
            return None
    elif delimiter == "sag":
        # The engine has already unescaped Markdown punctuation.
        reference = target
    else:
        # SAG opens literal filenames, including %20 and #.
        reference = _MARKDOWN_ESCAPE.sub(r"\1", target)
    name = reference.replace("\\", "/")
    if _EXTERNAL_IMAGE.match(name) or not name.lower().endswith(_IMAGE_EXTENSIONS):
        return None
    # Collapse repeated separators and "." but keep ".." visible to the validator.
    name = PurePosixPath(name).as_posix()
    if not _normalize_image_rel_path(name) or re.search(r'[\x00-\x1f<>"|?*]', name):
        return None
    parts = name.split("/")
    if any(part.endswith((".", " ")) or PureWindowsPath(part).is_reserved() for part in parts):
        return None
    # An upload directory can contain other attempts, including the restored publication.
    first = parts[0].lower()
    if first in {"version", ".versions", ".document-candidates"} or is_storage_id(first):
        return None
    return MarkdownImagePath(reference, Path(*parts), delimiter == "sag")


def markdown_image_paths(markdown: str, raw: Path, *, shared: bool = False) -> Iterator[MarkdownImagePath]:
    """Yield only image paths owned by this Markdown document."""
    from sag_api.sag.markdown_images import required_image_references

    required = ((target, "sag") for target in required_image_references(markdown, examples=_IMAGE_EXAMPLE))
    optional = ((markdown[t.start:t.end], t.delimiter) for t in _image_targets(markdown) if t.complete)
    # Windows paths compare case-insensitively. Retain the scanner's first
    # spelling in existing snapshot digests, then add SAG-only references.
    for target, delimiter in chain(optional, required):
        image = _markdown_image_path(target, delimiter)
        if image is None:
            continue
        folder = raw.parent / image.relative.parts[0]
        # Only this document's own sidecar is safe on the legacy shared source root.
        if (shared or folder.suffix.lower() == ASSETS_SUFFIX) and folder != raw.with_suffix(ASSETS_SUFFIX):
            continue
        yield image


def source_asset_url(source_id: str, publication_id: str | None, assets_dir: str, image_path: str) -> str:
    """Encode an already validated local image reference for the published asset endpoint."""
    query = f"?publication={quote(publication_id, safe='')}" if publication_id else ""
    return (
        f"/api/v1/sources/{quote(source_id, safe='')}/assets/{quote(assets_dir, safe='')}/"
        f"images/{quote(image_path, safe='/')}{query}"
    )


def parse_source_asset_url(url: str) -> tuple[str, str | None, str, str] | None:
    """Parse a local API image link once. Callers must still check publication ownership."""
    match = re.fullmatch(
        r"/api/v1/sources/([^/?#]+)/assets/([^/?#]+)/images/([^?#]+)(?:\?publication=([^&#?]+))?", url,
    )
    if not match or re.search(r"[\x00-\x20\x7f]|%(?![\da-fA-F]{2})", url):
        return None
    source, directory, path, publication = match.groups()
    try:
        source, directory, path = (unquote(part, errors="strict") for part in (source, directory, path))
        if publication:
            publication = unquote_plus(publication, errors="strict")
    except UnicodeDecodeError:
        return None
    if (
        not _valid_single_segment(source) or not _valid_single_segment(directory)
        or not directory.endswith(ASSETS_SUFFIX) or not _normalize_image_rel_path(path)
        or re.search(r"[\x00-\x1f\x7f]", source + directory + path + (publication or ""))
    ):
        return None
    return source, publication, directory, path


def iter_api_image_references(markdown: str) -> Iterator[tuple[str, str]]:
    """Yield complete local image links in rewritten tool passages, including HTML tables."""
    for token in _image_targets(markdown):
        if not token.complete:
            continue
        url = markdown[token.start:token.end]
        if token.delimiter in {"'", '"', "="}:
            url = unescape(url)
        if parse_source_asset_url(url) is not None:
            yield token.alt, url


def shorten_image_links(markdown: str, links: dict[str, str]) -> str:
    """Apply per-turn aliases only to complete image targets, including HTML table cells."""
    def resolve(target: str, delimiter: str) -> str | None:
        return links.get(unescape(target) if delimiter in {"'", '"', "="} else target)

    return _rewrite_images(markdown, resolve)


def source_asset_image_path(
    upload_dir: str, source_id: str, assets_dir: str, image_path: str,
    *, published_parent: os.PathLike[str] | None = None,
) -> str | None:
    """Return a confined path even for a missing image. Reject redirects between documents."""
    if not _valid_single_segment(source_id):
        return None
    if not _valid_single_segment(assets_dir) or not assets_dir.endswith(ASSETS_SUFFIX):
        return None
    normalized = _normalize_image_rel_path(image_path)
    if normalized is None:
        return None
    # The configured upload root itself can be a link. Its descendants must not
    # redirect even to a sibling publication in the same source.
    try:
        if published_parent is None:
            parent = resolved_path(upload_dir) / storage_id(source_id)
        else:
            _, parent = source_location(upload_dir, source_id, Path(published_parent))
    except (OSError, ValueError):
        return None
    candidate = parent / assets_dir / "images" / normalized
    try:
        checked_image_stat(candidate)
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return None
    return str(candidate)


def resolve_source_asset_image(
    upload_dir: str, source_id: str, assets_dir: str, image_path: str,
    *, published_parent: os.PathLike[str] | None = None,
) -> str | None:
    """Read within the published input's image directory, confined to its source."""
    candidate = source_asset_image_path(
        upload_dir, source_id, assets_dir, image_path, published_parent=published_parent,
    )
    return candidate if candidate is not None and long_path(candidate).is_file() else None


def legacy_asset_name(name: str) -> str:
    """Spelling received from a cache whose writer escaped only spaces."""
    try:
        decoded = unquote(name, errors="strict")
    except UnicodeDecodeError:
        return name
    return decoded if _valid_single_segment(decoded) else name


def _asset_image_parts(target: str, delimiter: str) -> tuple[str, str] | None:
    if _EXTERNAL_IMAGE.match(target):
        return None
    if delimiter in {"'", '"', "="}:
        target = unescape(target)
    else:
        target = target.replace(r"\%", "%25")  # A Markdown-escaped percent is a literal filename character.
    assets, separator, rest = target.removeprefix("./").partition("/images/")
    try:
        assets = unquote(assets, errors="strict")
        image = _normalize_image_rel_path(unquote(rest, errors="strict"))
    except UnicodeDecodeError:
        return None
    if not separator or not _valid_single_segment(assets) or not assets.endswith(ASSETS_SUFFIX):
        return None
    return (assets, image) if image is not None else None


@dataclass(frozen=True, slots=True)
class AssetImageReference:
    """A local image reference. Missing parts indicate malformed or unsafe input."""

    line_index: int
    alt: str
    parts: tuple[str, str] | None
    html: bool = False
    offset: int = field(default=0, compare=False)
    local_path: Path | None = None


def iter_asset_image_references(markdown: str, *, include_unrewritten: bool = False) -> Iterator[AssetImageReference]:
    """Include raw MinerU image paths as diagnostics only when a sidecar is expected."""
    line_index = previous = 0
    for token in _image_targets(markdown):
        target = markdown[token.start:token.end]
        if _EXTERNAL_IMAGE.match(target):
            continue
        parts = _asset_image_parts(target, token.delimiter) if token.complete else None
        unrewritten = include_unrewritten and target.removeprefix("./").startswith("images/")
        if parts is None and not unrewritten and ASSETS_SUFFIX not in unquote(target):
            continue
        line_index += markdown.count("\n", previous, token.start)
        previous = token.start
        local = _markdown_image_path(target, token.delimiter) if unrewritten and token.complete else None
        yield AssetImageReference(
            line_index, token.alt, parts, token.delimiter in {"'", '"', "="}, token.start,
            local.relative if local else None,
        )


def references_asset_directory(markdown: str, assets_dir: str) -> bool:
    spellings = {assets_dir, legacy_asset_name(assets_dir)}
    return any(ref.parts and ref.parts[0] in spellings for ref in iter_asset_image_references(markdown))


def rewrite_api_image_links(
    markdown: str, source_id: str, publication_id: str | None = None, *, expected_assets_dir: str | None = None,
) -> str:
    """把解析缓存里的相对图片路径 ``<xxx>.assets/images/<file>`` 改写为可鉴权访问的 API 路径。"""
    if not markdown or not _valid_single_segment(source_id):
        return markdown
    alias = legacy_asset_name(expected_assets_dir) if expected_assets_dir else None

    def resolve(target: str, delimiter: str) -> str | None:
        parts = _asset_image_parts(target, delimiter)
        if parts is None:
            return None
        directory = expected_assets_dir if expected_assets_dir and parts[0] == alias else parts[0]
        return source_asset_url(source_id, publication_id, directory, parts[1])

    return _rewrite_images(markdown, resolve, join_split_markers=bool(publication_id))


def _quarantine(path: str) -> str | None:
    """把已存在的目录改名让开并返回新名字；目录不存在时返回 None。

    Windows 的 ``os.replace`` 不能覆盖已存在的目录（抛 ``WinError 5``），而目录改名只依赖
    父目录的权限。先让旧目录让开、再改名新目录，就不会被旧目录里仍被占用或只读的文件挡住。
    """
    if not os.path.lexists(path):
        return None
    stale = f"{path}.old-{uuid.uuid4().hex[:12]}"
    os.replace(path, stale)
    return stale


def _discard_tree(path: str) -> None:
    """尽力删除目录树；旧目录里的只读文件会让 ``rmtree`` 失败，先去掉只读位再重试。"""
    try:
        shutil.rmtree(path)
        return
    except FileNotFoundError:
        return
    except OSError:
        pass
    for root, directories, filenames in os.walk(path):
        for name in directories + filenames:
            try:
                os.chmod(os.path.join(root, name), 0o700)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def write_assets(cache_path: str, files: dict[str, bytes]) -> str | None:
    """原子地替换 sidecar 目录；没有 sidecar 时清掉旧目录并返回 None。"""
    target = str(long_path(assets_dir_for(cache_path)))
    parent = os.path.dirname(target) or "."
    if not files:
        stale = _quarantine(target)
        if stale is not None:
            _discard_tree(stale)
        return None
    os.makedirs(parent, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=os.path.basename(cache_path) + ".staging-", dir=parent)
    try:
        for name, payload in files.items():
            destination = os.path.join(staging, *name.split("/"))
            os.makedirs(os.path.dirname(destination), exist_ok=True)
            with open(destination, "wb") as output:
                output.write(payload)
        stale = _quarantine(target)
        try:
            os.replace(staging, target)
        except OSError:
            if stale is not None:
                _discard_tree(target)
                os.replace(stale, target)
            raise
        if stale is not None:
            _discard_tree(stale)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return assets_dir_for(cache_path)


def remove_path(path: str) -> None:
    """删除文件或 sidecar 目录，忽略已不存在或无权限的条目。"""
    path = str(long_path(path))
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.lexists(path):
            os.remove(path)
    except OSError:
        pass
