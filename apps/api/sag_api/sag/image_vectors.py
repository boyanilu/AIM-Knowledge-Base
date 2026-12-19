"""独立轻量图片向量存储（旁路 LanceDB 表 ``document_images``）。

不修改 ``zleap-sag`` 内部表结构，仅在配置为多模态模型（``qwen3-vl-embedding``）时启用：
- 文档解析入库后，过滤公式/极小装饰图，提取正文图片与相邻图注，经
  ``DashScopeEmbeddingAdapter.batch_generate_multimodal`` 编码为与文本同空间的向量写入
  ``<data_dir>/lancedb/document_images.lance``。
- 文档删除 / 重处理 / 信源删除时同步清理对应向量，不留脏数据。
- 检索阶段走独立图片召回通道（默认 Top 3），避免图文相似度尺度不同导致混排失真；
  同时支持纯文搜图、图搜图与图文融合检索。
"""

from __future__ import annotations

import asyncio
import base64
import mimetypes
import os
import posixpath
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from sag_api.core.config import Settings
from sag_api.core.embedding_policy import is_qwen_vl_embedding
from sag_api.core.logging import get_logger
from sag_api.parsing.mineru_artifacts import ASSETS_SUFFIX, resolve_source_asset_image

log = get_logger("sag.image_vectors")

