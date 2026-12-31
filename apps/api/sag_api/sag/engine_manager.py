"""EngineManager —— 管理 aimlab-sag `DataEngine` 的生命周期与调用。

SAG 为每个业务信源缓存一个 `DataEngine`，向引擎传入通用存储范围标识。
引擎按需构造并缓存；同源检索可并行，删除和维护独占该源。生命周期读写闸门允许
已构造引擎跨源并发；文档处理使用公开持久操作与请求级控制。创建、逐出或
关闭引擎时会等待所有在途操作结束。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from aimlab.sag import DataEngine, EngineConfig, EngineRuntime
from aimlab.sag.operations import DeleteDataSourceRequest, DeleteSourceRequest, OperationResult, ProcessSourceRequest
from aimlab.sag.storage import VectorDeleteCallback, delete_unpublished_partition_rows

from sag_api.core.config import Settings
from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ConfigurationError, ServiceUnavailableError, VectorSchemaConflict
from sag_api.core.logging import get_logger
from sag_api.enums import (
    SEARCH_STRATEGIES,
    normalize_search_strategy,
)
from sag_api.sag.adapters import build_adapters
from sag_api.sag.config_builder import build_engine_config
from sag_api.sag.content_reader import ContentReader, ImageReferenceChunks
from sag_api.sag.dto import (
    ChunkInfo,
    EntityInfo,
    RetrievedSection,
    SearchOutcome,
    SourceGraphInfo,
    UniverseExpansionInfo,
    UniverseSourceStatsInfo,
    UniverseTimelineInfo,
)
from sag_api.sag.engine_access import EngineAccess
from sag_api.sag.errors import map_sag_errors
from sag_api.sag.incremental_processor import IncrementalDocumentProcessor, ProgressCallback
from sag_api.sag.search_reader import SearchReader, search_source_timeout_seconds
from sag_api.sag.universe_cursor import (
    decode_universe_cursor,
    encode_universe_cursor,
)
from sag_api.sag.universe_reader import UniverseReader

if TYPE_CHECKING:
    from sag_api.db.models import Source

log = get_logger("sag")

StageCallback = Callable[[str], Awaitable[None]]
RequestFactory = Callable[[IncrementalDocumentProcessor, EngineConfig, Settings], Awaitable[ProcessSourceRequest]]
PauseCheck = Callable[[], Awaitable[bool]]


class _DocumentAdmissionYielded(Exception):
    """A processor waiting to enter the engine yielded to a control intent."""


def _encode_universe_cursor(payload: dict[str, Any], secret: str) -> str:
    return encode_universe_cursor(payload, secret)


def _decode_universe_cursor(value: str, secret: str) -> dict[str, Any]:
    return decode_universe_cursor(value, secret)


class _EngineLifecycleGate:
    """Writer-preferring async gate around aimlab-sag's shared runtime reset."""

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    def locked(self) -> bool:
        return bool(self._writer or self._readers or self._waiting_writers)

    @asynccontextmanager
    async def read(self, *, timeout: float | None = None):
        async with self._condition:
            # Bound admission only; work inside the lease owns its own deadline.
            await asyncio.wait_for(
                self._condition.wait_for(lambda: not self._writer and self._waiting_writers == 0), timeout,
            )
            self._readers += 1
        try:
            yield
        finally:
            async with self._condition:
                self._readers -= 1
                if self._readers == 0:
                    self._condition.notify_all()

    @asynccontextmanager
    async def write(self):
        acquired = False
        async with self._condition:
            self._waiting_writers += 1
            try:
                await self._condition.wait_for(lambda: not self._writer and self._readers == 0)
                self._writer = True
                acquired = True
            finally:
                self._waiting_writers -= 1
                if not acquired:
                    self._condition.notify_all()
        try:
            yield
        finally:
            async with self._condition:
                self._writer = False
                self._condition.notify_all()


@dataclass(frozen=True, eq=False, slots=True)
class DocumentMaintenanceLease:
    """One admission pause. Identity distinguishes overlapping owners of the same source."""

    source_config_id: str


@dataclass
class _SourceLifetime:
    """Survive model resets and eviction until explicit release ends this binding."""

    removed: bool = False

    def check_available(self) -> None:
        if self.removed:
            raise ServiceUnavailableError(
                "信源引擎已关闭，请刷新后重试", layer=ErrorLayer.ENGINE, stage=ErrorStage.CONFIG,
            )


@dataclass
class _Slot:
    engine: DataEngine
    config: EngineConfig
    runtime: EngineRuntime | None = None
    lock: _EngineLifecycleGate = field(default_factory=_EngineLifecycleGate)
    state_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    concurrent_allowed: asyncio.Event = field(default_factory=asyncio.Event)
    concurrent_users: int = 0
    maintenance_requests: int = 0
    last_used: float = field(default_factory=time.monotonic)
    closing: bool = False
    lifetime: _SourceLifetime = field(default_factory=_SourceLifetime)
    source_provisioned: bool = True

    def __post_init__(self) -> None:
        self.idle.set()
        if not self.maintenance_requests:
            self.concurrent_allowed.set()

    def retire(self) -> None:
        self.closing = True
        # Wake processors queued outside the lifecycle gate. try_concurrent
        # always checks closing again before issuing a lease.
        self.concurrent_allowed.set()

    @asynccontextmanager
    async def try_concurrent(self):
        """Caller holds a lifecycle read lease. Never wait for maintenance here."""
        async with self.state_lock:
            admitted = not self.closing and self.concurrent_allowed.is_set()
            if admitted:
                self.concurrent_users += 1
                self.idle.clear()
                self.last_used = time.monotonic()
        if not admitted:
            yield None
            return
        try:
            yield self.engine
        finally:
            async with self.state_lock:
                self.concurrent_users -= 1
                if self.concurrent_users == 0:
                    self.idle.set()


