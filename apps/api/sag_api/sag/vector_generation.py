"""Physical vector destinations. The relational connection is shared by every generation."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from uuid import UUID

from aimlab.sag.config import ElasticsearchVectorConfig
from aimlab.sag.core.adapters import defaults, registry
from aimlab.sag.core.storage.index_schemas import INDEX_SCHEMAS, MODE_INDEX_NAMES
from aimlab.sag.core.storage.runtime import SqlRuntime
from sqlalchemy import text


def generation_name(generation: str) -> str:
    return "aim_vectors_" + UUID(generation).hex


class GenerationElasticsearchConfig(ElasticsearchVectorConfig):
    namespace: str


class _GenerationESClient:
    """Translate index names below repository routing and above the official ES client."""

    def __init__(self, raw, namespace: str):
        self.raw = raw
        self.namespace = namespace

    def physical(self, index: str) -> str:
        if index not in INDEX_SCHEMAS:
            raise ValueError(f"Unknown SAG index {index!r}")
        return f"{self.namespace}-{index}"

    async def schema_index_names(self):
        return frozenset([name for name in INDEX_SCHEMAS if await self.index_exists(name)])

    async def index_exists(self, index):
        return await self.raw.index_exists(self.physical(index))

    async def get_mapping(self, index):
        return await self.raw.get_mapping(self.physical(index))

    def _mapping_properties(self, index, dimensions):
        return self.raw._mapping_properties(index, dimensions)

    async def validate_declared_index(self, index, dimensions=None):
        # Run the engine's actual logical schema contract with generation-scoped I/O.
        await type(self.raw).validate_declared_index(self, index, dimensions)

    async def create_declared_index(self, index, dimensions):
        physical = self.physical(index)
        if not await self.raw.index_exists(physical):
            await self.raw.create_index(
                physical, mappings={"properties": self.raw._mapping_properties(index, dimensions)}
            )
        await self.validate_declared_index(index, dimensions)

    async def search(self, index, **kwargs):
        return await self.raw.search(index=self.physical(index), **kwargs)

    async def vector_search(self, index, **kwargs):
        return await self.raw.vector_search(index=self.physical(index), **kwargs)

    async def delete_document(self, index, record_id, **kwargs):
        return await self.raw.delete_document(self.physical(index), record_id, **kwargs)

    async def bulk_index(self, index, documents, **kwargs):
        return await self.raw.bulk_index(self.physical(index), documents, **kwargs)

    async def refresh_indexes(self, indices):
        await self.raw.refresh_indexes([self.physical(index) for index in indices])

    async def fetch_vector_fields(self, index, ids, fields):
        response = await self.search(index, query={"ids": {"values": ids}}, size=len(ids), return_full_response=True)
        return {hit["id"]: {field: hit["source"].get(field) for field in fields} for hit in response.get("hits", ())}

    async def ping(self):
        return await self.raw.ping()

    async def close(self):
        await self.raw.close()


class _GenerationESStore(defaults.ESVectorStore):
    def _raw(self):
        if self._client is None:
            raw = super()._raw()
            self._client = _GenerationESClient(raw, self._config.namespace)
        return self._client


def _es_factory(**kwargs):
    cls = (
        _GenerationESStore
        if isinstance(kwargs.get("config"), GenerationElasticsearchConfig)
        else defaults.ESVectorStore
    )
    return cls(**kwargs)


def install_es_generation_store():
    registry.register("vector", "es", _es_factory)


def _check_generation_database(base, name):
    # Guard the original vector database and the knowledge/relational database independently.
    if name in {base.vector.connection.database, getattr(base.relational, "database", None)}:
        raise ValueError("The generation database must be separate from the configured storage")


async def prepare_sql_destination(base, target):
    """Create the generation database before connecting the target vector adapter."""
    provider = base.vector.provider
    if provider not in {"pgvector", "oceanbase"}:
        return
    name = target.vector.connection.database
    _check_generation_database(base, name)
    runtime = SqlRuntime(base.vector.connection)
    try:
        async with runtime.engine().connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            if provider == "pgvector":
                exists = await conn.scalar(text("SELECT 1 FROM pg_database WHERE datname=:name"), {"name": name})
                if not exists:
                    await conn.exec_driver_sql(f'CREATE DATABASE "{name}"')
            else:
                await conn.exec_driver_sql(f"CREATE DATABASE IF NOT EXISTS `{name}`")
    finally:
        await runtime.close()


async def discard_destination(base, generation: str | None, data_dirs):
    name = generation_name(generation) if generation is not None else None
    provider = base.vector.provider
    if provider == "lancedb":
        for data_dir in set(data_dirs):
            if name is None:
                root = Path(data_dir).resolve()
                target = root / "lancedb"
            else:
                root = Path(data_dir).resolve() / "vector-generations"
                target = root / name
            if target.exists():
                if target.resolve().parent != root or target.is_symlink():
                    raise ValueError("Unexpected vector generation directory")
                await asyncio.to_thread(shutil.rmtree, target)
        return
    if provider == "elasticsearch":
        store = defaults.ESVectorStore(config=base.vector)
        try:
            raw = store._raw()
            for index in MODE_INDEX_NAMES["normal"]:
                physical = f"{name}-{index}" if name else index
                if await raw.index_exists(physical):
                    await raw.delete_index(physical)
        finally:
            await store.close()
        return
    if name is None:
        runtime = SqlRuntime(base.vector.connection)
        try:
            async with runtime.engine().connect() as conn:
                conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                if provider in {"pgvector", "oceanbase"}:
                    quote = '"' if provider == "pgvector" else "`"
                    for index in MODE_INDEX_NAMES["normal"]:
                        await conn.exec_driver_sql(f"DROP TABLE IF EXISTS {quote}{index}{quote}")
                    if provider == "pgvector":
                        await conn.exec_driver_sql('DROP TABLE IF EXISTS "document_images"')
        finally:
            await runtime.close()
        return
    _check_generation_database(base, name)
    runtime = SqlRuntime(base.vector.connection)
    try:
        async with runtime.engine().connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            if provider == "pgvector":
                await conn.exec_driver_sql(f'DROP DATABASE IF EXISTS "{name}"')
            elif provider == "oceanbase":
                await conn.exec_driver_sql(f"DROP DATABASE IF EXISTS `{name}`")
    finally:
        await runtime.close()
