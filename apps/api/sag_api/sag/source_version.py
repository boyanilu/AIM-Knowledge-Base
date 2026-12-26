"""Native, local source versions, restricted to the caller's published inputs.

The immutable SQLite file is never a live engine. Materialization builds a new
partition in the configured store and returns its input IDs only after the
relational graph and its vector records are both available. The business
transaction chooses when to expose that partition.
"""

from __future__ import annotations

import re
import struct
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite
import orjson
from aimlab.sag.core.storage.repositories.bundle import build_repository_bundle
from aimlab.sag.db.models import (
    Article,
    ArticleSection,
    DataSource,
    Entity,
    EntityType,
    EventEntity,
    SAGDataSourceManifest,
    SAGSourceManifest,
    SourceChunk,
    SourceEvent,
)
from aimlab.sag.modules.extract.saver import EventSaver
from sqlalchemy import DateTime, Numeric, String, and_, bindparam, delete, func, insert, inspect, or_, select, update
from sqlalchemy.orm import aliased, selectinload

from sag_api.core.paths import long_path, sqlite_file_uri
from sag_api.db.models import Document, Source
from sag_api.sag.engine_manager import EngineManager
from sag_api.sag.octx_vector_protocol import ROLE_STORAGE
from sag_api.sag.octx_vector_rebuilder import _effective_reuse_batch_size, rebuild_vectors
from sag_api.sag.source_version_vectors import OPTIONAL_HEADING, vector_batch
from sag_api.sag.vector_reset import _CheckedEmbedding, published_queries

_FILE = "graph.sqlite3"
_BATCH = 384
_TABLES = {
    "articles": Article,
    "sections": ArticleSection,
    "chunks": SourceChunk,
    "events": SourceEvent,
    "types": EntityType,
    "entities": Entity,
    "event_entities": EventEntity,
}
_TARGETS = {
    "source_id": "articles", "article_id": "articles", "entity_type_id": "types",
    "chunk_id": "chunks", "event_id": "events", "entity_id": "entities", "parent_id": "events",
}
_ROLES = {
    "chunks": ("chunk.content", "chunk.heading"),
    "events": ("event.title", "event.content"),
    "entities": ("entity.name",),
    "event_entities": ("event_entity.relation",),
}
Inputs = dict[str, tuple[int, int]]


def _queries(partition: str, inputs: Inputs) -> dict[str, Any]:
    """Select only current generations, including legacy generation-less imports."""
    queries = published_queries(partition, list(inputs))
    queries["events"] = queries["events"].where(SourceEvent.not_deleted())
    links = queries["event_entities"].where(SourceEvent.not_deleted())
    queries["event_entities"] = links
    entities = select(Entity).where(
        Entity.data_source_id == partition, Entity.id.in_(links.with_only_columns(EventEntity.entity_id))
    )
    queries["entities"] = entities
    queries["types"] = select(EntityType).where(
        EntityType.id.in_(entities.with_only_columns(Entity.entity_type_id)),
        or_(EntityType.data_source_id == partition, EntityType.data_source_id.is_(None)),
    )
    manifest = SAGSourceManifest
    selected = bindparam("articles", value=list(inputs), expanding=True, literal_execute=True, type_=String())
    generation = and_(manifest.data_source_id == partition, manifest.source_id == Article.id)
    articles = select(Article).outerjoin(manifest, generation).where(
        Article.id.in_(selected),
        Article.data_source_id == partition,
        or_(
            manifest.source_id.is_(None),
            and_(manifest.status == "ready", manifest.active_generation_id.is_not(None)),
        ),
    )
    queries["articles"] = articles
    queries["sections"] = select(ArticleSection).outerjoin(
        manifest, and_(manifest.data_source_id == partition, manifest.source_id == ArticleSection.article_id)
    ).where(
        ArticleSection.article_id.in_(selected),
        or_(
            and_(manifest.source_id.is_(None), ArticleSection.generation_id.is_(None)),
            and_(manifest.status == "ready", ArticleSection.generation_id == manifest.active_generation_id),
        ),
    )
    return queries


