"""Exercise the same capability decision in settings, search and JEV configuration."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aimlab.sag.core.adapters import AdapterRegistry, Capability

from sag_api.core.config import Settings
from sag_api.core.errors import ConfigurationError, ServiceUnavailableError
from sag_api.sag.engine_manager import EngineManager


@pytest.mark.parametrize(
    ("reason", "hint"),
    [("oceanbase_requires_4.3.5.1", "BP1"), ("oceanbase_fts_incomplete", "全文索引")],
)
async def test_oceanbase_probe_is_read_only_and_closes_on_failure(monkeypatch, reason, hint):
    settings = Settings(_env_file=None, sag_vector_provider="oceanbase", jev_endpoint="https://jev.example")
    vector = SimpleNamespace(
        capabilities=frozenset({Capability.VECTOR_KNN, Capability.FILTERED_KNN}),
        lexical_unavailable_reason=reason,
        detect_lexical_support=AsyncMock(return_value=False),
        close=AsyncMock(),
    )
    monkeypatch.setattr(AdapterRegistry, "create_vector_store", lambda *args, **kwargs: vector)
    report = await EngineManager.inspect_strategies(settings)
    assert report["enabled"] == ["vector"]
    assert hint in report["disabled"]["multi_jev"]["message"]
    vector.close.assert_awaited_once()
    vector.detect_lexical_support.side_effect = TimeoutError()
    unavailable = await EngineManager.inspect_strategies(settings)
    assert unavailable["enabled"] == ["vector"]
    assert "稍后重试" in unavailable["disabled"]["multi"]["message"]
    assert vector.close.await_count == 2


async def test_oceanbase_search_uses_runtime_capabilities_without_probing_twice(monkeypatch):
    settings = Settings(_env_file=None, jev_endpoint="https://jev.example")
    manager = EngineManager(settings)
    settings.sag_vector_provider = "oceanbase"
    vector = SimpleNamespace(
        capabilities=frozenset({Capability.VECTOR_KNN, Capability.FILTERED_KNN, Capability.LEXICAL_SEARCH}),
        detect_lexical_support=AsyncMock(return_value=True),
        close=AsyncMock(),
    )
    monkeypatch.setattr(AdapterRegistry, "create_vector_store", lambda *args, **kwargs: vector)
    assert "multi_jev" in (await manager.inspect_strategies(settings))["enabled"]
    await manager.require_jev_capabilities(settings)
    assert vector.close.await_count == 2
    slot = SimpleNamespace(engine=SimpleNamespace(resources=SimpleNamespace(vector=vector)))
    get_slot = AsyncMock(return_value=slot)
    monkeypatch.setattr(manager._access, "slot", get_slot)
    assert await manager._access.effective_search_strategy("vector", ("src", None)) == "vector"
    get_slot.assert_not_awaited()
    assert await manager._access.effective_search_strategy("multi_jev", ("src", None)) == "multi_jev"
    assert await manager._access.effective_search_strategy("multi_es_fast", ("src", None)) == "multi_es_fast"
    assert vector.detect_lexical_support.await_count == 2


async def test_oceanbase_cold_search_has_a_bounded_wait_for_capabilities(monkeypatch):
    settings = Settings(_env_file=None, search_source_timeout=1)
    manager = EngineManager(settings)
    settings.sag_vector_provider = "oceanbase"

    async def blocked_slot(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(manager._access, "slot", blocked_slot)
    with pytest.raises(ServiceUnavailableError, match="检索存储初始化超时"):
        await asyncio.wait_for(manager.search("src", "query", strategy="multi"), timeout=3)


@pytest.mark.parametrize("inputs", [(), ("published",)])
async def test_oceanbase_missing_jev_endpoint_precedes_cold_storage(monkeypatch, inputs):
    settings = Settings(_env_file=None, sag_vector_provider="oceanbase", jev_endpoint=None)
    manager = EngineManager(settings)
    slot = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(manager._access, "slot", slot)
    with pytest.raises(ConfigurationError) as error:
        await manager.search_many(
            [("src", None)], "q", strategy="multi_jev", source_ids_by_config={"src": inputs},
        )
    assert error.value.code == "jev_not_configured"
    slot.assert_not_awaited()
    settings.jev_endpoint = "https://jev.example/score"
    with pytest.raises(ServiceUnavailableError, match="检索存储初始化超时"):
        await manager.search("src", "q", strategy="multi_jev", source_ids=("published",))
    slot.assert_awaited_once()


@pytest.mark.parametrize("mode", ["multi_jev", "multi_es_fast"])
async def test_oceanbase_empty_scope_requires_no_index_or_fallback(monkeypatch, mode):
    manager = EngineManager(Settings(_env_file=None, sag_vector_provider="oceanbase", jev_endpoint="https://jev.example"))
    slot = AsyncMock(side_effect=AssertionError("no published documents"))
    monkeypatch.setattr(manager._access, "slot", slot)
    single = await manager.search("src", "q", strategy=mode, source_ids=())
    batch = await manager.search_many([("src", None)], "q", strategy=mode, source_ids_by_config={"src": ()})
    assert single.sections == batch.sections == []
    assert batch.stats["sources"] == 0
    assert batch.stats["effective_strategy"] == mode and not batch.stats["fallback_used"]
    slot.assert_not_awaited()
