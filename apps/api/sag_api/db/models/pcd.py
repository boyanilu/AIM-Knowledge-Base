"""Derived PCD data, scoped to one published input and replaced atomically."""

from sqlalchemy import JSON, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from sag_api.db.base import Base, CoordinateJSON, IDMixin, LongText


class PcdIndex(IDMixin, Base):
    __tablename__ = "pcd_indexes"
    __table_args__ = (Index("ix_pcd_fastener_device", "fastener", "device"),)

    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), unique=True)
    source_id: Mapped[str] = mapped_column(String(32), index=True)
    config_id: Mapped[str] = mapped_column(String(64))
    input_id: Mapped[str] = mapped_column(String(64))
    operation_id: Mapped[str | None] = mapped_column(String(128))
    sha256: Mapped[str] = mapped_column(String(64))
    method: Mapped[str] = mapped_column(String(16))
    incomplete: Mapped[bool]
    rejected_rows: Mapped[list[int]] = mapped_column(JSON)
    simulated: Mapped[bool]
    code: Mapped[str] = mapped_column(String(128), index=True)
    number: Mapped[str] = mapped_column(String(128), index=True)
    revision: Mapped[str] = mapped_column(String(16))
    revision_state: Mapped[str] = mapped_column(String(16))
    fastener: Mapped[str] = mapped_column(String(128))
    device: Mapped[str] = mapped_column(String(128), index=True)


class PcdIndexProgress(Base):
    """Last committed rebuild per PDF, including PDFs without a PCD table."""

    __tablename__ = "pcd_index_progress"

    document_id: Mapped[str] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), primary_key=True)
    build_key: Mapped[str] = mapped_column(String(64))
    index_id: Mapped[str | None] = mapped_column(ForeignKey("pcd_indexes.id", ondelete="CASCADE"), index=True)


class PcdCondition(Base):
    """One physical row. Only the middle cell can be absent in the supported templates."""

    __tablename__ = "pcd_conditions"
    __table_args__ = (
        Index("ix_pcd_entry", "entry", "entry_um"),
        Index("ix_pcd_middle", "middle", "middle_um"),
        Index("ix_pcd_exit", "exit", "exit_um"),
    )

    index_id: Mapped[str] = mapped_column(ForeignKey("pcd_indexes.id", ondelete="CASCADE"), primary_key=True)
    row_no: Mapped[int] = mapped_column(primary_key=True)
    raw: Mapped[str] = mapped_column(LongText)
    bbox: Mapped[list | None] = mapped_column(CoordinateJSON)
    entry: Mapped[str] = mapped_column(String(128))
    entry_um: Mapped[int]
    middle: Mapped[str | None] = mapped_column(String(128))
    middle_um: Mapped[int | None]
    exit: Mapped[str] = mapped_column(String(128))
    exit_um: Mapped[int]
    total_um: Mapped[int] = mapped_column(index=True)
    outside_range: Mapped[bool]


class PcdReference(Base):
    """A drawing (empty item) or the reference printed for one control item."""

    __tablename__ = "pcd_references"

    index_id: Mapped[str] = mapped_column(ForeignKey("pcd_indexes.id", ondelete="CASCADE"), primary_key=True)
    identifier: Mapped[str] = mapped_column(String(128), primary_key=True, index=True)
    item: Mapped[str] = mapped_column(String(64), primary_key=True)
