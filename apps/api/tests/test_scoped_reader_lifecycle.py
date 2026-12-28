"""Scoped SQL readers must honor storage overrides and hold their runtime until the query finishes."""

import asyncio
from types import SimpleNamespace

import pytest
from aimlab.sag.db.models import (
    DataSource,
    Entity,
    EventEntity,
    SAGDataSourceManifest,
    SAGSourceManifest,
    SourceChunk,
    SourceEvent,
)
from aimlab.sag.readers import ContentQueries
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable

from sag_api.sag import RetrievedSection
from sag_api.sag.engine_manager import _Slot
from tests.test_engine_batch_access import manager as manager


async def _store(label):
    """Put both IDs in each database so incorrect routing returns plausible but wrong results."""
    db = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with db.begin() as conn:
        for model in (SourceEvent, SourceChunk, Entity, EventEntity, SAGDataSourceManifest, SAGSourceManifest):
            await conn.execute(CreateTable(model.__table__))
    sessions = async_sessionmaker(db)
    async with sessions.begin() as session:
        for scid in ("blue", "red"):
            marker = f"{label}-{scid}"
            scope = dict(data_source_id=scid, source_id="doc", source_type="ARTICLE")
            session.add_all([
                SourceChunk(id=f"chunk-{scid}", heading=marker, content=marker, **scope),
                SourceEvent(
                    id=f"event-{scid}", chunk_id=f"chunk-{scid}", title=marker, summary="", content=marker, **scope,
                ),
                Entity(
                    id=f"entity-{scid}", data_source_id=scid, entity_type_id="tag", type="tag",
                    name=marker, normalized_name=marker,
                ),
                EventEntity(
                    id=f"link-{scid}", event_id=f"event-{scid}", entity_id=f"entity-{scid}",
                    weight=2 if scid == "red" else 1,
                ),
            ])
    relational = SimpleNamespace(session_factory=lambda: sessions)
    return SimpleNamespace(resources=SimpleNamespace(relational=relational), aclose=db.dispose)


@pytest.fixture
async def stores(manager, tmp_path):
    override = SimpleNamespace(config={"engine": {"data_dir": str(tmp_path / "custom")}})
    manager._slots["red"] = _Slot(await _store("default"), manager._config_for(None))
    manager._slots["other"] = _Slot(await _store("custom"), manager._config_for(override))
    return override


async def test_read_borrows_only_a_matching_store_and_preserves_the_cold_partition(manager, stores):
    kwargs = {"source": stores, "source_ids": ("doc",)}
    assert (await manager.get_chunk("blue", "chunk-blue", **kwargs)).content == "custom-blue"
    assert [row["heading"] for row in await manager.grep_chunks("blue", "blue", **kwargs)] == ["custom-blue"]
    assert set(manager._slots) == {"red", "other"}
    manager._slots["blue"] = manager._slots.pop("other")
    detail = await manager.universe_node_detail("blue", "event", "event-blue", **kwargs)
    assert detail["label"] == "custom-blue"


async def test_graph_ranks_across_stores_and_hydrates_only_selected_edges(manager, stores):
    sections = [
        RetrievedSection(source_config_id=scid, source_id=doc, chunk_id=f"chunk-{scid}", score=score)
        for scid, doc, score in (("blue", "doc", 0.7), ("red", "doc", 0.8), ("blue", "hidden", 1.0))
    ]
    args = sections, {"red": None, "blue": stores}
    scope = {"blue": ("doc",), "red": ("doc",)}
    result = await manager.graph_for_sections(*args, source_ids_by_config=scope)
    assert [event.title for event in result.events] == ["default-red", "custom-blue"]
    assert {entity.name for entity in result.entities} == {"default-red", "custom-blue"}
    assert [edge.event_id for edge in result.associations] == ["event-red", "event-blue"]
    page = await manager.graph_for_sections(*args, source_ids_by_config=scope, event_limit=1)
    assert [event.title for event in page.events] == ["default-red"]
    assert [entity.name for entity in page.entities] == ["default-red"]
    assert set(manager._slots) == {"red", "other"}


async def test_settings_reset_waits_for_inflight_sql_reader(manager, stores, monkeypatch):
    started, resume = asyncio.Event(), asyncio.Event()
    original = ContentQueries.chunk

    async def blocked(self, *args, **kwargs):
        started.set()
        await resume.wait()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(ContentQueries, "chunk", blocked)
    settings = manager._settings.model_copy(update={"embedding_model": "changed"})
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        read = tasks.create_task(manager.get_chunk("blue", "chunk-blue", source=stores))
        await started.wait()
        reset = tasks.create_task(manager.apply_settings(settings, reset_engines=True))
        while not manager._lifecycle_gate._waiting_writers and not reset.done():
            await asyncio.sleep(0)
        assert not reset.done()
        resume.set()
    assert read.result().content == "custom-blue"
    assert not manager._slots


async def test_empty_scope_never_opens_storage_and_cold_read_never_registers_a_deleted_source(manager):
    assert await manager.get_chunk("retired", "chunk", source_ids=()) is None
    assert not (await manager.universe_timeline("retired", source_ids=(), source_revision="1")).bundles
    graph = await manager.graph_for_sections(
        [RetrievedSection(source_config_id="retired", chunk_id="chunk")],
        {"retired": None}, source_ids_by_config={"retired": ()},
    )
    assert not graph.events and not manager._slots
    assert await manager.get_chunk("retired", "chunk") is None
    sessions = manager._slots["retired"].engine.resources.relational.session_factory()
    async with sessions() as session:
        assert await session.get(DataSource, "retired") is None
    await manager.provision("retired")
    async with sessions() as session:
        assert await session.get(DataSource, "retired") is not None
