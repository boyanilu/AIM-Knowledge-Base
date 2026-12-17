from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sag_api.enums import JobStatus, JobType


class VectorTableProgress(BaseModel):
    kind: Literal["entities", "events", "associations", "chunks", "other"]
    status: Literal["pending", "deleted", "skipped"]
    deleted_rows: int | None = None
    elapsed_ms: int | None = None


class SourceDeletionPartition(BaseModel):
    tables: list[VectorTableProgress]
    completed: bool


class SourceDeletionProgress(BaseModel):
    partition: int = Field(ge=1)
    partitions: list[SourceDeletionPartition]


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    type: JobType
    status: JobStatus
    source_id: str | None
    document_id: str | None
    progress: float
    stage: str | None = None
    deletion_progress: SourceDeletionProgress | None = None
    attempts: int
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @model_validator(mode="before")
    @classmethod
    def extract_deletion_from_payload(cls, value: object) -> object:
        payload = value.get("payload") if isinstance(value, dict) else getattr(value, "payload", None)
        if not isinstance(payload, dict):
            return value
        stage = payload.get("delete_stage")
        if not isinstance(stage, str) or not stage:
            return value
        fields = dict(value) if isinstance(value, dict) else {
            name: getattr(value, name) for name, field in cls.model_fields.items() if field.is_required()
        }
        fields.setdefault("stage", stage)
        if fields.get("type") == JobType.DELETE_SOURCE:
            # Only expose the typed summary. Range IDs and cleanup paths stay private.
            fields.setdefault("deletion_progress", payload.get("delete_progress"))
        return fields
