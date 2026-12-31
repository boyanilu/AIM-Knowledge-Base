"""Native, local source versions, restricted to the caller's published inputs.

The immutable SQLite file is never a live engine. Materialization builds a new
partition in the configured store and returns its input IDs only after the
relational graph and its vector records are both available. The business
transaction chooses when to expose that partition.
"""

from __future__ import annotations

import re
import struct
from pathlib import Path

import aiosqlite
import orjson
from aimlab.sag import storage as sag_storage
from aimlab.sag.exceptions import ValidationError as PartitionError
from aimlab.sag.operations import DeleteDataSourceRequest
from aimlab.sag.partitions import PARTITION_KINDS, PublishedPartition, restore_partition

from sag_api.core.errors import ConflictError
from sag_api.core.paths import long_path, sqlite_file_uri
from sag_api.db.models import Document, Source
from sag_api.sag.adapters import build_adapters
from sag_api.sag.engine_manager import EngineManager
from sag_api.sag.octx_vector_rebuilder import _effective_reuse_batch_size, rebuild_vectors
from sag_api.sag.partition import (
    require_delete_completion,
    sweep_partition_vectors,
    validate_retired_request,
    version_delete_request,
)
from sag_api.sag.source_version_vectors import OPTIONAL_HEADING, vector_batch
from sag_api.sag.vector_reset import _CheckedEmbedding

_FILE = "graph.sqlite3"
_BATCH = 384
_ROLES = {
    "chunks": ("chunk.content", "chunk.heading"),
    "events": ("event.title", "event.content"),
    "entities": ("entity.name",),
    "event_entities": ("event_entity.relation",),
}
Inputs = dict[str, tuple[int, int]]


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


async def _copy_graph(db, view: PublishedPartition) -> dict[str, int]:
    counts = dict.fromkeys(PARTITION_KINDS, 0)
    async for kind, rows in view.snapshot():
        await db.executemany(
            "INSERT INTO graph VALUES (?, ?, ?)",
            [(kind, row["id"], orjson.dumps(row, default=str)) for row in rows],
        )
        counts[kind] += len(rows)
    return counts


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
    path = long_path(directory / _FILE)
    path.touch(mode=0o600, exist_ok=False)
    async with manager.maintenance(partition, source=source) as engine, aiosqlite.connect(path) as db:
        await db.executescript("""
            CREATE TABLE graph(kind TEXT, id TEXT, record BLOB NOT NULL, PRIMARY KEY(kind,id)) WITHOUT ROWID;
            CREATE TABLE vectors(role TEXT, id TEXT, data BLOB NOT NULL, PRIMARY KEY(role,id)) WITHOUT ROWID;
            CREATE TABLE manifest(data BLOB NOT NULL);
        """)
        async with engine.resources.relational.session_factory()() as session:
            view = PublishedPartition(session, partition, list(inputs))
            await view.validate(inputs)
            counts = await _copy_graph(db, view)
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


async def _restore_graph(db, session, source, partition, manifest):
    async def keys():
        async with db.execute("SELECT kind, id FROM graph") as cursor:
            while batch := await cursor.fetchmany(2048):
                for kind, key in batch:
                    yield kind, key

    async def records():
        for kind in PARTITION_KINDS:
            async with db.execute("SELECT id, record FROM graph WHERE kind=?", (kind,)) as cursor:
                while batch := await cursor.fetchmany(_BATCH):
                    rows = []
                    for key, encoded in batch:
                        row = orjson.loads(encoded)
                        if row.get("id") != key:
                            raise ValueError("Source version record does not match its archive key")
                        rows.append(row)
                    yield kind, rows

    ids = await restore_partition(session, partition, source.name, manifest["counts"], keys(), records())
    if ids["articles"].keys() != manifest["inputs"].keys():
        raise ValueError("Unexpected source version inputs")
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

        def decode(data: bytes) -> list[float] | None:
            if role == OPTIONAL_HEADING and not data:
                return None
            # Route malformed rows through the same regeneration path as zero vectors.
            return list(unpack.unpack(data)) if len(data) == unpack.size else []

        return [decode(rows[key]) for key in keys]

    return read


async def _verify_vectors(view: PublishedPartition, vector, partition, dimensions: int) -> dict[str, int]:
    counts = dict.fromkeys(_ROLES, 0)
    for kind, roles in _ROLES.items():
        async for batch in view.id_batches(kind):
            if await vector_batch(
                vector, roles, list(batch), partition, dimensions=dimensions, verify_only=True,
            ) is None:
                raise ValueError(f"Missing or misrouted source version {kind} vectors")
            counts[kind] += len(batch)
    return counts


