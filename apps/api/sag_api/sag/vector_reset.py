"""Rebuild a candidate generation using exactly the publicly visible SAG records."""

from __future__ import annotations

from aimlab.sag import EngineRuntime, vector_rebuild
from aimlab.sag.exceptions import StorageError
from aimlab.sag.storage import valid_cosine_vector
from aimlab.sag.vector_rebuild import vector_count

from sag_api.sag.adapters import build_adapters
from sag_api.sag.octx_vector_rebuilder import rebuild_vectors
from sag_api.sag.vector_generation import prepare_sql_destination


async def count_published_vectors(config, source_id, document_ids):
    return await vector_rebuild.count_published_vectors(config, source_id, document_ids, adapters=build_adapters())


async def verify_published_vectors(config, source_id, document_ids):
    try:
        await vector_rebuild.verify_published_vectors(config, source_id, document_ids, adapters=build_adapters())
    except StorageError as exc:
        if exc.retryable:
            raise
        # Preserve the failure contract used by existing reset jobs.
        raise RuntimeError(exc.message) from exc


class _CheckedEmbedding:
    def __init__(self, client, dimensions):
        self.client = client
        self.dimensions = dimensions

    async def batch_generate(self, texts):
        if not texts:
            return []
        vectors = await self.client.batch_generate(texts)
        if len(vectors) != len(texts):
            raise ValueError("Embedding provider returned an incomplete batch")
        for vector in vectors:
            if not valid_cosine_vector(vector, self.dimensions):
                raise ValueError("Expected a finite, non-zero embedding vector of the configured width")
            if self.dimensions is None:
                self.dimensions = len(vector)
        return vectors


async def initialize_empty_schema(target):
    # An empty workspace still needs its ordinary relational schema for restart detection.
    await EngineRuntime(target, adapters=build_adapters()).bind(health_check=False).init_schema()


async def rebuild_published_vectors(base, target, source_id, document_ids, checkpoint, on_checkpoint):
    dimensions = target.embedding.schema_dimensions
    await prepare_sql_destination(base, target)
    if not document_ids:
        await initialize_empty_schema(target)
        return {"chunks": 0, "events": 0, "entities": 0, "event_entities": 0}

    async def progress(state):
        if on_checkpoint:
            await on_checkpoint({**state, "completed_vectors": vector_count(state["counts"])})

    async with vector_rebuild.open_vector_rebuild(target, adapters=build_adapters()) as resources:
        return await rebuild_vectors(
            source_id,
            dict(checkpoint or {}),
            session_factory=resources.session_factory,
            vector_store=resources.vector_store,
            embedding_client=_CheckedEmbedding(resources.embedding_client, dimensions),
            enable_vector_reuse=False,
            on_checkpoint=progress,
            document_ids=document_ids,
        )
