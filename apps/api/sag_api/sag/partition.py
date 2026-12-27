"""Delete only a retired partition, keeping the relational owner until all vectors are gone."""

import json
import re
from hashlib import sha256
from typing import Any

from aimlab.sag.operations import DeleteDataSourceRequest, DeleteSourceRequest, OperationContext, OperationResult
from aimlab.sag.storage import VectorTableResult, delete_unpublished_partition_rows, pending_partition_delete

from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ConflictError, UpstreamError
from sag_api.db.base import new_id


def range_delete_request(
    range_id: str, owner_id: str, *, operation_id: str | None = None,
) -> DeleteDataSourceRequest:
    operation_id = operation_id or new_id()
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


_VERSION_GC_OWNER = "source-version-gc"


def _version_command(
    source_id: str, range_id: str, resource_id: str | None, previous_id: str | None = None,
) -> DeleteDataSourceRequest:
    # Older collectors used new_id() and stored the command only in SAG.
    if previous_id and re.fullmatch(r"[0-9a-f]{32}", previous_id):
        return range_delete_request(range_id, _VERSION_GC_OWNER, operation_id=previous_id)
    operation_id = None
    if resource_id is not None:
        if not resource_id.strip():
            raise ConflictError("快照资源标识不能为空")
        identity = json.dumps([source_id, range_id, resource_id], separators=(",", ":")).encode()
        operation_id = "version-gc-" + sha256(identity).hexdigest()
    return range_delete_request(range_id, _VERSION_GC_OWNER, operation_id=operation_id)


def validate_retired_request(
    request: DeleteDataSourceRequest, job_id: str, source_id: str, range_id: str, resource_id: str,
) -> None:
    operation_id = request.context.operation_id
    expected = (
        range_delete_request(range_id, job_id, operation_id=operation_id)
        if request.context.owner_id == job_id
        else _version_command(source_id, range_id, resource_id, operation_id)
    )
    if request != expected:
        raise ConflictError("分区删除请求与当前快照资源不匹配")


async def version_delete_request(
    sessions, source_id: str, range_id: str, resource_id: str | None,
) -> tuple[DeleteDataSourceRequest, bool]:
    """Bind retries to one durable retirement, including pre-upgrade random IDs."""
    request = _version_command(source_id, range_id, resource_id)
    pending = await pending_partition_delete(
        sessions, range_id, owner_id=_VERSION_GC_OWNER, request_digest=request.context.request_digest,
    )
    if pending is None:
        return request, False
    if pending != _version_command(source_id, range_id, resource_id, pending.context.operation_id):
        raise ConflictError("未完成的分区删除与当前快照资源不匹配")
    return pending, True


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
