"""Durable requests and receipts used by the document jobs and publication service."""

from aimlab.sag.operations import (
    DeleteDataSourceRequest,
    DeleteSourceRequest,
    OperationContext,
    OperationResult,
    ProcessSourceRequest,
)
from aimlab.sag.pipeline import ChunkSetRef, EventSetRef
from aimlab.sag.storage import VectorTableResult

from sag_api.core.errors import ConflictError

__all__ = [
    "DeleteDataSourceRequest",
    "DeleteSourceRequest",
    "OperationContext",
    "OperationResult",
    "ProcessSourceRequest",
    "VectorTableResult",
    "document_references",
]


def document_references(result: OperationResult) -> tuple[ChunkSetRef, EventSetRef]:
    """Read the two stage receipts together before counting or publishing an input."""
    chunks = ChunkSetRef.model_validate(result.result["chunk_ref"])
    events = EventSetRef.model_validate(result.result["event_ref"])
    if chunks.source_id != result.source_id or events.source_id != result.source_id:
        raise ConflictError("文档结果引用与输入不一致")
    return chunks, events