class EngineManager:
    def __init__(self, settings: Settings):
        self._adapters = build_adapters()
        self._settings = settings
        self._slots: dict[str, _Slot] = {}
        # Queue ownership spans model resets. Tokens retain no retired engines.
        self._maintenance_leases: dict[str, set[DocumentMaintenanceLease]] = {}
        # A waiter can still reference an evicted handle when its source is
        # deleted. A weak reference avoids retaining every historical source ID.
        self._lifetimes: WeakValueDictionary[str, _SourceLifetime] = WeakValueDictionary()
        self._create_lock = asyncio.Lock()
        self._lifecycle_gate = _EngineLifecycleGate()
        # Freeze settings across a complete fan-out, including queued sources.
        # Lock order: search configuration -> create lock -> lifecycle gate.
        # Inner per-source search/use never re-enters this configuration gate.
        self._search_configuration_gate = _EngineLifecycleGate()
        self._cache_size = max(1, settings.engine_cache_size)
        self._schema_ready = False
        # 读侧协作者只依赖 EngineAccess 暴露的四个能力，不反向引用本管理器。
        self._access = EngineAccess(self)
        self._universe = UniverseReader(self._access)
        self._content = ContentReader(self._access)
        self._search = SearchReader(self._access)

    @property
    def settings(self) -> Settings:
        return self._settings

    async def count_source_vectors(self, source: Source, sag_source_ids: Sequence[str]) -> int:
        from sag_api.sag.vector_reset import count_published_vectors

        return await count_published_vectors(self._config_for(source), source.sag_source_config_id, sag_source_ids)

    def _reset_configs(
        self, source: Source | None, target_settings: Settings, generation: str,
    ) -> tuple[EngineConfig, EngineConfig]:
        from sag_api.sag.vector_generation import generation_name

        active = getattr(self._settings, "active_vector_generation", None)
        if active and generation_name(active) == generation_name(generation):
            raise ValueError("Cannot rebuild the active vector generation in place")
        overrides = (source.config or {}).get("engine") if source else None
        base_settings = self._settings.model_copy(update={"active_vector_generation": None})
        candidate = target_settings.model_copy(
            update={"active_vector_generation": generation, "data_dir": self._settings.data_dir},
        )
        return (
            build_engine_config(base_settings, overrides=overrides),
            build_engine_config(candidate, overrides=overrides),
        )

    async def rebuild_source_vectors(
        self, source: Source | None, sag_source_ids: Sequence[str], target_settings: Settings,
        generation: str, checkpoint: dict, on_checkpoint: Callable[[dict], Awaitable[None]] | None,
    ) -> dict[str, int]:
        from sag_api.sag.vector_reset import rebuild_published_vectors

        base, target = self._reset_configs(source, target_settings, generation)
        return await rebuild_published_vectors(
            base, target, source.sag_source_config_id if source else None, sag_source_ids, checkpoint, on_checkpoint,
        )

    async def verify_source_vectors(
        self, source: Source | None, sag_source_ids: Sequence[str], target_settings: Settings, generation: str,
    ) -> None:
        from sag_api.sag.vector_reset import verify_published_vectors

        _, target = self._reset_configs(source, target_settings, generation)
        await verify_published_vectors(target, source.sag_source_config_id if source else None, sag_source_ids)

    async def discard_vector_generation(self, generation: str | None, sources: Sequence[Source]) -> None:
        from sag_api.sag.vector_generation import discard_destination, generation_name

        active = getattr(self._settings, "active_vector_generation", None)
        if generation is None:
            if not active:
                raise ValueError("Cannot remove the default vector generation while it is active")
        elif not generation or (active and generation_name(active) == generation_name(generation)):
            raise ValueError("Cannot remove the active vector generation")
        base = build_engine_config(self._settings.model_copy(update={"active_vector_generation": None}))
        data_dirs = {base.data_dir, *(self._config_for(source).data_dir for source in sources)}
        await discard_destination(base, generation, data_dirs, active_generation=active)

    async def get_vector_store(self, source_config_id: str, source: Source | None = None) -> Any:
        """Legacy fixture access. Application code must hold a read or maintenance lease."""
        slot = await self._slot(source_config_id, source)
        return slot.engine.resources.vector

    async def get_sag_embedding(self, source_config_id: str, source: Source | None = None) -> Any:
        """Legacy fixture access. Application code must hold a read or maintenance lease."""
        slot = await self._slot(source_config_id, source)
        return slot.engine.resources.embedding

    # 门面策略(sag_api 对外) → SAG 引擎实际接收的策略名。
    # 门面提供更细粒度的可选项(如 multi_es_fast/precise),而引擎 mode
    # 默认已经是 fast;此处保留翻译点是为了给后续 precise 变体和 telemetry 区分留位置。
    _FACADE_TO_ENGINE_STRATEGY: dict[str, str] = {
        "vector": "vector",
        "multi": "full_expand",
        "multi_es_fast": "pruned_expand_rff",
        "multi_jev": "pruned_expand_jev",
    }

    def _effective_search_strategy(self, requested: str | None, *, vector: Any = None) -> str:
        """校验请求的门面策略。未识别或能力不满足时按配置策略回退,再兜底 vector。"""
        raw = requested or self._settings.search_strategy
        strategy = normalize_search_strategy(raw)
        if strategy == "multi_jev" and not self._settings.has_feature("jev"):
            raise ConfigurationError("不支持的检索模式", stage=ErrorStage.RETRIEVE)
        report = self.strategies_capability_report(self._settings, vector=vector)
        if strategy in report["enabled"]:
            if strategy != raw:
                log.info("旧检索策略 %s 已按精确模式 multi 执行", raw)
            return strategy
        unavailable = report["disabled"].get(strategy)
        if unavailable:
            if strategy == "multi_jev":
                # Explicit/default JEV selection must never silently change mode.
                raise ConfigurationError(unavailable["message"], code=unavailable["reason"], stage=ErrorStage.RETRIEVE)
            log.warning("策略 %s 不可用 (%s)，按后台默认策略回退", strategy, unavailable["message"])
        else:
            log.warning("忽略不支持的检索策略 %s", raw)
        fallback = normalize_search_strategy(self._settings.search_strategy)
        return fallback if fallback in report["enabled"] else "vector"

    def _engine_strategy(self, facade_strategy: str) -> str:
        """把门面策略翻译成 DataEngine.search 认识的名字。"""
        return self._FACADE_TO_ENGINE_STRATEGY.get(facade_strategy, facade_strategy)

    @classmethod
    def strategies_capability_report(cls, settings: Settings, *, vector: Any = None) -> dict[str, Any]:
        """Translate engine capabilities into the public mode names and disabled messages."""
        from aimlab.sag import available_strategies

        provider = settings.sag_vector_provider
        availability = available_strategies(provider if vector is None else vector, jev=bool(settings.jev_endpoint))
        enabled: list[str] = []
        disabled: dict[str, dict[str, str]] = {}
        for strategy in sorted(SEARCH_STRATEGIES):
            if strategy == "multi_jev" and not settings.has_feature("jev"):
                continue
            missing = availability[cls._FACADE_TO_ENGINE_STRATEGY[strategy]]
            if not missing:
                enabled.append(strategy)
                continue
            if "jev" in missing and (provider == "oceanbase" or "lexical_search" not in missing):
                # A cold OceanBase connection cannot confirm lexical capability yet.
                reason, message = "jev_not_configured", "尚未配置 JEV 精排服务，请先保存服务地址。"
            elif "lexical_search" in missing:
                reason = "vector_provider_lacks_lexical"
                message = f"当前向量存储 ({provider}) 不支持 BM25 词法检索，无法启用该检索模式。"
                if provider == "oceanbase":
                    message = {
                        "oceanbase_requires_4.3.5.1": "OceanBase 词法检索要求 V4.3.5 BP1 或更高版本。",
                        "oceanbase_fts_incomplete": "OceanBase 全文索引缺失或配置不匹配，请检查索引。",
                    }.get(
                        getattr(vector, "lexical_unavailable_reason", None),
                        "尚未确认 OceanBase 全文索引可用，请稍后重试。",
                    )
            else:
                reason, message = "missing_search_capability", f"检索缺少所需能力 {', '.join(missing)}。"
            disabled[strategy] = {"reason": reason, "message": message}
        return {"enabled": enabled, "disabled": disabled}

    @classmethod
    async def inspect_strategies(cls, settings: Settings) -> dict[str, Any]:
        """Settings reads must never initialize the engine or create vector tables."""
        if settings.sag_vector_provider != "oceanbase":
            return cls.strategies_capability_report(settings)
        from sag_api.sag.config_builder import _build_vector

        try:
            config = _build_vector(settings, settings.data_dir)
            vector = build_adapters().create_vector_store("oceanbase", config=config)
            try:
                async with asyncio.timeout(5):
                    await vector.detect_lexical_support()
                return cls.strategies_capability_report(settings, vector=vector)
            finally:
                await vector.close()
        except Exception as exc:
            log.warning("无法确认 OceanBase 全文索引状态 (%s)", type(exc).__name__)
            return cls.strategies_capability_report(settings)

    @classmethod
    async def require_jev_capabilities(cls, settings: Settings) -> None:
        """Reject explicit JEV activation before publishing incompatible settings."""
        if not settings.has_feature("jev"):
            raise ConfigurationError("不支持的检索模式")
        unavailable = (await cls.inspect_strategies(settings))["disabled"].get("multi_jev")
        if unavailable is not None:
            raise ConfigurationError(unavailable["message"], code=unavailable["reason"])

    def _config_for(self, source: Source | None) -> EngineConfig:
        overrides = None
        if source is not None and source.config:
            overrides = source.config.get("engine")
        return build_engine_config(self._settings, overrides=overrides)

    async def document_processing_identity(
        self,
        source_config_id: str,
        path: str,
        *,
        source: Source | None = None,
    ) -> dict[str, str]:
        """Read the effective target for business confirmation without engine admission."""
        from sag_api.sag.document_identity import document_processing_identity

        settings = self._settings.model_copy(deep=True)
        overrides = (source.config or {}).get("engine") if source is not None else None
        with map_sag_errors(stage=ErrorStage.CONFIG):
            config = build_engine_config(settings, overrides=overrides)
            return await document_processing_identity(config, settings, source_config_id, path)

    async def _ensure_engine_schema(self, engine: DataEngine, *, data_dir: str | None = None) -> None:
        # A source-specific directory can first be opened after the global index switch.
        shared = data_dir is None or data_dir == str(self._settings.data_dir)
        if shared and self._schema_ready:
            return

        from sqlalchemy.exc import SQLAlchemyError

        from sag_api.core.errors import UpstreamError

        try:
            with map_sag_errors(stage=ErrorStage.PERSIST):
                await engine.init_schema()
        except VectorSchemaConflict as error:
            if self._settings.sag_vector_provider == "lancedb":
                from sag_api.sag.vector_schema import inspect_lancedb

                # Retain the generic schema error for unreadable or mixed layouts.
                schema = None
                with suppress(Exception):
                    schema = await asyncio.to_thread(
                        inspect_lancedb, (data_dir or self._settings.data_dir,),
                        self._settings.active_vector_generation, main_only=True,
                    )
                expected = self._settings.effective_embedding_schema_dimensions
                if schema and len(schema.dimensions) == 1 and expected not in schema.dimensions:
                    raise VectorSchemaConflict(next(iter(schema.dimensions)), expected) from error
            raise
        except SQLAlchemyError as error:
            log.exception("知识引擎数据库结构初始化失败")
            raise UpstreamError(
                "信源引擎初始化失败，请稍后重试",
                layer=ErrorLayer.STORE,
                stage=ErrorStage.PERSIST,
            ) from error
        if shared:
            self._schema_ready = True

    @staticmethod
    async def _register_source(engine: DataEngine, source_config_id: str, source: Source | None) -> None:
        with map_sag_errors(stage=ErrorStage.PERSIST):
            name = str(getattr(source, "name", "") or "").strip() or f"sag-{source_config_id[-8:]}"
            description = str(getattr(source, "description", "") or "created by sag EngineManager")
            await engine.ensure_data_source(name[:100], description[:255])

    def _cached_slot(self, source_config_id: str, source: Source | None) -> _Slot | None:
        slot = self._slots.get(source_config_id)
        if slot is None or slot.closing:
            return None
        # The same partition ID can exist in multiple stores. A stale source
        # must never route a maintenance command to a previous binding.
        requested = self._config_for(source)
        if (
            slot.config.data_dir != requested.data_dir
            or slot.config.relational != requested.relational
            or slot.config.vector != requested.vector
        ):
            raise ConfigurationError("信源引擎配置已变化，请刷新后重试")
        return slot

    async def _slot(
        self, source_config_id: str, source: Source | None = None, *, provision_source: bool = True,
    ) -> _Slot:
        slot = self._cached_slot(source_config_id, source)
        lifetime = self._lifetimes.get(source_config_id)
        if lifetime is None:
            lifetime = slot.lifetime if slot is not None else _SourceLifetime()
            self._lifetimes[source_config_id] = lifetime
        if slot is not None and (slot.source_provisioned or not provision_source):
            slot.last_used = time.monotonic()
            return slot
        async with self._create_lock:
            lifetime.check_available()
            slot = self._cached_slot(source_config_id, source)
            if slot is not None:
                if provision_source and not slot.source_provisioned:
                    if slot.config != self._config_for(source):
                        raise ConfigurationError("信源引擎配置已变化，请刷新后重试")
                    async with self._lifecycle_gate.write():
                        await self._register_source(slot.engine, source_config_id, source)
                        slot.source_provisioned = True
                slot.last_used = time.monotonic()
                return slot
            async with self._lifecycle_gate.write():
                log.info("构造引擎 source_config_id=%s", source_config_id)
                config = self._config_for(source)
                # A live slot owns one handle. Its last sibling releases the shared clients.
                runtime = next(
                    (
                        item.runtime
                        for item in self._slots.values()
                        if not item.closing and item.runtime is not None and item.runtime.matches(config)
                    ),
                    None,
                )
                if runtime is None:
                    runtime = EngineRuntime(config, adapters=self._adapters)
                engine = runtime.bind(source_config_id, language=config.language, health_check=False)
                try:
                    with map_sag_errors(stage=ErrorStage.CONFIG):
                        await self._ensure_engine_schema(engine, data_dir=config.data_dir)
                        await engine.start()
                    if provision_source:
                        await self._register_source(engine, source_config_id, source)
                except BaseException:
                    try:
                        await engine.aclose()
                    except Exception:  # noqa: BLE001 - preserve provisioning error
                        log.exception(
                            "初始化失败后的引擎关闭异常 source_config_id=%s",
                            source_config_id,
                        )
                    raise
                slot = _Slot(
                    engine=engine, config=config, runtime=runtime, source_provisioned=provision_source,
                    maintenance_requests=len(self._maintenance_leases.get(source_config_id, ())), lifetime=lifetime,
                )
                self._slots[source_config_id] = slot
                await self._evict_lru(keep=source_config_id)
        return slot

    async def _evict_lru(self, *, keep: str) -> None:
        """超过缓存上限时逐出最久未用、且当前空闲（未持锁）的引擎槽。

        在 `_create_lock` 内调用。持锁中的槽跳过——正在服务的源不被打断。
        """
        while len(self._slots) > self._cache_size:
            candidates = [
                (s.last_used, scid)
                for scid, s in self._slots.items()
                if (scid != keep and not s.lock.locked() and s.concurrent_users == 0 and s.maintenance_requests == 0)
            ]
            if not candidates:
                break  # 其余都在忙，暂不逐出
            _, victim = min(candidates)
            slot = self._slots.pop(victim)
            slot.retire()
            try:
                await slot.idle.wait()
                async with slot.lock.write():
                    await slot.engine.aclose()
                log.info("LRU 逐出引擎 source_config_id=%s（缓存上限 %d）", victim, self._cache_size)
            except Exception as e:  # noqa: BLE001
                log.warning("逐出引擎失败 %s: %s", victim, e)

    @asynccontextmanager
    async def use(
        self, source_config_id: str, source: Source | None = None, *, provision_source: bool = True,
    ):
        """Serialize mutations with other mutations and all searches on this source."""
        while True:
            slot = await self._slot(source_config_id, source, provision_source=provision_source)
            async with self._lifecycle_gate.read(), slot.lock.write():
                slot.lifetime.check_available()
                if not slot.closing:
                    yield slot.engine
                    return

    @asynccontextmanager
    async def read(self, source_config_id: str, source: Source | None = None):
        """Search readers stay independent from document admission while maintenance drains."""
        while True:
            slot = await self._slot(source_config_id, source, provision_source=False)
            async with self._lifecycle_gate.read(), slot.lock.read():
                slot.lifetime.check_available()
                if not slot.closing:
                    yield slot.engine
                    return

    @asynccontextmanager
    async def use_concurrently(
        self,
        source_config_id: str,
        source: Source | None = None,
        *,
        should_pause: PauseCheck | None = None,
    ):
        """取得共享资源；业务调度拥有排队策略，持久操作隔离可变状态。"""
        while True:
            slot = await self._slot(
                source_config_id, source, provision_source=source_config_id not in self._maintenance_leases,
            )
            # Maintenance waiters must not hold the global lifecycle read gate;
            # otherwise a configuration reset could be delayed by work that has
            # not actually started yet.
            while not slot.concurrent_allowed.is_set():
                if should_pause is not None and await should_pause():
                    raise _DocumentAdmissionYielded
                try:
                    await asyncio.wait_for(slot.concurrent_allowed.wait(), timeout=0.1)
                except TimeoutError:
                    continue
            if not slot.source_provisioned and not slot.closing:
                # A queued processor can register its source only after the
                # pause ends. Recheck the binding before making that write.
                continue
            async with self._lifecycle_gate.read(), slot.try_concurrent() as engine:
                if engine is None:
                    slot.lifetime.check_available()
                    continue
                yield engine
                return

    @asynccontextmanager
    async def version_resources(self, source: Source):
        """Lease storage for an explicitly scoped, non-live version partition.

        No slot is aliased to the partition. A matching initialized runtime
        already owns the same schema, clients and limits. Keep it alive while
        the adapter queries by partition ID, including across settings changes.
        """
        async with self._lifecycle_gate.read():
            wanted = self._config_for(source)
            for slot in self._slots.values():
                if slot.config != wanted:
                    continue
                async with slot.try_concurrent() as engine:
                    if engine is None:
                        continue
                    yield engine.resources
                    return
        # A delete coordinator can close document admission before its worker
        # acquires the source lease we already own. Waiting for it would deadlock.
        # Serialize with mutations on the live slot and never provision the target.
        active = source.sag_source_config_id
        async with self.use(active, source=source) as engine:
            if self._slots[active].config != self._config_for(source):
                raise ConfigurationError("信源引擎配置已变化，请刷新后重试")
            yield engine.resources

    async def provision(self, source_config_id: str, source: Source | None = None) -> None:
        """确保该源的引擎 schema 与父记录就绪（幂等）。"""
        await self._slot(source_config_id, source)

    async def discard_unpublished_source(self, source_config_id: str, source: Source) -> None:
        """Undo provisioning for a freshly allocated source that never admitted documents."""
        try:
            # Registration may have committed before the slot was cached, or
            # another creation may have evicted it during the business commit.
            async with self.use(source_config_id, source, provision_source=False) as engine:
                sessions = engine.resources.relational.session_factory()
                await delete_unpublished_partition_rows(sessions, source_config_id)
        finally:
            await self.release(source_config_id)

    async def get_sag_session_factory(self, source_config_id: str, source: Source | None = None):
        """Legacy fixture access. Application code must hold a read or maintenance lease."""
        slot = await self._slot(source_config_id, source)
        return slot.engine.resources.relational.session_factory()

    @asynccontextmanager
    async def maintenance(
        self, source_config_id: str, source: Source | None = None, *, provision_source: bool = True,
    ):
        """Drain document processors and hold an exclusive OCTX mutation window."""
        while True:
            slot, lease = await self._acquire_maintenance(source_config_id, source, provision_source=provision_source)
            try:
                async with self._lifecycle_gate.read(), slot.lock.write():
                    slot.lifetime.check_available()
                    if not slot.closing:
                        yield slot.engine
                        return
            finally:
                self._finish_maintenance(lease)

    async def begin_document_maintenance(
        self,
        source_config_id: str,
        source: Source | None = None,
        *,
        provision_source: bool = False,
    ) -> DocumentMaintenanceLease:
        """Stop admitting processors and wait until existing users drain.

        The wait deliberately happens outside the job worker pool. The caller
        owns one maintenance request until ``end_document_maintenance``.
        The admission barrier itself must not recreate a retired partition.
        """
        _, lease = await self._acquire_maintenance(source_config_id, source, provision_source=provision_source)
        return lease

    async def _acquire_maintenance(
        self, source_config_id: str, source: Source | None, *, provision_source: bool,
    ) -> tuple[_Slot, DocumentMaintenanceLease]:
        while True:
            slot = await self._slot(source_config_id, source, provision_source=provision_source)
            async with slot.state_lock:
                slot.lifetime.check_available()
                if slot.closing:
                    continue
                lease = DocumentMaintenanceLease(source_config_id)
                holders = self._maintenance_leases.setdefault(source_config_id, set())
                holders.add(lease)
                slot.maintenance_requests = len(holders)
                slot.concurrent_allowed.clear()
            try:
                await slot.idle.wait()
            except BaseException:
                self._finish_maintenance(lease)
                raise
            if not slot.closing:
                return slot, lease
            self._finish_maintenance(lease)
            slot.lifetime.check_available()

    def _finish_maintenance(self, lease: DocumentMaintenanceLease) -> None:
        # No await between checking ownership and updating admission. Retried or
        # cancelled coordinators cannot decrement a replacement owner's pause.
        scid = lease.source_config_id
        holders = self._maintenance_leases.get(scid)
        if not holders or lease not in holders:
            return
        holders.remove(lease)
        if not holders:
            del self._maintenance_leases[scid]
        slot = self._slots.get(scid)
        if slot is not None:
            slot.maintenance_requests = len(holders)
            if not holders and not slot.closing:
                slot.concurrent_allowed.set()

    async def end_document_maintenance(self, lease: DocumentMaintenanceLease) -> None:
        """Release the exact pause acquired by begin_document_maintenance, at most once."""
        self._finish_maintenance(lease)

    async def delete_data(
        self,
        request: DeleteSourceRequest | DeleteDataSourceRequest,
        *,
        source: Source | None = None,
        on_vector_progress: VectorDeleteCallback | None = None,
        expected_config: EngineConfig | None = None,
    ) -> OperationResult:
        """Drain the existing runtime, then forward its bound public delete request."""
        source_config_id = request.data_source_id
        # A retry can arrive after the relational delete committed but its
        # receipt was lost. A new owner would survive the idempotent replay.
        async with self.maintenance(source_config_id, source, provision_source=False) as engine:
            if expected_config is not None and self._config_for(source) != expected_config:
                raise ConfigurationError("回收期间存储配置已变化")
            with map_sag_errors(stage=ErrorStage.PERSIST):
                if isinstance(request, DeleteSourceRequest):
                    result = await engine.delete_source(request)
                else:
                    result = await engine.delete_data_source(request, on_vector_progress=on_vector_progress)
                    if result.status == "succeeded":
                        self._slots[source_config_id].source_provisioned = False
        log.info(
            "删除操作返回 source_config_id=%s operation=%s status=%s checkpoint=%s",
            source_config_id,
            result.operation_type,
            result.status,
            result.checkpoint,
        )
        return result

    async def process_document(
        self,
        source_config_id: str,
        request_factory: RequestFactory,
        *,
        source: Source | None = None,
        on_stage: StageCallback | None = None,
        on_progress: ProgressCallback | None = None,
        should_pause: PauseCheck | None = None,
        document_title: str | None = None,
    ) -> OperationResult | None:
        """Own runtime admission; the caller binds and persists the public request."""

        async def never_pause() -> bool:
            return False

        effective_should_pause = should_pause or never_pause

        with map_sag_errors(stage=ErrorStage.EXTRACT):
            if await effective_should_pause():
                return None
            try:
                async with self.use_concurrently(
                    source_config_id,
                    source,
                    should_pause=effective_should_pause,
                ) as engine:
                    from sag_api.generation.responses.routing import request_settings

                    frozen = self._settings.model_copy(deep=True)
                    config = self._slots[source_config_id].config.model_copy(deep=True)
                    token = request_settings.set(frozen)
                    try:
                        processor = IncrementalDocumentProcessor(
                            engine,
                            source_config_id,
                            max_concurrency=frozen.document_extract_concurrency,
                            chunk_max_tokens=frozen.document_chunk_max_tokens,
                            chunk_mode=frozen.document_chunk_mode,
                            document_title=document_title,
                            max_entities_per_event=(8 if frozen.document_extraction_profile == "concise" else 20),
                        )
                        request = await request_factory(processor, config, frozen)
                        return await processor.process(
                            request,
                            should_pause=effective_should_pause,
                            on_stage=on_stage,
                            on_progress=on_progress,
                        )
                    finally:
                        request_settings.reset(token)
            except _DocumentAdmissionYielded:
                return None

    async def _search_raw(
        self,
        source_config_id: str,
        query: str,
        *,
        source: Source | None,
        strategy: str,
        top_k: int,
        source_ids: tuple[str, ...] | None = None,
        include_ranked_candidates: bool = False,
    ) -> SearchOutcome:
        return await self._search._search_raw(
            source_config_id,
            query,
            source=source,
            strategy=strategy,
            top_k=top_k,
            source_ids=source_ids,
            include_ranked_candidates=include_ranked_candidates,
        )

    async def search(
        self,
        source_config_id: str,
        query: str,
        *,
        source: Source | None = None,
        strategy: str | None = None,
        top_k: int | None = None,
        source_ids: tuple[str, ...] | None = None,
        include_ranked_candidates: bool = False,
    ) -> SearchOutcome:
        return await self._search.search(
            source_config_id,
            query,
            source=source,
            strategy=strategy,
            top_k=top_k,
            source_ids=source_ids,
            include_ranked_candidates=include_ranked_candidates,
        )

    async def search_many(
        self,
        targets: list[tuple[str, Source | None]],
        query: str,
        *,
        strategy: str | None = None,
        top_k: int | None = None,
        source_ids_by_config: dict[str, tuple[str, ...]] | None = None,
        include_ranked_candidates: bool = False,
    ) -> SearchOutcome:
        admission_timeout = (
            search_source_timeout_seconds(self._settings, strategy)
            if (strategy or self._settings.search_strategy) == "multi_jev" else None
        )
        try:
            async with self._search_configuration_gate.read(timeout=admission_timeout):
                return await self._search.search_many(
                    targets,
                    query,
                    strategy=strategy,
                    top_k=top_k,
                    source_ids_by_config=source_ids_by_config,
                    include_ranked_candidates=include_ranked_candidates,
                )
        except TimeoutError as error:
            if admission_timeout is not None:
                raise ServiceUnavailableError(
                    "JEV 检索超时，请稍后重试", layer=ErrorLayer.ENGINE, stage=ErrorStage.RETRIEVE,
                ) from error
            raise

    async def _search_chunk_vectors(
        self,
        targets: list[tuple[str, Source | None]],
        query: str,
        *,
        top_k: int,
        requested_sources: int,
        source_ids_by_config: dict[str, tuple[str, ...]] | None = None,
    ) -> SearchOutcome:
        return await self._search._search_chunk_vectors(
            targets,
            query,
            top_k=top_k,
            requested_sources=requested_sources,
            source_ids_by_config=source_ids_by_config,
        )

    async def search_chunk_vectors_by_vector(
        self,
        targets: list[tuple[str, Source | None]],
        query_vector: list[float],
        *,
        query_label: str = "",
        top_k: int,
        requested_sources: int,
        source_ids_by_config: dict[str, tuple[str, ...]] | None = None,
    ) -> SearchOutcome:
        async with self._search_configuration_gate.read():
            return await self._search.search_chunk_vectors_by_vector(
                targets, query_vector, query_label=query_label, top_k=top_k, requested_sources=requested_sources,
                source_ids_by_config=source_ids_by_config,
            )

    async def search_event_scores(
        self,
        query: str,
        sources_by_config: dict[str, Source | None],
        *,
        limit: int | None = None,
        source_ids_by_config: dict[str, tuple[str, ...]] | None = None,
    ) -> dict[tuple[str, str], float]:
        async with self._search_configuration_gate.read():
            return await self._search.search_event_scores(
                query, sources_by_config, limit=limit, source_ids_by_config=source_ids_by_config
            )

    async def universe_overview_stats(
        self,
        source_config_id: str,
        *,
        source_ids: tuple[str, ...],
        source: Source | None = None,
        bucket_count: int = 8,
        category_limit: int = 8,
    ) -> UniverseSourceStatsInfo:
        return await self._universe.universe_overview_stats(
            source_config_id,
            source_ids=source_ids,
            source=source,
            bucket_count=bucket_count,
            category_limit=category_limit,
        )

    async def _universe_entity_event_counts(
        self,
        session: Any,
        source_config_id: str,
        entity_ids: list[str],
        *,
        source_ids: tuple[str, ...],
        as_of_db: datetime,
    ) -> dict[str, int]:
        return await self._universe._universe_entity_event_counts(
            session, source_config_id, entity_ids, source_ids=source_ids, as_of_db=as_of_db
        )

    async def _universe_event_bundles(
        self,
        session: Any,
        source_config_id: str,
        events: list[dict[str, Any]],
        *,
        source_ids: tuple[str, ...],
        as_of_db: datetime,
        entity_limit: int,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        return await self._universe._universe_event_bundles(
            session, source_config_id, events, source_ids=source_ids, as_of_db=as_of_db, entity_limit=entity_limit
        )

    async def universe_timeline(
        self,
        source_config_id: str,
        *,
        source_ids: tuple[str, ...],
        source_revision: str,
        source: Source | None = None,
        limit: int = 6,
        entity_limit: int = 8,
        direction: str = "older",
        cursor: str | None = None,
        snapshot_id: str | None = None,
    ) -> UniverseTimelineInfo:
        return await self._universe.universe_timeline(
            source_config_id,
            source_ids=source_ids,
            source_revision=source_revision,
            source=source,
            limit=limit,
            entity_limit=entity_limit,
            direction=direction,
            cursor=cursor,
            snapshot_id=snapshot_id,
        )

    async def universe_expand(
        self,
        source_config_id: str,
        node_kind: str,
        node_id: str,
        *,
        source_ids: tuple[str, ...],
        source_revision: str,
        source: Source | None = None,
        limit: int = 4,
        cursor: str | None = None,
        snapshot_id: str | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
    ) -> UniverseExpansionInfo | None:
        return await self._universe.universe_expand(
            source_config_id,
            node_kind,
            node_id,
            source_ids=source_ids,
            source_revision=source_revision,
            source=source,
            limit=limit,
            cursor=cursor,
            snapshot_id=snapshot_id,
            after=after,
            before=before,
        )

    async def universe_node_detail(
        self,
        source_config_id: str,
        node_kind: str,
        node_id: str,
        *,
        source_ids: tuple[str, ...],
        source: Source | None = None,
    ) -> dict[str, Any] | None:
        return await self._universe.universe_node_detail(
            source_config_id, node_kind, node_id, source_ids=source_ids, source=source
        )

    async def graph_for_sections(
        self,
        sections: list[RetrievedSection],
        sources_by_config: dict[str, Source | None],
        *,
        source_ids_by_config: dict[str, tuple[str, ...]],
        event_limit: int = 50,
        entity_limit: int = 48,
        edge_limit: int = 96,
        event_scores: dict[tuple[str, str], float] | None = None,
    ) -> SourceGraphInfo:
        return await self._content.graph_for_sections(
            sections,
            sources_by_config,
            source_ids_by_config=source_ids_by_config,
            event_limit=event_limit,
            entity_limit=entity_limit,
            edge_limit=edge_limit,
            event_scores=event_scores,
        )

    async def list_entities(
        self,
        source_config_id: str,
        *,
        source_ids: tuple[str, ...],
        source: Source | None = None,
        types: list[str] | None = None,
        name: str | None = None,
        limit: int = 100,
    ) -> list[EntityInfo]:
        return await self._content.list_entities(
            source_config_id, source_ids=source_ids, source=source, types=types, name=name, limit=limit
        )

    async def source_graph(
        self,
        source_config_id: str,
        source_ids: list[str],
        *,
        source: Source | None = None,
        event_limit: int = 1_000,
        entity_limit: int = 1_000,
        expected_event_count: int | None = None,
        count_source_ids: list[str] | None = None,
    ) -> SourceGraphInfo:
        return await self._content.source_graph(
            source_config_id,
            source_ids,
            source=source,
            event_limit=event_limit,
            entity_limit=entity_limit,
            expected_event_count=expected_event_count,
            count_source_ids=count_source_ids,
        )

    async def entity_context(
        self,
        source_config_id: str,
        entity_id: str,
        *,
        source_ids: tuple[str, ...],
        source: Source | None = None,
        limit: int = 20,
    ) -> list[str]:
        return await self._content.entity_context(
            source_config_id, entity_id, source_ids=source_ids, source=source, limit=limit
        )

    async def list_chunk_headings(
        self,
        source_config_id: str,
        *,
        source: Source | None = None,
        doc_sag_id: str | None = None,
        limit: int | None = None,
    ) -> list[dict]:
        return await self._content.list_chunk_headings(
            source_config_id, source=source, doc_sag_id=doc_sag_id, limit=limit
        )

    async def get_document_markdown(
        self,
        source_config_id: str,
        article_id: str,
        *,
        source: Source | None = None,
    ) -> str | None:
        return await self._content.get_document_markdown(source_config_id, article_id, source=source)

    async def grep_chunks(
        self,
        source_config_id: str,
        pattern: str,
        *,
        source: Source | None = None,
        limit: int = 20,
        source_ids: tuple[str, ...] | None = None,
    ) -> list[dict]:
        return await self._content.grep_chunks(
            source_config_id, pattern, source=source, limit=limit, source_ids=source_ids
        )

    async def image_reference_chunks(
        self,
        source_config_id: str,
        publication_id: str,
        image_paths: list[str],
        *,
        source: Source,
    ) -> ImageReferenceChunks:
        return await self._content.image_reference_chunks(
            source_config_id, publication_id, image_paths, source=source,
        )

    async def get_chunk(
        self,
        source_config_id: str,
        chunk_id: str,
        *,
        source_ids: tuple[str, ...] | None = None,
        source: Source | None = None,
    ) -> ChunkInfo | None:
        return await self._content.get_chunk(source_config_id, chunk_id, source_ids=source_ids, source=source)

    async def release(self, source_config_id: str) -> None:
        """关闭并移除某源的引擎槽（信源删除时调用；幂等）。"""
        async with self._create_lock:
            async with self._lifecycle_gate.write():
                self._maintenance_leases.pop(source_config_id, None)
                lifetime = self._lifetimes.pop(source_config_id, None)
                if lifetime is not None:
                    lifetime.removed = True
                slot = self._slots.pop(source_config_id, None)
                if slot is None:
                    return
                slot.retire()
                try:
                    await slot.idle.wait()
                    async with slot.lock.write():  # 等待在途操作结束
                        await slot.engine.aclose()
                except Exception as e:  # noqa: BLE001
                    log.warning("释放引擎失败 %s: %s", source_config_id, e)

    async def aclose_all(self) -> None:
        async with self._create_lock:
            async with self._lifecycle_gate.write():
                await self._close_all_slots()

    async def apply_settings(
        self, settings: Any, *, reset_engines: bool, publish: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """Publish runtime settings and reset slots in the same admission barrier."""
        async with self._search_configuration_gate.write():
            async with self._create_lock:
                async with self._lifecycle_gate.write():
                    if publish is not None:
                        await publish()
                    for field_name in settings.__class__.model_fields:
                        setattr(self._settings, field_name, getattr(settings, field_name))
                    if reset_engines:
                        self._schema_ready = False
                        await self._close_all_slots(reset=True)

    async def _close_all_slots(self, *, reset: bool = False) -> None:
        # Caller owns the create lock and lifecycle writer; don't acquire them twice.
        if not reset:
            self._maintenance_leases.clear()
            for lifetime in self._lifetimes.values():
                lifetime.removed = True
            self._lifetimes.clear()
        slots = list(self._slots.items())
        for _, slot in slots:
            slot.retire()
        self._slots.clear()
        cancelled = None
        for scid, slot in slots:
            try:
                await slot.idle.wait()
                async with slot.lock.write():
                    await slot.engine.aclose()
            except asyncio.CancelledError as error:
                # Detached handles are no longer reachable from a later aclose_all().
                cancelled = error
            except Exception as e:  # noqa: BLE001
                log.warning("关闭引擎失败 %s: %s", scid, e)
        if cancelled is not None:
            raise cancelled