IMAGE_TABLE_NAME = "document_images"
DEFAULT_IMAGE_TOP_K = 3
_EMBED_BATCH_SIZE = 4
_DELETE_BATCH_SIZE = 256
_MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10MB
_RASTER_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif")
_SKIP_FILENAME_TOKENS = ("equation", "formula")
_MIN_SIDE_PX = 80
_MIN_AREA_PX = 12_000
_MAX_ASPECT_RATIO = 8.0

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((<[^>\n]+>|[^)\s]+)(?:\s+\"[^\"]*\")?\)")
_CAPTION_PREFIX_RE = re.compile(r"^(?:图|表|Figure|Fig\.?|Table)\s*[\d一二三四五六七八九十]", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class DocumentImageCandidate:
    assets_dir: str
    image_path: str
    file_path: str
    image_url: str
    caption: str
    heading: str


@dataclass(frozen=True, slots=True)
class ImageSearchHit:
    id: str
    source_id: str
    document_id: str
    image_url: str
    caption: str
    heading: str
    score: float
    publication_id: str | None = None


def is_image_embedding_enabled(settings: Settings) -> bool:
    """仅当配置为 qwen3-vl-embedding 且具备有效接入配置时启用图片向量化。"""
    if not is_qwen_vl_embedding(settings.embedding_model or ""):
        return False
    return bool((settings.effective_embedding_base_url or "").strip())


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


def should_index_image(
    file_path: str,
    image_name: str,
    *,
    min_side: int = _MIN_SIDE_PX,
    min_area: int = _MIN_AREA_PX,
    max_aspect_ratio: float = _MAX_ASPECT_RATIO,
) -> bool:
    """过滤公式切片、非位图、超大文件及宽高过小的装饰图。"""
    lower_name = os.path.basename(image_name).lower()
    if any(token in lower_name for token in _SKIP_FILENAME_TOKENS):
        return False
    if not lower_name.endswith(_RASTER_EXTENSIONS):
        return False
    try:
        size = os.path.getsize(file_path)
    except OSError:
        return False
    if size <= 0 or size > _MAX_IMAGE_BYTES:
        return False
    dims = _read_image_dimensions(file_path)
    if dims is not None:
        width, height = dims
        if min(width, height) < min_side:
            return False
        if width * height < min_area:
            return False
        ratio = max(width / height, height / width)
        if ratio > max_aspect_ratio:
            return False
    return True


def image_file_to_data_uri(file_path: str) -> str:
    mime = mimetypes.guess_type(file_path)[0] or "image/jpeg"
    with open(file_path, "rb") as fp:
        encoded = base64.b64encode(fp.read()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _parse_asset_target(target: str) -> tuple[str, str] | None:
    bare = target[1:-1] if target.startswith("<") and target.endswith(">") else target
    if re.match(r"^(?:https?:|data:|blob:|/api/v1/)", bare, re.IGNORECASE):
        return None
    stripped = bare.removeprefix("./")
    assets_part, sep, rest = stripped.partition("/images/")
    if not sep:
        return None
    assets_dir = unquote(assets_part)
    if not assets_dir or "/" in assets_dir or "\\" in assets_dir or not assets_dir.endswith(ASSETS_SUFFIX):
        return None
    image_rel = posixpath.normpath(unquote(rest))
    if not image_rel or image_rel in {".", ".."} or image_rel.startswith(("../", "/")):
        return None
    return assets_dir, image_rel


def _adjacent_caption(lines: list[str], index: int, alt: str) -> str:
    """取图片紧邻下一行（或上一行）的图注；若无则退回 alt 文本。"""
    for offset in (1, 2, -1):
        cursor = index + offset
        if cursor < 0 or cursor >= len(lines):
            continue
        candidate = lines[cursor].strip()
        if not candidate or candidate.startswith("#") or _MD_IMAGE_RE.search(candidate):
            continue
        if _CAPTION_PREFIX_RE.match(candidate) and len(candidate) <= 200:
            return candidate
        if offset == 1 and len(candidate) <= 80:
            return candidate
    return alt.strip()[:200]


def published_parent_for(storage_path: str | None) -> Path | None:
    """提取已发布输入文件的真实父目录；无目录部分的纯文件名返回 None，回退到信源根目录。"""
    if not storage_path:
        return None
    parent = Path(storage_path).parent
    return parent if parent != Path(".") else None


def extract_document_images(
    markdown: str,
    *,
    upload_dir: str,
    source_id: str,
    publication_id: str | None = None,
    published_parent: os.PathLike[str] | None = None,
) -> list[DocumentImageCandidate]:
    """从解析后的 Markdown 中提取可入库的图片、所属标题与图注（已过滤公式/小图）。"""
    lines = markdown.splitlines()
    current_heading = ""
    seen: set[tuple[str, str]] = set()
    candidates: list[DocumentImageCandidate] = []
    encoded_source = quote(source_id, safe="")
    pub_query = f"?publication={quote(publication_id, safe='')}" if publication_id else ""

    for line_idx, line in enumerate(lines):
        heading_match = _HEADING_RE.match(line)
        if heading_match:
            current_heading = heading_match.group(1).strip()
            continue
        for match in _MD_IMAGE_RE.finditer(line):
            alt = match.group(1) or ""
            parsed = _parse_asset_target(match.group(2))
            if parsed is None:
                continue
            assets_dir, image_path = parsed
            key = (assets_dir, image_path)
            if key in seen:
                continue
            resolved = resolve_source_asset_image(
                upload_dir,
                source_id,
                assets_dir,
                image_path,
                published_parent=published_parent,
            )
            if resolved is None or not should_index_image(resolved, image_path):
                continue
            seen.add(key)
            caption = _adjacent_caption(lines, line_idx, alt)
            image_url = (
                f"/api/v1/sources/{encoded_source}/assets/"
                f"{quote(assets_dir, safe='')}/images/{quote(image_path, safe='/')}{pub_query}"
            )
            candidates.append(
                DocumentImageCandidate(
                    assets_dir=assets_dir,
                    image_path=image_path,
                    file_path=resolved,
                    image_url=image_url,
                    caption=caption,
                    heading=current_heading,
                )
            )
    return candidates


def _lancedb_dir(data_dir: str, generation: str | None = None) -> Path:
    if generation:
        from sag_api.sag.vector_generation import generation_name

        return Path(data_dir) / "vector-generations" / generation_name(generation)
    return Path(data_dir) / "lancedb"


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _open_lancedb(data_dir: str, generation: str | None = None):
    import lancedb

    db_path = _lancedb_dir(data_dir, generation)
    db_path.mkdir(parents=True, exist_ok=True)
    return lancedb.connect(str(db_path))


def _table_names(db: Any) -> set[str]:
    names = db.list_tables() if hasattr(db, "list_tables") else db.table_names()
    if hasattr(names, "tables"):
        return set(names.tables)
    return set(names)


def _image_table_schema(dimensions: int):
    import pyarrow as pa

    return pa.schema(
        [
            pa.field("id", pa.string()),
            pa.field("source_id", pa.string()),
            pa.field("document_id", pa.string()),
            pa.field("assets_dir", pa.string()),
            pa.field("image_path", pa.string()),
            pa.field("image_url", pa.string()),
            pa.field("caption", pa.string()),
            pa.field("heading", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), dimensions)),
        ]
    )


