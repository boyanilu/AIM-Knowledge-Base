from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, model_validator

from sag_api.enums import JobStatus, JobType


class JobOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    type: JobType
    status: JobStatus
    source_id: str | None
    document_id: str | None
    progress: float
    stage: str | None = None
    attempts: int
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @model_validator(mode="before")
    @classmethod
    def extract_stage_from_payload(cls, value: object) -> object:
        if isinstance(value, dict):
            if "stage" not in value:
                payload = value.get("payload")
                if isinstance(payload, dict):
                    stage = payload.get("delete_stage") or payload.get("stage")
                    if isinstance(stage, str) and stage:
                        return {**value, "stage": stage}
            return value
        payload = getattr(value, "payload", None)
        if isinstance(payload, dict):
            stage = payload.get("delete_stage") or payload.get("stage")
            if isinstance(stage, str) and stage:
                return {
                    "id": value.id,
                    "type": value.type,
                    "status": value.status,
                    "source_id": value.source_id,
                    "document_id": value.document_id,
                    "progress": value.progress,
                    "stage": stage,
                    "attempts": value.attempts,
                    "error": value.error,
                    "created_at": value.created_at,
                    "started_at": value.started_at,
                    "finished_at": value.finished_at,
                }
        return value
