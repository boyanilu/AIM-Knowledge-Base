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
