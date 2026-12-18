from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from sag_api.enums import ConnectorKind, SourceStatus, SourceType
from sag_api.schemas.job import JobOut


class ConnectorOut(BaseModel):
    kind: str
    title: str
    description: str
    supports_sync: bool
    config_fields: list[dict[str, Any]]


class SourceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    connector_kind: ConnectorKind = ConnectorKind.FILE_UPLOAD
    config: dict[str, Any] = Field(default_factory=dict)


class SourceUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    description: str | None = None
    status: SourceStatus | None = None
    hidden: bool | None = None


class SourceEmbeddingOut(BaseModel):
    model: str
    dimensions: int | None = None


class SourceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    description: str
    source_type: SourceType
    connector_kind: ConnectorKind
    status: SourceStatus
    hidden: bool = False
    document_count: int
    snapshot_count: int = 0
    active_snapshot_id: str | None = None
    snapshot_revision: int = 0
    snapshot_operation_id: str | None = None
    chunk_count: int
    event_count: int
    extraction_models: list[str] = Field(default_factory=list)
    embedding_models: list[SourceEmbeddingOut] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    deletion_job: JobOut | None = None
