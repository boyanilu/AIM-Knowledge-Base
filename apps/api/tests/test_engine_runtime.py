"""Verify resource ownership changes with actual namespace provisioning and local stores."""

import asyncio

import pytest
from aimlab.sag import DataEngine
from aimlab.sag.core.adapters import defaults, registry
from aimlab.sag.exceptions import StateError

from sag_api.core.config import Settings
from sag_api.db.models import Source
from sag_api.sag import EngineManager
from sag_api.sag.adapters import build_adapters
from sag_api.sag.query_adapters import ScopedAdapter


def test_application_factories_do_not_change_standalone_defaults():
    standalone = registry.create_llm()
    private = build_adapters()
    assert isinstance(private.create_llm(), ScopedAdapter)
    assert isinstance(build_adapters().create_llm(), ScopedAdapter)
    assert type(registry.create_llm()) is type(standalone)
    assert type(standalone) is defaults.OpenAILLMAdapter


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
