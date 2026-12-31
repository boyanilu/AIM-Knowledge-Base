"""Round-trip actual SAG SQLite and LanceDB partitions with an offline embedding stub."""

import asyncio
from decimal import Decimal
from uuid import uuid4

import pytest
from aimlab.sag.db.models import (
    Article,
    ArticleSection,
    DataSource,
    Entity,
    EntityType,
    EventEntity,
    SAGSourceManifest,
    SourceChunk,
    SourceEvent,
)
from aimlab.sag.storage import VectorRecord
from sqlalchemy import delete, insert, select

from sag_api.core.config import Settings
from sag_api.core.errors import ConfigurationError
from sag_api.db.models import Document, Source
from sag_api.enums import DocumentStatus
from sag_api.sag import EngineManager
from sag_api.sag.octx_vector_rebuilder import rebuild_vectors
from sag_api.sag.source_version import capture, drop_partition, materialize, verify_partition
from tests.test_document_durable_processing import admitted_document_task as admitted_document_task


async def _graph(manager):
    source = Source(id="demo", name="资料", sag_source_config_id=uuid4().hex)
    config = source.sag_source_config_id
    sessions = await manager.get_sag_session_factory(config, source)
    vector = await manager.get_vector_store(config, source)
    docs = [
        Document(
            source_id=source.id, sag_source_id=key, is_active=True, status=DocumentStatus.READY,
            control_revision=1, chunk_count=1, event_count=events,
        )
        for key, events in (("new", 2), ("legacy", 0))
    ]
    async with sessions.begin() as session:
        session.add(SAGSourceManifest(
            data_source_id=config, source_id="new", source_type="ARTICLE", active_generation_id="current",
            operation_id="test", fence_scope="test", fence_token=1, status="ready", chunk_count=1, event_count=2,
        ))
        for key in ("new", "legacy", "outside"):
            session.add(Article(id=key, data_source_id=config, title=key, content=f"body-{key}"))
        session.add(EntityType(id="type", scope="source", data_source_id=config, type="topic", name="Topic"))
        await session.flush()
        for key, generation in (("new", "current"), ("legacy", None), ("new", "old"), ("outside", None)):
            marker = generation or key
            session.add(ArticleSection(
                id="s-" + marker, article_id=key, rank=1, generation_id=generation, heading=marker, content=marker,
                raw_content="原始 " + marker, image_url="assets/example.png",
            ))
            session.add(SourceChunk(
                id="c-" + marker, data_source_id=config, article_id=key, source_id=key, source_type="ARTICLE",
                generation_id=generation, heading=marker, content="content-" + marker, references=["s-" + marker],
                extra_data={"octx": {"record_id": "exchange"}} if key == "legacy" else None,
            ))
        session.add(Entity(
            id="entity", data_source_id=config, entity_type_id="type", type="topic", name="Name",
            normalized_name="name", float_value=Decimal("1234.5600"),
        ))
        session.add(SourceEvent(
            id="excluded", title="excluded", summary="", content="", article_id="outside",
            source_type="ARTICLE", source_id="outside", data_source_id=config, chunk_id="c-outside",
        ))
        await session.flush()
        for name, parent, generation in (
            ("parent", "excluded", "current"), ("child", "parent", "current"), ("stale", None, "old"),
        ):
            session.add(SourceEvent(
                id=name, title=name, summary=name, content="text", article_id="new", source_type="ARTICLE",
                source_id="new", data_source_id=config, chunk_id="c-" + generation, parent_id=parent,
                references=["s-" + generation], generation_id=generation, level=int(bool(parent)),
            ))
            await session.flush()
        session.add(EventEntity(id="link", entity_id="entity", event_id="child", weight=Decimal("1.25")))
    return source, docs, sessions, vector


_VECTOR = [0.25, 0.75] * 8


