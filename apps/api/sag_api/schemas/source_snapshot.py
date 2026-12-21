from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from sag_api.enums import JobStatus


class SnapshotEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(default="", max_length=100)
    note: str = Field(default="", max_length=2000)


class SnapshotCreate(SnapshotEdit):
    include_vectors: bool = True
    expected_revision: int = Field(ge=0)


class SnapshotRestore(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0)


class SnapshotOut(BaseModel):
    id: str
    name: str
    note: str
    created_at: datetime
    updated_at: datetime
    size_bytes: int
    document_count: int
    chunk_count: int
    event_count: int
    excluded_count: int
    extraction_models: list[str]
    embedding_model: str | None
    embedding_dimensions: int | None
    includes_vectors: bool
    requires_rebuild: bool


class SnapshotDocument(BaseModel):
    id: str
    filename: str
    size_bytes: int
    chunk_count: int
    event_count: int
    change: Literal["unchanged", "added", "changed", "removed"]


class SnapshotDetail(BaseModel):
    snapshot: SnapshotOut
    revision: int
    documents: list[SnapshotDocument]


class SnapshotOperation(BaseModel):
    id: str
    kind: Literal["create", "restore"]
    snapshot_id: str
    status: JobStatus
    progress: float
    elapsed_ms: int | None
    error: str | None


class SnapshotList(BaseModel):
    source_id: str
    revision: int
    active_snapshot_id: str | None
    ready_count: int
    excluded_count: int
    busy_count: int
    incomplete_image_documents: str | None = None
    total_bytes: int
    snapshots: list[SnapshotOut]
    operation: SnapshotOperation | None