async def _check_inputs(session, partition: str, inputs: Inputs, queries: dict[str, Any]) -> None:
    active = select(DataSource.id).outerjoin(
        SAGDataSourceManifest, SAGDataSourceManifest.data_source_id == DataSource.id,
    ).where(
        DataSource.id == partition,
        or_(SAGDataSourceManifest.data_source_id.is_(None), SAGDataSourceManifest.active.is_(True)),
    )
    if not inputs or not await session.scalar(active):
        raise ValueError("Source version has no active inputs")
    articles = await session.scalars(queries["articles"].with_only_columns(Article.id))
    if set(articles) != inputs.keys():
        raise ValueError("Source version is missing published articles")
    for i, kind in enumerate(("chunks", "events")):
        model = _TABLES[kind]
        query = queries[kind].with_only_columns(model.source_id, func.count()).group_by(model.source_id)
        counts = dict((await session.execute(query)).all())
        if any(counts.get(key, 0) != expected[i] for key, expected in inputs.items()):
            raise ValueError(f"Source version has incomplete {kind}")


async def _capture_vectors(db, vector, partition: str, dimensions: int) -> bool:
    # The graph has already committed. Roll back just this transaction if any
    # required vector is absent, so the version never advertises partial reuse.
    for kind, roles in _ROLES.items():
        size = _effective_reuse_batch_size(1024, dimensions=dimensions, role_count=len(roles))
        async with db.execute("SELECT id FROM graph WHERE kind=?", (kind,)) as cursor:
            while batch := await cursor.fetchmany(size):
                ids = [item[0] for item in batch]
                values = await vector_batch(vector, roles, ids, partition, dimensions=dimensions)
                if values is None:
                    await db.rollback()
                    return False
                await db.executemany("INSERT INTO vectors VALUES (?, ?, ?)", values)
    return True


async def _copy_graph(db, session, queries) -> dict[str, int]:
    # Keep only keys in memory. A broken edge into a previous generation or
    # another source must fail the save, before the version can be selected.
    keys = {kind: set() for kind in _TABLES}
    parents = set()
    for kind, model in _TABLES.items():
        query = queries[kind].with_only_columns(*model.__table__.c)
        if kind == "articles":
            query = query.add_columns(SAGSourceManifest.active_generation_id)
        if kind == "events":
            parent = aliased(SourceEvent)
            query = query.outerjoin(parent, and_(
                parent.id == SourceEvent.parent_id, parent.data_source_id == SourceEvent.data_source_id,
            )).add_columns(parent.source_id.label("parent_source"))
        records = await session.stream(query.execution_options(yield_per=_BATCH))
        async for batch in records.mappings().partitions(_BATCH):
            encoded = []
            for row in batch:
                item = dict(row)
                keys[kind].add(item["id"])
                if kind == "articles":
                    active = item.pop("active_generation_id")
                    generation = ((item.get("extra_data") or {}).get("sag_pipeline") or {}).get("generation_id")
                    if generation and generation != active:
                        raise ValueError("Source version article has an unpublished generation")
                if kind in {"chunks", "events"}:
                    if item.get("conversation_id") or item.get("article_id") not in (None, item["source_id"]):
                        raise ValueError("Unexpected source version input binding")
                if kind == "events":
                    # An imported parent can be in an excluded article. Keep
                    # the selected child as a root without importing its parent.
                    parent_source = item.pop("parent_source")
                    if parent_source and parent_source not in keys["articles"]:
                        item.update(parent_id=None, level=0)
                if kind == "chunks" and item.get("generation_id"):
                    if any(key not in keys["sections"] for key in item.get("references") or ()):
                        raise ValueError("Source version has a dangling section reference")
                for field, target in _TARGETS.items():
                    if (value := item.get(field)) is None:
                        continue
                    if field == "parent_id":
                        parents.add(value)
                    elif value not in keys[target]:
                        raise ValueError(f"Source version has a dangling {target} reference")
                encoded.append((kind, item["id"], orjson.dumps(item, default=str)))
            await db.executemany("INSERT INTO graph VALUES (?, ?, ?)", encoded)
    if not parents <= keys["events"]:
        raise ValueError("Source version has a dangling parent reference")
    return {kind: len(ids) for kind, ids in keys.items()}


