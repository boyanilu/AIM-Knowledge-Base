from __future__ import annotations

from sqlalchemy import JSON, Boolean, Integer, String
from sqlalchemy import Enum as SAEnum
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column

from sag_api.db.base import Base, IDMixin, LongText, TimestampMixin
from sag_api.enums import ConnectorKind, SourceStatus, SourceType


class Source(IDMixin, TimestampMixin, Base):
    """信源 —— 与 aimlab-sag 的一个数据源（source_config_id）一一对应。"""

    __tablename__ = "sources"

    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(LongText, default="")
    source_type: Mapped[SourceType] = mapped_column(
        SAEnum(SourceType, native_enum=False, length=16), default=SourceType.DOCUMENT
    )
    connector_kind: Mapped[ConnectorKind] = mapped_column(
        SAEnum(ConnectorKind, native_enum=False, length=32),
        default=ConnectorKind.FILE_UPLOAD,
    )
    # aimlab-sag 数据源标识（一实例一源）
    sag_source_config_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # 连接器配置 + 引擎覆盖（如 per-source language / entity_types）
    config: Mapped[dict] = mapped_column("config_json", JSON, default=dict)
    status: Mapped[SourceStatus] = mapped_column(
        SAEnum(SourceStatus, native_enum=False, length=16), default=SourceStatus.ACTIVE
    )
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    snapshot_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    active_snapshot_id: Mapped[str | None] = mapped_column(String(32))
    snapshot_job_id: Mapped[str | None] = mapped_column(String(32))
    document_count: Mapped[int] = mapped_column(Integer, default=0)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    event_count: Mapped[int] = mapped_column(Integer, default=0)

    @hybrid_property
    def is_deleting(self) -> bool:
        return self.status in {SourceStatus.DELETING, SourceStatus.DELETE_FAILED}

    @is_deleting.inplace.expression
    @classmethod
    def _is_deleting_expression(cls):
        return cls.status.in_([SourceStatus.DELETING, SourceStatus.DELETE_FAILED])
