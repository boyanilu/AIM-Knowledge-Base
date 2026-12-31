from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Self

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    computed_field,
    field_validator,
    model_validator,
)

from sag_api.enums import DocumentStatus
from sag_api.parsing.document_paths import is_parsed_only
from sag_api.schemas.job import JobOut


class MessageItem(BaseModel):
    text: str
    author: str | None = None
    role: str | None = None
    ts: str | None = None
    thread: str | None = None


def ingest_input_error(text: str | None, messages: Sequence[object] | None) -> str | None:
    if text is not None and messages is not None:
        return "text 和 messages 不能同时提供，请分两次提交"
    if not text and not messages:
        return "请提供非空的 text 或 messages"
    return None


class IngestRequest(BaseModel):
    """统一写入：文本或一批消息，二选一。"""

    text: str | None = None
    title: str | None = None
    messages: list[MessageItem] | None = Field(default=None)

    @model_validator(mode="after")
    def validate_input(self) -> Self:
        if error := ingest_input_error(self.text, self.messages):
            raise ValueError(error)
        return self


class DocumentReprocessRequest(BaseModel):
    confirmation_token: str | None = Field(default=None, min_length=32, max_length=128)
    restart_from_original: bool = Field(default=False, strict=True)
    retry_from_checkpoint: bool = Field(default=False, strict=True)
    retry_images_only: bool = Field(default=False, strict=True)


class DocumentModelOut(BaseModel):
    model: str
    provider: str | None = None


class DocumentEmbeddingOut(DocumentModelOut):
    dimensions: int | None = None


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    source_id: str
    job_id: str | None = None
    filename: str
    content_type: str
    size_bytes: int
    status: DocumentStatus
    has_publication: bool
    deletion_job: JobOut | None = None
    chunk_count: int
    event_count: int
    progress: int
    processing_stage: str | None = None
    processed_chunks: int | None = None
    total_chunks: int | None = None
    processed_images: int | None = None
    total_images: int | None = None
    reused_images: int | None = None
    failed_images: int | None = None
    token_usage: int
    extraction_model: DocumentModelOut | None = None
    embedding_model: DocumentEmbeddingOut | None = Field(
        default=None, validation_alias=AliasChoices("embedding_model", "vector_identity"),
    )
    error: str | None
    error_layer: str | None = None
    error_stage: str | None = None
    parser_provider: str | None = None
    mineru_provider: str | None = None
    mineru_model: str | None = None
    parser_status: str | None = None
    fallback_from: str | None = None
    fallback_reason: str | None = None
    octx_installation_id: str | None = Field(default=None, exclude=True)
    octx_document_id: str | None = Field(default=None, exclude=True)
    storage_path: str | None = Field(default=None, exclude=True)
    created_at: datetime
    updated_at: datetime

    @computed_field
    @property
    def original_file_available(self) -> bool:
        """OCTX packages can carry parsed concepts without original attachment bytes."""
        return not is_parsed_only(self)

    @field_validator("extraction_model", "embedding_model", mode="before")
    @classmethod
    def omit_unnamed_model(cls, value: object) -> object:
        if isinstance(value, dict) and not value.get("model"):
            return None
        return value

    @field_validator("error", mode="before")
    @classmethod
    def redact_storage_error(cls, value: object, info: ValidationInfo) -> object:
        """Keep SQL and local storage details in server logs, not in the UI."""
        if not isinstance(value, str):
            return value
        normalized = value.lower()
        sql_markers = (
            "sqlite3.",
            "sqlalchemy.exc",
            "[sql:",
            "[parameters:",
            "sqlalche.me/e/",
        )
        if not any(marker in normalized for marker in sql_markers):
            return value
        if info.data.get("status") == DocumentStatus.DELETE_FAILED:
            return "文档删除失败，请重试；若仍失败，请查看服务日志。"
        if "foreign key constraint failed" in normalized:
            return "信息源初始化未完成，文档尚未入库，请重试。"
        return "文档入库失败，请重试；若仍失败，请查看服务日志。"
