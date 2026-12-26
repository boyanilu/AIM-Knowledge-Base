"""Rebuild a candidate generation using exactly the publicly visible SAG records."""

from __future__ import annotations

import math

from aimlab.sag import DataEngine
from aimlab.sag.core.resources import build_container, build_storage
from aimlab.sag.core.storage.repositories.bundle import build_repository_bundle
from aimlab.sag.core.storage.schema import prepare_vector_schema
from aimlab.sag.db.models import Entity, EventEntity, SAGDataSourceManifest, SAGSourceManifest, SourceChunk, SourceEvent
from aimlab.sag.modules.extract.saver import EventSaver
from sqlalchemy import String, and_, bindparam, func, or_, select
from sqlalchemy.orm import selectinload

from sag_api.sag.octx_vector_protocol import _fetch_vector_fields, _float_vector
from sag_api.sag.octx_vector_rebuilder import rebuild_vectors
from sag_api.sag.vector_generation import prepare_sql_destination


def vector_count(counts: dict) -> int:
    return (
        2 * (counts.get("chunks", 0) + counts.get("events", 0))
        + counts.get("entities", 0)
        + counts.get("event_entities", 0)
    )


def _published_rows(model, source_id, document_ids):
    # An unmanaged legacy/OCTX record is visible only in the absence of a managed publication.
    manifest = (
        select(SAGSourceManifest.source_id)
        .where(
            SAGSourceManifest.data_source_id == model.data_source_id,
            SAGSourceManifest.source_id == model.source_id,
        )
        .correlate(model)
    )
    active = manifest.where(
        SAGSourceManifest.active_generation_id == model.generation_id,
        SAGSourceManifest.status == "ready",
    ).exists()
    inactive_source = (
        select(SAGDataSourceManifest.data_source_id)
        .where(
            SAGDataSourceManifest.data_source_id == source_id,
            SAGDataSourceManifest.active.is_(False),
        )
        .exists()
    )
    # SQLAlchemy quotes the IDs as typed strings. This also avoids SQLite's bind parameter limit.
    ids = bindparam("published_ids", value=list(document_ids), expanding=True, literal_execute=True, type_=String())
    return and_(
        model.data_source_id == source_id,
        model.source_id.in_(ids),
        ~inactive_source,
        or_(active, and_(model.generation_id.is_(None), ~manifest.exists())),
    )


def published_queries(source_id, document_ids):
    events = _published_rows(SourceEvent, source_id, document_ids)
    linked_entities = (
        select(EventEntity.entity_id).join(SourceEvent, SourceEvent.id == EventEntity.event_id).where(events)
    )
    return {
        "chunks": select(SourceChunk).where(_published_rows(SourceChunk, source_id, document_ids)),
        "events": select(SourceEvent).where(events),
        "entities": select(Entity).where(Entity.data_source_id == source_id, Entity.id.in_(linked_entities)),
        "event_entities": select(EventEntity).join(SourceEvent, SourceEvent.id == EventEntity.event_id).where(events),
    }


async def count_published_vectors(config, source_id, document_ids):
    if not document_ids:
        return 0
    storage = build_storage(config)
    try:
        counts = {}
        async with storage.relational.session_factory()() as session:
            for kind, query in published_queries(source_id, document_ids).items():
                counts[kind] = await session.scalar(select(func.count()).select_from(query.subquery()))
        return vector_count(counts)
    finally:
        await storage.aclose()


async def verify_published_vectors(config, source_id, document_ids):
    """Read each expected role from the physical candidate after the provider's publish barrier."""
    dimensions = config.embedding.schema_dimensions
    storage = build_storage(config)
    try:
        scan = await prepare_vector_schema(
            storage.vector, storage_mode="normal", dimensions=dimensions, create_missing=False,
        )
        if scan.missing_objects:
            raise RuntimeError("Incomplete candidate vector schema")
        if not document_ids:
            return
        queries = published_queries(source_id, document_ids)
        async with storage.relational.session_factory()() as session:
            for kind, model, collection, roles in (
                ("chunks", SourceChunk, "source_chunks", ("heading_vector", "content_vector")),
                ("events", SourceEvent, "event_vectors_wide", ("title_vector", "content_vector")),
                ("entities", Entity, "entity_vectors", ("vector",)),
                ("event_entities", EventEntity, "event_entity_vectors", ("vector",)),
            ):
                query = queries[kind].with_only_columns(model.id).order_by(model.id).limit(64)
                last_id = None
                while True:
                    ids = list(await session.scalars(query if last_id is None else query.where(model.id > last_id)))
                    if not ids:
                        break
                    values = await _fetch_vector_fields(
                        storage.vector, collection, ids, ["data_source_id", *roles], routing=source_id,
                    )
                    for record_id in ids:
                        record = values.get(record_id, {})
                        if record.get("data_source_id") != source_id:
                            raise RuntimeError(f"Missing or misrouted {kind} record in the candidate index")
                        for role in roles:
                            vector = _float_vector(record.get(role))
                            if len(vector) != dimensions or not all(math.isfinite(value) for value in vector):
                                raise RuntimeError(f"Invalid {kind} vector in the candidate index")
                    last_id = ids[-1]
    finally:
        await storage.aclose()


class _CheckedEmbedding:
    def __init__(self, client, dimensions):
        self.client = client
        self.dimensions = dimensions

    async def batch_generate(self, texts):
        if not texts:
            return []
        vectors = await self.client.batch_generate(texts)
        if len(vectors) != len(texts) or any(
            len(vector) != self.dimensions or not all(math.isfinite(value) for value in vector) for vector in vectors
        ):
            raise ValueError("Embedding provider returned an incomplete batch, invalid dimensions or nonfinite values")
        return vectors


async def initialize_empty_schema(target):
    # An empty workspace still needs its ordinary relational schema for restart detection.
    await DataEngine(target, health_check=False).init_schema()


async def rebuild_published_vectors(base, target, source_id, document_ids, checkpoint, on_checkpoint):
    dimensions = target.embedding.schema_dimensions
    await prepare_sql_destination(base, target)
    if not document_ids:
        await initialize_empty_schema(target)
        return {"chunks": 0, "events": 0, "entities": 0, "event_entities": 0}
    resources = build_container(target)
    try:
        scan = await prepare_vector_schema(
            resources.vector,
            storage_mode="normal",
            dimensions=dimensions,
            create_missing=True,
        )
        if scan.missing_objects:
            raise RuntimeError("Incomplete target vector schema")
        queries = published_queries(source_id, document_ids)
        queries["events"] = queries["events"].options(
            selectinload(SourceEvent.event_associations).selectinload(EventEntity.entity)
        )
        queries["event_entities"] = queries["event_entities"].options(selectinload(EventEntity.event))
        saver = EventSaver(
            resources.relational.session_factory(),
            build_repository_bundle(resources.relational, resources.vector, storage_mode="normal"),
            resources.embedding,
        )

        async def progress(state):
            if on_checkpoint:
                await on_checkpoint({**state, "completed_vectors": vector_count(state["counts"])})

        return await rebuild_vectors(
            source_id,
            dict(checkpoint or {}),
            session_factory=resources.relational.session_factory(),
            vector_store=resources.vector,
            embedding_client=_CheckedEmbedding(resources.embedding, dimensions),
            enable_vector_reuse=False,
            on_checkpoint=progress,
            published_queries=queries,
            event_payload=saver._build_event_document,
        )
    finally:
        await resources.aclose()
