from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from sag_api.upgrades import detector
from sag_api.upgrades.backup import create_backup, create_sqlite_backup
from sag_api.upgrades.detector import _relational_probe
from sag_api.upgrades.fresh_workspace import _metadata_snapshot_is_valid
from sag_api.upgrades.types import StorageLayout


def test_probe_sees_committed_wal_without_checkpointing_or_reading_uncommitted_changes(tmp_path: Path) -> None:
    path = tmp_path / "sag.db"
    wal = tmp_path / "sag.db-wal"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE sag_schema_meta (id INTEGER PRIMARY KEY, schema_version TEXT)")
        writer.execute("INSERT INTO sag_schema_meta VALUES (1, 'previous')")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        writer.execute("UPDATE sag_schema_meta SET schema_version='current'")
        writer.commit()
        writer.execute("UPDATE sag_schema_meta SET schema_version='pending'")
        before = path.read_bytes(), wal.read_bytes()
        assert _relational_probe(path)[1] == "current"
        assert (path.read_bytes(), wal.read_bytes()) == before


def test_probe_rejects_stale_schema_if_a_writer_arrives_during_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "sag.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE documents (id INTEGER)")
    read_columns = detector._table_columns

    def add_table(db: sqlite3.Connection, table: str) -> set[str]:
        columns = read_columns(db, table)
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("CREATE TABLE changes (id INTEGER)")
        return columns

    monkeypatch.setattr(detector, "_table_columns", add_table)
    with pytest.raises(sqlite3.OperationalError, match="changed during storage inspection"):
        _relational_probe(path)


def test_storage_probe_and_backup_treat_uri_characters_as_filename_data(tmp_path: Path) -> None:
    root = tmp_path / "知识库#1 %20"
    root.mkdir()
    original, snapshot = root / "sag.db", root / "backup.db"
    with closing(sqlite3.connect(original)) as db:
        db.execute("CREATE TABLE documents AS SELECT 42 AS id")

    assert _relational_probe(original)[0] == {"documents": {"id"}}
    create_sqlite_backup(original, snapshot)
    with closing(sqlite3.connect(snapshot)) as db:
        assert db.execute("SELECT id FROM documents").fetchall() == [(42,)]
    assert _metadata_snapshot_is_valid(snapshot)
    snapshot.write_bytes(b"invalid database")
    assert not _metadata_snapshot_is_valid(snapshot)
    assert not (tmp_path / "知识库").exists()


def test_backup_copies_octx_payload_without_windows_restricted_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = tmp_path / "engine"
    artifact = engine / "octx" / "releases" / "asset" / "1.0.0" / "package.octx"
    artifact.parent.mkdir(parents=True)
    artifact.write_bytes(b"existing-package")
    layout = StorageLayout(
        root=tmp_path,
        engine=engine,
        sag_db=None,
        upgrades=tmp_path / ".storage-upgrades",
        backups=tmp_path / ".storage-upgrades" / "backups",
        staging=tmp_path / ".storage-upgrades" / "staging",
    )
    original_copystat = shutil.copystat

    def reject_octx_metadata(source, destination, *, follow_symlinks=True):
        if Path(source).suffix == ".octx":
            raise PermissionError(5, "Access is denied", destination)
        return original_copystat(source, destination, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(shutil, "copystat", reject_octx_metadata)

    backup = create_backup(layout, "migration", source_version="0.7.1")

    assert (backup.engine_path / artifact.relative_to(engine)).read_bytes() == b"existing-package"


def test_backup_skips_transient_octx_staging_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = tmp_path / "engine"
    release = engine / "octx" / "releases" / "asset" / "1.0.0" / "package.octx"
    workspace = engine / "octx" / "workspaces" / "source" / ".octx" / "state.json"
    transient = engine / "octx" / "staging" / "transfer" / "export-1" / "workspace" / "document.md"
    for path, payload in (
        (release, b"existing-package"),
        (workspace, b"persistent-state"),
        (transient, b"temporary-export"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    layout = StorageLayout(
        root=tmp_path,
        engine=engine,
        sag_db=None,
        upgrades=tmp_path / ".storage-upgrades",
        backups=tmp_path / ".storage-upgrades" / "backups",
        staging=tmp_path / ".storage-upgrades" / "staging",
    )
    original_copyfile = shutil.copyfile

    def reject_transient_staging(source, destination, *, follow_symlinks=True):
        if Path(source).is_relative_to(engine / "octx" / "staging"):
            raise FileNotFoundError(2, "No such file or directory", destination)
        return original_copyfile(source, destination, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(shutil, "copyfile", reject_transient_staging)

    backup = create_backup(layout, "migration", source_version="0.7.1")

    assert (backup.engine_path / release.relative_to(engine)).read_bytes() == b"existing-package"
    assert (backup.engine_path / workspace.relative_to(engine)).read_bytes() == b"persistent-state"
    assert not (backup.engine_path / "octx" / "staging").exists()