async def capture(
    manager: EngineManager, source: Source, documents: list[Document], directory: Path, *, include_vectors: bool,
) -> bool:
    """Save immutable published content, without copying runtime configuration or operation history."""
    inputs = {
        doc.sag_source_id: (doc.chunk_count, doc.event_count) for doc in documents
        if doc.sag_source_id and doc.source_id == source.id and doc.has_publication
    }
    if not inputs or len(inputs) != len(documents):
        raise ValueError("Invalid or duplicate source version inputs")
    partition = source.sag_source_config_id
    queries = _queries(partition, inputs)
    path = long_path(directory / _FILE)
    path.touch(mode=0o600, exist_ok=False)
    async with manager.maintenance(partition, source=source) as engine, aiosqlite.connect(path) as db:
        await db.executescript("""
            CREATE TABLE graph(kind TEXT, id TEXT, record BLOB NOT NULL, PRIMARY KEY(kind,id)) WITHOUT ROWID;
            CREATE TABLE vectors(role TEXT, id TEXT, data BLOB NOT NULL, PRIMARY KEY(role,id)) WITHOUT ROWID;
            CREATE TABLE manifest(data BLOB NOT NULL);
        """)
        async with engine.resources.relational.session_factory()() as session:
            await _check_inputs(session, partition, inputs, queries)
            counts = await _copy_graph(db, session, queries)
        await db.commit()
        dimensions = manager.settings.effective_embedding_schema_dimensions
        stored = include_vectors and await _capture_vectors(db, engine.resources.vector, partition, dimensions)
        manifest = {
            "format": 1, "source_id": source.id, "inputs": inputs, "counts": counts,
            "dimensions": dimensions if stored else None,
        }
        await db.execute("INSERT INTO manifest VALUES (?)", (orjson.dumps(manifest),))
        await db.commit()
    return stored


def _references(value: Any, ids: dict[str, dict[str, str]]) -> Any:
    if isinstance(value, list):
        return [_references(item, ids) for item in value]
    if isinstance(value, dict):
        return {key: _references(item, ids) for key, item in value.items()}
    if isinstance(value, str):
        return ids["sections"].get(value, ids["chunks"].get(value, value))
    return value


def _materialized_row(kind, encoded, ids, partition):
    row = orjson.loads(encoded)
    for column in _TABLES[kind].__table__.c:
        value = row[column.name]
        if value is not None:
            if isinstance(column.type, DateTime):
                row[column.name] = datetime.fromisoformat(value)
            elif isinstance(column.type, Numeric):
                row[column.name] = Decimal(value)
    row["id"] = ids[kind][row["id"]]
    if "data_source_id" in row:
        row["data_source_id"] = partition
    if "generation_id" in row:
        # The new articles are complete, unmanaged publications. Copying an
        # old generation without its operation ledger would hide them in SAG.
        row["generation_id"] = None
    if kind == "articles":
        pipeline = (row.get("extra_data") or {}).get("sag_pipeline")
        if isinstance(pipeline, dict):
            pipeline["generation_id"] = None
    if kind == "types" and not row.get("article_id"):
        # A global definition must never become another workspace default.
        row.update(scope="source", is_default=False)
    if kind in {"chunks", "events"}:
        if row.get("conversation_id") or row.get("article_id") not in (None, row["source_id"]):
            raise ValueError("Unexpected source version input binding")
        row["references"] = _references(row.get("references"), ids)
    for field, target in _TARGETS.items():
        if row.get(field) is not None:
            row[field] = ids[target][row[field]]
    return row


async def _restore_graph(db, session, source, partition, counts):
    ids = {kind: {} for kind in _TABLES}
    async with db.execute("SELECT kind, id FROM graph") as cursor:
        while batch := await cursor.fetchmany(2048):
            for kind, key in batch:
                ids[kind][key] = str(uuid4())
    if {kind: len(mapping) for kind, mapping in ids.items()} != counts:
        raise ValueError("Incomplete source version graph")

    # Reserve by INSERT, not by opening a slot that implicitly creates the
    # partition. An occupied ID is never an invitation to append or replace.
    await session.execute(insert(DataSource.__table__), {"id": partition, "name": source.name[:100]})
    for kind, model in _TABLES.items():
        parents = []
        async with db.execute("SELECT record FROM graph WHERE kind=?", (kind,)) as cursor:
            while batch := await cursor.fetchmany(_BATCH):
                rows = [_materialized_row(kind, item[0], ids, partition) for item in batch]
                if kind == "events":
                    for row in rows:
                        if row.get("parent_id"):
                            parents.append({"child": row["id"], "parent": row["parent_id"]})
                            row["parent_id"] = None
                await session.execute(insert(model.__table__), rows)
        # A child may occur before its parent or in a different batch.
        if parents:
            await session.execute(
                update(SourceEvent.__table__).where(SourceEvent.id == bindparam("child"))
                .values(parent_id=bindparam("parent"), updated_time=SourceEvent.updated_time), parents,
            )
    return ids


def _vector_reader(db, ids, dimensions: int):
    unpack = struct.Struct(f"<{dimensions}f")
    originals = {}
    for kind, roles in _ROLES.items():
        reverse = {new: old for old, new in ids[kind].items()}
        originals.update(dict.fromkeys(roles, reverse))

    async def read(role, records):
        keys = [originals[role][record.id] for record in records]
        args = ",".join("?" for _ in keys)
        rows = dict(await db.execute_fetchall(
            f"SELECT id,data FROM vectors WHERE role=? AND id IN ({args})", (role, *keys),
        ))
        if len(rows) != len(keys):
            raise ValueError("Missing source version vectors")
        return [None if role == OPTIONAL_HEADING and not rows[key] else list(unpack.unpack(rows[key])) for key in keys]

    return read


