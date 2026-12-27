"""Manifest visibility shared by relational readers and the vector rebuild."""

from collections.abc import Sequence

from aimlab.sag.db.models import Article, SAGDataSourceManifest, SAGSourceManifest, SourceChunk, SourceEvent
from sqlalchemy import and_, false, or_, select, tuple_


def visible_generation(
    model: type[SourceChunk] | type[SourceEvent] | type[Article], *, data_source_id: str | None = None,
):
    """Match the ready generation, or a generation-less row of a never-managed input."""
    if model is Article:
        # The article carrier can be staged before its new chunks become visible.
        source_id = Article.id
        generation_id = Article.extra_data["sag_pipeline"]["generation_id"].as_string()
    else:
        source_id = model.source_id
        generation_id = model.generation_id
    namespace = model.data_source_id if data_source_id is None else data_source_id
    manifests = select(SAGSourceManifest.source_id).where(SAGSourceManifest.data_source_id == namespace)
    ready = manifests.where(SAGSourceManifest.status == "ready")
    if data_source_id is None:
        # Point reads and cross-source joins look up just the matching manifest by primary key.
        same_input = SAGSourceManifest.source_id == source_id
        managed = manifests.where(same_input).correlate(model).exists()
        active = ready.where(
            same_input, SAGSourceManifest.active_generation_id == generation_id,
        ).correlate(model).exists()
    else:
        # For aggregates, let SQLite build the set of visible pairs once per query.
        managed = source_id.in_(manifests)
        active = tuple_(source_id, generation_id).in_(ready.add_columns(SAGSourceManifest.active_generation_id))
    inactive_source = (
        select(SAGDataSourceManifest.data_source_id)
        .where(
            SAGDataSourceManifest.data_source_id == namespace,
            SAGDataSourceManifest.active.is_(False),
        )
        .correlate(model)
        .exists()
    )
    visible = and_(~inactive_source, or_(active, and_(generation_id.is_(None), ~managed)))
    return visible if data_source_id is None else and_(model.data_source_id == data_source_id, visible)


def visible_events(data_source_id: str, source_ids: Sequence[str]):
    if not data_source_id or not source_ids:
        return false()
    return and_(
        SourceEvent.source_id.in_(source_ids),
        SourceEvent.not_deleted(),
        visible_generation(SourceEvent, data_source_id=data_source_id),
    )
