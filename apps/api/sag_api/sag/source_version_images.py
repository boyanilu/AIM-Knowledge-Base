"""Keep the optional image index aligned with the active source version."""

from __future__ import annotations

import asyncio
import math
import sqlite3
import struct
from collections.abc import Iterator
from contextlib import closing
from itertools import chain
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from sag_api.core.config import settings
from sag_api.core.errors import ValidationError
from sag_api.db.models import Document
from sag_api.parsing.mineru_artifacts import assets_dir_for
from sag_api.sag import image_vectors as images

_CACHE = "image-vectors.sqlite3"


def _source_images(source_id: str, publications: dict[str, str], *, vectors: bool) -> Iterator[dict]:
    if not publications:
        return
    table = images._open_image_table(settings.effective_data_dir, settings.active_vector_generation)
    if table is None or table.schema.field("vector").type.list_size != settings.effective_embedding_schema_dimensions:
        return
    document_ids = ", ".join(images._sql_literal(value) for value in publications)
    query = table.search().where(f"source_id = {images._sql_literal(source_id)} AND document_id IN ({document_ids})")
    columns = ["document_id", "image_url", "assets_dir", "image_path"]
    if vectors:
        columns.append("vector")
    for batch in query.select(columns).to_batches(batch_size=128):
        for row in batch.to_pylist():
            publication = parse_qs(urlsplit(row["image_url"] or "").query).get("publication", [None])[0]
            if publication and publications.get(row["document_id"]) == publication:
                yield row


def _capture(root: Path, source_id: str, publications: dict[str, str], vectors: bool) -> bool:
    rows = _source_images(source_id, publications, vectors=vectors)
    first = next(rows, None)
    if first is None:
        return False
    dimensions = settings.effective_embedding_schema_dimensions
    with closing(sqlite3.connect(root / _CACHE)) as cache, cache:
        cache.execute(
            "CREATE TABLE images (doc TEXT, assets TEXT, path TEXT, vector BLOB, PRIMARY KEY(doc, assets, path))"
        )
        for row in chain((first,), rows):
            # Keep keys even without vector data, to verify parked image indexes.
            vector = row.get("vector")
            data = b""
            if vector and len(vector) == dimensions and all(v is not None and math.isfinite(v) for v in vector):
                data = struct.pack(f"<{dimensions}f", *vector)
            cache.execute(
                "INSERT INTO images VALUES (?, ?, ?, ?)",
                (row["document_id"], row["assets_dir"], row["image_path"], data),
            )
    return True


async def capture_images(
    root: Path, source_id: str, documents: list[Document], *, include_vectors: bool = True,
) -> bool:
    if not images.is_image_embedding_enabled(settings):
        return False
    publications = {d.id: d.sag_source_id for d in documents if d.source_id == source_id and d.has_publication}
    return await asyncio.to_thread(_capture, root, source_id, publications, include_vectors)


def _read_cache(path: Path):
    return closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True))


def verify_cached_images(
    root: Path,
    source_id: str,
    documents: list[Document],
    *,
    document_ids: dict[str, str] | None = None,
    required: bool = False,
) -> None:
    """Check the parked image index using only keys, without loading vector payloads."""
    cache = root / _CACHE
    if not images.is_image_embedding_enabled(settings):
        return
    if not cache.is_file():
        if required:
            raise ValidationError("快照缺少图片索引清单")
        return
    with _read_cache(cache) as connection:
        expected = {
            (document_ids.get(doc) if document_ids is not None else doc, assets, path)
            for doc, assets, path in connection.execute("SELECT doc, assets, path FROM images")
        }
    publications = {d.id: d.sag_source_id for d in documents if d.source_id == source_id and d.sag_source_id}
    for row in _source_images(source_id, publications, vectors=False):
        expected.discard((row["document_id"], row["assets_dir"], row["image_path"]))
    if expected:
        raise ValidationError("版本缓存中的图片向量不完整")


def _load_images(
    cache: Path | None, old_id: str, parsed: Path, source_id: str,
) -> tuple[str, dict[tuple[str, str], list[float]]]:
    # Only the restored parser sidecar may supply image paths or captions.
    source_root = (Path(settings.upload_dir) / source_id).resolve()
    if not parsed.resolve().is_relative_to(source_root):
        raise ValidationError("快照解析文件超出当前信源范围")
    if not Path(assets_dir_for(str(parsed))).is_dir():
        return "", {}
    vectors = {}
    if cache is not None and cache.is_file():
        codec = struct.Struct(f"<{settings.effective_embedding_schema_dimensions}f")
        with _read_cache(cache) as connection:
            rows = connection.execute("SELECT assets, path, vector FROM images WHERE doc=?", (old_id,))
            for assets, path, data in rows:
                if len(data) == codec.size:
                    vector = codec.unpack(data)
                    if all(map(math.isfinite, vector)):
                        vectors[assets, path] = list(vector)
    return parsed.read_text(encoding="utf-8"), vectors


async def restore_images(
    root: Path,
    source_id: str,
    document_ids: dict[str, str],
    documents: list[Document],
    parsed_paths: dict[str, str],
    *,
    reuse_vectors: bool,
) -> None:
    """Prepare images for fresh IDs before the source switches to them."""
    if not parsed_paths or not images.is_image_embedding_enabled(settings):
        return
    cache = root / _CACHE if reuse_vectors else None
    by_id = {d.id: d for d in documents if d.source_id == source_id and d.sag_source_id}
    adapter = None
    try:
        for old_id, new_id in document_ids.items():
            if not parsed_paths.get(new_id):
                continue
            parsed = Path(parsed_paths[new_id])
            markdown, cached = await asyncio.to_thread(_load_images, cache, old_id, parsed, source_id)
            if markdown:
                if adapter is None:
                    adapter = images.build_multimodal_embedding_adapter(settings)
                await images.index_document_images(
                    data_dir=settings.effective_data_dir,
                    generation=settings.active_vector_generation,
                    upload_dir=settings.upload_dir,
                    source_id=source_id,
                    document_id=new_id,
                    publication_id=by_id[new_id].sag_source_id,
                    published_parent=parsed.parent,
                    markdown=markdown,
                    cached_vectors=cached,
                    adapter=adapter,
                )
    finally:
        if adapter is not None:
            await adapter.close()