async def _verify_vectors(session, vector, partition, queries) -> dict[str, int]:
    # Project keys and routing, not the vectors themselves. A count alone can't
    # distinguish a lost input from stale records elsewhere in the partition.
    counts = dict.fromkeys(_ROLES, 0)
    for kind, roles in _ROLES.items():
        query = queries[kind].with_only_columns(_TABLES[kind].id)
        keys = await session.stream_scalars(query.execution_options(yield_per=1024))
        async for batch in keys.partitions(1024):
            if await vector_batch(vector, roles, list(batch), partition) is None:
                raise ValueError(f"Missing or misrouted source version {kind} vectors")
            counts[kind] += len(batch)
    return counts


async def _verify(resources, partition: str, inputs: Inputs, expected: dict[str, int] | None = None):
    queries = _queries(partition, inputs)
    async with resources.relational.session_factory()() as session:
        await _check_inputs(session, partition, inputs, queries)
        counts = await _verify_vectors(session, resources.vector, partition, queries)
        if expected is not None:
            # A deleted association can make both itself and its entity vanish
            # from the visible queries. Check against the sealed graph inventory.
            counts["articles"] = len(inputs)
            for kind in ("sections", "types"):
                counts[kind] = await session.scalar(queries[kind].with_only_columns(func.count(_TABLES[kind].id)))
            if counts != expected:
                raise ValueError("Incomplete source version graph")


def _open_archive(directory: Path):
    uri = sqlite_file_uri(directory / _FILE) + "?mode=ro&immutable=1"
    return aiosqlite.connect(uri, uri=True)


async def _manifest(db, source_id: str) -> dict:
    (encoded,) = await db.execute_fetchall("SELECT data FROM manifest")
    manifest = orjson.loads(encoded[0])
    if (
        manifest["format"] != 1 or manifest["source_id"] != source_id
        or not isinstance(manifest["counts"], dict) or manifest["counts"].keys() != _TABLES.keys()
    ):
        raise ValueError("Unexpected source version manifest")
    return manifest


async def verify_partition(
    manager: EngineManager, source: Source, partition_id: str, inputs: Inputs, *, directory: Path | None = None,
) -> None:
    """Verify a parked version, without opening (and implicitly creating) a missing partition."""
    expected = None
    if directory is not None:
        async with _open_archive(directory) as db:
            manifest = await _manifest(db, source.id)
        # Cold installations have fresh article IDs. Match the per-article
        # counts independently of those IDs before inspecting the live store.
        if sorted(map(tuple, manifest["inputs"].values())) != sorted(map(tuple, inputs.values())):
            raise ValueError("Unexpected source version inputs")
        expected = manifest["counts"]
    async with manager.version_resources(source) as resources:
        await _verify(resources, partition_id, inputs, expected)


def _distinct_partition(source: Source, partition: str) -> bool:
    # CHAR columns may ignore trailing spaces or case under some collations.
    return bool(
        partition and partition == partition.strip() and len(partition) <= 36
        and partition.casefold() != source.sag_source_config_id.strip().casefold()
    )


async def materialize(
    manager: EngineManager, source: Source, directory: Path, target_config_id: str, *, reuse_vectors: bool,
) -> dict[str, str]:
    """Install into an unpublished partition. The caller owns cleanup even on cancellation."""
    if not _distinct_partition(source, target_config_id):
        raise ValueError("Expected a new source version partition")
    async with manager.version_resources(source) as resources, _open_archive(directory) as db:
        sessions = resources.relational.session_factory()
        manifest = await _manifest(db, source.id)
        async with sessions.begin() as session:
            ids = await _restore_graph(db, session, source, target_config_id, manifest["counts"])
        inputs = {ids["articles"][key]: counts for key, counts in manifest["inputs"].items()}
        queries = published_queries(target_config_id, list(inputs))
        queries["events"] = queries["events"].options(
            selectinload(SourceEvent.event_associations).selectinload(EventEntity.entity)
        )
        queries["event_entities"] = queries["event_entities"].options(selectinload(EventEntity.event))
        dimensions = manager.settings.effective_embedding_schema_dimensions
        reader = None
        if reuse_vectors and manifest["dimensions"] == dimensions:
            reader = _vector_reader(db, ids, dimensions)
        saver = EventSaver(
            sessions, build_repository_bundle(resources.relational, resources.vector, storage_mode="normal"),
            resources.embedding,
        )
        counts = await rebuild_vectors(
            target_config_id, {}, session_factory=sessions, vector_store=resources.vector,
            embedding_client=_CheckedEmbedding(resources.embedding, dimensions), enable_vector_reuse=False,
            published_queries=queries, event_payload=saver._build_event_document,
            local_embedding_identity={"dimensions": dimensions}, native_vectors=reader, reuse_batch_size=900,
        )
        if any(counts.get(kind) != manifest["counts"][kind] for kind in _ROLES):
            raise ValueError("Incomplete source version vector installation")
        await _verify(resources, target_config_id, inputs, manifest["counts"])
        return ids["articles"]