@pytest.fixture
async def manager(tmp_path):
    # The SAG LanceDB backend intentionally ignores vectors with <= 8 values.
    engine = EngineManager(Settings(
        _env_file=None, data_dir=str(tmp_path / "store"), embedding_schema_dimensions=len(_VECTOR),
        llm_model="offline", llm_api_key="offline", llm_base_url="https://example.invalid/v1",
    ))
    try:
        yield engine
    finally:
        await engine.aclose_all()


class _OfflineEmbedding:
    async def batch_generate(self, texts):
        return [_VECTOR for _ in texts]


async def test_native_version_reuses_vectors_and_restores_only_visible_records(
    tmp_path, manager, monkeypatch,
):
    source, docs, sessions, vector = await _graph(manager)
    original = source.sag_source_config_id
    await rebuild_vectors(
        original, {}, session_factory=sessions, vector_store=vector, embedding_client=_OfflineEmbedding(),
    )
    # Untitled native chunks are allowed to have a content vector only.
    chunk, = await vector.get_many("source_chunks", ["c-current"])
    del chunk.vectors["heading_vector"]
    await vector.upsert("source_chunks", [chunk])
    # Distinguish the two roles and records in a batch containing a null heading.
    legacy, = await vector.get_many("source_chunks", ["c-legacy"])
    legacy.vectors["heading_vector"] = [0.5] * len(_VECTOR)
    legacy.vectors["content_vector"] = _VECTOR[::-1]
    await vector.upsert("source_chunks", [legacy])
    assert await capture(manager, source, docs, tmp_path, include_vectors=True)
    before = {path.name: path.read_bytes() for path in tmp_path.glob("graph*")}

    async def forbid_embedding(_texts):
        raise AssertionError("compatible vectors should be reused")

    monkeypatch.setattr(await manager.get_sag_embedding(original, source), "batch_generate", forbid_embedding)
    target = uuid4().hex
    mapping = await materialize(manager, source, tmp_path, target, reuse_vectors=True)
    assert mapping.keys() == {"new", "legacy"}
    assert {path.name: path.read_bytes() for path in tmp_path.glob("graph*")} == before
    inputs = {mapping["new"]: (1, 2), mapping["legacy"]: (1, 0)}
    await verify_partition(manager, source, target, inputs, directory=tmp_path)
    # After publishing the new partition, checking a parked one should not
    # provision an engine or run schema reflection for the new source ID.
    switched = Source(id=source.id, name=source.name, sag_source_config_id=target)
    await verify_partition(manager, switched, original, {"new": (1, 2), "legacy": (1, 0)})
    assert target not in manager._slots
    async with sessions() as session:
        sections = {x.heading: x for x in await session.scalars(
            select(ArticleSection).where(ArticleSection.article_id.in_(inputs))
        )}
        assert set(sections) == {"current", "legacy"}
        assert sections["current"].raw_content == "原始 current"
        assert sections["current"].image_url == "assets/example.png"
        chunks = {x.heading: x for x in await session.scalars(select(SourceChunk).where(
            SourceChunk.data_source_id == target
        ))}
        assert chunks["legacy"].extra_data["octx"]["record_id"] == "exchange"
        assert chunks["current"].references == [sections["current"].id]
        events = {x.title: x for x in await session.scalars(select(SourceEvent).where(
            SourceEvent.data_source_id == target
        ))}
        assert events.keys() == {"parent", "child"}
        assert events["parent"].parent_id is None and events["parent"].level == 0
        assert events["child"].parent_id == events["parent"].id
        assert events["child"].chunk_id == chunks["current"].id
        entity = await session.scalar(select(Entity).where(Entity.data_source_id == target))
        assert entity.float_value == Decimal("1234.5600")
        relation = await session.scalar(select(EventEntity).where(EventEntity.entity_id == entity.id))
        assert relation.event_id == events["child"].id
        assert relation.weight == Decimal("1.25")
    record, = await vector.get_many("event_vectors_wide", [events["child"].id])
    assert record.vectors["content_vector"] == _VECTOR
    assert record.payload["entity_ids"] == [entity.id]
    assert record.payload["source_id"] == mapping["new"]
    restored, = await vector.get_many("source_chunks", [chunks["current"].id])
    assert restored.vectors["content_vector"] == _VECTOR
    assert not restored.vectors.get("heading_vector")
    # Every saved vector field must survive the ID remap, including links.
    for collection, pairs in (
        ("source_chunks", {"c-current": chunks["current"].id, "c-legacy": chunks["legacy"].id}),
        ("event_vectors_wide", {title: event.id for title, event in events.items()}),
        ("entity_vectors", {"entity": entity.id}),
        ("event_entity_vectors", {"link": relation.id}),
    ):
        all_ids = [*pairs, *pairs.values()]
        records = {item.id: item for item in await vector.get_many(collection, all_ids)}
        for old, new in pairs.items():
            assert records[old].vectors and records[old].vectors == records[new].vectors
            assert records[new].payload["data_source_id"] == target
    # Even on an ID collision the fast path may never overwrite live entries.
    legacy.vectors["content_vector"] = _VECTOR
    receipt = await vector.insert_many("source_chunks", [legacy])
    assert receipt.failure_count == 1 and not receipt.succeeded_ids
    unchanged, = await vector.get_many("source_chunks", ["c-legacy"])
    assert unchanged.vectors["content_vector"] == _VECTOR[::-1]
    del record.vectors["content_vector"]
    await vector.upsert("event_vectors_wide", [record])
    with pytest.raises(ValueError, match="vectors"):
        await verify_partition(manager, source, target, inputs)
    await vector.delete("event_vectors_wide", [record.id])
    with pytest.raises(ValueError, match="vectors"):
        await verify_partition(manager, source, target, inputs)
    for active in (original, original.upper(), original + " "):
        with pytest.raises(ValueError, match="active"):
            await drop_partition(manager, source, active)
    await drop_partition(manager, source, target)
    await drop_partition(manager, source, target)
    async with sessions() as session:
        assert await session.get(DataSource, target) is None
        assert await session.get(Article, "new") is not None
    assert (await vector.get_many("source_chunks", [chunks["current"].id, "c-current"]))[0].id == "c-current"


