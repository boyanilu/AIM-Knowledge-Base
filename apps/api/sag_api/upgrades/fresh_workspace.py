from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import text

from sag_api.core.paths import sqlite_file_uri
from sag_api.sag.adapters import initialize_workspace
from sag_api.sag.config_builder import build_engine_config
from sag_api.upgrades.active_engine import ActiveEngineStore
from sag_api.upgrades.backup import create_backup, create_sqlite_backup, file_sha256, verify_backup
from sag_api.upgrades.contracts import FreshWorkspacePhase, StorageUpgradeContext, UpgradeReport
from sag_api.upgrades.detector import detect_storage
from sag_api.upgrades.lock import UpgradeLock
from sag_api.upgrades.types import StorageLayout, StorageUpgradeError, StorageVersion

FRESH_WORKSPACE_ID = "fresh-knowledge-workspace"
TARGET_VERSION = "0.8.2"
KNOWLEDGE_TABLES = (
    "messages",
    "threads",
    "agent_bindings",
    "exploration_steps",
    "exploration_sessions",
    "universe_partitions",
    "universe_dirty_sources",
    "universe_overviews",
    "octx_operation_leases",
    "octx_document_bindings",
    "octx_source_bindings",
    "octx_transfers",
    "jobs",
    "documents",
    "octx_installations",
    "octx_releases",
    "octx_assets",
    "agents",
    "sources",
)
FRESH_WORKSPACE_PHASES = tuple(FreshWorkspacePhase)
PRESERVED_METADATA_DIR = "preserved-metadata"