def _all_lancedb_generations(data_dir: str, active_generation: str | None = None) -> list[str | None]:
    """Enumerate default lancedb/ plus every aim_vectors_<hex> generation directory."""
    from uuid import UUID

    seen: set[str | None] = {None}
    ordered: list[str | None] = [None]
    if active_generation:
        normalized = str(UUID(active_generation))
        if normalized not in seen:
            seen.add(normalized)
            ordered.append(normalized)
    generations_root = Path(data_dir) / "vector-generations"
    if generations_root.is_dir():
        for entry in sorted(generations_root.iterdir(), key=lambda p: p.name):
            if not entry.is_dir() or entry.is_symlink():
                continue
            name = entry.name
            if not name.startswith("aim_vectors_"):
                continue
            raw_hex = name.removeprefix("aim_vectors_")
            try:
                gen_id = str(UUID(raw_hex))
            except ValueError:
                continue
            if gen_id not in seen:
                seen.add(gen_id)
                ordered.append(gen_id)
    return ordered


def _open_image_table(data_dir: str, generation: str | None = None):
    if not _lancedb_dir(data_dir, generation).exists():
        return None
    db = _open_lancedb(data_dir, generation)
    if IMAGE_TABLE_NAME not in _table_names(db):
        return None
    return db.open_table(IMAGE_TABLE_NAME)


def delete_by_document(
    data_dir: str,
    document_id: str,
    *,
    generation: str | None = None,
    all_generations: bool = False,
    strict: bool = False,
) -> None:
    """删除某文档对应的全部图片向量（用于删除文档或重处理前清理）。"""
    delete_by_documents(
        data_dir, [document_id], generation=generation, all_generations=all_generations, strict=strict,
    )


def delete_by_documents(
    data_dir: str,
    document_ids: list[str],
    *,
    generation: str | None = None,
    all_generations: bool = True,
    strict: bool = True,
) -> None:
    """批量回收版本中的图片，每代索引只打开一次。"""
    ids = list(dict.fromkeys(doc for doc in document_ids if doc))
    if not ids:
        return
    targets = _all_lancedb_generations(data_dir, generation) if all_generations else [generation]
    for target_gen in targets:
        try:
            table = _open_image_table(data_dir, target_gen)
            if table is None:
                continue
            for start in range(0, len(ids), _DELETE_BATCH_SIZE):
                group = ids[start : start + _DELETE_BATCH_SIZE]
                joined = ", ".join(_sql_literal(doc) for doc in group)
                table.delete(f"document_id IN ({joined})")
        except Exception:  # noqa: BLE001 - 严格模式上抛供删除任务重试，非严格模式不阻断主流程
            if strict:
                raise
            log.warning("清理文档图片向量失败 doc=%s count=%d gen=%s", ids[0], len(ids), target_gen, exc_info=True)


def delete_by_source(
    data_dir: str,
    source_id: str,
    *,
    generation: str | None = None,
    all_generations: bool = False,
    strict: bool = False,
) -> None:
    """删除某信源对应的全部图片向量（用于删除信源清理）。"""
    if not source_id:
        return
    predicate = f"source_id = {_sql_literal(source_id)}"
    targets = _all_lancedb_generations(data_dir, generation) if all_generations else [generation]
    for target_gen in targets:
        try:
            table = _open_image_table(data_dir, target_gen)
            if table is not None:
                table.delete(predicate)
        except Exception:  # noqa: BLE001 - 严格模式上抛供删除任务重试，非严格模式不阻断主流程
            if strict:
                raise
            log.warning("清理信源图片向量失败 source=%s gen=%s", source_id, target_gen, exc_info=True)


