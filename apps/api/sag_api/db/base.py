"""声明式基类与通用 Mixin。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Float, String, Text
from sqlalchemy.dialects.mysql import DATETIME, DOUBLE, LONGTEXT
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql.expression import FunctionElement
from sqlalchemy.types import TypeDecorator

# In MySQL mode plain TEXT is limited to 64 KiB. Keep full responses and
# parser output, double precision graph coordinates and UTC microseconds.
LongText = Text().with_variant(LONGTEXT(), "mysql")
Float64 = Float().with_variant(DOUBLE(asdecimal=False), "mysql")


class CoordinateJSON(JSON):
    """Use the normal JSON codec for graph and page coordinates."""


@compiles(CoordinateJSON, "mysql")
def _coordinate_storage(element, compiler, **kw):
    # OceanBase's binary JSON parser can change the last bit of a double.
    # These fields are read as a whole, so keep the original round-trip spelling.
    return "LONGTEXT"


def new_id() -> str:
    return uuid.uuid4().hex


class Base(DeclarativeBase):
    # MySQL-mode OceanBase has no INSERT RETURNING. Load server timestamps
    # during flush so reading a just-created object never starts implicit I/O.
    __mapper_args__ = {"eager_defaults": True}


class UTCDateTime(TypeDecorator[datetime]):
    """Store instants in UTC and always return timezone-aware datetimes.

    SQLite drops timezone metadata for ``DateTime`` values. The decorator keeps
    its persisted value in UTC and restores the missing UTC tzinfo on reads;
    timezone-aware databases retain their native timestamp semantics.
    """

    impl = DateTime
    cache_ok = True

    def __init__(self) -> None:
        super().__init__(timezone=True)

    def load_dialect_impl(self, dialect):
        if dialect.name == "mysql":
            return dialect.type_descriptor(DATETIME(fsp=6))
        return super().load_dialect_impl(dialect)

    def process_bind_param(self, value: datetime | None, _dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    def process_result_value(self, value: datetime | None, _dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class CurrentTimestamp(FunctionElement):
    inherit_cache = True
    type = UTCDateTime()


@compiles(CurrentTimestamp)
def _current_timestamp(element, compiler, **kw):
    return "CURRENT_TIMESTAMP"


@compiles(CurrentTimestamp, "mysql")
def _current_timestamp_mysql(element, compiler, **kw):
    return "CURRENT_TIMESTAMP(6)"


class IDMixin:
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), server_default=CurrentTimestamp(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), server_default=CurrentTimestamp(), onupdate=CurrentTimestamp(), nullable=False
    )