async def _sweep_orphans(vector, partition: str) -> None:
    from aimlab.sag.core.adapters.models import Filter, VectorQuery

    names = await vector.schema_object_names()
    collections = sorted({collection for collection, _ in ROLE_STORAGE.values()} & names)
    # A failed Elasticsearch bulk write can leave unrefreshed rows that
    # would otherwise appear only after the sweep has returned.
    if collections:
        await vector.publish(collections)
    request = VectorQuery(filters=Filter.eq("data_source_id", partition), limit=512)
    for collection in collections:
        previous = None
        while hits := await vector.query(collection, request):
            ids = tuple(hit.id for hit in hits)
            if ids == previous or any(hit.payload.get("data_source_id") != partition for hit in hits):
                raise RuntimeError("Source version vector sweep did not converge")
            result = await vector.delete(collection, ids)
            if result.failure_count or result.success_count != len(ids):
                raise RuntimeError("Incomplete source version vector deletion")
            await vector.publish((collection,))
            previous = ids


async def _has_partition(relational, config, partition: str) -> bool:
    if config.provider == "sqlite" and not Path(config.path).is_file():
        return False
    async with relational.session_factory()() as session:
        connection = await session.connection()
        if not await connection.run_sync(lambda conn: inspect(conn).has_table(DataSource.__tablename__)):
            return False
        existing = await session.scalar(select(DataSource.id).where(DataSource.id == partition))
        if existing is not None and existing != partition:
            raise ValueError("Ambiguous source version partition")
        return existing is not None


async def drop_import_partition(manager: EngineManager, partition_id: str) -> None:
    """Remove only a claimed unpublished ZIP partition from the existing stores."""
    from aimlab.sag.core.resources import build_storage
    from aimlab.sag.db.models import KBDocument

    if not re.fullmatch(r"kb_[0-9a-f]{24}", partition_id):
        raise ValueError("Invalid bundle partition")
    # An interrupted first import can leave only some indexes, or the operator
    # may have changed dimensions. Opening an engine would provision new tables.
    await manager.release(partition_id)
    config = manager._config_for(None)
    storage = build_storage(config)
    try:
        if config.vector.provider != "lancedb" or Path(config.vector.path).is_dir():
            await _sweep_orphans(storage.vector, partition_id)
        if await _has_partition(storage.relational, config.relational, partition_id):
            async with storage.relational.session_factory().begin() as session:
                # Events and entities restrict deletion of their parents.
                # KBDocument has no FK. The other imported rows cascade.
                for model in (SourceEvent, Entity, KBDocument):
                    await session.execute(delete(model).where(model.data_source_id == partition_id))
                await session.execute(delete(DataSource).where(DataSource.id == partition_id))
    finally:
        await storage.aclose()


async def drop_partition(manager: EngineManager, source: Source, partition_id: str) -> None:
    """Retire exactly the reserved partition. Replays must never re-create a missing source."""
    from aimlab.sag.core.resources import build_storage

    from sag_api.jobs.tasks import _require_delete_completion
    from sag_api.services.source_service import _range_delete_request

    if not _distinct_partition(source, partition_id):
        raise ValueError("Refusing to drop the active source version")
    config = manager._config_for(source)
    storage = build_storage(config)
    try:
        if await _has_partition(storage.relational, config.relational, partition_id):
            request = _range_delete_request(partition_id, "source-version-gc")
            _require_delete_completion(request, await manager.delete_data(request, source=source))
        await manager.release(partition_id)
        # A partially failed installation or an interrupted delete can leave
        # vectors without relational rows. Sweep by partition, in bounded pages.
        if config.vector.provider != "lancedb" or Path(config.vector.path).is_dir():
            await _sweep_orphans(storage.vector, partition_id)
    finally:
        await storage.aclose()
