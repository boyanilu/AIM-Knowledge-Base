"""独立轻量图片向量存储（旁路 LanceDB 表 ``document_images``）。

不修改 ``aimlab-sag`` 内部表结构，仅在配置为多模态模型（``qwen3-vl-embedding``）时启用：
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
import hashlib
import json
import math
import mimetypes
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from sag_api.core.config import Settings
from sag_api.core.embedding_policy import dashscope_base_url, is_qwen_vl_embedding
from sag_api.core.errors import ValidationError
from sag_api.core.logging import get_logger
from sag_api.core.paths import long_path, resolved_path, source_location
from sag_api.parsing.mineru_artifacts import assets_dir_for, parse_source_asset_url, source_asset_url
from sag_api.sag import image_index_store as store
from sag_api.sag.image_candidates import (
    IMAGE_MIME_TYPES,
    DocumentImageCandidate,
    ImageScan,
    read_image_bytes,
    scan_document_images,
)
from sag_api.sag.image_candidates import (
    extract_document_images as extract_document_images,
)
from sag_api.sag.image_candidates import (
    should_index_image as should_index_image,
)
from sag_api.sag.image_index_store import IMAGE_TABLE_NAME as IMAGE_TABLE_NAME
from sag_api.sag.image_index_store import _open_image_table, _sql_literal
from sag_api.sag.image_vector_compatibility import portable_image_fingerprint
from sag_api.sag.octx_vector_protocol import configured_embedding_identity

log = get_logger("sag.image_vectors")

DEFAULT_IMAGE_TOP_K = 3
_EMBED_BATCH_SIZE = 4
_DELETE_BATCH_SIZE = 256
_MAX_FINGERPRINT_ROWS = 4096
_MAX_FINGERPRINT_HITS = 2


def _legacy_image_mimes() -> dict[str, str]:
    # Snapshot the v0.0.6 rule before requests can change mimetypes.types_map.
    legacy = {}
    try:
        for suffix in IMAGE_MIME_TYPES:
            fallback = "image/webp" if suffix == ".webp" else "image/jpeg"
            legacy[suffix] = mimetypes.guess_type(f"image{suffix}")[0] or fallback
    except OSError:
        # An unreadable Windows registry cannot establish any v1 matches.
        return {}
    return legacy


_LEGACY_IMAGE_MIMES = _legacy_image_mimes()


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
    # Publication-relative identity for locating the original Markdown reference.
    assets_dir: str = ""
    image_path: str = ""
    recall_origin: str = "vector"

    @property
    def asset_key(self) -> tuple[str, str, str | None, str, str]:
        """A published asset is independent of row IDs and route-specific scores."""
        return self.source_id, self.document_id, self.publication_id, self.assets_dir, self.image_path


def is_image_embedding_enabled(settings: Settings) -> bool:
    """仅当配置为 qwen3-vl-embedding 且具备有效接入配置时启用图片向量化。"""
    if not is_qwen_vl_embedding(settings.embedding_model or ""):
        return False
    return bool((settings.effective_embedding_base_url or "").strip())


def vector_target(settings: Settings) -> dict:
    """Bind a durable request to its generation and credential-free embedding inputs."""
    images = is_image_embedding_enabled(settings)
    endpoint = settings.effective_embedding_base_url or ""
    url = urlsplit(dashscope_base_url(endpoint) if images else endpoint)
    identity = [
        url.scheme, url.hostname, url.port, url.path.rstrip("/"),
        configured_embedding_identity(settings), settings.effective_embedding_request_dimensions,
        settings.embedding_max_tokens,
    ]
    return {
        "generation": settings.active_vector_generation,
        "config_digest": hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
        "images": images,
    }


def _image_mime(file_path: str) -> str:
    suffix = Path(file_path).suffix.lower()
    # Indexed images must not depend on OS MIME overrides. Keep the fallback for other query files.
    return IMAGE_MIME_TYPES.get(suffix) or mimetypes.types_map.get(suffix) or "image/jpeg"


def _image_uri(file_path: str, data: bytes) -> str:
    mime = _image_mime(file_path)
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def image_file_to_data_uri(file_path: str) -> str:
    return _image_uri(file_path, long_path(file_path).read_bytes())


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
                group = ids[start:start + _DELETE_BATCH_SIZE]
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


def _search_rows_sync(
    data_dir: str,
    query_vector: list[float],
    *,
    source_ids: list[str] | None = None,
    publications_by_source: dict[str, tuple[str, ...]] | None = None,
    top_k: int = DEFAULT_IMAGE_TOP_K,
    generation: str | None = None,
    settings: Settings | None = None,
    image_path: str | None = None,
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
    scope = " AND ".join(filters)
    if scope:
        query = query.where(scope, prefilter=True)
    raw_rows = query.limit(top_k).to_list()
    hits = _image_hits(raw_rows)
    if settings is not None and image_path and publications_by_source and len(hits) == top_k:
        try:
            extra = _fingerprint_hits(table, scope, query_vector, raw_rows, settings, image_path)
        except Exception as exc:  # A missing attachment or a stale index must not discard vector hits.
            log.debug("跳过图片指纹补召，类型 %s", type(exc).__name__)
        else:
            if extra:
                # Only reserve tail slots. The caller still checks the published pixels before reranking.
                return hits[:-len(extra)] + extra
    return hits


def _fingerprint_hits(
    table: Any, scope: str, query_vector: list[float], rows: list[dict], settings: Settings, image_path: str,
) -> list[ImageSearchHit]:
    """Recover exact upload bytes missed by the mixed image + heading embedding."""
    if "input_fingerprint" not in table.schema.names:
        return []
    adapter = build_multimodal_embedding_adapter(settings, prepare_only=True)
    if adapter is None:
        return []
    digest = hashlib.sha256(read_image_bytes(os.path.abspath(image_path))).hexdigest()
    cache: dict[tuple[str, str], str] = {}

    def matches(row: dict) -> bool:
        if not row.get("input_fingerprint"):
            return False
        hint = _hint(row.get("heading"), row.get("caption"))
        key = hint, Path(row["image_path"]).suffix.lower()
        if key not in cache:
            cache[key] = _input_fingerprint(hint, digest, adapter, row["image_path"])
        return cache[key] == row["input_fingerprint"]

    if any(matches(row) for row in rows):
        return []
    # Never decode the corpus or fetch vectors to scan it. Skip oversized scopes entirely.
    columns = ["id", "heading", "caption", "image_path", "input_fingerprint"]
    candidates = table.search().where(scope).select(columns).limit(_MAX_FINGERPRINT_ROWS + 1).to_list()
    if len(candidates) > _MAX_FINGERPRINT_ROWS:
        return []
    ids = {_sql_literal(r["id"]) for r in candidates if r.get("id") and matches(r)}
    if not ids:
        return []
    # Rescore within exactly the same generation and visibility filter. Recheck any changed rows.
    query = table.search(query_vector, vector_column_name="vector").metric("cosine")
    query = query.where(f"{scope} AND id IN ({', '.join(sorted(ids))})", prefilter=True)
    ranked = query.limit(min(len(rows), _MAX_FINGERPRINT_HITS)).to_list()
    return _image_hits([r for r in ranked if matches(r)], origin="fingerprint")


def _image_hits(raw_rows: list[dict], *, origin: str = "vector") -> list[ImageSearchHit]:
    hits: list[ImageSearchHit] = []
    for row in raw_rows:
        try:
            distance = float(row["_distance"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(distance):
            continue
        score = max(0.0, min(1.0, 1.0 - distance))
        parts = parse_source_asset_url(str(row.get("image_url") or ""))
        if not parts:
            continue
        source, publication_id, directory, path = parts
        if (source, directory, path) != (row.get("source_id"), row.get("assets_dir"), row.get("image_path")):
            continue
        hits.append(
            ImageSearchHit(
                id=str(row.get("id") or ""),
                source_id=source,
                document_id=str(row.get("document_id") or ""),
                image_url=source_asset_url(*parts),
                caption=str(row.get("caption") or ""),
                heading=str(row.get("heading") or ""),
                score=round(score, 4),
                publication_id=publication_id,
                assets_dir=directory,
                image_path=path,
                recall_origin=origin,
            )
        )
    return hits


def build_multimodal_embedding_adapter(settings: Settings, *, prepare_only: bool = False):
    """按当前配置构造 DashScope 多模态 Embedding 适配器；非 qwen3-vl-embedding 返回 None。"""
    if not is_image_embedding_enabled(settings):
        return None
    from aimlab.sag.config import EmbeddingConfig

    from sag_api.sag.embedding_adapters import DashScopeEmbeddingAdapter

    api_key = "" if prepare_only else settings.effective_embedding_api_key or ""
    config = EmbeddingConfig(
        model=settings.embedding_model,
        api_key=api_key,
        base_url=settings.effective_embedding_base_url or "",
        schema_dimensions=settings.effective_embedding_schema_dimensions,
        request_dimensions=settings.effective_embedding_request_dimensions,
        max_tokens=settings.embedding_max_tokens,
        timeout=settings.embedding_timeout,
    )
    return DashScopeEmbeddingAdapter(config, keyless=not api_key)


AssetKey = tuple[str, str]
ImageTarget = tuple[str, str | None, str, str, str | None]
ImageGuard = Callable[[], Awaitable[None]]
ImageProgress = Callable[[int, int, int], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ImageIndexPlan:
    scan: ImageScan
    fingerprints: dict[AssetKey, str]
    pending: list[DocumentImageCandidate]
    dimensions: int | None
    target: ImageTarget | None = None
    obsolete: dict[AssetKey, str] = field(default_factory=dict)


class ImageIndexError(Exception):
    """Some images failed after other valid rows were merged and verified."""

    retryable = False

    def __init__(self, indexed: int, failed: int, error_type: str):
        super().__init__(error_type)
        self.indexed = indexed
        self.failed = failed
        self.error_type = error_type


def _key(item: DocumentImageCandidate) -> AssetKey:
    return item.assets_dir, item.image_path


def _hint(heading: str | None, caption: str | None) -> str:
    return " ".join(part for part in (heading, caption) if part).strip()


def _local_fingerprint(prepared: dict | str, digest: str, file_path: str) -> str:
    # v0.0.6 chose MIME from the OS and did not record it. Preserve its local
    # identity only where that rule agrees with the actual data URI we send.
    suffix = Path(file_path).suffix.lower()
    legacy = _LEGACY_IMAGE_MIMES.get(suffix)
    mime = _image_mime(file_path)
    inputs = ["image.v1", prepared, digest] if legacy == mime else ["image.v2", prepared, digest, mime]
    recipe = json.dumps(inputs, sort_keys=True)
    return hashlib.sha256(recipe.encode()).hexdigest()


def _input_fingerprint(text: str, digest: str, adapter: Any, file_path: str) -> str:
    # Use the provider's own truncation and credential-free model identity.
    prepared = asdict(adapter.prepare_input(text)) if hasattr(adapter, "prepare_input") else text
    return _local_fingerprint(prepared, digest, file_path)


def _fingerprint(item: DocumentImageCandidate, data: bytes, adapter: Any) -> str:
    return _input_fingerprint(
        _hint(item.heading, item.caption), hashlib.sha256(data).hexdigest(), adapter, item.file_path,
    )


def image_fingerprints(
    scan: ImageScan, adapter: Any, *, portable: dict[AssetKey, bytes] | None = None,
) -> dict[AssetKey, str]:
    """Derive local and optional bundle identities from a single read of each image."""
    fingerprints = {}
    for item in scan.candidates:
        try:
            data = item.read_bytes()
        except (TimeoutError, ConnectionError):
            raise
        except OSError:
            scan.missing_files += 1
            continue
        key = _key(item)
        if portable is None:
            fingerprints[key] = _fingerprint(item, data, adapter)
        else:
            hint = _hint(item.heading, item.caption)
            prepared = adapter.prepare_input(hint)
            digest = hashlib.sha256(data).hexdigest()
            fingerprints[key] = _local_fingerprint(asdict(prepared), digest, item.file_path)
            portable[key] = portable_image_fingerprint(
                digest, _image_mime(item.file_path), prepared.wire_text if hint else None,
            )
    return fingerprints


def image_manifest_digest(fingerprints: dict[AssetKey, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(fingerprints.items())).encode()).hexdigest()


def restored_image_inputs(
    settings: Settings, source_id: str, document_id: str, publication_id: str, parsed: Path, adapter: Any,
    *, original_path: str | None = None,
) -> dict[str, Any]:
    """Bind snapshot and ZIP restoration to the new publication and its own parser output."""
    try:
        source_root, parsed = source_location(settings.upload_dir, source_id, parsed)
    except ValueError as exc:
        raise ValidationError("解析文件超出当前信源范围") from exc
    if resolved_path(parsed) != parsed:
        raise ValidationError("解析文件超出当前信源范围")
    native = bool(
        original_path and parsed.parent != source_root and parsed.suffix.lower() in {".md", ".markdown"}
        and parsed == resolved_path(original_path)
    )
    return dict(
        data_dir=settings.effective_data_dir, generation=settings.active_vector_generation,
        upload_dir=settings.upload_dir, source_id=source_id, document_id=document_id,
        publication_id=publication_id, published_parent=parsed.parent,
        native_markdown=native,
        expected_assets_dir=Path(assets_dir_for(str(parsed))).name,
        markdown=long_path(parsed).read_text(encoding="utf-8-sig"), adapter=adapter,
    )


def prepare_image_index(
    *,
    data_dir: str,
    generation: str | None,
    source_id: str,
    document_id: str,
    publication_id: str | None,
    upload_dir: str,
    markdown: str,
    adapter: Any,
    published_parent: os.PathLike[str] | None = None,
    expected_assets_dir: str | None = None,
    portable: dict[AssetKey, bytes] | None = None,
    native_markdown: bool = False,
    allow_missing_native_images: bool = False,
) -> ImageIndexPlan:
    """Read-only preflight. Neither the adapter nor the index is written during a scan."""
    scan = scan_document_images(
        markdown, upload_dir=upload_dir, source_id=source_id, publication_id=publication_id,
        published_parent=published_parent, expected_assets_dir=expected_assets_dir, native_markdown=native_markdown,
        allow_missing_native_images=allow_missing_native_images,
    )
    dimensions = getattr(getattr(adapter, "config", None), "schema_dimensions", None)
    target = (data_dir, generation, source_id, document_id, publication_id)
    existing = {}
    # An entirely filtered, complete scan has no reusable rows. Its normal
    # empty-plan verification handles cleanup without requiring a vector width.
    if dimensions and scan.referenced_urls and (scan.candidates or not scan.complete):
        existing = store.reusable_fingerprints(
            *target, dimensions, expected_urls=scan.referenced_urls,
        )
    fingerprints = image_fingerprints(scan, adapter, portable=portable)
    pending = [
        item for item in scan.candidates
        if _key(item) in fingerprints and existing.get(_key(item)) != fingerprints[_key(item)]
    ]
    obsolete = {key: old for key, old in existing.items() if old != fingerprints.get(key)}
    return ImageIndexPlan(scan, fingerprints, pending, dimensions, target, obsolete)


def _verified_bytes(item: DocumentImageCandidate, fingerprint: str, adapter: Any) -> bytes:
    data = item.read_bytes()
    if _fingerprint(item, data, adapter) != fingerprint:
        raise ValueError("图片预检后文件已变化")
    return data


def _payload(item: DocumentImageCandidate, fingerprint: str, adapter: Any) -> dict[str, str]:
    data = _verified_bytes(item, fingerprint, adapter)
    entry = {"image": _image_uri(item.file_path, data)}
    if hint := _hint(item.heading, item.caption):
        entry["text"] = hint
    return entry


async def _image_io(function, *args, **kwargs):
    """Keep the document lease until in-flight local I/O has really finished."""
    worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        draining = asyncio.gather(worker, return_exceptions=True)
        while not draining.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(draining)
        raise


async def _encode_batch(
    adapter: Any,
    entries: list[tuple[DocumentImageCandidate, dict[str, str]]],
    before_batch: ImageGuard | None,
) -> AsyncIterator[list[tuple[DocumentImageCandidate, list[float] | None]]]:
    from aimlab.sag.exceptions import AIInvalidRequestError

    if before_batch:
        await before_batch()
    try:
        vectors = await adapter.batch_generate_multimodal([entry for _, entry in entries])
    except AIInvalidRequestError as error:
        if error.retryable:
            raise
        if len(entries) > 1:
            # Yield each successful half immediately, before requesting the next one.
            mid = len(entries) // 2
            for part in (entries[:mid], entries[mid:]):
                async for batch in _encode_batch(adapter, part, before_batch):
                    yield batch
            return
        vectors = [None]
    # The adapter restores provider index order. A truncated response has no safe mapping.
    if not isinstance(vectors, (list, tuple)) or len(vectors) != len(entries):
        vectors = [None] * len(entries)
    yield [(item, vector) for (item, _), vector in zip(entries, vectors, strict=True)]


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
    expected_assets_dir: str | None = None,
    native_markdown: bool = False,
    batch_size: int = _EMBED_BATCH_SIZE,
    cached_vectors: dict[AssetKey, list[float]] | None = None,
    cached_fingerprints: dict[AssetKey, str] | None = None,
    plan: ImageIndexPlan | None = None,
    repair_only: bool = False,
    before_batch: ImageGuard | None = None,
    before_write: ImageGuard | None = None,
    on_progress: ImageProgress | None = None,
) -> int:
    """Synchronize a publication, preserving earlier rows on incomplete input or provider failure."""
    plan = plan or await _image_io(
        prepare_image_index, data_dir=data_dir, generation=generation, upload_dir=upload_dir, source_id=source_id,
        document_id=document_id, publication_id=publication_id, markdown=markdown, adapter=adapter,
        published_parent=published_parent, expected_assets_dir=expected_assets_dir, native_markdown=native_markdown,
    )
    return await write_image_plan(
        plan=plan, adapter=adapter, data_dir=data_dir, generation=generation, source_id=source_id,
        document_id=document_id, publication_id=publication_id, batch_size=batch_size, cached_vectors=cached_vectors,
        cached_fingerprints=cached_fingerprints, repair_only=repair_only,
        before_batch=before_batch, before_write=before_write, on_progress=on_progress,
    )


async def discard_obsolete_images(plan: ImageIndexPlan, *, before_write: ImageGuard) -> None:
    """Retire only previously verified rows whose own referenced inputs are no longer valid."""
    if not plan.obsolete:
        return
    if plan.target is None:
        raise ValueError("无法确认图片预检的发布版本")
    items = list(plan.obsolete.items())
    # Keep each SQL expression bounded, and recheck the lease before every write.
    for start in range(0, len(items), 64):
        await before_write()
        await _image_io(store.delete_obsolete_image_rows, *plan.target, dict(items[start:start + 64]))


async def verify_image_plan(
    plan: ImageIndexPlan, *, target: ImageTarget | None = None, dimensions: int | None = None,
) -> bool:
    """Reopen the publication and verify every expected row. True means cleanup is still required."""
    target = target or plan.target
    if target is None:
        raise ValueError("无法确认图片预检的发布版本")
    return await _image_io(
        store.verify_image_rows, *target, dimensions or plan.dimensions, plan.fingerprints,
        expected_urls={_key(item): item.image_url for item in plan.scan.candidates},
    )


async def write_image_plan(
    *,
    plan: ImageIndexPlan,
    adapter: Any,
    data_dir: str,
    generation: str | None,
    source_id: str,
    document_id: str,
    publication_id: str | None,
    batch_size: int = _EMBED_BATCH_SIZE,
    cached_vectors: dict[AssetKey, list[float]] | None = None,
    cached_fingerprints: dict[AssetKey, str] | None = None,
    repair_only: bool = False,
    before_batch: ImageGuard | None = None,
    before_write: ImageGuard | None = None,
    on_progress: ImageProgress | None = None,
) -> int:
    """Checkpoint only durable, verified batches, then verify the entire publication once."""
    target = (data_dir, generation, source_id, document_id, publication_id)
    if plan.target is not None and plan.target != target:
        raise ValueError("图片预检的发布版本或目标向量代已变化")
    # Restoring local vectors needs no provider request. Keep its verified
    # merges bounded independently of the much smaller multimodal API limit.
    cache_batch_size = min(store.IMAGE_BATCH_SIZE, max(1, batch_size))
    batch_size = min(_EMBED_BATCH_SIZE, cache_batch_size)
    dimensions = plan.dimensions
    total = len(plan.fingerprints)
    reused = total - len(plan.pending)
    indexed = 0
    rejected = {}
    urls = {_key(item): item.image_url for item in plan.scan.candidates}
    table = None

    def merge_batch(rows: list[dict[str, Any]]):
        current = store.merge_image_rows(*target, dimensions, rows, replace=False, table=table)
        expected = {(row["assets_dir"], row["image_path"]): row["input_fingerprint"] for row in rows}
        store.verify_image_rows(*target, dimensions, expected, batch_table=current, expected_urls=urls)
        return current

    async def report_progress() -> None:
        if on_progress:
            await on_progress(reused + indexed, total, len(rejected))

    def changed_inputs(batch) -> set[AssetKey]:
        # The published files may have been repaired while the request was in flight.
        changed = set()
        for item, vector in batch:
            if vector is None:
                continue
            key = _key(item)
            try:
                _verified_bytes(item, plan.fingerprints[key], adapter)
            except (TimeoutError, ConnectionError):
                raise
            except (OSError, ValueError):
                changed.add(key)
        return changed

    async def persist(batch: list[tuple[DocumentImageCandidate, list[float] | None]]) -> None:
        nonlocal dimensions, indexed, table
        changed = await _image_io(changed_inputs, batch)
        rows = []
        for item, vector in batch:
            key = _key(item)
            if key in changed:
                rejected[key] = "ImageFileChanged"
                continue
            if vector is None or not store.valid_image_vector(vector, dimensions):
                rejected[key] = "InvalidImageEmbedding"
                continue
            dimensions = dimensions or len(vector)
            rows.append({
                "id": f"{document_id}:{item.image_path}",
                "source_id": source_id, "document_id": document_id,
                "assets_dir": item.assets_dir, "image_path": item.image_path, "image_url": item.image_url,
                "caption": item.caption, "heading": item.heading, "vector": vector,
                "input_fingerprint": plan.fingerprints[key],
            })
        if rows:
            if before_write:
                await before_write()
            table = await _image_io(merge_batch, rows)
            indexed += len(rows)
        # A rejected last image has no later successful batch to report its failure.
        await report_progress()

    restored, pending = [], []
    for item in plan.pending:
        key = _key(item)
        cached = (cached_vectors or {}).get(key)
        if (
            cached and (cached_fingerprints or {}).get(key) == plan.fingerprints[key]
            and store.valid_image_vector(cached, dimensions)
        ):
            restored.append((item, cached))
        else:
            pending.append(item)

    for start in range(0, len(restored), cache_batch_size):
        await persist(restored[start:start + cache_batch_size])
    for start in range(0, len(pending), batch_size):
        entries = []
        group = pending[start:start + batch_size]
        for item in group:
            key = _key(item)
            try:
                payload = await _image_io(_payload, item, plan.fingerprints[key], adapter)
            except (TimeoutError, ConnectionError):
                raise
            except (OSError, ValueError):
                rejected[key] = "ImageFileChanged"
                continue
            entries.append((item, payload))
        if len(entries) < len(group):
            await report_progress()
        if entries:
            async for batch in _encode_batch(adapter, entries, before_batch):
                await persist(batch)

    if rejected:
        raise ImageIndexError(indexed, len(rejected), next(iter(rejected.values())))
    if not plan.scan.complete:
        raise ImageIndexError(indexed, plan.scan.invalid_paths + plan.scan.missing_files, "IncompleteImageReferences")
    stale = await verify_image_plan(plan, target=target, dimensions=dimensions)
    if stale and not repair_only:
        if before_write:
            await before_write()
        await _image_io(store.delete_stale_image_rows, *target, plan.fingerprints)
    log.info("文档图片向量同步完成 doc=%s source=%s indexed=%d reused=%d", document_id, source_id, indexed, reused)
    return total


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
    expected_assets_dir: str | None = None,
    repair_only: bool = False,
    before_batch: ImageGuard | None = None,
    before_write: ImageGuard | None = None,
    on_progress: ImageProgress | None = None,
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
            expected_assets_dir=expected_assets_dir,
            repair_only=repair_only,
            before_batch=before_batch,
            before_write=before_write,
            on_progress=on_progress,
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
    try:
        item: dict[str, str] = {}
        if image_path:
            item["image"] = await asyncio.to_thread(image_file_to_data_uri, image_path)
        if text.strip():
            item["text"] = text.strip()
        if not item:
            return None
        return await adapter.generate_multimodal(item)
    finally:
        await adapter.close()


def image_index_available(data_dir: str, generation: str | None) -> bool:
    """A missing table is different from a completed search with no matches."""
    return _open_image_table(data_dir, generation) is not None


async def search_images(
    data_dir: str,
    query_vector: list[float],
    *,
    source_ids: list[str] | None = None,
    publications_by_source: dict[str, tuple[str, ...]] | None = None,
    top_k: int = DEFAULT_IMAGE_TOP_K,
    generation: str | None = None,
    settings: Settings | None = None,
    image_path: str | None = None,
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
        settings=settings,
        image_path=image_path,
    )