def _upsert_rows_sync(
    data_dir: str,
    document_id: str,
    rows: list[dict[str, Any]],
    dimensions: int,
    generation: str | None = None,
) -> None:
    db = _open_lancedb(data_dir, generation)
    table = db.create_table(
        IMAGE_TABLE_NAME,
        schema=_image_table_schema(dimensions),
        exist_ok=True,
    )
    table.delete(f"document_id = {_sql_literal(document_id)}")
    if rows:
        table.add(rows)


def _search_rows_sync(
    data_dir: str,
    query_vector: list[float],
    *,
    source_ids: list[str] | None = None,
    publications_by_source: dict[str, tuple[str, ...]] | None = None,
    top_k: int = DEFAULT_IMAGE_TOP_K,
    generation: str | None = None,
) -> list[ImageSearchHit]:
    if top_k < 1:
        return []
    table = _open_image_table(data_dir, generation)
    if table is None or table.count_rows() == 0:
        return []

    query = table.search(query_vector, vector_column_name="vector").metric("cosine")
    filters = []
    if source_ids is not None:
        valid_ids = [sid for sid in source_ids if sid]
        if not valid_ids:
            return []
        joined = ", ".join(_sql_literal(sid) for sid in valid_ids)
        filters.append(f"source_id IN ({joined})")
    if publications_by_source is not None:
        # Parked snapshots share the image table. Filter before top-k or a
        # closer, inactive image can crowd out every visible result. The URL
        # already carries the publication, including in pre-snapshot stores.
        scopes = []
        for source, publications in publications_by_source.items():
            ids = ", ".join(_sql_literal(quote(pub, safe="")) for pub in publications if pub)
            if ids:
                scopes.append(
                    f"(source_id = {_sql_literal(source)} AND split_part(image_url, '?publication=', 2) IN ({ids}))"
                )
        if not scopes:
            return []
        filters.append("(" + " OR ".join(scopes) + ")")
    if filters:
        query = query.where(" AND ".join(filters), prefilter=True)
    raw_rows = query.limit(top_k).to_list()
    hits: list[ImageSearchHit] = []
    for row in raw_rows:
        distance = float(row.get("_distance", 1.0))
        score = max(0.0, min(1.0, 1.0 - distance))
        image_url = str(row.get("image_url") or "")
        publication_id = parse_qs(urlsplit(image_url).query).get("publication", [None])[0]
        hits.append(
            ImageSearchHit(
                id=str(row.get("id") or ""),
                source_id=str(row.get("source_id") or ""),
                document_id=str(row.get("document_id") or ""),
                image_url=image_url,
                caption=str(row.get("caption") or ""),
                heading=str(row.get("heading") or ""),
                score=round(score, 4),
                publication_id=publication_id,
            )
        )
    return hits


def build_multimodal_embedding_adapter(settings: Settings):
    """按当前配置构造 DashScope 多模态 Embedding 适配器；非 qwen3-vl-embedding 返回 None。"""
    if not is_image_embedding_enabled(settings):
        return None
    from zleap.sag.config import EmbeddingConfig

    from sag_api.sag.embedding_adapters import DashScopeEmbeddingAdapter

    config = EmbeddingConfig(
        model=settings.embedding_model,
        api_key=settings.effective_embedding_api_key or "",
        base_url=settings.effective_embedding_base_url or "",
        schema_dimensions=settings.effective_embedding_schema_dimensions,
        request_dimensions=settings.effective_embedding_request_dimensions,
        max_tokens=settings.embedding_max_tokens,
        timeout=settings.embedding_timeout,
    )
    return DashScopeEmbeddingAdapter(config, keyless=not bool(settings.effective_embedding_api_key))


