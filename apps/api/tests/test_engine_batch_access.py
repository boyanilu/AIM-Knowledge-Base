"""Multi-source readers hold one lifecycle lease and ordered per-source leases."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sag_api.core.config import Settings
from sag_api.core.errors import ConfigurationError
from sag_api.sag.engine_manager import EngineManager, _Slot


@pytest.fixture
async def manager(tmp_path):
    instance = EngineManager(Settings(_env_file=None, data_dir=str(tmp_path), embedding_schema_dimensions=16))
    try:
        yield instance
    finally:
        await instance.aclose_all()


def _warm(manager, scid):
    slot = _Slot(engine=SimpleNamespace(aclose=AsyncMock()), config=manager._config_for(None))
    manager._slots[scid] = slot
    return slot


async def test_empty_or_missing_publication_scope_skips_all_vector_channels(manager):
    targets = [("empty", None), ("missing", None)]
    scope = {"empty": (), "unselected": ("doc",)}
    text = await manager.search_many(targets, "text", strategy="vector", source_ids_by_config=scope)
    image = await manager.search_chunk_vectors_by_vector(
        targets, [1.0] * 16, top_k=2, requested_sources=2, source_ids_by_config=scope,
    )
    events = await manager.search_event_scores("event", dict(targets), source_ids_by_config=scope)
    assert not text.sections and not image.sections and not events
    assert not manager._slots


async def test_text_and_multimodal_batch_keep_sheet_coordinates_through_reranking(manager):
    from sag_api.schemas.search import SectionOut
    from sag_api.services.retrieval_service import rerank_sections

    location = {
        "sheet_name": "cost", "table_index": 0, "record_group_id": "g",
        "cell_range": {"row_start": 2, "row_end": 5, "column_start": 2, "column_end": 6},
    }
    common = {"source_id": "book", "data_source_id": "catalog", "content": "windproof-60"}
    rows = [
        SimpleNamespace(id="a", score=1.0, payload={**common, "extra_data": {**location, "display_rows": []}}),
        SimpleNamespace(id="b", score=0.8, payload=common),
    ]
    slot = _warm(manager, "catalog")
    slot.engine.recall_vectors = AsyncMock(return_value=SimpleNamespace(content=rows, embedding_ms=1, search_ms=2))
    targets, publications = [("catalog", None)], {"catalog": ("book",)}
    text = await manager.search_many(
        targets, "windproof-60", strategy="vector", top_k=2, source_ids_by_config=publications,
    )
    image = await manager.search_chunk_vectors_by_vector(
        targets, [1.0] * 16, top_k=2, requested_sources=1, source_ids_by_config=publications,
    )
    assert [out.stats["chunk_recall"] for out in (text, image)] == ["batch-vector", "multimodal-vector"]
    for result in (text, image):
        table, legacy = result.sections
        assert SectionOut(**table.model_dump()).metadata == location
        assert legacy.metadata == {}
    longer = table.model_copy(update={"content": "windproof-60 costs", "metadata": {}})
    [merged] = rerank_sections("windproof-60", [table], lexical=[longer], limit=1).sections
    assert merged.metadata == location and merged.content == longer.content


async def test_cold_batch_opens_one_engine_and_reuses_it_without_aliasing(manager):
    async with asyncio.timeout(60):
        async with manager._access.read_batch({"z": None, "a": None}) as first:
            assert list(manager._slots) == ["a"]
            assert first is manager._slots["a"].engine
        async with manager.use_concurrently("a"):
            async with manager._access.read_batch({"c": None, "b": None}) as borrowed:
                assert borrowed is first
                assert manager._slots["a"].lock.locked()
    assert list(manager._slots) == ["a"]


async def test_batch_checks_all_targets_and_skips_incompatible_borrowers(manager, tmp_path):
    stale = _warm(manager, "a")
    stale.config.embedding.model = "old-space"
    compatible = _warm(manager, "b")
    async with manager._access.read_batch({"c": None}) as borrowed:
        assert borrowed is compatible.engine
        assert not stale.lock.locked()
    other = SimpleNamespace(config={"engine": {"data_dir": str(tmp_path / "elsewhere")}})
    for targets in ({"a": None, "b": None}, {"b": None, "c": other}):
        with pytest.raises(ConfigurationError):
            async with manager._access.read_batch(targets):
                pytest.fail("mixed storage or embedding identities must not share one search")
    assert not manager._lifecycle_gate.locked()
    assert list(manager._slots) == ["a", "b"]


async def test_batch_overlaps_documents_but_blocks_target_maintenance_and_release(manager):
    a, z = _warm(manager, "a"), _warm(manager, "z")
    maintained = asyncio.Event()

    async def maintain():
        async with manager.maintenance("z"):
            maintained.set()

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        async with manager._access.read_batch({"z": None, "cold": None, "a": None}) as engine:
            assert engine is a.engine
            async with manager.use_concurrently("z"):
                assert z.concurrent_users == 1
            group.create_task(maintain())
            while not z.lock._waiting_writers:
                await asyncio.sleep(0)
            group.create_task(manager.release("a"))
            while not manager._lifecycle_gate._waiting_writers:
                await asyncio.sleep(0)
            assert not maintained.is_set()
            a.engine.aclose.assert_not_awaited()
    assert maintained.is_set()
    a.engine.aclose.assert_awaited_once()
    assert list(manager._slots) == ["z"]


async def test_cancelling_a_partial_batch_unwinds_earlier_readers_in_id_order(manager):
    a, z = _warm(manager, "a"), _warm(manager, "z")

    async def batch():
        async with manager._access.read_batch({"z": None, "a": None}):
            pytest.fail("z is still held by a writer")

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        async with manager.use("z"):
            pending = group.create_task(batch())
            while not a.lock._readers:
                await asyncio.sleep(0)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert not a.lock.locked()
    assert not manager._lifecycle_gate.locked()
    assert not z.lock.locked()


async def test_stale_slot_cannot_answer_by_falling_back_to_a_single_source(manager, tmp_path):
    slot = _warm(manager, "source")
    slot.engine.search = AsyncMock()
    slot.engine.recall_vectors = AsyncMock()
    moved = SimpleNamespace(config={"engine": {"data_dir": str(tmp_path / "moved")}})
    for ranked in (False, True):
        with pytest.raises(ConfigurationError):
            await manager.search_many(
                [("source", moved)], "query", strategy="vector", include_ranked_candidates=ranked,
            )
    slot.engine.search.assert_not_awaited()
    slot.engine.recall_vectors.assert_not_awaited()
    assert not manager._lifecycle_gate.locked()
    assert not slot.lock.locked()


async def test_separate_stores_recall_only_their_partitions_and_rank_together(manager, tmp_path, monkeypatch):
    from aimlab.sag.core.adapters import VectorRecord

    separate = SimpleNamespace(config={"engine": {"data_dir": str(tmp_path / "another")}})
    targets = [("a", None), ("b", None), ("c", separate)]
    published = {scid: (f"doc-{scid}",) for scid, _ in targets}
    query = [1.0, 0.0] * 8
    weaker = [0.8, 0.6] * 8
    embeds = []
    for owner, source in (targets[0], targets[2]):
        await manager.provision(owner, source)
        resources = manager._slots[owner].engine.resources
        embed = AsyncMock(return_value=query)
        monkeypatch.setattr(resources.embedding, "generate", embed)
        embeds.append(embed)
        for collection in ("source_chunks", "event_vectors_wide"):
            records = []
            # Both stores contain matching IDs. A global allowlist on either store would leak rows.
            for scid in published:
                payload = {"data_source_id": scid, "source_id": f"doc-{scid}"}
                vector = weaker if scid == "b" else query
                vectors = {"content_vector": vector}
                if collection == "event_vectors_wide":
                    vectors["title_vector"] = vector
                records.append(VectorRecord(f"{owner}-{scid}", payload, vectors))
            assert (await resources.vector.upsert(collection, records)).failure_count == 0

    text = await manager.search_many(targets, "text", strategy="vector", top_k=2, source_ids_by_config=published)
    image = await manager.search_chunk_vectors_by_vector(
        targets, query, top_k=3, requested_sources=3, source_ids_by_config=published,
    )
    scores = await manager.search_event_scores("event", dict(targets), source_ids_by_config=published)
    assert [s.chunk_id for s in text.sections] == ["a-a", "c-c"]
    assert [s.chunk_id for s in image.sections] == ["a-a", "c-c", "a-b"]
    assert set(scores) == {("a", "a-a"), ("b", "a-b"), ("c", "c-c")}
    assert [embed.await_count for embed in embeds] == [2, 2]
    assert set(manager._slots) == {"a", "c"}
