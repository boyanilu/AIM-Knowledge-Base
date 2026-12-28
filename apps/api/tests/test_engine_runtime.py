"""Verify resource ownership changes with actual namespace provisioning and local stores."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aimlab.sag import DataEngine
from aimlab.sag.core.adapters import defaults, registry
from aimlab.sag.exceptions import StateError
from aimlab.sag.storage import partition_exists
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.core.config import Settings
from sag_api.core.errors import ConfigurationError, ServiceUnavailableError
from sag_api.db.models import Source
from sag_api.enums import SourceStatus
from sag_api.runtime import _warmup_engines
from sag_api.sag import EngineManager
from sag_api.sag.adapters import build_adapters
from sag_api.sag.engine_manager import _Slot
from sag_api.sag.partition import range_delete_request, require_delete_completion
from sag_api.sag.query_adapters import ScopedAdapter


def test_application_factories_do_not_change_standalone_defaults():
    standalone = registry.create_llm()
    private = build_adapters()
    assert isinstance(private.create_llm(), ScopedAdapter)
    assert isinstance(build_adapters().create_llm(), ScopedAdapter)
    assert type(registry.create_llm()) is type(standalone)
    assert type(standalone) is defaults.OpenAILLMAdapter


async def test_read_handle_registers_the_source_only_on_first_mutation(tmp_path, monkeypatch):
    manager = EngineManager(Settings(_env_file=None, data_dir=str(tmp_path), embedding_schema_dimensions=16))
    register = AsyncMock()
    monkeypatch.setattr(DataEngine, "ensure_data_source", register)
    try:
        async with manager.read("one") as reader:
            register.assert_not_awaited()
        source = Source(name="First", description="Description")
        await asyncio.gather(manager.provision("one", source), manager.provision("one", source))
        async with manager.use("one", source) as writer:
            assert writer is reader
        register.assert_awaited_once_with("First", "Description")
    finally:
        await manager.aclose_all()


async def test_warm_partition_cannot_be_deleted_through_a_different_storage_binding(tmp_path):
    manager = EngineManager(Settings(_env_file=None, data_dir=str(tmp_path), embedding_schema_dimensions=16))
    request = range_delete_request("same-id", "worker")
    moved = Source(name="moved", config={"engine": {"data_dir": str(tmp_path / "other")}})
    try:
        await manager.provision(request.data_source_id)
        with pytest.raises(ConfigurationError):
            await manager.delete_data(request, source=moved)
        async with manager.read(request.data_source_id) as engine:
            assert await partition_exists(engine.resources.relational.session_factory(), request.data_source_id)
    finally:
        await manager.aclose_all()


async def test_restart_after_committed_partition_delete_never_recreates_owner(tmp_path):
    settings = Settings(_env_file=None, data_dir=str(tmp_path), embedding_schema_dimensions=16, engine_warmup_count=3)
    request = range_delete_request("one", "worker")
    manager = EngineManager(settings)
    try:
        await manager.provision("one")
        require_delete_completion(request, await manager.delete_data(request))
    finally:
        await manager.aclose_all()

    # A worker that lost the last reply drains admission before retrying the same command.
    manager = EngineManager(settings)
    metadata = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(metadata, expire_on_commit=False)
    try:
        async with metadata.begin() as connection:
            await connection.run_sync(Source.__table__.create)
        async with sessions.begin() as session:
            legacy = Source(name="Legacy", sag_source_config_id="legacy")
            session.add_all([
                legacy,
                Source(name="Deleting", sag_source_config_id="one", status=SourceStatus.DELETING),
                Source(name="Failed", sag_source_config_id="two", status=SourceStatus.DELETE_FAILED),
            ])
        await _warmup_engines(manager, settings, sessions)
        assert set(manager._slots) == {"legacy"}
        # Warmup cannot register a stale binding. The first real write still can.
        async with manager.read("legacy", legacy) as reader:
            assert not await partition_exists(reader.resources.relational.session_factory(), "legacy")
        async with manager.use_concurrently("legacy", legacy) as writer:
            assert writer is reader
            assert await partition_exists(writer.resources.relational.session_factory(), "legacy")
        lease = await manager.begin_document_maintenance("one")
        try:
            require_delete_completion(request, await manager.delete_data(request))
        finally:
            await manager.end_document_maintenance(lease)
        async with manager.read("one") as engine:
            assert not await partition_exists(engine.resources.relational.session_factory(), "one")
    finally:
        await metadata.dispose()
        await manager.aclose_all()


@pytest.mark.parametrize("transition", ["reset", "release", "reset-release"])
async def test_waiter_keeps_the_exact_maintenance_pause_across_model_reset_or_release(transition, tmp_path):
    manager = EngineManager(Settings(_env_file=None, data_dir=str(tmp_path), embedding_schema_dimensions=16))
    config = manager._config_for(None)
    old = _Slot(SimpleNamespace(aclose=AsyncMock()), config)
    manager._slots["one"] = old
    coordinator = await manager.begin_document_maintenance("one")
    waiting = asyncio.Event()
    resume = asyncio.Event()

    async def pause():
        waiting.set()
        await resume.wait()
        return False

    async def admit():
        async with manager.use_concurrently("one", should_pause=pause) as engine:
            return engine

    pending = asyncio.create_task(admit())
    try:
        async with asyncio.timeout(60):
            await waiting.wait()
            if transition != "release":
                updated = manager.settings.model_copy(update={"embedding_model": "changed"})
                await manager.apply_settings(updated, reset_engines=True)
            if transition == "reset":
                resume.set()
                async with manager.maintenance("one") as active:
                    current = manager._slots["one"]
                    assert current is not old and current.maintenance_requests == 2
                    await manager.end_document_maintenance(coordinator)
                    await manager.end_document_maintenance(coordinator)
                    assert current.maintenance_requests == 1 and not current.concurrent_allowed.is_set()
                    assert not pending.done()
                assert await pending is active
            else:
                await manager.release("one")
                resume.set()
                with pytest.raises(ServiceUnavailableError):
                    await pending
                assert not manager._slots
                await manager.end_document_maintenance(coordinator)
                assert not manager._slots
                successor = await manager.begin_document_maintenance("one")
                await manager.end_document_maintenance(coordinator)
                assert not manager._slots["one"].concurrent_allowed.is_set()
                await manager.end_document_maintenance(successor)
            assert not manager._maintenance_leases
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await manager.aclose_all()


async def test_cancelling_a_drain_during_reset_releases_only_its_own_pause():
    manager = EngineManager(Settings(_env_file=None))
    slot = _Slot(SimpleNamespace(aclose=AsyncMock()), manager._config_for(None))
    manager._slots["one"] = slot
    async with asyncio.timeout(3):
        async with manager.use_concurrently("one"):
            first = asyncio.create_task(manager.begin_document_maintenance("one"))
            second = asyncio.create_task(manager.begin_document_maintenance("one"))
            while slot.maintenance_requests != 2:
                await asyncio.sleep(0)
            reset = asyncio.create_task(manager.apply_settings(manager.settings.model_copy(), reset_engines=True))
            while not manager._lifecycle_gate._waiting_writers:
                await asyncio.sleep(0)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert slot.maintenance_requests == 1 and not slot.concurrent_allowed.is_set()
            second.cancel()
            with pytest.raises(asyncio.CancelledError):
                await second
            assert slot.concurrent_allowed.is_set()
        await reset
    assert not manager._maintenance_leases and not manager._slots


async def test_cancelled_reset_still_closes_the_remaining_handles():
    manager = EngineManager(Settings(_env_file=None))
    closing = asyncio.Event()

    async def wait_for_cancellation():
        closing.set()
        await asyncio.Future()

    second = AsyncMock()
    for key, close in (("first", wait_for_cancellation), ("second", second)):
        manager._slots[key] = _Slot(SimpleNamespace(aclose=close), manager._config_for(None))
    async with asyncio.timeout(3):
        task = asyncio.create_task(manager.apply_settings(manager.settings.model_copy(), reset_engines=True))
        await closing.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    second.assert_awaited_once()
    assert not manager._slots and not manager._lifecycle_gate.locked()


async def test_cancelled_source_registration_closes_the_unpublished_handle(monkeypatch, tmp_path):
    manager = EngineManager(Settings(_env_file=None, data_dir=str(tmp_path), embedding_schema_dimensions=16))
    bound = []

    async def cancel_registration(engine, name, description):
        bound.append(engine)
        assert (engine.data_source_id, name, description) == ("one", "First", "Description")
        raise asyncio.CancelledError

    monkeypatch.setattr(DataEngine, "ensure_data_source", cancel_registration)
    try:
        with pytest.raises(asyncio.CancelledError):
            await manager.provision("one", Source(name="First", description="Description"))
        assert not manager._slots
        with pytest.raises(StateError):
            _ = bound[0].resources
    finally:
        await manager.aclose_all()


async def test_manager_shares_compatible_clients_and_drains_before_switch(tmp_path):
    config = Settings(
        _env_file=None, data_dir=str(tmp_path / "main"), sag_language="zh", llm_model="offline",
        embedding_schema_dimensions=16, llm_api_key="offline", llm_base_url="http://127.0.0.1:1",
    )
    manager = EngineManager(config)
    switched = asyncio.Event()
    reset = None
    try:
        await manager.provision("one")
        await manager.provision("two", Source(name="Two", config={"engine": {"language": "en"}}))
        other = Source(name="Other", config={"engine": {"data_dir": str(tmp_path / "other")}})
        await manager.provision("other", other)
        one = manager._slots["one"].engine.resources
        two = manager._slots["two"].engine.resources
        assert one.vector is two.vector
        assert one.embedding is two.embedding
        assert one.prompts.language == "zh"
        assert two.prompts.language == "en"
        assert manager._slots["other"].engine.resources.vector is not two.vector
        await manager.release("one")
        assert await two.vector.schema_object_names()

        async def publish():
            switched.set()

        async with manager.use("two"):
            next_config = config.model_copy(update={"llm_model": "updated"})
            reset = asyncio.create_task(manager.apply_settings(next_config, reset_engines=True, publish=publish))
            await asyncio.sleep(0)
            assert not switched.is_set()
            assert not reset.done()
        await asyncio.wait_for(reset, timeout=10)
        assert switched.is_set() and not manager._slots
        await manager.provision("two")
        assert manager._slots["two"].engine.resources.embedding is not two.embedding
    finally:
        if reset is not None and not reset.done():
            await reset
        await manager.aclose_all()
