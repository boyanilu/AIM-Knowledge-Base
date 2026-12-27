"""Delete only a retired partition, keeping the relational owner until all vectors are gone."""

import json
from hashlib import sha256
from typing import Any

from aimlab.sag.operations import DeleteDataSourceRequest, DeleteSourceRequest, OperationContext, OperationResult
from aimlab.sag.storage import VectorTableResult, delete_unpublished_partition_rows

from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ConflictError, UpstreamError
from sag_api.db.base import new_id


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
    """For unpublished partitions, require every announced table before removing SQL rows."""
    expected = 0

    async def record_plan(kinds: tuple[str, ...], result: VectorTableResult | None) -> None:
        nonlocal expected
        if result is None:
            expected = len(kinds)

    receipts = await vector.delete_partition(partition, on_progress=record_plan)
    if (
        not expected or not isinstance(receipts, tuple) or len(receipts) != expected
        or any(not isinstance(item, VectorTableResult) or item.position != i for i, item in enumerate(receipts))
    ):
        raise RuntimeError("Incomplete partition vector deletion")


async def delete_source_partition(
    source_config_id: str, *, sag_session_factory: Any, vector_client: Any,
) -> None:
    """Collect an unpublished OCTX or bundle partition. Failed sweeps can be replayed."""
    if sag_session_factory is None or vector_client is None:
        raise RuntimeError("Missing partition storage")
    await sweep_partition_vectors(vector_client, source_config_id)
    await delete_unpublished_partition_rows(sag_session_factory, source_config_id)
