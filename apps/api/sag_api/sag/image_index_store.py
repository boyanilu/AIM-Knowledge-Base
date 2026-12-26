"""Read and atomically merge one document's image vectors in LanceDB."""

from __future__ import annotations

import math
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from filelock import FileLock

IMAGE_TABLE_NAME = "document_images"
IMAGE_BATCH_SIZE = 128
_FINGERPRINT = "input_fingerprint"
_MERGE_KEYS = ["source_id", "document_id", "assets_dir", "image_path", "image_url"]


class ImageIndexSchemaMismatch(ValueError):
    """The image table cannot be interpreted using the current storage contract."""


class ImageIndexDimensionMismatch(ImageIndexSchemaMismatch):
    """The active table cannot accept vectors from this embedding model."""

    def __init__(self, message: str, actual: int | None = None, expected: int | None = None):
        self.actual = actual
        self.expected = expected
        super().__init__(message)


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


def _open_image_table(data_dir: str, generation: str | None = None):
    if not _lancedb_dir(data_dir, generation).exists():
        return None
    db = _open_lancedb(data_dir, generation)
    if IMAGE_TABLE_NAME not in _table_names(db):
        return None
    return db.open_table(IMAGE_TABLE_NAME)


def image_table_schema(dimensions: int):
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
            pa.field(_FINGERPRINT, pa.string()),
        ]
    )


def image_table_dimensions(schema: Any) -> int:
    """Only report a width for a recognized table, including legacy tables."""
    vector = schema.field("vector").type if schema.get_field_index("vector") >= 0 else None
    width = getattr(vector, "list_size", None)
    if width is None or width <= 0:
        raise ImageIndexSchemaMismatch("无法确认图片索引结构")
    for field in image_table_schema(width):
        if field.name == _FINGERPRINT and field.name not in schema.names:
            continue  # Legacy tables gain a fingerprint column on their first merge.
        if schema.get_field_index(field.name) < 0 or schema.field(field.name).type != field.type:
            raise ImageIndexSchemaMismatch("图片索引结构不兼容")
    return width


def _check_dimensions(schema: Any, dimensions: int) -> None:
    actual = image_table_dimensions(schema)
    if actual != dimensions:
        raise ImageIndexDimensionMismatch("图片索引维度不匹配，请使用全部向量重建", actual, dimensions)


def _publication_query(publication_id: str | None) -> str:
    # Keep the same URL encoding as the pre-top-k publication filter in image_vectors.
    return f"publication={quote(publication_id, safe='')}" if publication_id else ""


def _publication_filter(source_id: str, document_id: str, publication_id: str | None) -> str:
    return (
        f"source_id = {_sql_literal(source_id)} AND document_id = {_sql_literal(document_id)} "
        f"AND split_part(image_url, '?', 2) = {_sql_literal(_publication_query(publication_id))}"
    )


def _asset_filter(keys: Iterable[tuple[str, str]]) -> str:
    """Match exact pairs, never a cross product of directories and paths."""
    paths: dict[str, list[str]] = {}
    for assets_dir, path in keys:
        paths.setdefault(assets_dir, []).append(_sql_literal(path))
    clauses = [
        f"(assets_dir = {_sql_literal(directory)} AND image_path IN ({', '.join(names)}))"
        for directory, names in paths.items()
    ]
    return "(" + " OR ".join(clauses) + ")"


def valid_image_vector(vector: object, dimensions: int | None) -> bool:
    if not isinstance(vector, (list, tuple)) or (dimensions is not None and len(vector) != dimensions):
        return False
    try:
        return all(not isinstance(value, bool) and math.isfinite(value) for value in vector) and any(vector)
    except (TypeError, ValueError, OverflowError):
        return False


def _reusable_rows(
    table: Any, scope: str, dimensions: int,
    *, vectors: dict[tuple[str, str], list[float]] | None = None,
) -> tuple[dict[tuple[str, str], tuple[str, str]], int]:
    """Return the fingerprint and URL of each unambiguous key, plus the total scoped row count."""
    if table is None:
        return {}, 0
    _check_dimensions(table.schema, dimensions)
    if _FINGERPRINT not in table.schema.names:
        return {}, 0
    columns = ["assets_dir", "image_path", "image_url", "vector", _FINGERPRINT]
    query = table.search().where(scope).select(columns)
    result = {}
    total = 0
    seen = set()
    for batch in query.to_batches(batch_size=IMAGE_BATCH_SIZE):
        total += batch.num_rows
        for row in batch.to_pylist():
            key = row["assets_dir"], row["image_path"]
            if key in seen:
                # Never choose between conflicting or duplicated rows, even if only one is valid.
                result.pop(key, None)
                if vectors is not None:
                    vectors.pop(key, None)
                continue
            seen.add(key)
            fingerprint = row[_FINGERPRINT]
            if (
                all(key) and row["image_url"] and fingerprint and fingerprint.strip()
                and valid_image_vector(row["vector"], dimensions)
            ):
                result[key] = fingerprint, row["image_url"]
                if vectors is not None:
                    vectors[key] = row["vector"]
    return result, total