async def test_missing_vectors_require_rebuild_and_incomplete_graph_is_rejected(
    tmp_path, manager, monkeypatch,
):
    source, docs, _, _ = await _graph(manager)
    docs[0].chunk_count = 2
    with pytest.raises(ValueError, match="chunks"):
        await capture(manager, source, docs, tmp_path, include_vectors=False)
    docs[0].chunk_count = 1
    path = tmp_path / "valid"
    path.mkdir()
    assert not await capture(manager, source, docs, path, include_vectors=True)
    embedding = await manager.get_sag_embedding(source.sag_source_config_id, source)
    monkeypatch.setattr(embedding, "batch_generate", _OfflineEmbedding().batch_generate)
    target = uuid4().hex
    mapping = await materialize(manager, source, path, target, reuse_vectors=False)
    await verify_partition(manager, source, target, {mapping["new"]: (1, 2), mapping["legacy"]: (1, 0)})


async def test_legacy_snapshot_regenerates_invalid_vectors_without_touching_valid_peers(
    tmp_path, manager, monkeypatch,
):
    import sqlite3
    from contextlib import closing

    source, docs, sessions, vector = await _graph(manager)
    original = source.sag_source_config_id
    await rebuild_vectors(
        original, {}, session_factory=sessions, vector_store=vector, embedding_client=_OfflineEmbedding(),
    )
    assert await capture(manager, source, docs, tmp_path, include_vectors=True)
    # Old archives could store zero, non-finite and truncated vectors.
    with closing(sqlite3.connect(tmp_path / "graph.sqlite3")) as connection, connection:
        connection.executemany(
            "UPDATE vectors SET data=? WHERE role=? AND id=?",
            [
                (bytes(4 * len(_VECTOR)), "chunk.content", "c-current"),
                (b"\xff" * (4 * len(_VECTOR)), "chunk.heading", "c-legacy"),
                (b"short", "entity.name", "entity"),
            ],
        )
    regenerated = []

    async def generate(texts):
        regenerated.extend(texts)
        return [_VECTOR for _ in texts]

    monkeypatch.setattr(await manager.get_sag_embedding(original, source), "batch_generate", generate)
    target = uuid4().hex
    mapping = await materialize(manager, source, tmp_path, target, reuse_vectors=True)
    assert sorted(regenerated) == ["Name", "content-current", "legacy"]
    await verify_partition(manager, source, target, {mapping["new"]: (1, 2), mapping["legacy"]: (1, 0)})