async def _verify(resources, partition: str, inputs: Inputs, dimensions: int, expected: dict[str, int] | None = None):
    async with resources.relational.session_factory()() as session:
        view = PublishedPartition(session, partition, list(inputs))
        await view.validate(inputs)
        counts = await _verify_vectors(view, resources.vector, partition, dimensions)
        if expected is not None:
            # A deleted association can make both itself and its entity vanish
            # from the visible queries. Check against the sealed graph inventory.
            counts["articles"] = len(inputs)
            for kind in ("sections", "types"):
                counts[kind] = await view.count(kind)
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
        or not isinstance(manifest["counts"], dict) or manifest["counts"].keys() != set(PARTITION_KINDS)
    ):
        raise ValueError("Unexpected source version manifest")
    return manifest


async def archived_chunk(directory: Path, source_id: str, chunk_id: str) -> tuple[dict, dict] | None:
    """Probe the exact archive key. The caller must verify the archive seal before using a match."""
    try:
        async with _open_archive(directory) as db:
            await db.execute("PRAGMA trusted_schema=OFF")
            rows = await db.execute_fetchall(
                "SELECT record FROM graph WHERE kind='chunks' AND id=? LIMIT 2", (chunk_id,),
            )
            if not rows:
                return None
            (encoded,), = rows
            manifest = await _manifest(db, source_id)
        record = orjson.loads(encoded)
        metadata = record["extra_data"]
        if (
            record["id"] == chunk_id and record["source_type"] == "ARTICLE"
            and record["source_id"] in manifest["inputs"] and record["article_id"] == record["source_id"]
            and not record["conversation_id"]
            and isinstance(metadata, dict)
            and all(metadata.get(key) for key in ("client_key", "source_version", "chunk_version"))
        ):
            return manifest["inputs"], record
    except (aiosqlite.Error, KeyError, TypeError, ValueError):
        pass
    return None


async def restored_chunk_id(manager: EngineManager, source: Source, input_id: str, saved: dict) -> str | None:
    """Cold restores remap the graph's IDs, while the authored chunk and its metadata stay intact."""
    partition = source.sag_source_config_id
    fields = ("source_type", "rank", "heading", "content", "raw_content", "chunk_length", "extra_data")
    match = None
    try:
        async with (
            manager.read(partition, source) as engine,
            engine.resources.relational.session_factory()() as session,
        ):
            view = PublishedPartition(session, partition, [input_id])
            async for row in view.rows("chunks"):
                if (
                    row["data_source_id"] == partition and row["source_id"] == input_id
                    and row["generation_id"] is None and all(row[key] == saved[key] for key in fields)
                ):
                    if match is not None:
                        return None
                    match = row["id"]
    except PartitionError:
        return None
    return match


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
        await _verify(resources, partition_id, inputs, manager.settings.effective_embedding_schema_dimensions, expected)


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
            ids = await _restore_graph(db, session, source, target_config_id, manifest)
        inputs = {ids["articles"][key]: counts for key, counts in manifest["inputs"].items()}
        dimensions = manager.settings.effective_embedding_schema_dimensions
        reader = None
        if reuse_vectors and manifest["dimensions"] == dimensions:
            reader = _vector_reader(db, ids, dimensions)
        counts = await rebuild_vectors(
            target_config_id, {}, session_factory=sessions, vector_store=resources.vector,
            embedding_client=_CheckedEmbedding(resources.embedding, dimensions), enable_vector_reuse=False,
            document_ids=list(inputs),
            local_embedding_identity={"dimensions": dimensions}, native_vectors=reader, reuse_batch_size=900,
        )
        if any(counts.get(kind) != manifest["counts"][kind] for kind in _ROLES):
            raise ValueError("Incomplete source version vector installation")
        await _verify(resources, target_config_id, inputs, dimensions, manifest["counts"])
        return ids["articles"]


async def _has_partition(relational, config, partition: str) -> bool:
    if config.provider == "sqlite" and not Path(config.path).is_file():
        return False
    return await sag_storage.partition_exists(relational.session_factory(), partition)


async def drop_import_partition(manager: EngineManager, partition_id: str) -> None:
    """Remove only a claimed unpublished ZIP partition from the existing stores."""
    if not re.fullmatch(r"kb_[0-9a-f]{24}", partition_id):
        raise ValueError("Invalid bundle partition")
    # An interrupted first import can leave only some indexes, or the operator
    # may have changed dimensions. Opening an engine would provision new tables.
    await manager.release(partition_id)
    config = manager._config_for(None)
    storage = sag_storage.build_storage(config, adapters=build_adapters())
    try:
        if config.vector.provider != "lancedb" or Path(config.vector.path).is_dir():
            await sweep_partition_vectors(storage.vector, partition_id)
        if await _has_partition(storage.relational, config.relational, partition_id):
            await sag_storage.delete_unpublished_partition_rows(storage.relational.session_factory(), partition_id)
    finally:
        await storage.aclose()