def exportable_vectors(
    table: Any, source_id: str, document_id: str, publication_id: str, dimensions: int,
    fingerprints: dict[tuple[str, str], str], urls: dict[tuple[str, str], str],
) -> dict[tuple[str, str], list[float]]:
    """Return only unique rows for assets actually included in this publication's archive."""
    vectors = {}
    current, _ = _reusable_rows(
        table, _publication_filter(source_id, document_id, publication_id), dimensions, vectors=vectors,
    )
    return {
        key: vectors[key] for key, fingerprint in fingerprints.items()
        if current.get(key) == (fingerprint, urls[key])
    }


def _existing_image_table(data_dir: str, generation: str | None):
    # LanceDB 0.34 creates __manifest on connect, even when merely listing local tables.
    root = _lancedb_dir(data_dir, generation)
    if not (root / f"{IMAGE_TABLE_NAME}.lance").is_dir() or not (root / "__manifest").is_dir():
        return None
    return _open_image_table(data_dir, generation)


def check_image_schema(data_dir: str, generation: str | None, dimensions: int) -> None:
    """Check an existing destination before staging any part of a bundle."""
    root = _lancedb_dir(data_dir, generation)
    try:
        (root / f"{IMAGE_TABLE_NAME}.lance").stat()
    except FileNotFoundError:
        return
    table = _existing_image_table(data_dir, generation)
    if table is None:
        raise ImageIndexSchemaMismatch("无法打开图片索引")
    _check_dimensions(table.schema, dimensions)


def reusable_fingerprints(
    data_dir: str,
    generation: str | None,
    source_id: str,
    document_id: str,
    publication_id: str | None,
    dimensions: int,
    *,
    expected_urls: dict[tuple[str, str], str] | None = None,
) -> dict[tuple[str, str], str]:
    """Probe without creating the database, table or fingerprint column."""
    table = _existing_image_table(data_dir, generation)
    current, _ = _reusable_rows(table, _publication_filter(source_id, document_id, publication_id), dimensions)
    return {
        key: fingerprint for key, (fingerprint, url) in current.items()
        if expected_urls is None or expected_urls.get(key) == url
    }


def _writable_table(data_dir: str, generation: str | None, schema: Any):
    db = _open_lancedb(data_dir, generation)
    name = IMAGE_TABLE_NAME
    dimensions = schema.field("vector").type.list_size
    if name in _table_names(db):
        table = db.open_table(name)
        _check_dimensions(table.schema, dimensions)
        if _FINGERPRINT in table.schema.names:
            return table

    # Concurrent exist_ok creates can commit two Overwrite transactions. Serialize
    # only schema changes across workers and recheck after taking the lock.
    lock = _lancedb_dir(data_dir, generation) / f".{name}.lock"
    with FileLock(lock, timeout=30):
        if name not in _table_names(db):
            return db.create_table(name, schema=schema)
        table = db.open_table(name)
        _check_dimensions(table.schema, dimensions)
        if _FINGERPRINT not in table.schema.names:
            table.add_columns(schema.field(_FINGERPRINT))
        return table