def _metadata_snapshot_is_valid(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        with closing(sqlite3.connect(sqlite_file_uri(path) + "?mode=ro", uri=True)) as database:
            database.execute("SELECT 1 FROM documents LIMIT 1")
            return database.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    except (OSError, sqlite3.Error):
        return False


async def _metadata_file(session_factory: Any) -> Path:
    """Use the actual connection's filename, including for SQLite URI connections."""
    async with session_factory() as session:
        if session.get_bind().dialect.name == "sqlite":
            for _, name, filename in await session.execute(text("PRAGMA database_list")):
                if name == "main" and filename and Path(filename).is_file():
                    return Path(filename).resolve()
    raise StorageUpgradeError(
        "fresh workspace requires a readable local metadata database for backup",
        stage="fresh_backup",
        recoverable=True,
    )


def _preserve_metadata_in_place(
    layout: StorageLayout,
    journal: FreshWorkspaceJournal,
) -> Path:
    if layout.sag_db is None or not layout.sag_db.is_file():
        raise StorageUpgradeError(
            "Windows fresh workspace requires the local metadata database",
            stage="fresh_backup",
            recoverable=True,
            diagnostic_path=journal.path,
        )
    backup_root = journal.path.parent / PRESERVED_METADATA_DIR
    backup_root.mkdir(parents=True, exist_ok=True)
    snapshot = backup_root / "sag.db"
    # An unjournaled file may come from an interrupted copy of an older state.
    draft = backup_root / "sag.db.tmp"
    draft.unlink(missing_ok=True)
    create_sqlite_backup(layout.sag_db, draft)
    if not _metadata_snapshot_is_valid(draft):
        raise StorageUpgradeError(
            "Windows metadata snapshot failed validation",
            stage="fresh_backup",
            recoverable=True,
            diagnostic_path=journal.path,
        )
    os.replace(draft, snapshot)
    return backup_root


@dataclass
class FreshWorkspaceJournal:
    path: Path
    journal_id: str
    phase: FreshWorkspacePhase
    target_engine: Path
    reports: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(cls, path: Path, *, root: Path) -> FreshWorkspaceJournal:
        journal_id = uuid4().hex
        journal = cls(
            path=path,
            journal_id=journal_id,
            phase=FreshWorkspacePhase.TARGET_CREATED,
            target_engine=root / f"engine-{TARGET_VERSION}-fresh-{journal_id}",
        )
        journal._write()
        return journal

    @classmethod
    def load(cls, path: Path) -> FreshWorkspaceJournal:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            target_engine = Path(str(payload["target_engine"])).expanduser().resolve()
            journal = cls(
                path=path,
                journal_id=str(payload["journal_id"]),
                phase=FreshWorkspacePhase(payload["phase"]),
                target_engine=target_engine,
                reports=dict(payload.get("reports", {})),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise StorageUpgradeError(
                "fresh workspace journal is invalid",
                stage="fresh_journal",
                recoverable=True,
                diagnostic_path=path,
            ) from error
        expected = path.parents[2] / f"engine-{TARGET_VERSION}-fresh-{journal.journal_id}"
        if journal.target_engine != expected:
            raise StorageUpgradeError(
                "fresh workspace journal target is invalid",
                stage="fresh_journal",
                recoverable=False,
                diagnostic_path=path,
            )
        return journal

    def advance(self, phase: FreshWorkspacePhase, *, report: Any | None = None) -> None:
        current_index = FRESH_WORKSPACE_PHASES.index(self.phase)
        target_index = FRESH_WORKSPACE_PHASES.index(phase)
        if target_index != current_index + 1:
            raise StorageUpgradeError(
                f"fresh workspace phase must advance exactly once: {self.phase} -> {phase}",
                stage="fresh_journal",
                recoverable=True,
                diagnostic_path=self.path,
            )
        self.phase = phase
        if report is not None:
            self.reports[phase.value] = report
        self._write()

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "journal_id": self.journal_id,
            "phase": self.phase.value,
            "reports": self.reports,
            "target_engine": str(self.target_engine),
        }
        descriptor, temporary = tempfile.mkstemp(
            dir=self.path.parent,
            prefix=f".{self.path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                json.dump(payload, output, ensure_ascii=False, sort_keys=True)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


async def _verify_saved_knowledge(session: Any, snapshot: Path) -> None:
    # A crash may have committed the entire deletion without advancing its journal.
    # A partially cleared or edited workspace must still match the saved records.
    has_rows = False
    matches = True
    try:
        with closing(sqlite3.connect(sqlite_file_uri(snapshot) + "?mode=ro", uri=True)) as copy:
            copy.execute("BEGIN")
            for table in KNOWLEDGE_TABLES:
                sql = f'SELECT * FROM "{table}" ORDER BY rowid'
                saved = copy.execute(sql)
                current = await session.stream(text(sql))
                try:
                    async for batch in current.partitions(128):
                        has_rows = True
                        if saved.fetchmany(len(batch)) != [tuple(row) for row in batch]:
                            matches = False
                            break
                    if saved.fetchone() is not None:
                        matches = False
                finally:
                    await current.close()
                if has_rows and not matches:
                    raise StorageUpgradeError(
                        "metadata changed since backup", stage="fresh_backup", recoverable=True,
                    )
    except sqlite3.Error as error:
        raise StorageUpgradeError(
            "metadata backup is incomplete", stage="fresh_backup", recoverable=True,
        ) from error


async def clear_knowledge_domain(session_factory: Any, *, snapshot: Path) -> dict[str, int]:
    """Verify the saved knowledge before clearing it in one FK-safe transaction."""
    deleted: dict[str, int] = {}
    async with session_factory.begin() as session:
        await session.execute(text("BEGIN IMMEDIATE"))
        await _verify_saved_knowledge(session, snapshot)
        for table in KNOWLEDGE_TABLES:
            result = await session.execute(text(f'DELETE FROM "{table}"'))
            deleted[table] = int(result.rowcount or 0)
    return deleted


class FreshKnowledgeWorkspaceAdapter:
    """Create a clean current engine while preserving account and application settings."""

    async def create(
        self,
        context: StorageUpgradeContext,
        *,
        preserve_legacy_in_place: bool = False,
    ) -> UpgradeReport:
        settings = context.settings
        layout = StorageLayout.from_settings(settings)
        state_root = layout.upgrades / FRESH_WORKSPACE_ID
        journal_path = state_root / "journal.json"
        pointer = ActiveEngineStore(layout.upgrades / "active-engine.json")

        with UpgradeLock(layout.upgrades / "upgrade.lock", timeout=0):
            journal = (
                FreshWorkspaceJournal.load(journal_path)
                if journal_path.is_file()
                else FreshWorkspaceJournal.create(journal_path, root=layout.root)
            )
            self._validate_target(layout, journal)
            if journal.phase in (FreshWorkspacePhase.TARGET_CREATED, FreshWorkspacePhase.BUSINESS_BACKED_UP):
                layout = replace(layout, sag_db=await _metadata_file(context.session_factory))

            if journal.phase is FreshWorkspacePhase.TARGET_CREATED:
                await self._create_target(settings, journal)
            else:
                self._require_current_target(settings, journal)

            if journal.phase is FreshWorkspacePhase.TARGET_CREATED:
                if preserve_legacy_in_place:
                    backup_path = _preserve_metadata_in_place(layout, journal)
                    journal.advance(
                        FreshWorkspacePhase.BUSINESS_BACKED_UP,
                        report={
                            "mode": "preserve_in_place",
                            "metadata_backup": str(backup_path / "sag.db"),
                            "metadata_source": str(layout.sag_db),
                            "metadata_sha256": file_sha256(backup_path / "sag.db"),
                            "preserved_engine": str(layout.engine),
                        },
                    )
                else:
                    backup = create_backup(
                        layout,
                        f"fresh-{journal.journal_id}",
                        source_version="fresh-reset",
                    )
                    journal.advance(
                        FreshWorkspacePhase.BUSINESS_BACKED_UP,
                        report={"manifest": str(backup.manifest_path), "metadata_source": str(layout.sag_db)},
                    )
                    backup_path = backup.backup_root
            else:
                backup_path = self._backup_from_journal(journal)

            if journal.phase is FreshWorkspacePhase.BUSINESS_BACKED_UP:
                snapshot = self._verified_snapshot(layout, journal)
                deleted = await clear_knowledge_domain(context.session_factory, snapshot=snapshot)
                journal.advance(FreshWorkspacePhase.BUSINESS_CLEARED, report=deleted)

            if journal.phase is FreshWorkspacePhase.BUSINESS_CLEARED:
                pointer.activate(layout.engine, journal.target_engine)
                journal.advance(
                    FreshWorkspacePhase.POINTER_ACTIVATED,
                    report={"target_engine": str(journal.target_engine)},
                )

            if journal.phase is FreshWorkspacePhase.POINTER_ACTIVATED:
                pointer.activate(layout.engine, journal.target_engine)
                journal.advance(FreshWorkspacePhase.COMPLETED)

            return UpgradeReport("fresh", journal.path, backup_path)

    @staticmethod
    def _verified_snapshot(layout: StorageLayout, journal: FreshWorkspaceJournal) -> Path:
        report = journal.reports[FreshWorkspacePhase.BUSINESS_BACKED_UP.value]
        if report.get("mode") == "preserve_in_place":
            snapshot = journal.path.parent / PRESERVED_METADATA_DIR / "sag.db"
            checksum = report.get("metadata_sha256")
            valid = report.get("metadata_backup") == str(snapshot)
            if checksum is not None:
                valid = valid and snapshot.is_file() and file_sha256(snapshot) == checksum
        else:
            manifest = verify_backup(layout, f"fresh-{journal.journal_id}", source_version="fresh-reset")
            valid = report.get("manifest") == str(manifest.manifest_path)
            snapshot = manifest.backup_root / "sag.db"
        if (
            not valid
            or report.get("metadata_source", str(layout.sag_db)) != str(layout.sag_db)
            or not _metadata_snapshot_is_valid(snapshot)
        ):
            raise StorageUpgradeError(
                "metadata backup does not match this workspace", stage="fresh_backup", recoverable=True,
                diagnostic_path=journal.path,
            )
        return snapshot

    @staticmethod
    def _validate_target(layout: StorageLayout, journal: FreshWorkspaceJournal) -> None:
        if journal.target_engine.parent != layout.root:
            raise StorageUpgradeError(
                "fresh workspace target must remain below the storage root",
                stage="fresh_target",
                recoverable=False,
                diagnostic_path=journal.path,
            )

    @staticmethod
    def _backup_from_journal(journal: FreshWorkspaceJournal) -> Path:
        report = journal.reports.get(FreshWorkspacePhase.BUSINESS_BACKED_UP.value)
        if isinstance(report, dict) and report.get("mode") == "preserve_in_place":
            snapshot_value = report.get("metadata_backup")
            snapshot = Path(str(snapshot_value)) if snapshot_value else None
            if snapshot is None or not _metadata_snapshot_is_valid(snapshot):
                raise StorageUpgradeError(
                    "Windows metadata snapshot is missing",
                    stage="fresh_backup",
                    recoverable=False,
                    diagnostic_path=journal.path,
                )
            return snapshot.parent
        manifest = report.get("manifest") if isinstance(report, dict) else None
        path = Path(str(manifest)) if manifest else None
        if path is None or not path.is_file():
            raise StorageUpgradeError(
                "fresh workspace backup is missing",
                stage="fresh_backup",
                recoverable=False,
                diagnostic_path=journal.path,
            )
        return path.parent

    @staticmethod
    def _require_current_target(settings, journal: FreshWorkspaceJournal) -> None:
        target_settings = settings.model_copy(update={"data_dir": str(journal.target_engine)})
        target_layout = StorageLayout.from_settings(target_settings)
        probe = detect_storage(target_layout, target_settings)
        if (
            probe.version is not StorageVersion.CURRENT
            or probe.vector_dimensions != {target_settings.effective_embedding_schema_dimensions}
        ):
            raise StorageUpgradeError(
                "fresh workspace target is incomplete",
                stage="fresh_target",
                recoverable=True,
                diagnostic_path=journal.path,
            )

    @staticmethod
    async def _create_target(settings, journal: FreshWorkspaceJournal) -> None:
        if journal.target_engine.exists():
            try:
                FreshKnowledgeWorkspaceAdapter._require_current_target(settings, journal)
                return
            except StorageUpgradeError:
                shutil.rmtree(journal.target_engine)

        target = settings.model_copy(update={"data_dir": str(journal.target_engine)})
        await initialize_workspace(build_engine_config(target))

        try:
            FreshKnowledgeWorkspaceAdapter._require_current_target(settings, journal)
        except StorageUpgradeError as error:
            raise StorageUpgradeError(
                "fresh workspace target did not initialize a current storage schema",
                stage="fresh_target",
                recoverable=True,
                diagnostic_path=journal.path,
            ) from error
