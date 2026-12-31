"""异步数据库引擎与会话。"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator

from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import Session, sessionmaker

from sag_api.core.config import settings
from sag_api.db.base import Base, CurrentTimestamp, new_id


def _ensure_sqlite_dir(url: str) -> None:
    """SQLite 文件所在目录不存在时先创建。"""
    marker = "sqlite+aiosqlite:///"
    if url.startswith(marker):
        path = url[len(marker) :]
        if path and path not in (":memory:",):
            os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)


def _create_engine() -> AsyncEngine:
    _ensure_sqlite_dir(settings.database_url)
    if settings.metadata_provider:
        from sag_api.sag.config_builder import create_metadata_engine

        return create_metadata_engine(settings)
    if settings.database_tls is not None:
        raise ValueError("SAG_DATABASE_TLS 只适用于 openGauss 或 OceanBase 元数据库")
    return create_async_engine(settings.database_url, echo=False, future=True, pool_pre_ping=True)


engine = _create_engine()

# SQLite：外键约束 + 并发友好（WAL 读写并行，busy_timeout 让写入等待而非立即报锁；
# 30s 上限覆盖 CI 慢盘下知识宇宙重建等跨事务写竞争）
if settings.database_url.startswith("sqlite"):

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()


def _batch_defaults(session: Session, _context, instances) -> None:
    """Allow executemany for new documents and jobs on servers without batch RETURNING."""
    if instances is not None or len(session.new) < 2:
        return
    from sag_api.db.models import Document, Job

    rows = [row for row in session.new if isinstance(row, (Document, Job))]
    if len(rows) < 2:
        return
    # Read the database clock once for the batch. Retain imported timestamps,
    # explicit IDs, revisions and inactive documents, including false and zero.
    now = session.connection().scalar(select(CurrentTimestamp()))
    for row in rows:
        if row.id is None:
            row.id = new_id()
        if row.created_at is None:
            row.created_at = now
        if row.updated_at is None:
            row.updated_at = now
        for column in row.__table__.columns:
            if (
                column.server_default is not None and column.default is not None
                and column.default.is_scalar and getattr(row, column.key) is None
            ):
                setattr(row, column.key, column.default.arg)


def session_factory(pool: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    if pool.dialect.name in {"dm", "mysql"}:
        sync = sessionmaker()
        event.listen(sync, "before_flush", _batch_defaults)
        return async_sessionmaker(pool, expire_on_commit=False, sync_session_class=sync)
    return async_sessionmaker(pool, expire_on_commit=False)


SessionLocal = session_factory(engine)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


# 已存在的表需要补的新列（dev 轻量增量迁移；生产用 Alembic）。
# create_all 只建新表、不改旧表，故对演进列做幂等 ADD COLUMN。
_COLUMN_UPGRADES: dict[str, dict[str, str]] = {
    "agents": {"is_default": "BOOLEAN NOT NULL DEFAULT FALSE"},
    "sources": {
        "hidden": "BOOLEAN NOT NULL DEFAULT FALSE",
        "snapshot_revision": "INTEGER NOT NULL DEFAULT 0",
        "active_snapshot_id": "VARCHAR(32)",
        "snapshot_job_id": "VARCHAR(32)",
    },
    "documents": {
        "snapshot_origin_id": "VARCHAR(32)",
        "progress": "INTEGER NOT NULL DEFAULT 0",
        "processing_stage": "VARCHAR(32)",
        "processed_chunks": "INTEGER",
        "total_chunks": "INTEGER",
        "processed_images": "INTEGER",
        "total_images": "INTEGER",
        "reused_images": "INTEGER",
        "failed_images": "INTEGER",
        "processing_run_id": "VARCHAR(32)",
        "published_operation_id": "VARCHAR(128)",
        "control_revision": "INTEGER NOT NULL DEFAULT 0",
        "token_usage": "BIGINT NOT NULL DEFAULT 0",
        "error_layer": "VARCHAR(16)",
        "error_stage": "VARCHAR(16)",
        "octx_installation_id": "VARCHAR(32)",
        "octx_document_id": "VARCHAR(36)",
        "is_active": "BOOLEAN NOT NULL DEFAULT TRUE",
        "parser_provider": "VARCHAR(16)",
        "mineru_provider": "VARCHAR(16)",
        "mineru_model": "VARCHAR(16)",
        "parser_status": "VARCHAR(16)",
        "fallback_from": "VARCHAR(16)",
        "fallback_reason": "TEXT",
        "extraction_model_json": "JSON",
        "vector_identity_json": "JSON",
    },
    "jobs": {"image_checkpoint_json": "JSON", "claim_revision": "INTEGER NOT NULL DEFAULT 0"},
    "threads": {"archived": "BOOLEAN NOT NULL DEFAULT FALSE"},
    "messages": {
        "asked_by_id": "VARCHAR(32)",
        "run_id": "VARCHAR(32)",
        "request_id": "VARCHAR(64)",
        "reply_to_id": "VARCHAR(32)",
        "run_config_json": "JSON",
        "attachments_json": "JSON",
        "source_scope_json": "JSON",
        "steps_json": "JSON",
        "prompt_preview": "TEXT NOT NULL DEFAULT ''",
        "status": "VARCHAR(16) NOT NULL DEFAULT 'ok'",
        "error_json": "JSON",
    },
    "universe_dirty_sources": {"revision": "INTEGER NOT NULL DEFAULT 1"},
    "universe_partitions": {"sag_source_config_id": "VARCHAR(64)"},
}

# Existing tables also need newly introduced hot-path indexes. Keep these
# idempotent for local/embedded upgrades; production deployments can express
# the same DDL in their migration runner.
_INDEX_UPGRADES = {
    "messages": ("ix_messages_thread_created_id", "ix_messages_run_id"),
    "documents": ("ix_documents_source_sag_source", "ix_documents_source_active_created"),
    "source_snapshots": ("ix_source_snapshots_source_created",),
}


async def _ensure_columns() -> None:
    from sqlalchemy import inspect as sa_inspect

    def _existing(sync_conn, table: str) -> set[str] | None:
        if sync_conn.dialect.name == "mysql":
            columns = sync_conn.scalars(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :table"
            ), {"table": table})
            return set(columns) or None
        insp = sa_inspect(sync_conn)
        if not insp.has_table(table):
            return None
        return {c["name"] for c in insp.get_columns(table)}

    async with engine.begin() as conn:
        for table, cols in _COLUMN_UPGRADES.items():
            existing = await conn.run_sync(_existing, table)
            if existing is None:
                continue
            for col, ddl in cols.items():
                if col not in existing:
                    if conn.dialect.name == "dm":
                        ddl = ddl.replace("BOOLEAN NOT NULL DEFAULT FALSE", "SMALLINT DEFAULT 0 NOT NULL")
                    elif conn.dialect.name == "mysql":
                        # OceanBase fills existing rows with the empty string for
                        # NOT NULL text. An explicit LONGTEXT default fails (1067).
                        if ddl == "TEXT NOT NULL DEFAULT ''":
                            ddl = "LONGTEXT NOT NULL"
                        elif ddl == "TEXT":
                            ddl = "LONGTEXT"
                    await conn.exec_driver_sql(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


async def _ensure_indexes() -> None:
    from sqlalchemy import inspect

    from sag_api.db import models  # noqa: F401
    from sag_api.db.base import Base

    def ensure(sync):
        inspector = inspect(sync)
        for table, names in _INDEX_UPGRADES.items():
            if inspector.has_table(table):
                # SQLAlchemy's MySQL parser skips the LOCAL / BLOCK_SIZE clauses
                # in OceanBase DDL. Check the catalog before trying to add a key.
                existing = None
                if sync.dialect.name == "mysql":
                    existing = set(sync.scalars(text(
                        "SELECT index_name FROM information_schema.statistics "
                        "WHERE table_schema = DATABASE() AND table_name = :table"
                    ), {"table": table}))
                for index in Base.metadata.tables[table].indexes:
                    if index.name in names and (existing is None or index.name not in existing):
                        index.create(sync, checkfirst=existing is None)

    async with engine.begin() as conn:
        await conn.run_sync(ensure)


async def init_db() -> None:
    """开发态建表（生产用 Alembic）。导入 models 以注册到 metadata。"""
    from sag_api.db import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _ensure_columns()
    await _ensure_indexes()


async def dispose_db() -> None:
    await engine.dispose()
