from __future__ import annotations

from sqlalchemy import JSON, BigInteger, Boolean, ForeignKey, Index, Integer, String, and_, case, select
from sqlalchemy import Enum as SAEnum
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, column_property, declared_attr, mapped_column

from sag_api.db.base import Base, IDMixin, LongText, TimestampMixin
from sag_api.db.models.job import Job
from sag_api.enums import DocumentStatus, JobType


class Document(IDMixin, TimestampMixin, Base):
    __tablename__ = "documents"
    __table_args__ = (
        Index("ix_documents_source_sag_source", "source_id", "sag_source_id"),
        Index("ix_documents_source_active_created", "source_id", "is_active", "created_at"),
    )

    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    filename: Mapped[str] = mapped_column(String(512))
    # Stable across restores, unlike the local row id and engine publication.
    snapshot_origin_id: Mapped[str | None] = mapped_column(String(32))
    content_type: Mapped[str] = mapped_column(String(128), default="application/octet-stream")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    storage_path: Mapped[str] = mapped_column(String(1024))
    status: Mapped[DocumentStatus] = mapped_column(
        SAEnum(DocumentStatus, native_enum=False, length=16), default=DocumentStatus.PENDING
    )
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    event_count: Mapped[int] = mapped_column(Integer, default=0)
    progress: Mapped[int] = mapped_column(Integer, default=0)
    # Display-only facts for the current execution, separate from durable checkpoints.
    processing_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    processed_chunks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_chunks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    processed_images: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_images: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reused_images: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed_images: Mapped[int | None] = mapped_column(Integer, nullable=True)
    processing_run_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    token_usage: Mapped[int] = mapped_column(BigInteger, default=0)
    error: Mapped[str | None] = mapped_column(LongText, nullable=True)
    # 失败归属：责任层（api/engine/llm/store）与链路环节（parse/chunk/extract/...），
    # 便于研发从导出日志直接定位。仅在 status=failed 时有值。
    error_layer: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error_stage: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # aimlab-sag ingest 返回的 source_id（用于溯源）
    sag_source_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_operation_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # Zero is reserved for rows predating publication qualification. New controls
    # bind this revision so a superseded candidate cannot switch publication.
    control_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # OCTX 更新先写入影子 installation；最终切换时只暴露新文档版本。
    octx_installation_id: Mapped[str | None] = mapped_column(
        ForeignKey("octx_installations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    octx_document_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    parser_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    mineru_provider: Mapped[str | None] = mapped_column(String(16), nullable=True)
    mineru_model: Mapped[str | None] = mapped_column(String(16), nullable=True)
    parser_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    fallback_from: Mapped[str | None] = mapped_column(String(16), nullable=True)
    fallback_reason: Mapped[str | None] = mapped_column(LongText, nullable=True)
    extraction_model: Mapped[dict | None] = mapped_column(
        "extraction_model_json", JSON(none_as_null=True), nullable=True
    )
    # Identity of the embedding configuration that produced this document's
    # current vectors.  The endpoint is represented only by a one-way
    # fingerprint; credentials and the raw URL are never persisted.
    vector_identity: Mapped[dict | None] = mapped_column(
        "vector_identity_json",
        JSON,
        nullable=True,
    )

    @hybrid_property
    def has_publication(self) -> bool:
        """A candidate's execution state does not revoke its prior publication."""
        return bool(
            self.is_active and self.control_revision > 0 and self.sag_source_id
            and self.status not in {DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED}
        )

    @has_publication.inplace.expression
    @classmethod
    def _has_publication_expression(cls):
        return and_(
            cls.is_active.is_(True), cls.control_revision > 0,
            cls.sag_source_id.is_not(None), cls.sag_source_id != "",
            cls.status.not_in([DocumentStatus.DELETING, DocumentStatus.DELETE_FAILED]),
        )

    @declared_attr
    def has_incomplete_image_index(cls) -> Mapped[bool]:
        """Archive inventory only. A reparse changes stage and revision before replacing the publication."""
        unfinished = select(Job.id).where(
            Job.document_id == cls.id, Job.source_id == cls.source_id,
            Job.type == JobType.PROCESS_DOCUMENT,
            Job.image_checkpoint["phase"].as_string() == "image_indexing",
            Job.image_checkpoint["operation_id"].as_string() == cls.published_operation_id,
            Job.image_checkpoint["publication_id"].as_string() == cls.sag_source_id,
        ).correlate_except(Job).exists()
        # CASE short-circuits the correlated lookup even in SQLite's SELECT list.
        return column_property(
            case(
                (cls.status == DocumentStatus.READY, False),
                (~cls.has_publication, False),
                (cls.processing_stage == "image_indexing", True),
                else_=unfinished,
            ),
            deferred=True, raiseload=True,
        )