async def prepare_retired_delete(
    manager: EngineManager, source: Source, partition_id: str, resource_id: str, *,
    job_id: str, bound: DeleteDataSourceRequest,
) -> DeleteDataSourceRequest | None:
    """Under the source lease, keep a bound job or finish the prior GC command."""
    if not _distinct_partition(source, partition_id):
        raise ConflictError("当前索引不可回收")
    validate_retired_request(bound, job_id, source.id, partition_id, resource_id)
    config = manager._config_for(source)
    storage = sag_storage.build_storage(config, adapters=build_adapters())
    try:
        sessions = storage.relational.session_factory()
        async with manager.read(partition_id, source) as engine:
            existing = await engine.get_operation_status(bound.context.operation_id)
        if existing is not None:
            if existing.status == "succeeded":
                require_delete_completion(bound, existing)
                if await _has_partition(storage.relational, config.relational, partition_id):
                    raise ConflictError("已删除分区再次被使用")
            elif bound != await sag_storage.pending_partition_delete(
                sessions, partition_id, owner_id=bound.context.owner_id, request_digest=bound.context.request_digest,
            ):
                raise ConflictError("已绑定的分区删除请求无法恢复")
            return bound
        if bound.context.owner_id != job_id:
            raise ConflictError("已绑定的分区删除操作不存在")
        request, pending = await version_delete_request(
            sessions, source.id, partition_id, resource_id,
        )
        if pending:
            return request
        # A committed receipt can outlive the original owner. Check it before
        # treating a row at the same key as a fresh delete target.
        async with manager.read(partition_id, source) as engine:
            receipt = await engine.get_operation_status(request.context.operation_id)
        managed = await _has_partition(storage.relational, config.relational, partition_id)
        if receipt is not None:
            require_delete_completion(request, receipt)
            if managed:
                raise ConflictError("已删除分区再次被使用")
            return request
        if managed:
            return bound
        # A legacy terminal command has no discoverable owner or operation ID.
        # Treat only an independently verified orphan like ordinary snapshot GC.
        await _sweep_orphan(manager, source, partition_id, resource_id, config)
        return None
    finally:
        await storage.aclose()


async def _sweep_orphan(manager, source, partition_id, resource_id, config) -> None:
    if config.vector.provider == "lancedb" and not Path(config.vector.path).is_dir():
        return
    # Wait for readers and keep resets out through the final ownership check
    # and the sweep, without re-registering a retired source.
    async with manager.maintenance(partition_id, source=source, provision_source=False) as engine:
        if config != manager._config_for(source):
            raise ConflictError("回收期间存储配置已变化")
        resources = engine.resources
        request, pending = await version_delete_request(
            resources.relational.session_factory(), source.id, partition_id, resource_id,
        )
        if pending or await _has_partition(resources.relational, config.relational, partition_id):
            raise ConflictError("回收期间分区状态已变化")
        receipt = await engine.get_operation_status(request.context.operation_id) if resource_id else None
        if receipt is not None:
            require_delete_completion(request, receipt)
        else:
            await sweep_partition_vectors(resources.vector, partition_id)
    await manager.release(partition_id)


async def drop_partition(
    manager: EngineManager, source: Source, partition_id: str, *, resource_id: str | None = None,
) -> None:
    """Retire exactly the reserved partition. Replays must never re-create a missing source."""
    if not _distinct_partition(source, partition_id):
        raise ValueError("Refusing to drop the active source version")
    config = manager._config_for(source)
    storage = sag_storage.build_storage(config, adapters=build_adapters())
    try:
        managed = await _has_partition(storage.relational, config.relational, partition_id)
        request, pending = await version_delete_request(
            storage.relational.session_factory(), source.id, partition_id, resource_id,
        )
        # The relation commit may already have removed the owner before the
        # final receipt was written. Only the guarded operation can finish it.
        if managed or pending:
            if managed and not pending and resource_id:
                async with manager.read(partition_id, source) as engine:
                    receipt = await engine.get_operation_status(request.context.operation_id)
                if receipt is not None and receipt.status == "succeeded":
                    raise ConflictError("已删除分区再次被使用")
            result = await manager.delete_data(request, source=source, expected_config=config)
            require_delete_completion(request, result)
            await manager.release(partition_id)
            return
        # An interrupted installation can leave vectors without a relational owner.
        await _sweep_orphan(manager, source, partition_id, resource_id, config)
    finally:
        await storage.aclose()