async def test_managed_version_delete_needs_no_second_sweep(manager, monkeypatch):
    from unittest.mock import AsyncMock

    source, _, sessions, vector = await _graph(manager)
    retired = uuid4().hex
    async with sessions.begin() as session:
        session.add(DataSource(id=retired, name=retired))
    record = VectorRecord("partial", {"data_source_id": retired}, {"vector": _VECTOR})
    assert (await vector.upsert("entity_vectors", [record])).success_count == 1
    extra_sweep = AsyncMock()
    monkeypatch.setattr("sag_api.sag.source_version.sweep_partition_vectors", extra_sweep)
    await drop_partition(manager, source, retired)
    extra_sweep.assert_not_awaited()
    assert not await vector.get_many("entity_vectors", ["partial"])


async def test_version_gc_cannot_follow_a_reset_to_a_different_store(manager, monkeypatch, tmp_path):
    from aimlab.sag.storage import partition_exists

    from sag_api.core.errors import ConfigurationError

    source, *_ = await _graph(manager)
    retired = uuid4().hex
    await manager.provision(retired, source)
    delete = manager.delete_data

    async def reset_before_admission(request, **kwargs):
        moved = manager.settings.model_copy(update={"data_dir": str(tmp_path / "other")})
        await manager.apply_settings(moved, reset_engines=True)
        await manager.provision(retired, source)
        return await delete(request, **kwargs)

    monkeypatch.setattr(manager, "delete_data", reset_before_admission)
    with pytest.raises(ConfigurationError, match="存储配置已变化"):
        await drop_partition(manager, source, retired, resource_id=uuid4().hex)
    async with manager.read(retired, source) as current:
        assert await partition_exists(current.resources.relational.session_factory(), retired)


@pytest.mark.parametrize("legacy", [False, True])
async def test_version_gc_replays_interrupted_range_delete(manager, monkeypatch, legacy):
    from lancedb.table import AsyncTable

    from sag_api.core.errors import ConflictError, UpstreamError

    source, _, sessions, vector = await _graph(manager)
    retired, resource_id = uuid4().hex, uuid4().hex
    async with sessions.begin() as session:
        session.add(DataSource(id=retired, name=retired))
    await vector.upsert("entity_vectors", [
        VectorRecord(key, {"data_source_id": partition}, {"vector": _VECTOR})
        for key, partition in (("retired", retired), ("active", source.sag_source_config_id))
    ])
    original = AsyncTable.delete

    async def lose_ack(table, predicate):
        result = await original(table, predicate)
        if table.name == "entity_vectors":
            raise OSError("lost vector acknowledgement")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(AsyncTable, "delete", lose_ack)
        with pytest.raises(UpstreamError) as failed:
            await drop_partition(manager, source, retired, resource_id=None if legacy else resource_id)
    assert failed.value.retryable
    await manager.release(retired)
    async with sessions() as session:
        assert await session.get(DataSource, retired) is not None

    if not legacy:
        with pytest.raises(ConflictError, match="快照资源不匹配"):
            await drop_partition(manager, source, retired, resource_id=uuid4().hex)
    await drop_partition(manager, source, retired, resource_id=resource_id)
    async with sessions() as session:
        assert await session.get(DataSource, retired) is None
    assert [row.id for row in await vector.get_many("entity_vectors", ["retired", "active"])] == ["active"]


