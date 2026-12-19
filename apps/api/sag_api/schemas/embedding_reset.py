from typing import Literal

from pydantic import BaseModel, Field

from sag_api.core.chatbot_config import Draft, EmbeddingModelDraft
from sag_api.enums import JobStatus

ResetScope = Literal["all", "images_only"]


class ResetPreviewRequest(Draft):
    scope: ResetScope = "all"
    target: EmbeddingModelDraft = Field(default_factory=EmbeddingModelDraft)


class ResetConfirmation(ResetPreviewRequest):
    confirmation_token: str = Field(min_length=32, max_length=2048)


class EmbeddingModel(BaseModel):
    model: str
    provider: str
    dimensions: int


class EmbeddingUsage(BaseModel):
    model: str | None
    provider: str | None
    dimensions: int | None
    document_count: int


class ImageResetFailure(BaseModel):
    source_id: str
    document_id: str
    filename: str
    error_type: str


class ImageResetSummary(BaseModel):
    image_references: int = 0
    image_filtered: int = 0
    image_total: int = 0
    image_reused: int = 0
    image_pending: int = 0
    image_failed: int = 0
    image_failures: list[ImageResetFailure] = Field(default_factory=list)


class ResetPreview(ImageResetSummary):
    scope: ResetScope = "all"
    confirmation_token: str
    target: EmbeddingModel
    distribution: list[EmbeddingUsage]
    source_count: int
    document_count: int


class ResetStatus(ImageResetSummary):
    scope: ResetScope = "all"
    id: str
    status: JobStatus
    stage: str
    failed_stage: str | None = None
    progress: float
    target: EmbeddingModel
    error: str | None
    source_count: int
    document_count: int
    current_source: str | None = None
    completed_sources: int = 0
    completed_vectors: int = 0
    total_vectors: int = 0
    completed_documents: int = 0
    image_indexed: int = 0
