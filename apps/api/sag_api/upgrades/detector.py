from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from sag_api.core.config import Settings
from sag_api.core.paths import long_path, sqlite_file_uri
from sag_api.sag.adapters import check_workspace_schema
from sag_api.sag.vector_schema import has_relational_content, inspect_lancedb
from sag_api.upgrades.types import StorageLayout, StorageProbe, StorageVersion


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in db.execute(f'PRAGMA table_info("{table}")')}


def _standalone_signature(path: Path) -> tuple[int, int, int] | None:
    if any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        return None
    stat = path.stat()
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _relational_probe(db_path: Path) -> tuple[dict[str, set[str]], str | None]:
    db_path = long_path(db_path).resolve()
    # Even mode=ro creates WAL and SHM files on a cleanly closed WAL database.
    # Immutable reads skip journals and locking, so use them only for a standalone
    # file and reject the result if a writer appeared during the startup probe.
    signature = _standalone_signature(db_path)
    uri = sqlite_file_uri(db_path) + "?mode=ro"
    if signature is not None:
        uri += "&immutable=1"
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True), poolclass=NullPool)
    with engine.connect() as connection:
        connection.exec_driver_sql("BEGIN")
        db = connection.connection.driver_connection
        tables = {str(row[0]) for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        columns = {table: _table_columns(db, table) for table in tables}
        schema_version: str | None = None
        if "sag_schema_meta" in tables:
            row = db.execute("SELECT schema_version FROM sag_schema_meta WHERE id=1").fetchone()
            schema_version = str(row[0]) if row else None
            if "data_source" in tables and "data_source_id" in columns.get("article", set()):
                check_workspace_schema(connection, db_path.parent)
    if signature is not None and _standalone_signature(db_path) != signature:
        raise sqlite3.OperationalError("engine database changed during storage inspection")
    return columns, schema_version


def _vector_tables(lance_path: Path) -> set[str]:
    if not lance_path.is_dir():
        return set()
    # Listing through LanceDB can create a manifest in a legacy workspace.
    return {entry.stem for entry in lance_path.iterdir() if entry.suffix == ".lance" and entry.is_dir()}


def detect_storage(layout: StorageLayout, settings: Settings) -> StorageProbe:
    if settings.sag_vector_provider != "lancedb" or settings.sag_relational_provider not in (
        None,
        "sqlite",
    ):
        return StorageProbe(
            StorageVersion.UNSUPPORTED,
            "legacy storage detection supports only SQLite plus LanceDB",
        )

    if not layout.engine.exists():
        return StorageProbe(StorageVersion.EMPTY, "engine directory does not exist")
    if not layout.engine.is_dir():
        return StorageProbe(StorageVersion.UNKNOWN, "engine path is not a directory")
    if not any(layout.engine.iterdir()):
        return StorageProbe(StorageVersion.EMPTY, "engine directory is empty")

    db_path = layout.engine / "sag.db"
    if not db_path.is_file():
        return StorageProbe(StorageVersion.UNKNOWN, "engine database is missing")
    try:
        columns, schema_version = _relational_probe(db_path)
        lance_path = layout.engine / "lancedb"
        if settings.active_vector_generation:
            from sag_api.sag.vector_generation import generation_name

            lance_path = layout.engine / "vector-generations" / generation_name(settings.active_vector_generation)
        vectors = _vector_tables(lance_path)
        widths: frozenset[int] = frozenset()
        if "sag_schema_meta" in columns:
            widths = inspect_lancedb(
                (str(layout.engine),), settings.active_vector_generation, main_only=True,
            ).dimensions
            if not widths and has_relational_content((str(layout.engine),)):
                raise ValueError("Missing engine vector indexes for existing content")
    except Exception as error:
        return StorageProbe(StorageVersion.UNKNOWN, f"storage cannot be inspected: {error}")

    article_columns = columns.get("article", set())
    if "sag_schema_meta" in columns and "data_source" in columns and "data_source_id" in article_columns:
        return StorageProbe(
            StorageVersion.CURRENT,
            "aimlab-sag schema metadata and current columns are present",
            columns,
            vectors,
            schema_version,
            widths,
        )
    if (
        "source_config" in columns
        and "source_config_id" in article_columns
        and "data_source_id" not in article_columns
        and {"source_chunks", "event_vectors"} <= vectors
    ):
        return StorageProbe(
            StorageVersion.LEGACY_0_7,
            "legacy 0.7 relational and vector contracts are present",
            columns,
            vectors,
            schema_version,
        )
    return StorageProbe(
        StorageVersion.UNKNOWN,
        "storage does not match a supported complete schema",
        columns,
        vectors,
        schema_version,
    )