async def test_version_gc_recovers_after_relation_commit_without_recreating_owner(manager):
    from aimlab.sag.db import SAGOperation
    from aimlab.sag.exceptions import StorageError
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    from sag_api.core.errors import UpstreamError

    source, _, sessions, _ = await _graph(manager)
    retired, resource = uuid4().hex, uuid4().hex
    async with sessions.begin() as session:
        session.add(DataSource(id=retired, name=retired))

    def interrupt_receipt(session, *_):
        for row in session.dirty:
            if isinstance(row, SAGOperation) and row.data_source_id == retired and row.checkpoint == "ready":
                raise StorageError("final receipt unavailable", retryable=True)

    event.listen(Session, "before_flush", interrupt_receipt)
    try:
        with pytest.raises(UpstreamError) as failed:
            await drop_partition(manager, source, retired, resource_id=resource)
        assert failed.value.retryable
    finally:
        event.remove(Session, "before_flush", interrupt_receipt)
    await manager.release(retired)
    operations = select(SAGOperation).where(SAGOperation.data_source_id == retired)
    async with sessions() as session:
        assert await session.get(DataSource, retired) is None
        interrupted = (await session.scalars(operations)).one()
        assert interrupted.checkpoint == "relations_deleted"
    await drop_partition(manager, source, retired, resource_id=resource)
    async with sessions() as session:
        assert await session.get(DataSource, retired) is None
        completed = (await session.scalars(operations)).one()
        assert completed.operation_id == interrupted.operation_id
        assert completed.status == "succeeded" and completed.checkpoint == "ready"


async def test_orphan_vector_cleanup_never_provisions_a_retired_partition(manager):
    source, _, sessions, vector = await _graph(manager)
    retired = uuid4().hex
    await vector.upsert("entity_vectors", [
        VectorRecord(id=key, payload={"data_source_id": partition}, vectors={"vector": _VECTOR})
        for key, partition in (("orphan", retired), ("keep", source.sag_source_config_id))
    ])
    await drop_partition(manager, source, retired)
    await drop_partition(manager, source, retired)
    remaining = await vector.get_many("entity_vectors", ["orphan", "keep"])
    assert [record.id for record in remaining] == ["keep"]
    async with sessions() as session:
        assert await session.get(DataSource, retired) is None
    assert retired not in manager._slots


async def test_unstarted_version_cleanup_does_not_create_a_store(tmp_path, manager):
    source = Source(id="demo", name="资料", sag_source_config_id=uuid4().hex)
    await drop_partition(manager, source, uuid4().hex)
    assert not (tmp_path / "store" / "sag.db").exists()
    assert not (tmp_path / "store" / "lancedb").exists()


async def test_parked_graph_verification_detects_lost_sections_and_edges(tmp_path, manager):
    source, docs, sessions, vector = await _graph(manager)
    parked = source.sag_source_config_id
    await rebuild_vectors(
        parked, {}, session_factory=sessions, vector_store=vector, embedding_client=_OfflineEmbedding(),
    )
    assert await capture(manager, source, docs, tmp_path, include_vectors=True)
    switched = Source(id=source.id, name=source.name, sag_source_config_id=uuid4().hex)
    inputs = {"new": (1, 2), "legacy": (1, 0)}
    await verify_partition(manager, switched, parked, inputs, directory=tmp_path)
    for model, key in ((ArticleSection, "s-current"), (EventEntity, "link")):
        async with sessions.begin() as session:
            table = model.__table__
            saved = (await session.execute(select(table).where(table.c.id == key))).mappings().one()
            await session.execute(delete(table).where(table.c.id == key))
        # All documents, chunks and events still exist, as do their vectors.
        with pytest.raises(ValueError, match="graph"):
            await verify_partition(manager, switched, parked, inputs, directory=tmp_path)
        async with sessions.begin() as session:
            await session.execute(insert(table), dict(saved))
    assert switched.sag_source_config_id not in manager._slots


