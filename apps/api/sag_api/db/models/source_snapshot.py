"""The source row is the publication pointer. A resource without a cache owner is disposable."""

from sqlalchemy import JSON, BigInteger, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from sag_api.db.base import Base, IDMixin, LongText, TimestampMixin


class SourceSnapshot(IDMixin, TimestampMixin, Base):
    __tablename__ = "source_snapshots"
    __table_args__ = (Index("ix_source_snapshots_source_created", "source_id", "created_at"),)

    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100))
    note: Mapped[str] = mapped_column(LongText, default="")
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    digest: Mapped[str] = mapped_column(String(128))
    summary: Mapped[dict] = mapped_column(JSON)
    # Lists and progress polling never load the private file and document inventory.
    manifest: Mapped[dict] = mapped_column(JSON, deferred=True)


class SnapshotResource(IDMixin, TimestampMixin, Base):
    """Durable ownership of staged, parked or retired resources outside business SQL.

    Record the exact targets before writing. Publication consumes the staging
    row in its own transaction. A parked partition stays owned until activated
    or its snapshot is removed. No directory scan or age heuristic is needed.
    """

    __tablename__ = "snapshot_resources"

    source_id: Mapped[str] = mapped_column(ForeignKey("sources.id", ondelete="CASCADE"), index=True)
    cache_for: Mapped[str | None] = mapped_column(
        ForeignKey("source_snapshots.id", ondelete="SET NULL"), unique=True,
    )
    job_id: Mapped[str | None] = mapped_column(String(32))
    archive_id: Mapped[str | None] = mapped_column(String(32))
    partition_id: Mapped[str | None] = mapped_column(String(64), unique=True)
    generation: Mapped[str | None] = mapped_column(String(64))
    # Snapshot document id -> local document id in this engine partition.
    documents: Mapped[dict] = mapped_column(JSON, default=dict)
