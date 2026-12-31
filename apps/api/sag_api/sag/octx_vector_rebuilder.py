from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from aimlab.sag.pipeline import chunk_embedding_inputs, event_embedding_inputs, relation_embedding_input
from aimlab.sag.storage import valid_cosine_vector
from aimlab.sag.vector_rebuild import VectorRebuildReader, VectorRebuildRecord

logger = logging.getLogger(__name__)

_REUSE_BATCH_MEMORY_BUDGET_BYTES = 16 * 1024 * 1024
NativeVectorReader = Callable[[str, Sequence[Any]], Awaitable[list[list[float] | None]]]


def _effective_reuse_batch_size(
    configured: int,
    *,
    dimensions: int,
    role_count: int,
) -> int:
    if configured < 1 or dimensions < 1 or role_count < 1:
        raise ValueError("OCTX reuse batch inputs must be positive")
    bytes_per_record = dimensions * role_count * 4
    memory_limited = max(1, _REUSE_BATCH_MEMORY_BUDGET_BYTES // bytes_per_record)
    return min(configured, memory_limited)


async def _generate(client: Any, texts: list[str], dimensions: int | None = None) -> list[list[float]]:
    if not texts:
        return []
    vectors = await client.batch_generate(texts)
    if len(vectors) != len(texts):
        raise RuntimeError(f"embedding batch size mismatch: expected={len(texts)} actual={len(vectors)}")
    if not all(valid_cosine_vector(vector, dimensions) for vector in vectors):
        raise ValueError("Embedding provider returned an invalid cosine vector")
    return vectors


def _exchange_record_id(role: str, record: Any) -> str | None:
    extra = record.extra_data if isinstance(getattr(record, "extra_data", None), dict) else {}
    octx = extra.get("octx") if isinstance(extra.get("octx"), dict) else {}
    if role == "event_entity.relation":
        event_id = octx.get("event_id")
        entity_id = octx.get("entity_id")
        if isinstance(event_id, str) and isinstance(entity_id, str):
            return f"event_entity:{event_id}:{entity_id}"
        return None
    value = octx.get("record_id")
    return value if isinstance(value, str) else None


async def _vectors_for_role(
    role: str,
    records: Sequence[Any],
    texts: list[str],
    embedding_client: Any,
    *,
    plan_path: str | Path | None = None,
    reuse_reader: Any = None,
    native_vectors: NativeVectorReader | None = None,
    dimensions: int | None = None,
) -> Sequence[list[float] | None]:
    dimensions = dimensions or getattr(embedding_client, "dimensions", None) or None
    if native_vectors is not None:
        # A sealed legacy snapshot may predate validation at float32 precision.
        vectors = await native_vectors(role, records)
        if len(vectors) != len(records):
            raise ValueError("Incomplete source version vector batch")
        missing = [
            index for index, vector in enumerate(vectors)
            if not (role == "chunk.heading" and vector is None) and not valid_cosine_vector(vector, dimensions)
        ]
        if missing:
            generated = await _generate(embedding_client, [texts[index] for index in missing], dimensions)
            for index, value in zip(missing, generated, strict=True):
                vectors[index] = value
        return vectors
    record_ids = [_exchange_record_id(role, record) for record in records]
    if all(record_id is not None for record_id in record_ids):
        keys = [str(record_id) for record_id in record_ids]
        reused_by_id: dict[str, list[float]] = {}
        if reuse_reader is not None:
            try:
                reused_by_id = reuse_reader.get_many(role, keys, texts=texts)
            except (OSError, RuntimeError, ValueError, sqlite3.DatabaseError) as error:
                logger.warning(
                    "OCTX vector reuse failed; rebuilding role=%s error=%s",
                    role,
                    error,
                )
        elif plan_path is not None:
            from sag_api.sag.octx_vector_reuse import ArrowVectorReuseReader

            try:
                with ArrowVectorReuseReader(plan_path) as reader:
                    reused_by_id = reader.get_many(role, keys, texts=texts)
            except (OSError, RuntimeError, ValueError, sqlite3.DatabaseError) as error:
                logger.warning(
                    "OCTX vector reuse failed; rebuilding role=%s error=%s",
                    role,
                    error,
                )

        reused_by_id = {
            key: vector for key, vector in reused_by_id.items() if valid_cosine_vector(vector, dimensions)
        }
        if all(key in reused_by_id for key in keys):
            return [reused_by_id[key] for key in keys]
        if reused_by_id:
            missing_indices = [index for index, key in enumerate(keys) if key not in reused_by_id]
            generated = await _generate(embedding_client, [texts[index] for index in missing_indices], dimensions)
            generated_by_index = dict(zip(missing_indices, generated, strict=True))
            return [
                reused_by_id[key] if index not in generated_by_index else generated_by_index[index]
                for index, key in enumerate(keys)
            ]
    return await _generate(embedding_client, texts, dimensions)


async def _write(
    vector_store: Any,
    index: str,
    documents: list[dict[str, Any]],
    *,
    native: bool = False,
) -> int:
    from aimlab.sag.storage import VectorRecord

    from sag_api.sag.octx_vector_protocol import ROLE_STORAGE
    from sag_api.sag.source_version_vectors import OPTIONAL_HEADING

    collection = "event_vectors_wide" if index == "event_vectors" else index
    records: list[VectorRecord] = []
    for document in documents:
        item = dict(document)
        record_id = str(item.pop("id"))
        vectors = {
            key: item.pop(key) if native else [float(value) for value in item.pop(key)]
            for key in tuple(item)
            if (key == "vector" or key.endswith("_vector")) and item[key] is not None
        }
        source_config_id = item.pop("source_config_id", None)
        if source_config_id is not None:
            item["data_source_id"] = str(source_config_id)
            if collection in {"entity_vectors", "event_entity_vectors"}:
                item["source_config_id"] = str(source_config_id)
        records.append(VectorRecord(id=record_id, payload=item, vectors=vectors))

    if native:
        required = {
            field for role, (table, field) in ROLE_STORAGE.items() if table == collection and role != OPTIONAL_HEADING
        }
        if any(not required.issubset(record.vectors) for record in records):
            raise ValueError("Missing required source version vector")
        result = await vector_store.insert_many(collection, records)
    else:
        result = await vector_store.upsert(collection, records)
    if result.failure_count:
        failed = "; ".join(f"{item.id}: {item.error}" for item in result.failed_items[:5])
        raise RuntimeError(f"OCTX vector batch failed for {collection}: {failed}")
    written = result.success_count
    if written != len(documents):
        raise RuntimeError(f"OCTX vector batch incomplete for {collection}: expected={len(documents)} actual={written}")
    return written


async def rebuild_vectors(
    source_config_id: str,
    checkpoint: dict,
    *,
    batch_size: int = 50,
    reuse_batch_size: int = 500,
    enable_vector_reuse: bool = True,
    verify_checkpoint: bool = False,
    session_factory: Any = None,
    embedding_client: Any = None,
    vector_store: Any = None,
    on_checkpoint: Callable[[dict], Awaitable[None]] | None = None,
    package_path: str | Path | None = None,
    plan_path: str | Path | None = None,
    prevalidated_vector_valid: bool | None = None,
    local_embedding_identity: dict[str, Any] | None = None,
    document_ids: Sequence[str] | None = None,
    native_vectors: NativeVectorReader | None = None,
) -> dict[str, int]:
    """Rebuild all SAG vector kinds from one isolated relational partition."""
    if batch_size < 1:
        raise ValueError("OCTX vector batch size must be positive")
    if reuse_batch_size < 1:
        raise ValueError("OCTX reused vector batch size must be positive")

    def chunk_inputs(record: VectorRebuildRecord) -> tuple[str, str]:
        heading, content = record.payload["heading"], record.payload["content"]
        return chunk_embedding_inputs(heading, content)

    def event_inputs(record: VectorRebuildRecord) -> tuple[str, str]:
        title, content = record.payload["title"], record.payload["content"]
        return event_embedding_inputs(title, content)

    def relation_input(record: VectorRebuildRecord) -> str:
        payload = record.payload
        return relation_embedding_input(payload["description"], payload["event_id"], payload["entity_id"])

    # 0.8.2 无全局客户端/会话工厂:必须由调用方(engine_manager)注入引擎级资源。
    if embedding_client is None or vector_store is None or session_factory is None:
        raise RuntimeError(
            "0.8.2 无全局资源:rebuild_vectors 必须注入 session_factory / embedding_client / vector_store"
        )
    embedding = embedding_client
    reader = VectorRebuildReader(session_factory, source_config_id, document_ids=document_ids)
    reusable: set[str] = set()
    reuse_reader = None
    if enable_vector_reuse and package_path is not None and plan_path is not None:
        from sag_api.sag.octx_vector_reuse import ArrowVectorReuseReader, prepare_vector_reuse

        try:
            reusable = await asyncio.to_thread(
                prepare_vector_reuse,
                package_path,
                plan_path,
                embedding,
                prevalidated_vector_valid=prevalidated_vector_valid,
                local_identity=local_embedding_identity,
            )
        except Exception:
            # Vector reuse is an acceleration layer. Any failure while preparing
            # it must degrade to a full rebuild, never fail the import task.
            logger.exception("OCTX vector reuse preparation failed; rebuilding all vectors")
            reusable = set()
        checkpoint["reusable_roles"] = sorted(reusable)
        if reusable:
            reuse_reader = ArrowVectorReuseReader(plan_path)
    counts: dict[str, int] = dict(checkpoint.get("counts") or {})
    reused: dict[str, int] = dict(checkpoint.get("reused_by_kind") or {})
    for kind in ("chunks", "events", "entities", "event_entities"):
        counts.setdefault(kind, 0)

    async def persist_checkpoint() -> None:
        checkpoint["counts"] = dict(counts)
        if on_checkpoint is not None:
            await on_checkpoint(checkpoint)

    # 复用批量只能基于**当前配置**的维度估算。引擎资源对象
    # （LimitedEmbeddingAdapter）不暴露 dimensions，因此优先使用调用方注入的身份；
    # 两者都拿不到时退化为 0（不复用批量优化），不报错。
    dimensions = 0
    if local_embedding_identity is not None:
        try:
            dimensions = int(local_embedding_identity.get("dimensions") or 0)
        except (TypeError, ValueError):
            dimensions = 0
    if not dimensions:
        dimensions = int(getattr(embedding, "dimensions", 0) or 0)

    def kind_batch_size(roles: tuple[str, ...]) -> int:
        if dimensions and (native_vectors is not None or all(role in reusable for role in roles)):
            checkpoint["current_mode"] = "reuse"
            return _effective_reuse_batch_size(
                reuse_batch_size,
                dimensions=dimensions,
                role_count=len(roles),
            )
        checkpoint["current_mode"] = "generate" if not reusable else "mixed"
        return batch_size

    async def checkpoint_valid(kind: str, last_id: str) -> bool:
        """A resumable ZIP can outlive individual rows and predate cosine validation."""
        from sag_api.sag.octx_vector_protocol import ROLE_STORAGE

        remaining = counts[kind]
        if not last_id or remaining <= 0:
            return False
        collection = reader.collection(kind)
        fields = [field for index, field in ROLE_STORAGE.values() if index == collection]
        async for page in reader.batches(kind, batch_size=64):
            keys = [record.id for record in page[:remaining]]
            rows = await vector_store.get_many(collection, keys)
            if {row.id for row in rows} != set(keys) or any(
                row.payload.get("data_source_id") != source_config_id
                or any(not valid_cosine_vector(row.vectors.get(field), dimensions or None) for field in fields)
                for row in rows
            ):
                return False
            remaining -= len(keys)
            if not remaining:
                return keys[-1] == last_id
        return False

    async def batches(kind: str, *, size: int):
        cursor = reader.checkpoint_key(kind)
        last_id = str(checkpoint.get(cursor) or "")
        if verify_checkpoint and (last_id or counts[kind]):
            if not await checkpoint_valid(kind, last_id):
                checkpoint.pop(cursor, None)
                counts[kind] = 0
                reused.pop(kind, None)
                checkpoint["reused_by_kind"] = dict(reused)
                last_id = ""
        async for records in reader.batches(kind, after=last_id, batch_size=size):
            checkpoint["current_kind"] = kind
            checkpoint["current_batch_size"] = len(records)
            checkpoint["batch_state"] = "started"
            await persist_checkpoint()
            hits_before = reuse_reader.rows_read if reuse_reader is not None else 0
            yield records
            if reuse_reader is not None:
                hits = reuse_reader.rows_read - hits_before
                reused[kind] = reused.get(kind, 0) + hits
                checkpoint["reused_by_kind"] = dict(reused)
                required = len(records) * (2 if kind in ("chunks", "events") else 1)
                checkpoint["current_mode"] = "reuse" if hits == required else "mixed" if hits else "generate"
            checkpoint[cursor] = records[-1].id
            checkpoint["batch_state"] = "completed"
            await persist_checkpoint()

    try:
        async for records in batches("chunks", size=kind_batch_size(("chunk.heading", "chunk.content"))):
            inputs = [chunk_inputs(record) for record in records]
            content_vectors = await _vectors_for_role(
                "chunk.content",
                records,
                [body for _, body in inputs],
                embedding,
                reuse_reader=reuse_reader,
                native_vectors=native_vectors,
                dimensions=dimensions,
            )
            # Native untitled chunks share their existing body vector. A snapshot
            # reader must still restore the original heading field, including nulls.
            heading_indices = [
                index
                for index, record in enumerate(records)
                if native_vectors is not None or document_ids is None or record.payload["heading"]
            ]
            heading_vectors = list(content_vectors)
            if heading_indices:
                generated = await _vectors_for_role(
                    "chunk.heading",
                    [records[index] for index in heading_indices],
                    [inputs[index][0] for index in heading_indices],
                    embedding,
                    reuse_reader=reuse_reader,
                    native_vectors=native_vectors,
                    dimensions=dimensions,
                )
                for index, vector in zip(heading_indices, generated, strict=True):
                    heading_vectors[index] = vector
            documents = [
                {
                    **record.payload,
                    "content": record.payload["content"] or "",
                    "heading_vector": heading_vector,
                    "content_vector": content_vector,
                }
                for record, heading_vector, content_vector in zip(
                    records, heading_vectors, content_vectors, strict=True
                )
            ]
            counts["chunks"] += await _write(
                vector_store, "source_chunks", documents, native=native_vectors is not None
            )

        async for records in batches("events", size=kind_batch_size(("event.title", "event.content"))):
            inputs = [event_inputs(record) for record in records]
            title_vectors = await _vectors_for_role(
                "event.title",
                records,
                [title for title, _ in inputs],
                embedding,
                reuse_reader=reuse_reader,
                native_vectors=native_vectors,
                dimensions=dimensions,
            )
            content_vectors = await _vectors_for_role(
                "event.content",
                records,
                [body for _, body in inputs],
                embedding,
                reuse_reader=reuse_reader,
                native_vectors=native_vectors,
                dimensions=dimensions,
            )
            documents = [
                {**record.payload, "title_vector": title_vector, "content_vector": content_vector}
                for record, title_vector, content_vector in zip(records, title_vectors, content_vectors, strict=True)
            ]
            counts["events"] += await _write(
                vector_store, "event_vectors", documents, native=native_vectors is not None
            )

        for kind, role in (("entities", "entity.name"), ("event_entities", "event_entity.relation")):
            async for records in batches(kind, size=kind_batch_size((role,))):
                texts = [record.payload["name"] if kind == "entities" else relation_input(record) for record in records]
                vectors = await _vectors_for_role(
                    role,
                    records,
                    texts,
                    embedding,
                    reuse_reader=reuse_reader,
                    native_vectors=native_vectors,
                    dimensions=dimensions,
                )
                documents = [
                    {**record.payload, "vector": vector} for record, vector in zip(records, vectors, strict=True)
                ]
                counts[kind] += await _write(
                    vector_store,
                    reader.collection(kind),
                    documents,
                    native=native_vectors is not None,
                )

        collections = tuple(
            reader.collection(kind) for kind in ("chunks", "events", "entities", "event_entities") if counts[kind]
        )
        if collections:
            await vector_store.publish(collections)
    finally:
        if reuse_reader is not None:
            reuse_reader.close()
    return counts