def merge_image_rows(
    data_dir: str,
    generation: str | None,
    source_id: str,
    document_id: str,
    publication_id: str | None,
    dimensions: int,
    rows: list[dict[str, Any]],
    *,
    replace: bool,
    keep: dict[tuple[str, str], str] | None = None,
    table: Any = None,
) -> Any:
    """Patch or synchronize one publication. Reuse the returned table within this write plan."""
    import pyarrow as pa

    if not rows and not replace:
        return
    scope = _publication_filter(source_id, document_id, publication_id)
    if replace and keep:
        table = _open_image_table(data_dir, generation)
        current, total = _reusable_rows(table, scope, dimensions)
        if any(key not in current or current[key][0] != fingerprint for key, fingerprint in keep.items()):
            raise RuntimeError("待保留的图片向量已变化")
        if not rows and total == len(keep):
            return
        # Exclude the exact stored URLs so a partial repair never rewrites reusable vectors.
        urls = ", ".join(_sql_literal(current[key][1]) for key in keep)
        scope += f" AND image_url NOT IN ({urls})"
    if not rows:
        if table is None:
            table = _open_image_table(data_dir, generation)
        if table is not None:
            table.delete(scope)
        return

    keys = set(keep or {})
    for row in rows:
        key = row.get("assets_dir"), row.get("image_path")
        if (
            not all(key) or key in keys
            or row.get("source_id") != source_id or row.get("document_id") != document_id
            or not row.get("image_url") or row["image_url"].partition("?")[2] != _publication_query(publication_id)
        ):
            raise ValueError("图片索引记录重复或与当前文档不匹配")
        keys.add(key)

    schema = image_table_schema(dimensions)
    if sys.platform == "win32" and pa.default_memory_pool().backend_name == "mimalloc":
        # Windows PyArrow can crash in from_pylist when short-lived workers
        # hand buffers to LanceDB. Keep the allocator local to this batch.
        pool = pa.system_memory_pool()
        data = pa.Table.from_arrays(
            [
                pa.array([row.get(field.name) for row in rows], type=field.type, memory_pool=pool)
                for field in schema
            ],
            schema=schema,
        )
    else:
        data = pa.Table.from_pylist(rows, schema=schema)
    if not all(valid_image_vector(vector.as_py(), dimensions) for vector in data["vector"]):
        raise ValueError("图片向量无效")
    if table is None:
        table = _writable_table(data_dir, generation, schema)
    merge = table.merge_insert(_MERGE_KEYS).when_matched_update_all().when_not_matched_insert_all()
    if replace:
        merge = merge.when_not_matched_by_source_delete(scope)
    merge.execute(data)
    return table


def verify_image_rows(
    data_dir: str,
    generation: str | None,
    source_id: str,
    document_id: str,
    publication_id: str | None,
    dimensions: int | None,
    expected: dict[tuple[str, str], str],
    *,
    expected_urls: dict[tuple[str, str], str] | None = None,
    batch_table: Any = None,
) -> bool:
    """Verify a just-written batch or re-open the full publication. Report extra rows for cleanup."""
    scope = _publication_filter(source_id, document_id, publication_id)
    try:
        if batch_table is None:
            table = _existing_image_table(data_dir, generation)
        else:
            if not expected:
                return False
            table = batch_table
            scope += f" AND {_asset_filter(expected)}"
        if not expected:
            return table is not None and table.count_rows(scope) > 0
        if dimensions is None:
            raise ImageIndexDimensionMismatch("无法确认图片向量维度")
        current, total = _reusable_rows(table, scope, dimensions)
    except (ImageIndexSchemaMismatch, TimeoutError, ConnectionError):
        raise
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
        if getattr(error, "retryable", False):
            raise
        raise RuntimeError("图片向量索引读取失败") from None
    for key, fingerprint in expected.items():
        if (
            key not in current or current[key][0] != fingerprint
            or (expected_urls is not None and current[key][1] != expected_urls.get(key))
        ):
            raise RuntimeError("图片向量索引回读校验失败")
    return total > len(expected)


def delete_obsolete_image_rows(
    data_dir: str,
    generation: str | None,
    source_id: str,
    document_id: str,
    publication_id: str | None,
    obsolete: dict[tuple[str, str], str],
) -> None:
    """An incomplete scan never authorizes a sweep. Match each old fingerprint on its original asset."""
    if not obsolete:
        return
    table = _existing_image_table(data_dir, generation)
    if table is None or _FINGERPRINT not in table.schema.names:
        return
    scope = _publication_filter(source_id, document_id, publication_id)
    matches = " OR ".join(
        f"(assets_dir = {_sql_literal(directory)} AND image_path = {_sql_literal(path)} "
        f"AND {_FINGERPRINT} = {_sql_literal(fingerprint)})"
        for (directory, path), fingerprint in obsolete.items()
    )
    table.delete(f"{scope} AND ({matches})")


def delete_stale_image_rows(
    data_dir: str,
    generation: str | None,
    source_id: str,
    document_id: str,
    publication_id: str | None,
    keep: dict[tuple[str, str], str],
) -> None:
    """Prune only the verified publication. Other versions can still back snapshots."""
    table = _open_image_table(data_dir, generation)
    if table is None:
        raise RuntimeError("图片向量索引已变化")
    scope = _publication_filter(source_id, document_id, publication_id)
    if keep:
        scope += f" AND (assets_dir IS NULL OR image_path IS NULL OR NOT {_asset_filter(keep)})"
    table.delete(scope)