async def index_document_images(
    *,
    data_dir: str,
    upload_dir: str,
    source_id: str,
    document_id: str,
    markdown: str,
    adapter: Any,
    publication_id: str | None = None,
    generation: str | None = None,
    published_parent: os.PathLike[str] | None = None,
    batch_size: int = _EMBED_BATCH_SIZE,
    cached_vectors: dict[tuple[str, str], list[float]] | None = None,
) -> int:
    """为单篇文档提取并写入图片向量；先清旧数据再写新数据（幂等）。"""
    candidates = await asyncio.to_thread(
        extract_document_images,
        markdown,
        upload_dir=upload_dir,
        source_id=source_id,
        publication_id=publication_id,
        published_parent=published_parent,
    )
    if not candidates:
        await asyncio.to_thread(delete_by_document, data_dir, document_id, generation=generation)
        return 0

    rows: list[dict[str, Any]] = []
    dimensions: int | None = None
    # Reuse only the vector. IDs and URLs must refer to the new publication.
    by_asset = dict(cached_vectors or {})
    for start in range(0, len(candidates), max(1, batch_size)):
        batch = candidates[start : start + max(1, batch_size)]
        pending = [item for item in batch if (item.assets_dir, item.image_path) not in by_asset]
        payloads: list[dict[str, str]] = []
        for item in pending:
            data_uri = await asyncio.to_thread(image_file_to_data_uri, item.file_path)
            entry: dict[str, str] = {"image": data_uri}
            text_hint = " ".join(part for part in (item.heading, item.caption) if part).strip()
            if text_hint:
                entry["text"] = text_hint
            payloads.append(entry)
        if pending:
            vectors = await adapter.batch_generate_multimodal(payloads)
            for item, vector in zip(pending, vectors, strict=True):
                by_asset[item.assets_dir, item.image_path] = vector
        for item in batch:
            vector = by_asset.pop((item.assets_dir, item.image_path))
            dimensions = len(vector)
            rows.append(
                {
                    "id": f"{document_id}:{item.image_path}",
                    "source_id": source_id,
                    "document_id": document_id,
                    "assets_dir": item.assets_dir,
                    "image_path": item.image_path,
                    "image_url": item.image_url,
                    "caption": item.caption,
                    "heading": item.heading,
                    "vector": [float(v) for v in vector],
                }
            )
    if dimensions is not None:
        await asyncio.to_thread(_upsert_rows_sync, data_dir, document_id, rows, dimensions, generation)
    log.info("文档图片向量入库完成 doc=%s source=%s count=%d", document_id, source_id, len(rows))
    return len(rows)


async def index_document_images_if_enabled(
    *,
    settings: Settings,
    source_id: str,
    document_id: str,
    markdown: str,
    publication_id: str | None = None,
    data_dir: str | None = None,
    generation: str | None = None,
    published_parent: os.PathLike[str] | None = None,
) -> int:
    """按模型兼容开关决定是否执行图片向量化；非 qwen3-vl-embedding 直接跳过。"""
    adapter = build_multimodal_embedding_adapter(settings)
    if adapter is None:
        return 0
    resolved_generation = (
        generation if generation is not None else getattr(settings, "active_vector_generation", None)
    )
    try:
        return await index_document_images(
            data_dir=data_dir or settings.effective_data_dir,
            upload_dir=settings.upload_dir,
            source_id=source_id,
            document_id=document_id,
            markdown=markdown,
            adapter=adapter,
            publication_id=publication_id,
            generation=resolved_generation,
            published_parent=published_parent,
        )
    finally:
        await adapter.close()


async def embed_query_vector(
    settings: Settings,
    *,
    text: str = "",
    image_path: str | None = None,
) -> list[float] | None:
    """用 qwen3-vl-embedding 编码纯文、纯图或图文融合查询向量；非多模态模型返回 None。"""
    adapter = build_multimodal_embedding_adapter(settings)
    if adapter is None:
        return None
    item: dict[str, str] = {}
    if image_path:
        item["image"] = await asyncio.to_thread(image_file_to_data_uri, image_path)
    if text.strip():
        item["text"] = text.strip()
    if not item:
        return None
    try:
        return await adapter.generate_multimodal(item)
    finally:
        await adapter.close()


async def search_images(
    data_dir: str,
    query_vector: list[float],
    *,
    source_ids: list[str] | None = None,
    publications_by_source: dict[str, tuple[str, ...]] | None = None,
    top_k: int = DEFAULT_IMAGE_TOP_K,
    generation: str | None = None,
) -> list[ImageSearchHit]:
    """独立图片召回通道（不与文本分块混排），默认返回 Top 3 最相关图片。"""
    return await asyncio.to_thread(
        _search_rows_sync,
        data_dir,
        query_vector,
        source_ids=source_ids,
        publications_by_source=publications_by_source,
        top_k=top_k,
        generation=generation,
    )
