"""Guarded LanceDB writes for whole source partitions and local version batches."""

from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from time import perf_counter

from aimlab.sag import DataEngine
from aimlab.sag.core.adapters import defaults, registry
from aimlab.sag.core.adapters.models import BulkResult, VectorRecord
from aimlab.sag.core.storage.index_schemas import MODE_INDEX_NAMES
from aimlab.sag.exceptions import StateError, VectorSyncError
from aimlab.sag.operations import DeleteDataSourceRequest, OperationResult

from sag_api.sag.source_version_vectors import SnapshotVectorBatch

_TABLE_KINDS = {
    "entity_vectors": "entities",
    "event_vectors_wide": "events",
    "event_entity_vectors": "associations",
    "source_chunks": "chunks",
}


@dataclass(frozen=True)
class VectorTableResult:
    position: int
    deleted_rows: int | None
    elapsed_ms: int | None  # None when the table was absent.


# Publish the actual plan before the first write, then each confirmed receipt.
VectorDeleteCallback = Callable[[tuple[str, ...], VectorTableResult | None], Awaitable[None]]


@dataclass
class _SourceDeletion:
    data_source_id: str
    on_progress: VectorDeleteCallback | None
    cleared: bool = False


_deletion: ContextVar[_SourceDeletion | None] = ContextVar("source_vector_deletion", default=None)


async def delete_data_source(
    engine: DataEngine, request: DeleteDataSourceRequest, on_progress: VectorDeleteCallback | None = None,
) -> OperationResult:
    """Do not acknowledge a whole-source deletion until LanceDB has swept the partition."""
    vector = engine.resources.vector
    if vector.provider != "lancedb":
        return await engine.delete_data_source(request)
    deletion = _SourceDeletion(request.data_source_id, on_progress)
    token = _deletion.set(deletion)
    try:
        result = await engine.delete_data_source(request)
        if result.status == "succeeded" and result.checkpoint == "ready" and not deletion.cleared:
            # The engine skips vector calls for empty relations and replays of a ready
            # receipt. The engine slot is still drained. Use the same range guard and
            # limited vector writer as a normal batch, including on a failed sweep's retry.
            async with engine._operations().write_coordination():
                await vector.delete("source_chunks", ())
            if not deletion.cleared:
                raise StateError("LanceDB did not confirm the source vector sweep")
        return result
    finally:
        _deletion.reset(token)


class _BatchLanceDBVectorStore(defaults.LanceDBVectorStore):
    async def upsert(self, collection: str, records: Sequence[VectorRecord]) -> BulkResult:
        if isinstance(records, SnapshotVectorBatch):
            result = await records.insert_lance(self._raw(), collection)
            if result is not None:
                return result
        return await super().upsert(collection, records)

    async def delete(self, collection: str, ids: Sequence[str]) -> BulkResult:
        deletion = _deletion.get()
        if deletion is None:
            return await super().delete(collection, ids)
        if deletion.cleared:
            return BulkResult(succeeded_ids=tuple(ids))

        from lancedb.expr import col

        # The range is hidden and write-coordinated. SQL cascades may already
        # have removed children, so the incoming IDs can be incomplete or empty.
        indexes = MODE_INDEX_NAMES[self._storage_mode]
        kinds = tuple(_TABLE_KINDS.get(index, "other") for index in indexes)
        if deletion.on_progress is not None:
            await deletion.on_progress(kinds, None)
        for position, index in enumerate(indexes):
            try:
                table = await self._raw()._open_table(index)
                if table is None:
                    result = VectorTableResult(position, None, None)
                else:
                    started = perf_counter()
                    receipt = await table.delete(col("data_source_id") == deletion.data_source_id)
                    elapsed_ms = round((perf_counter() - started) * 1000)
                    result = VectorTableResult(position, getattr(receipt, "num_deleted_rows", None), elapsed_ms)
            except Exception as exc:
                # A failed_items list cannot signal a failure when there are no IDs.
                raise VectorSyncError(
                    provider=self.provider, collection=index, failed_ids=tuple(ids), retryable=True,
                    reason=f"LanceDB batch delete failed ({type(exc).__name__})",
                ) from exc
            if deletion.on_progress is not None:
                await deletion.on_progress(kinds, result)
        deletion.cleared = True
        return BulkResult(succeeded_ids=tuple(ids))


def install_lancedb_batch_delete() -> None:
    registry.register("vector", "lancedb", _BatchLanceDBVectorStore)
