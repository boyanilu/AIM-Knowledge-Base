"""Delete only a retired partition, keeping the relational owner until all vectors are gone."""

import json
from hashlib import sha256
from typing import Any

from aimlab.sag.core.adapters import Filter, VectorQuery
from aimlab.sag.db.models import DataSource, Entity, KBDocument, SourceEvent
from aimlab.sag.operations import DeleteDataSourceRequest, DeleteSourceRequest, OperationContext, OperationResult
from sqlalchemy import and_, delete, select

from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ConflictError, UpstreamError
from sag_api.db.base import new_id
from sag_api.sag.octx_vector_protocol import ROLE_STORAGE


def range_delete_request(range_id: str, owner_id: str) -> DeleteDataSourceRequest:
    operation_id = new_id()
    digest = sha256(json.dumps(
        {"operation_type": "delete_data_source", "data_source_id": range_id},
        sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()
    return DeleteDataSourceRequest(
        context=OperationContext(
            operation_id=operation_id, idempotency_key=operation_id, request_digest=digest,
            fence_scope=range_id, fence_token=1, owner_id=owner_id, isolation="input",
        ), data_source_id=range_id,
    )


def require_delete_completion(
    request: DeleteSourceRequest | DeleteDataSourceRequest, result: OperationResult,
) -> None:
    """Only the bound public receipt may authorize application file cleanup."""
    input_delete = isinstance(request, DeleteSourceRequest)
    operation_type = "delete_source" if input_delete else "delete_data_source"
    input_id = request.source_id if input_delete else None
    if (
        not isinstance(result, OperationResult)
        or result.operation_id != request.context.operation_id
        or result.idempotency_key != request.context.idempotency_key
        or result.request_digest != request.context.request_digest
        or result.operation_type != operation_type
        or result.data_source_id != request.data_source_id
        or result.source_id != input_id
        or result.fence_token != request.context.fence_token
    ):
        raise ConflictError("删除回执与请求不匹配", layer=ErrorLayer.ENGINE, stage=ErrorStage.PERSIST)
    if result.status != "succeeded" or result.checkpoint != "ready":
        raise UpstreamError(
            result.failure_message or "持久删除尚未完成", layer=ErrorLayer.ENGINE, stage=ErrorStage.PERSIST,
            retryable=bool(result.retryable) if result.status == "failed" else True,
        )
    if (result.result or {}).get("target") != ("source" if input_delete else "data_source"):
        raise ConflictError("删除回执缺少完成目标", layer=ErrorLayer.ENGINE, stage=ErrorStage.PERSIST)


async def sweep_partition_vectors(vector: Any, partition: str) -> None:
    """Drain the first page repeatedly. Never skip rows by advancing an offset after deletion."""
    if not partition or not partition.strip():
        raise ValueError("A source partition is required")
    names = await vector.schema_object_names()
    collections = sorted({collection for collection, _ in ROLE_STORAGE.values()} & names)
    if not collections:
        return
    # A partial Elasticsearch write may not be searchable yet.
    await vector.publish(collections)
    request = VectorQuery(filters=Filter.eq("data_source_id", partition), limit=512)
    for collection in collections:
        previous: set[str] = set()
        while hits := await vector.query(collection, request):
            ids = tuple(hit.id for hit in hits)
            if any(not hit.id or hit.payload.get("data_source_id") != partition for hit in hits):
                raise RuntimeError("Out-of-scope partition vector")
            if len(set(ids)) != len(ids) or previous.intersection(ids):
                raise RuntimeError("Partition vector sweep did not converge")
            result = await vector.delete(collection, ids)
            if result.failure_count or len(result.succeeded_ids) != len(ids) or set(result.succeeded_ids) != set(ids):
                raise RuntimeError("Incomplete partition vector deletion")
            await vector.publish((collection,))
            previous = set(ids)


async def delete_partition_rows(sessions: Any, partition: str) -> None:
    async with sessions.begin() as session:
        def matches(column):
            # Keep the indexed comparison and check the bytes as well on case-insensitive stores.
            if session.get_bind().dialect.name == "mysql":
                from sqlalchemy import cast, literal
                from sqlalchemy.dialects.mysql import BINARY

                return and_(column == partition, cast(column, BINARY) == cast(literal(partition), BINARY))
            return column == partition

        # MySQL collations can match a different case or a trailing space.
        found = await session.scalar(select(DataSource.id).where(DataSource.id == partition))
        if found is not None and found != partition:
            raise ValueError("Ambiguous source partition")
        # Events and entities restrict parent deletion. KBDocument has no FK.
        for model in (SourceEvent, Entity, KBDocument):
            await session.execute(delete(model).where(matches(model.data_source_id)))
        await session.execute(delete(DataSource).where(matches(DataSource.id)))


async def delete_source_partition(
    source_config_id: str, *, sag_session_factory: Any, vector_client: Any,
) -> None:
    """Collect an unpublished OCTX or bundle partition. Failed sweeps can be replayed."""
    if sag_session_factory is None or vector_client is None:
        raise RuntimeError("Missing partition storage")
    await sweep_partition_vectors(vector_client, source_config_id)
    await delete_partition_rows(sag_session_factory, source_config_id)