async def test_version_holding_source_lease_can_finish_during_delete_maintenance(tmp_path, manager, monkeypatch):
    source, docs, _, _ = await _graph(manager)
    active = source.sag_source_config_id
    slot = manager._slots[active]
    embedding = await manager.get_sag_embedding(active, source)
    monkeypatch.setattr(embedding, "batch_generate", _OfflineEmbedding().batch_generate)
    # A pending DELETE closes document admission before waiting for the source
    # lease. It must drain an existing borrower and stay closed until its owner exits.
    async with asyncio.timeout(3):
        async with manager.version_resources(source):
            pending = asyncio.create_task(manager.begin_document_maintenance(active, source))
            while slot.concurrent_allowed.is_set():
                await asyncio.sleep(0)
            assert not pending.done() and not slot.idle.is_set()
        lease = await pending
    try:
        async with asyncio.timeout(3), manager.version_resources(source):
            assert slot.lock.locked() and slot.concurrent_users == 0
        async with asyncio.timeout(30):
            assert not await capture(manager, source, docs, tmp_path, include_vectors=False)
            target = uuid4().hex
            ids = await materialize(manager, source, tmp_path, target, reuse_vectors=False)
            inputs = {ids["new"]: (1, 2), ids["legacy"]: (1, 0)}
            await verify_partition(manager, source, target, inputs, directory=tmp_path)
            assert target not in manager._slots
            await drop_partition(manager, source, target)
        assert not slot.concurrent_allowed.is_set() and slot.maintenance_requests == 1
        source.config = {"engine": {"data_dir": str(tmp_path / "other")}}
        with pytest.raises(ConfigurationError):
            async with manager.version_resources(source):
                pytest.fail("storage configured for a different directory was borrowed")
    finally:
        await manager.end_document_maintenance(lease)
    assert slot.concurrent_allowed.is_set() and slot.maintenance_requests == 0


@pytest.mark.parametrize("chunk_id", ["c-old", "c-legacy"])
async def test_invalid_publication_and_dangling_links_never_become_versions(tmp_path, manager, chunk_id):
    source, docs, sessions, _ = await _graph(manager)
    docs[0].control_revision = 0
    with pytest.raises(ValueError, match="inputs"):
        await capture(manager, source, docs, tmp_path, include_vectors=False)
    docs[0].control_revision = 1
    async with sessions.begin() as session:
        event = await session.get(SourceEvent, "child")
        event.chunk_id = chunk_id
    with pytest.raises(ValueError, match="reference"):
        await capture(manager, source, docs, tmp_path, include_vectors=False)


async def test_real_document_publication_can_be_searched_after_restore(tmp_path, admitted_document_task):
    from sag_api.jobs import tasks

    session, engine, _, models, source, doc, job, _ = admitted_document_task
    await tasks.process_document(session, job, engine_manager=engine)
    await session.refresh(doc)
    assert doc.has_publication and doc.chunk_count and doc.event_count
    assert await capture(engine, source, [doc], tmp_path, include_vectors=True)
    calls = len(models.calls)
    target = uuid4().hex
    mapping = await materialize(engine, source, tmp_path, target, reuse_vectors=True)
    assert len(models.calls) == calls
    article_id = mapping[doc.sag_source_id]
    switched = Source(id=source.id, name=source.name, sag_source_config_id=target)
    result = await engine.search(
        target, "Acme Corporation migration", source=switched, source_ids=(article_id,), strategy="vector",
    )
    assert result.sections
    assert {item.source_id for item in result.sections} == {article_id}
    assert "database migration" in result.sections[0].content
