"""Bind published AIM assets, leases and citations to the SAG multimodal index."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import EllipsisType
from typing import Any
from urllib.parse import urlsplit

from aimlab.sag.multimodal import (
    ImageScope,
    dashscope_base_url,
    embedding_input,
    encode_image_batch,
    fingerprint_matcher,
    image_data_uri,
    image_hint,
    image_mime,
    is_qwen_vl_embedding,
)
from aimlab.sag.multimodal import image_fingerprints as fingerprint_image

from sag_api.core.async_io import run_storage_io
from sag_api.core.chatbot_runtime import query_operation
from sag_api.core.config import Settings
from sag_api.core.errors import ValidationError
from sag_api.core.logging import get_logger
from sag_api.core.paths import long_path, resolved_path, source_location
from sag_api.parsing.mineru_artifacts import assets_dir_for, parse_source_asset_url, source_asset_url
from sag_api.parsing.text import decode_markdown_bytes
from sag_api.sag import image_index_store as store
from sag_api.sag.image_candidates import (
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
from sag_api.sag.image_index_store import _open_image_table as _open_image_table
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.sag.query_adapters import active_query_embedding_snapshot

log = get_logger("sag.image_vectors")

DEFAULT_IMAGE_TOP_K = 3
_EMBED_BATCH_SIZE = 4
_MAX_FINGERPRINT_ROWS = 4096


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
        configured_embedding_identity(settings, include_input=False), settings.effective_embedding_request_dimensions,
        settings.embedding_max_tokens,
    ]
    return {
        "generation": settings.active_vector_generation,
        "config_digest": hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
        "images": images,
    }


def image_file_to_data_uri(file_path: str) -> str:
    return image_data_uri(long_path(file_path).read_bytes(), image_mime(file_path))


def _deletion_indexes(
    settings: Settings | None, data_dir: str, generation: str | None | EllipsisType,
    *, all_generations: bool, strict: bool,
):
    # Each index opens lazily, before the loop body handling individual deletes.
    try:
        yield from store.deletion_indexes(settings, data_dir, generation, all_generations=all_generations)
    except Exception:
        if strict:
            raise
        log.warning("打开待清理的图片向量索引失败", exc_info=True)


def delete_by_document(
    data_dir: str,
    document_id: str,
    *,
    generation: str | None | EllipsisType = ...,
    all_generations: bool = False,
    strict: bool = False,
    settings: Settings | None = None,
) -> None:
    """删除某文档对应的全部图片向量（用于删除文档或重处理前清理）。"""
    delete_by_documents(
        data_dir, [document_id], generation=generation, all_generations=all_generations,
        strict=strict, settings=settings,
    )


def delete_by_documents(
    data_dir: str,
    document_ids: list[str],
    *,
    generation: str | None | EllipsisType = ...,
    all_generations: bool = True,
    strict: bool = True,
    settings: Settings | None = None,
) -> None:
    """Reclaim retired document IDs from the active index and legacy generations."""
    if not document_ids:
        return
    for index in _deletion_indexes(settings, data_dir, generation, all_generations=all_generations, strict=strict):
        try:
            index.delete_documents(document_ids)
        except Exception:
            if strict:
                raise
            log.warning("清理文档图片向量失败 count=%d", len(document_ids), exc_info=True)


def delete_by_source(
    data_dir: str,
    source_id: str,
    *,
    generation: str | None | EllipsisType = ...,
    all_generations: bool = False,
    strict: bool = False,
    settings: Settings | None = None,
) -> None:
    if not source_id:
        return
    for index in _deletion_indexes(settings, data_dir, generation, all_generations=all_generations, strict=strict):
        try:
            index.delete_source(source_id)
        except Exception:
            if strict:
                raise
            log.warning("清理信源图片向量失败 source=%s", source_id, exc_info=True)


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
    index = store.image_index(settings, data_dir=data_dir, generation=generation)
    scope = ImageScope(
        source_ids=tuple(source_ids) if source_ids is not None else None,
        publications_by_source=publications_by_source,
    )
    matches = None

    def matches_upload(row: dict) -> bool:
        nonlocal matches
        # Only read the attachment if top-k was filled and exact recovery can help.
        if not row.get("input_fingerprint") or not settings or not image_path:
            return False
        if matches is None:
            adapter = build_multimodal_embedding_adapter(settings, prepare_only=True)
            if adapter is None:
                return False
            digest = hashlib.sha256(read_image_bytes(os.path.abspath(image_path))).hexdigest()
            matches = fingerprint_matcher(digest, adapter)
        return matches(row)

    rows = index.search(
        query_vector, scope=scope, top_k=top_k,
        fingerprint_match=matches_upload if settings and image_path else None, max_scan=_MAX_FINGERPRINT_ROWS,
    )
    hits: list[ImageSearchHit] = []
    for row in rows:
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
                score=row["score"],
                publication_id=publication_id,
                assets_dir=directory,
                image_path=path,
                recall_origin=row.get("recall_origin", "vector"),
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
    index: store.ImageIndex | None = field(default=None, repr=False, compare=False)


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


def _fingerprint(item: DocumentImageCandidate, data: bytes, adapter: Any) -> str:
    return fingerprint_image(data, item.file_path, image_hint(item.heading, item.caption), adapter)[0]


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
        fingerprints[key], digest = fingerprint_image(
            data, item.file_path, image_hint(item.heading, item.caption), adapter, portable=portable is not None,
        )
        if portable is not None and digest is not None:
            portable[key] = digest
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
        data_dir=settings.effective_data_dir, generation=settings.active_vector_generation, settings=settings,
        upload_dir=settings.upload_dir, source_id=source_id, document_id=document_id,
        publication_id=publication_id, published_parent=parsed.parent,
        native_markdown=native,
        expected_assets_dir=Path(assets_dir_for(str(parsed))).name,
        markdown=decode_markdown_bytes(long_path(parsed).read_bytes()), adapter=adapter,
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
    settings: Settings | None = None,
    read_existing: bool = True,
) -> ImageIndexPlan:
    """Read-only preflight. Neither the adapter nor the index is written during a scan."""
    scan = scan_document_images(
        markdown, upload_dir=upload_dir, source_id=source_id, publication_id=publication_id,
        published_parent=published_parent, expected_assets_dir=expected_assets_dir, native_markdown=native_markdown,
        allow_missing_native_images=allow_missing_native_images,
    )
    dimensions = getattr(getattr(adapter, "config", None), "schema_dimensions", None)
    target = (data_dir, generation, source_id, document_id, publication_id)
    index = store.image_index(settings, data_dir=data_dir, generation=generation)
    existing = {}
    # An entirely filtered, complete scan has no reusable rows. Its normal
    # empty-plan verification handles cleanup without requiring a vector width.
    if read_existing and dimensions and scan.referenced_urls and (scan.candidates or not scan.complete):
        existing = index.reusable_fingerprints(
            target[2:], dimensions, expected_urls=scan.referenced_urls,
        )
    fingerprints = image_fingerprints(scan, adapter, portable=portable)
    pending = [
        item for item in scan.candidates
        if _key(item) in fingerprints and existing.get(_key(item)) != fingerprints[_key(item)]
    ]
    obsolete = {key: old for key, old in existing.items() if old != fingerprints.get(key)}
    return ImageIndexPlan(scan, fingerprints, pending, dimensions, target, obsolete, index)


def _verified_bytes(item: DocumentImageCandidate, fingerprint: str, adapter: Any) -> bytes:
    data = item.read_bytes()
    if _fingerprint(item, data, adapter) != fingerprint:
        raise ValueError("图片预检后文件已变化")
    return data


def _payload(item: DocumentImageCandidate, fingerprint: str, adapter: Any) -> dict[str, str]:
    data = _verified_bytes(item, fingerprint, adapter)
    return embedding_input(
        image=data, mime_type=image_mime(item.file_path), text=image_hint(item.heading, item.caption),
    )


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
    settings: Settings | None = None,
    repair_only: bool = False,
    before_batch: ImageGuard | None = None,
    before_write: ImageGuard | None = None,
    on_progress: ImageProgress | None = None,
) -> int:
    """Synchronize a publication, preserving earlier rows on incomplete input or provider failure."""
    plan = plan or await run_storage_io(
        prepare_image_index, data_dir=data_dir, generation=generation, upload_dir=upload_dir, source_id=source_id,
        settings=settings,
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
    if plan.target is None or plan.index is None:
        raise ValueError("无法确认图片预检的发布版本")
    items = list(plan.obsolete.items())
    # Keep each SQL expression bounded, and recheck the lease before every write.
    for start in range(0, len(items), 64):
        await before_write()
        await run_storage_io(plan.index.delete_obsolete, plan.target[2:], dict(items[start:start + 64]))


async def verify_image_plan(
    plan: ImageIndexPlan, *, target: ImageTarget | None = None, dimensions: int | None = None,
) -> bool:
    """Reopen the publication and verify every expected row. True means cleanup is still required."""
    target = target or plan.target
    if target is None or plan.index is None:
        raise ValueError("无法确认图片预检的发布版本")
    return await run_storage_io(
        plan.index.verify, target[2:], dimensions or plan.dimensions, plan.fingerprints,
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
    if plan.index is None or plan.target != target:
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
    index = plan.index

    def merge_batch(rows: list[dict[str, Any]]):
        index.merge(target[2:], dimensions, rows)
        expected = {(row["assets_dir"], row["image_path"]): row["input_fingerprint"] for row in rows}
        index.verify(target[2:], dimensions, expected, batch=True, expected_urls=urls)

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
        nonlocal dimensions, indexed
        changed = await run_storage_io(changed_inputs, batch)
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
            await run_storage_io(merge_batch, rows)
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
                payload = await run_storage_io(_payload, item, plan.fingerprints[key], adapter)
            except (TimeoutError, ConnectionError):
                raise
            except (OSError, ValueError):
                rejected[key] = "ImageFileChanged"
                continue
            entries.append((item, payload))
        if len(entries) < len(group):
            await report_progress()
        if entries:
            async for batch in encode_image_batch(adapter, entries, before_batch):
                await persist(batch)

    if rejected:
        raise ImageIndexError(indexed, len(rejected), next(iter(rejected.values())))
    if not plan.scan.complete:
        raise ImageIndexError(indexed, plan.scan.invalid_paths + plan.scan.missing_files, "IncompleteImageReferences")
    stale = await verify_image_plan(plan, target=target, dimensions=dimensions)
    if stale and not repair_only:
        if before_write:
            await before_write()
        await run_storage_io(index.delete_stale, target[2:], plan.fingerprints)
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
            settings=settings, data_dir=data_dir or settings.effective_data_dir,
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


@query_operation
async def embed_query_vector(
    settings: Settings,
    *,
    text: str = "",
    image_path: str | None = None,
) -> list[float] | None:
    """用 qwen3-vl-embedding 编码纯文、纯图或图文融合查询向量；非多模态模型返回 None。"""
    snapshot = active_query_embedding_snapshot()
    if snapshot is not None:
        if not is_qwen_vl_embedding(snapshot.stock.embedding_model or ""):
            return None
        adapter = snapshot.adapter("embedding")
    else:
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
        # The operation owns its shared adapter, including concurrent text searches.
        if snapshot is None:
            await adapter.close()


def image_index_available(data_dir: str, generation: str | None, settings: Settings | None = None) -> bool:
    """A missing table is different from a completed search with no matches."""
    return store.image_index(settings, data_dir=data_dir, generation=generation).dimensions() is not None


async def search_images(
    data_dir: str,
    query_vector: list[float],
    *,
    source_ids: list[str] | None = None,
    publications_by_source: dict[str, tuple[str, ...]] | None = None,
    top_k: int = DEFAULT_IMAGE_TOP_K,
    generation: str | None | EllipsisType = ...,
    settings: Settings | None = None,
    image_path: str | None = None,
) -> list[ImageSearchHit]:
    """独立图片召回通道（不与文本分块混排），默认返回 Top 3 最相关图片。"""
    if generation is ...:
        generation = getattr(settings, "active_vector_generation", None)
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
