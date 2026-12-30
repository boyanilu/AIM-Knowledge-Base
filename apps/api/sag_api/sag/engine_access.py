"""引擎访问接缝 —— 读侧协作者访问 `EngineManager` 能力的唯一入口。

`UniverseReader` / `ContentReader` / `SearchReader` 不直接持有 `EngineManager`，
只持有这个接缝；接缝本身持有管理器并**惰性**转发属性查找。

为什么惰性而非构造时绑定：既有测试与调用方用
``monkeypatch.setattr(manager, "read", fake)`` / ``manager._search_raw`` 等方式
在实例上打桩。若在构造时把方法对象绑定进接缝，打桩就再也影响不到读侧代码
（属性查找发生在构造那一刻）。用属性动态取值可保持原有打桩语义不变，
同时读侧依旧只依赖接缝，不出现 `manager -> reader -> manager` 的回环依赖。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from functools import partial
from typing import TYPE_CHECKING, Any

from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ConfigurationError, ServiceUnavailableError
from sag_api.enums import SEARCH_STRATEGIES, normalize_search_strategy

if TYPE_CHECKING:
    from aimlab.sag import DataEngine, EngineConfig

    from sag_api.core.config import Settings
    from sag_api.db.models import Source
    from sag_api.sag.engine_manager import EngineManager, _Slot


def _read_identity(config: EngineConfig) -> tuple[Any, ...]:
    """Vector readers must share storage, embedding space and admission limits."""
    return config.storage_mode, config.relational, config.vector, config.embedding, config.runtime_limits


class EngineAccess:
    """把 `EngineManager` 的槽 / 会话 / 策略 / 生命周期能力转发给读侧协作者。"""

    def __init__(self, manager: EngineManager) -> None:
        self._manager = manager

    # --- 引擎槽与运行时 ---

    def _matching_slot(self, scid: str, wanted: tuple[Any, ...]) -> _Slot | None:
        slot = self._manager._slots.get(scid)
        if slot is None or slot.closing:
            return None
        if _read_identity(slot.config) != wanted:
            raise ConfigurationError("信源引擎配置已变化，请刷新后重试")
        return slot

    def _shared_slot(self, source_config_id: str, source: Any = None) -> Any:
        """Reuse compatible initialized storage for a cold read scope.

        Source filters remain the reader's responsibility. Do not create a slot
        alias: mutations must still provision their own source engine normally.
        """
        manager = self._manager
        wanted = _read_identity(manager._config_for(source))
        if self._matching_slot(source_config_id, wanted) is not None:
            return None
        for slot in manager._slots.values():
            if slot.closing:
                continue
            if _read_identity(slot.config) == wanted:
                slot.last_used = time.monotonic()
                return slot
        return None

    async def slot(self, source_config_id: str, source: Any = None) -> Any:
        shared = self._shared_slot(source_config_id, source)
        if shared is not None:
            return shared
        return await self._manager._slot(source_config_id, source, provision_source=False)

    @asynccontextmanager
    async def read(self, source_config_id: str, source: Any = None) -> AsyncIterator[DataEngine]:
        async with self._manager.read(source_config_id, source) as engine:
            # Re-check under the lease, including after a queue wait or batch failure.
            if source_config_id in self._manager._slots:
                self._matching_slot(source_config_id, _read_identity(self._manager._config_for(source)))
            yield engine

    def read_groups(self, sources: Mapping[str, Source | None]) -> list[dict[str, Source | None]]:
        """Separate valid stores before recall. A stale live binding must fail the whole request."""
        identities: list[tuple[Any, ...]] = []
        groups: list[dict[str, Source | None]] = []
        for scid, source in sorted(sources.items()):
            wanted = _read_identity(self._manager._config_for(source))
            self._matching_slot(scid, wanted)
            if wanted not in identities:
                identities.append(wanted)
                groups.append({})
            groups[identities.index(wanted)][scid] = source
        return groups

    def _batch_slots(self, targets: list[tuple[str, Source | None]]) -> list[_Slot]:
        """Caller owns the lifecycle read gate and has sorted the targets by ID."""
        manager = self._manager
        first, source = targets[0]
        wanted = _read_identity(manager._config_for(source))
        slots = []
        for scid, source in targets:
            if scid != first and _read_identity(manager._config_for(source)) != wanted:
                raise ConfigurationError("批量检索的信源使用了不兼容的存储、向量模型或并发配置")
            slot = self._matching_slot(scid, wanted)
            if slot is not None:
                slots.append(slot)
        if slots:
            return slots
        # A cold partition cannot be provisioned for mutation until the lifecycle
        # lease ends. One compatible runtime can search all of these partitions.
        for _, slot in sorted(manager._slots.items()):
            if not slot.closing and _read_identity(slot.config) == wanted:
                return [slot]
        return []

    @asynccontextmanager
    async def read_batch(self, sources_by_config: Mapping[str, Source | None]) -> AsyncIterator[DataEngine]:
        """Pin one runtime and protect every warm target against maintenance."""
        targets = sorted(sources_by_config.items())
        if not targets or any(not scid.strip() for scid, _ in targets):
            raise ValueError("批量检索需要非空的信源 ID")
        while True:
            async with self._manager._lifecycle_gate.read():
                slots = self._batch_slots(targets)
                if slots:
                    async with AsyncExitStack() as stack:
                        for slot in slots:
                            await stack.enter_async_context(slot.lock.read())
                            slot.last_used = time.monotonic()
                        yield slots[0].engine
                        return
            # Provisioning needs the lifecycle writer. Re-check after it returns
            # because a settings reset or eviction may win the next admission.
            await self._manager._slot(*targets[0], provision_source=False)

    @asynccontextmanager
    async def relational_read(self, sources: Mapping[str, Source | None]) -> AsyncIterator[Any]:
        """Keep the selected runtime and all warm targets leased until the session closes."""
        async with self.read_batch(sources) as engine:
            sessions = engine.resources.relational.session_factory()
            async with sessions() as session:
                yield session

    @asynccontextmanager
    async def relational_groups(self, sources: Mapping[str, Source | None]):
        """Freeze configuration across graph selection and relationship hydration.

        Reuse one session for the common single-store case. Across stores, release
        each group's lease before opening the next. A cold store needs the lifecycle
        writer and the number of stores may exceed the engine cache size.
        """
        async with self._manager._search_configuration_gate.read():
            groups = self.read_groups(sources)
            if len(groups) == 1:
                async with self.relational_read(groups[0]) as session:
                    yield [(groups[0], lambda: nullcontext(session))]
            else:
                yield [(group, partial(self.relational_read, group)) for group in groups]

    # --- 配置 ---

    @property
    def settings(self) -> Settings:
        return self._manager._settings

    # --- 检索策略（规则仍由 EngineManager 持有）---

    async def effective_search_strategy(
        self, requested: str | None, target: tuple[str, Any] | None,
    ) -> str:
        # Only OceanBase requires a schema-dependent capability. On a cold
        # search, use the same initialized storage that will execute the plan.
        strategy = normalize_search_strategy(requested or self.settings.search_strategy)
        if strategy == "multi_jev" and not self.settings.jev_endpoint:
            # This configuration error is known before touching a cold store.
            return self._manager._effective_search_strategy(requested)
        if strategy != "vector" and self.settings.sag_vector_provider == "oceanbase":
            if target is None:
                # No publication will be queried. The offline provider preview
                # cannot decide whether this deployment supports full-text search.
                if strategy in SEARCH_STRATEGIES:
                    return strategy
                return self._manager._effective_search_strategy(requested)
            try:
                async with asyncio.timeout(max(1.0, self.settings.search_source_timeout)):
                    slot = await self.slot(*target)
            except TimeoutError as error:
                raise ServiceUnavailableError(
                    "检索存储初始化超时，请稍后重试", layer=ErrorLayer.ENGINE, stage=ErrorStage.RETRIEVE,
                ) from error
            return self._manager._effective_search_strategy(requested, vector=slot.engine.resources.vector)
        return self._manager._effective_search_strategy(requested)

    def engine_strategy(self, facade_strategy: str) -> str:
        return self._manager._engine_strategy(facade_strategy)

    # --- 读侧互相调用（经管理器转发，保持打桩语义）---

    async def search(self, *args: Any, **kwargs: Any) -> Any:
        return await self._manager.search(*args, **kwargs)

    async def search_many(self, *args: Any, **kwargs: Any) -> Any:
        return await self._manager.search_many(*args, **kwargs)

    async def search_raw(self, *args: Any, **kwargs: Any) -> Any:
        return await self._manager._search_raw(*args, **kwargs)

    async def search_chunk_vectors(self, *args: Any, **kwargs: Any) -> Any:
        return await self._manager._search_chunk_vectors(*args, **kwargs)

    async def universe_entity_event_counts(self, *args: Any, **kwargs: Any) -> Any:
        return await self._manager._universe_entity_event_counts(*args, **kwargs)

    async def universe_event_bundles(self, *args: Any, **kwargs: Any) -> Any:
        return await self._manager._universe_event_bundles(*args, **kwargs)
