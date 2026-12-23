"""Inspect local fixed-width vector columns without provisioning a store."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import lancedb
import pyarrow as pa
from zleap.sag.core.storage.lancedb_store import LanceDBStore

from sag_api.core.config import Settings
from sag_api.sag.config_builder import build_engine_config
from sag_api.sag.image_index_store import IMAGE_TABLE_NAME, _lancedb_dir, image_table_schema
from sag_api.sag.octx_vector_protocol import ROLE_STORAGE

_MAIN_TABLES = {table for table, _ in ROLE_STORAGE.values()}
_CONTENT_TABLES = ("source_chunk", "source_event", "entity", "event_entity", "article", "kb_document")


@dataclass(frozen=True)
class VectorSchema:
    dimensions: frozenset[int]
    populated: bool


def _exists(path: Path) -> bool:
    # Path.exists() can turn an access failure into a false "empty" result.
    try:
        path.stat()
    except FileNotFoundError:
        return False
    return True


def _table_dimensions(name: str, schema: pa.Schema, store: LanceDBStore) -> int:
    fields = ["vector"] if name == IMAGE_TABLE_NAME else [col for table, col in ROLE_STORAGE.values() if table == name]
    widths = {schema.field(field).type.list_size for field in fields}
    if len(widths) != 1:
        raise ValueError("Inconsistent vector column widths")
    width = widths.pop()
    if width <= 0 or width > 8192:
        raise ValueError("Unsupported vector column width")
    # Compare with the contract at the *stored* width. A missing column or a
    # different element type must not be treated as an empty dimension change.
    if name == IMAGE_TABLE_NAME:
        expected = image_table_schema(width)
        # Legacy tables acquire this column lazily on the first merge.
        if "input_fingerprint" not in schema.names:
            expected = expected.remove(expected.get_field_index("input_fingerprint"))
    else:
        expected = store._declared_schema(name, width)
    if any(schema.field(field.name).type != field.type for field in expected):
        raise ValueError("Incompatible vector table schema")
    return width


def inspect_lancedb(data_dirs: tuple[str, ...], generation: str | None) -> VectorSchema:
    """Only open existing namespaces. LanceDB creates __manifest even for list_tables()."""
    widths: set[int] = set()
    populated = False
    for data_dir in data_dirs:
        root = _lancedb_dir(data_dir, generation)
        if not _exists(root):
            continue
        tables = {entry.stem for entry in root.iterdir() if entry.suffix == ".lance"}
        if not tables:
            continue
        main_tables = tables & _MAIN_TABLES
        if main_tables and main_tables != _MAIN_TABLES:
            raise ValueError("Incomplete LanceDB schema")
        if not (root / "__manifest").is_dir() or tables - _MAIN_TABLES - {IMAGE_TABLE_NAME}:
            raise ValueError("Unrecognized LanceDB namespace")
        db = lancedb.connect(str(root))
        declared = LanceDBStore(str(root))
        for name in tables:
            table = db.open_table(name)
            widths.add(_table_dimensions(name, table.schema, declared))
            populated = populated or table.count_rows() > 0
    return VectorSchema(frozenset(widths), populated)


def has_relational_content(data_dirs: tuple[str, ...]) -> bool:
    """Include shadow partitions and legacy rows that have no published application document."""
    for data_dir in data_dirs:
        path = Path(data_dir) / "sag.db"
        if not _exists(path):
            continue
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
            for table in _CONTENT_TABLES:
                if db.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone():
                    return True
    return False


async def prepare_empty_indexes(target: Settings, data_dirs: tuple[str, ...]) -> None:
    """Create and verify every candidate, including a workspace with no Source rows."""
    from sag_api.sag.vector_reset import initialize_empty_schema, verify_published_vectors

    for data_dir in data_dirs:
        if not target.active_vector_generation or _exists(_lancedb_dir(data_dir, target.active_vector_generation)):
            raise ValueError("Expected a fresh vector generation")
        config = build_engine_config(target, overrides={"data_dir": data_dir})
        await initialize_empty_schema(config)
        await verify_published_vectors(config, None, [])
