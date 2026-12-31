"""Keep the metadata and knowledge databases tied to one isolated edition."""

from contextlib import AsyncExitStack
from pathlib import Path

from aimlab.sag.config import OceanBaseConnectionConfig, RelationalConfig
from aimlab.sag.storage import create_relational_engine
from sqlalchemy import Column, Integer, MetaData, String, Table, inspect, select
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from sag_api.core.config import Settings
from sag_api.sag.config_builder import build_engine_config, build_metadata_config

_SERVER_PROVIDERS = {"dm", "opengauss", "oceanbase", "mysql"}
_BINDING = Table(
    "aim_edition_storage", MetaData(),
    Column("slot", Integer, primary_key=True, autoincrement=False),
    Column("installation", String(32), nullable=False),
    Column("edition_id", String(32), nullable=False),
    Column("purpose", String(16), nullable=False),
)


def _same_database(left: RelationalConfig | OceanBaseConnectionConfig, right: RelationalConfig) -> bool:
    left_db = left.database.upper() if left.provider == "dm" else left.database
    right_db = right.database.upper() if right.provider == "dm" else right.database
    return (
        left.provider == right.provider and left.host.casefold() == right.host.casefold()
        and left.port == right.port and left_db == right_db
    )


def _check_database(
    conn: Connection, installation: str | None, edition_id: str | None, purpose: str, claim: bool,
) -> None:
    inspector = inspect(conn)
    if installation is None:
        if inspector.has_table(_BINDING.name):
            raise RuntimeError("该数据库属于独立版本，请使用对应的版本目录启动。")
        return
    if not inspector.has_table(_BINDING.name):
        # A dedicated edition can claim a new database only. Never add tables
        # to an existing installation on the strength of a connection string.
        if inspector.get_table_names():
            raise RuntimeError("数据库已有数据且没有版本标记，不能自动接管。")
        if not claim:
            return
        _BINDING.create(conn)
        conn.execute(_BINDING.insert().values(
            slot=1, installation=installation, edition_id=edition_id, purpose=purpose,
        ))
    rows = conn.execute(select(_BINDING)).all()
    if rows != [(1, installation, edition_id, purpose)]:
        raise RuntimeError("数据库与独立版本目录或用途不匹配，已停止启动。")


async def check_server_storage(settings: Settings, metadata: AsyncEngine) -> None:
    """Check ownership before migrations, job recovery or engine provisioning."""
    installation = None
    if settings.edition_server_storage:
        installation = (Path(settings.data_dir).parent / ".server-storage").read_text(encoding="ascii").strip()
    pools: dict[str, AsyncEngine] = {}
    if metadata.dialect.name != "sqlite":
        pools["metadata"] = metadata

    # Resolve the configured base, independently of a temporary or active
    # vector generation. The engine manages that generation's own lifecycle.
    async with AsyncExitStack() as stack:
        if settings.sag_relational_provider in _SERVER_PROVIDERS or settings.sag_vector_provider == "oceanbase":
            config = build_engine_config(settings.model_copy(update={"active_vector_generation": None}))
            relational = config.relational
            if relational.provider in _SERVER_PROVIDERS:
                if installation and _same_database(build_metadata_config(settings), relational):
                    raise RuntimeError("独立版本需要分开的元数据库和引擎数据库。")
                knowledge = create_relational_engine(relational)
                stack.push_async_callback(knowledge.dispose)
                pools["knowledge"] = knowledge
            if config.vector.provider == "oceanbase":
                vector = config.vector.connection
                if not _same_database(vector, relational) or vector.user != relational.user:
                    if installation:
                        raise RuntimeError("独立版本的 OceanBase 基础向量表必须与引擎关系表使用同一数据库。")
                    # A non-edition configuration can use a separate vector pool.
                    # Reject a pointer into a database already owned by an edition.
                    external = create_relational_engine(RelationalConfig(**vector.model_dump()))
                    stack.push_async_callback(external.dispose)
                    pools["vector"] = external

        # Inspect both destinations before claiming either one. DM and
        # MySQL-mode OceanBase can commit DDL outside the current transaction.
        for claim in ([False, True] if installation else [False]):
            for purpose, pool in pools.items():
                async with pool.begin() as conn:
                    await conn.run_sync(_check_database, installation, settings.edition_id, purpose, claim)
