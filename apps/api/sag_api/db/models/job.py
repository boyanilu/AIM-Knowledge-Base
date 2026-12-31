from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, ForeignKey, Integer, cast
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.elements import ColumnElement

from sag_api.db.base import Base, Float64, IDMixin, LongText, TimestampMixin, UTCDateTime
from sag_api.enums import JobStatus, JobType


class Job(IDMixin, TimestampMixin, Base):
    __tablename__ = "jobs"

    type: Mapped[JobType] = mapped_column(SAEnum(JobType, native_enum=False, length=32))
    status: Mapped[JobStatus] = mapped_column(
        SAEnum(JobStatus, native_enum=False, length=16), default=JobStatus.QUEUED, index=True
    )
    source_id: Mapped[str | None] = mapped_column(
        ForeignKey("sources.id", ondelete="CASCADE"), nullable=True, index=True
    )
    document_id: Mapped[str | None] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=True, index=True
    )
    progress: Mapped[float] = mapped_column(Float64, default=0.0)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # A resume can reuse both attempts and started_at. Only a new worker claim advances this value.
    claim_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Also guard handlers that flush ORM attributes directly instead of issuing a conditional UPDATE.
    __mapper_args__ = {"eager_defaults": True, "version_id_col": claim_revision, "version_id_generator": False}
    payload: Mapped[dict] = mapped_column("payload_json", JSON, default=dict)
    # Image batches advance independently of the persisted Markdown request.
    image_checkpoint: Mapped[dict | None] = mapped_column(
        "image_checkpoint_json", JSON(none_as_null=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(LongText, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


def job_payload_matches(session: AsyncSession, expected: dict) -> ColumnElement[bool]:
    """Compare a saved payload for CAS without changing the JSON storage column."""
    if session.get_bind().dialect.name == "postgresql":
        # PostgreSQL JSON has no equality operator; JSONB compares its values.
        return cast(Job.payload, JSONB) == expected
    if session.get_bind().dialect.name == "mysql":
        # A bound JSON document is text on the MySQL wire. Compare JSON values
        # so object order and serialization whitespace do not affect the CAS.
        return Job.payload == cast(expected, JSON)
    return Job.payload == expected
