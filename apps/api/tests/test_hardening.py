"""R3 稳定硬化：就绪/存活探针、上传白名单、Job 退避重试、引擎 LRU 逐出。"""

import asyncio

import httpx
import pytest

from tests.document_requests import processing_parameters


def test_test_runtime_disables_background_engine_warmup():
    """Shared SQLite tests must not provision sources left by earlier cases."""
    from sag_api.core.config import settings

    assert settings.engine_warmup_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["upstream", "cancel"])
async def test_source_creation_rolls_back_when_engine_provision_fails(failure):
    from sqlalchemy import select

    from sag_api.core.db import SessionLocal, init_db
    from sag_api.core.errors import UpstreamError
    from sag_api.db.models import Source
    from sag_api.schemas.source import SourceCreate
    from sag_api.services.source_service import create_source

    error = UpstreamError if failure == "upstream" else asyncio.CancelledError

    class FailingEngineManager:
        async def provision(self, *_args, **_kwargs):
            raise error("engine unavailable")

        async def discard_unpublished_source(self, _partition, _source):
            pass

    await init_db()
    async with SessionLocal() as session:
        with pytest.raises(error, match="engine unavailable"):
            await create_source(
                session,
                SourceCreate(name="must-not-be-partial"),
                engine_manager=FailingEngineManager(),
            )
        stored = (
            await session.execute(select(Source).where(Source.name == "must-not-be-partial"))
        ).scalar_one_or_none()
        assert stored is None


@pytest.mark.parametrize("interrupted", ["registration", "before_commit", "after_commit"])
async def test_source_creation_only_publishes_after_provision(tmp_path, monkeypatch, interrupted):
    from aimlab.sag.storage import partition_exists
    from sqlalchemy import select

    from sag_api.core.config import Settings
    from sag_api.core.db import SessionLocal, init_db
    from sag_api.db.models import Source
    from sag_api.sag import EngineManager
    from sag_api.schemas.source import SourceCreate
    from sag_api.services.source_service import create_source

    await init_db()
    manager = EngineManager(
        Settings(_env_file=None, data_dir=str(tmp_path), embedding_schema_dimensions=16, engine_cache_size=1)
    )
    register = manager._register_source
    partitions = []
    committed = interrupted == "after_commit"

    async def visible():
        async with SessionLocal() as reader:
            return await reader.scalar(select(Source.id).where(Source.sag_source_config_id == partitions[0]))

    async def create_owner(engine, partition, source):
        await register(engine, partition, source)
        if source is None:
            return
        partitions.append(partition)
        assert await visible() is None
        if interrupted == "registration":
            raise asyncio.CancelledError

    monkeypatch.setattr(manager, "_register_source", create_owner)
    try:
        async with SessionLocal() as session:
            commit = session.commit

            async def lost_ack():
                if committed:
                    await commit()
                else:
                    await manager.provision("peer")
                    assert partitions[0] not in manager._slots
                raise asyncio.CancelledError

            monkeypatch.setattr(session, "commit", lost_ack)
            with pytest.raises(asyncio.CancelledError):
                await create_source(session, SourceCreate(name="publication boundary"), engine_manager=manager)
        assert bool(await visible()) == committed
        assert (partitions[0] in manager._slots) == committed
        async with manager.read(partitions[0]) as handle:
            assert await partition_exists(handle.resources.relational.session_factory(), partitions[0]) == committed
    finally:
        await manager.aclose_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", ["zh", {"language": "ja"}])
async def test_invalid_source_engine_config_never_publishes_a_source(overrides):
    from sqlalchemy import select

    from sag_api.core.config import Settings
    from sag_api.core.db import SessionLocal, init_db
    from sag_api.core.errors import ValidationError
    from sag_api.db.models import Source
    from sag_api.sag import EngineManager
    from sag_api.schemas.source import SourceCreate
    from sag_api.services.source_service import create_source

    await init_db()
    manager = EngineManager(Settings(_env_file=None))
    data = SourceCreate(name="invalid-engine-config", config={"engine": overrides})
    async with SessionLocal() as session:
        with pytest.raises(ValidationError):
            await create_source(session, data, engine_manager=manager)
    async with SessionLocal() as session:
        assert await session.scalar(select(Source.id).where(Source.name == data.name)) is None


async def _register(c, email="hard@t.com"):
    r = await c.post("/api/v1/auth/register", json={"email": email, "password": "password123"})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.mark.asyncio
async def test_health_ready_and_upload_whitelist():
    from sag_api.main import app

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            assert (await c.get("/api/v1/system/health")).json()["status"] == "ok"
            ready = await c.get("/api/v1/system/ready")
            assert ready.status_code == 200 and ready.json()["db"] is True

            caps = (await c.get("/api/v1/system/capabilities")).json()
            assert ".md" in caps["allowed_upload_exts"]

            A = await _register(c)
            _created = await c.post("/api/v1/sources", headers=A, json={"name": "白名单"})
            assert _created.status_code == 201, _created.text
            sid = _created.json()["id"]

            # 创建信源必须同步建立引擎父记录；增量加载器会直接写 article，
            # 缺少该记录时将触发 FOREIGN KEY constraint failed。
            from aimlab.sag.db import DataSource

            from sag_api.core.db import SessionLocal
            from sag_api.db.models import Source

            async with SessionLocal() as session:
                source = await session.get(Source, sid)
                assert source is not None
                source_config_id = source.sag_source_config_id
            engine_session_factory = await app.state.engine_manager.get_sag_session_factory(source_config_id)
            async with engine_session_factory() as engine_session:
                parent = await engine_session.get(DataSource, source_config_id)
                assert parent is not None
                assert parent.name == "白名单"

            # 不支持的扩展名 → 422（校验失败），前端展示明确提示
            bad = await c.post(
                f"/api/v1/sources/{sid}/documents",
                headers=A,
                files={"file": ("evil.exe", b"MZ", "application/octet-stream")},
            )
            assert bad.status_code == 422
            assert "不支持" in bad.json()["error"]["message"]

            # 允许的扩展名 → 201
            ok = await c.post(
                f"/api/v1/sources/{sid}/documents",
                headers=A,
                files={"file": ("note.md", b"# hi", "text/markdown")},
            )
            assert ok.status_code == 201


@pytest.mark.asyncio
async def test_job_retry_backoff(monkeypatch):
    """可重试失败退避重排至成功；不可重试失败立即 FAILED。"""
    from sqlalchemy import delete

    from sag_api.core.db import SessionLocal, init_db
    from sag_api.core.errors import ServiceUnavailableError, ValidationError
    from sag_api.db.models import Job
    from sag_api.enums import JobStatus, JobType
    from sag_api.jobs import inproc
    from sag_api.jobs.tasks import TASK_HANDLERS

    monkeypatch.setattr(inproc, "_BACKOFF_BASE_SECONDS", 0.01)
    await init_db()
    # 清除其他用例残留的 Job，避免 _recover 用我们的桩处理器跑它们污染计数
    async with SessionLocal() as s:
        await s.execute(delete(Job))
        await s.commit()

    calls = {"n": 0}

    async def flaky_handler(session, job, **_):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ServiceUnavailableError("上游暂时不可用")

    monkeypatch.setitem(TASK_HANDLERS, JobType.PROCESS_DOCUMENT, flaky_handler)

    queue = inproc.InProcessAsyncQueue(SessionLocal, engine_manager=None, concurrency=1)
    await queue.start()
    try:
        async with SessionLocal() as s:
            job = Job(type=JobType.PROCESS_DOCUMENT, status=JobStatus.QUEUED)
            s.add(job)
            await s.commit()
            jid = job.id
        await queue.enqueue(jid)

        # 轮询至终态
        for _ in range(200):
            await asyncio.sleep(0.05)
            async with SessionLocal() as s:
                st = (await s.get(Job, jid)).status
            if st in (JobStatus.SUCCEEDED, JobStatus.FAILED):
                break
        async with SessionLocal() as s:
            done = await s.get(Job, jid)
        assert done.status == JobStatus.SUCCEEDED
        assert done.attempts == 3  # 两次失败 + 一次成功
        assert calls["n"] == 3

        # 不可重试：一次即失败
        calls["n"] = 0

        async def bad_handler(session, job, **_):
            calls["n"] += 1
            raise ValidationError("坏输入")

        monkeypatch.setitem(TASK_HANDLERS, JobType.PROCESS_DOCUMENT, bad_handler)
        async with SessionLocal() as s:
            job2 = Job(type=JobType.PROCESS_DOCUMENT, status=JobStatus.QUEUED)
            s.add(job2)
            await s.commit()
            jid2 = job2.id
        await queue.enqueue(jid2)
        for _ in range(100):
            await asyncio.sleep(0.05)
            async with SessionLocal() as s:
                st = (await s.get(Job, jid2)).status
            if st in (JobStatus.SUCCEEDED, JobStatus.FAILED):
                break
        async with SessionLocal() as s:
            done2 = await s.get(Job, jid2)
        assert done2.status == JobStatus.FAILED
        assert done2.attempts == 1 and calls["n"] == 1
    finally:
        await queue.stop()


@pytest.mark.asyncio
async def test_engine_schema_bootstrap_retries_after_failure():
    from sqlalchemy.exc import SQLAlchemyError

    from sag_api.core.config import settings
    from sag_api.core.errors import UpstreamError
    from sag_api.sag.engine_manager import EngineManager

    class SchemaEngine:
        def __init__(self):
            self.calls = 0

        async def init_schema(self):
            self.calls += 1
            if self.calls == 1:
                raise SQLAlchemyError("ddl unavailable")

    manager = EngineManager(settings)
    engine = SchemaEngine()

    with pytest.raises(UpstreamError):
        await manager._ensure_engine_schema(engine)
    assert manager._schema_ready is False

    await manager._ensure_engine_schema(engine)
    await manager._ensure_engine_schema(engine)
    assert manager._schema_ready is True
    assert engine.calls == 2


@pytest.mark.asyncio
async def test_engine_lru_eviction():
    """超出缓存上限逐出最久未用；持锁的槽不被逐出。"""
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager, _Slot

    class FakeEngine:
        def __init__(self):
            self.closed = False

        async def aclose(self):
            self.closed = True

    mgr = EngineManager(settings)
    mgr._cache_size = 3
    engines = {}
    for i in range(3):
        eng = FakeEngine()
        engines[f"s{i}"] = eng
        mgr._slots[f"s{i}"] = _Slot(engine=eng, last_used=float(i), config=processing_parameters()[0])

    # s0 最久未用，但先把它锁住 → 应跳过它，逐出次久的 s1
    async with mgr._slots["s0"].lock.write():
        newest = FakeEngine()
        mgr._slots["s_new"] = _Slot(engine=newest, last_used=100.0, config=processing_parameters()[0])  # 现在 4 个 > 3
        await mgr._evict_lru(keep="s_new")

    assert "s1" not in mgr._slots and engines["s1"].closed is True
    assert "s0" in mgr._slots  # 持锁被跳过
    assert "s_new" in mgr._slots and "s2" in mgr._slots


@pytest.mark.asyncio
async def test_engine_close_all_waits_for_inflight_use():
    """运行期保存配置不能关闭正在 ingest/search 的引擎。"""
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager, _Slot

    class FakeEngine:
        closed = False

        async def aclose(self):
            self.closed = True

    engine = FakeEngine()
    manager = EngineManager(settings)
    manager._slots["source"] = _Slot(engine=engine, config=processing_parameters()[0])
    entered = asyncio.Event()
    release = asyncio.Event()

    async def in_flight():
        async with manager.use("source"):
            entered.set()
            await release.wait()

    use_task = asyncio.create_task(in_flight())
    await entered.wait()
    close_task = asyncio.create_task(manager.aclose_all())
    await asyncio.sleep(0)
    assert engine.closed is False
    release.set()
    await use_task
    await close_task
    assert engine.closed is True


@pytest.mark.asyncio
async def test_searches_overlap_during_document_drain_and_yield_to_waiting_writer():
    from types import SimpleNamespace

    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager, _Slot

    manager = EngineManager(settings)
    both_entered, release_reads = asyncio.Event(), asyncio.Event()
    writing, release_write = asyncio.Event(), asyncio.Event()
    running = 0

    async def search(request):
        nonlocal running
        running += 1
        if running == 2:
            both_entered.set()
        try:
            await release_reads.wait()
        finally:
            running -= 1
        return SimpleNamespace(query=request.query)

    async def maintain():
        async with manager.maintenance("source"):
            assert running == 0
            writing.set()
            await release_write.wait()

    async def read():
        return await manager._search_raw("source", "查询", source=None, strategy="vector", top_k=1)

    slot = manager._slots["source"] = _Slot(engine=SimpleNamespace(search=search), config=manager._config_for(None))
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        async with manager.use_concurrently("source"):
            group.create_task(maintain())
            while slot.concurrent_allowed.is_set():
                await asyncio.sleep(0)
            for _ in range(2):
                group.create_task(read())
            await both_entered.wait()
        while not slot.lock._waiting_writers:
            await asyncio.sleep(0)
        late = group.create_task(read())
        release_reads.set()
        await writing.wait()
        assert not late.done()
        release_write.set()
    assert late.result().query == "查询" and slot.concurrent_allowed.is_set()


@pytest.mark.asyncio
async def test_engine_lifecycle_reset_waits_for_inflight_operations():
    """新引擎重置共享资源前，必须等待已有引擎操作退出。"""
    from sag_api.sag.engine_manager import _EngineLifecycleGate

    gate = _EngineLifecycleGate()
    reader_entered = asyncio.Event()
    release_reader = asyncio.Event()
    writer_entered = asyncio.Event()

    async def hold_operation():
        async with gate.read():
            reader_entered.set()
            await release_reader.wait()

    async def reset_runtime():
        async with gate.write():
            writer_entered.set()

    reader = asyncio.create_task(hold_operation())
    await reader_entered.wait()
    writer = asyncio.create_task(reset_runtime())
    await asyncio.sleep(0.02)
    assert writer_entered.is_set() is False

    release_reader.set()
    await asyncio.gather(reader, writer)
    assert writer_entered.is_set() is True


@pytest.mark.asyncio
async def test_engine_allows_same_source_document_concurrency():
    """文档处理不再占用每源串行锁，同一信源可同时处理多篇文档。"""
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager, _Slot

    class FakeEngine:
        async def aclose(self):
            pass

    manager = EngineManager(settings)
    manager._slots["source"] = _Slot(engine=FakeEngine(), config=processing_parameters()[0])
    entered = 0
    both_entered = asyncio.Event()
    release = asyncio.Event()

    async def in_flight():
        nonlocal entered
        async with manager.use_concurrently("source"):
            entered += 1
            if entered == 2:
                both_entered.set()
            await release.wait()

    first = asyncio.create_task(in_flight())
    second = asyncio.create_task(in_flight())
    await asyncio.wait_for(both_entered.wait(), timeout=1)
    assert manager._slots["source"].concurrent_users == 2
    release.set()
    await asyncio.gather(first, second)
    assert manager._slots["source"].concurrent_users == 0


@pytest.mark.asyncio
async def test_document_cleanup_drains_and_blocks_same_source_processing():
    """清理派生数据期间不允许同一信源启动新的文档处理。"""
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager, _Slot
    from tests.document_requests import deletion_receipt, deletion_request

    class FakeEngine:
        async def aclose(self):
            pass

        async def delete_source(self, request):
            assert (request.data_source_id, request.source_id) == ("source", "document")
            cleanup_entered.set()
            await release_cleanup.wait()
            return deletion_receipt(request)

    cleanup_entered = asyncio.Event()
    release_cleanup = asyncio.Event()

    manager = EngineManager(settings)
    slot = _Slot(engine=FakeEngine(), config=processing_parameters()[0])
    manager._slots["source"] = slot

    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    second_entered = asyncio.Event()
    release_second = asyncio.Event()

    async def first_processing():
        async with manager.use_concurrently("source"):
            first_entered.set()
            await release_first.wait()

    async def second_processing():
        async with manager.use_concurrently("source"):
            second_entered.set()
            await release_second.wait()

    first = asyncio.create_task(first_processing())
    await first_entered.wait()
    cleanup = asyncio.create_task(manager.delete_data(deletion_request("source", "document")))
    for _ in range(20):
        if not slot.concurrent_allowed.is_set():
            break
        await asyncio.sleep(0)
    assert slot.concurrent_allowed.is_set() is False

    second = asyncio.create_task(second_processing())
    release_first.set()
    await cleanup_entered.wait()
    await asyncio.sleep(0)
    assert second_entered.is_set() is False

    release_cleanup.set()
    await cleanup
    await asyncio.wait_for(second_entered.wait(), timeout=1)
    release_second.set()
    await asyncio.gather(first, second)


@pytest.mark.asyncio
async def test_engine_maintenance_drains_writers_and_reopens_admission():
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager, _Slot

    class FakeEngine:
        async def aclose(self):
            pass

    manager = EngineManager(settings)
    slot = _Slot(engine=FakeEngine(), config=processing_parameters()[0])
    manager._slots["source"] = slot
    writer_entered = asyncio.Event()
    release_writer = asyncio.Event()
    maintenance_entered = asyncio.Event()
    release_maintenance = asyncio.Event()
    late_writer_entered = asyncio.Event()

    async def writer():
        async with manager.use_concurrently("source"):
            writer_entered.set()
            await release_writer.wait()

    async def maintenance():
        async with manager.maintenance("source"):
            maintenance_entered.set()
            assert slot.concurrent_users == 0
            assert slot.concurrent_allowed.is_set() is False
            await release_maintenance.wait()

    async def late_writer():
        async with manager.use_concurrently("source"):
            late_writer_entered.set()

    first = asyncio.create_task(writer())
    await writer_entered.wait()
    exclusive = asyncio.create_task(maintenance())
    for _ in range(20):
        if not slot.concurrent_allowed.is_set():
            break
        await asyncio.sleep(0)
    late = asyncio.create_task(late_writer())
    release_writer.set()
    await maintenance_entered.wait()
    assert late_writer_entered.is_set() is False
    release_maintenance.set()
    await exclusive
    await asyncio.wait_for(late_writer_entered.wait(), timeout=1)
    await asyncio.gather(first, late)
    assert slot.concurrent_allowed.is_set() is True


@pytest.mark.asyncio
async def test_document_waiting_for_engine_admission_yields_to_maintenance():
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager, _Slot

    class FakeEngine:
        async def aclose(self):
            pass

    manager = EngineManager(settings)
    manager._slots["source"] = _Slot(engine=FakeEngine(), config=processing_parameters()[0])
    lease = await manager.begin_document_maintenance("source")
    try:

        async def should_pause():
            return True

        async def should_not_bind(_processor):
            raise AssertionError("paused admission must not build a new request")

        outcome = await asyncio.wait_for(
            manager.process_document(
                "source",
                should_not_bind,
                should_pause=should_pause,
            ),
            timeout=0.2,
        )
        assert outcome is None
    finally:
        await manager.end_document_maintenance(lease)


@pytest.mark.asyncio
async def test_search_falls_back_to_vector():
    """multi 失败或空结果时自动回退 vector；vector 自身失败不再回退。"""
    from sag_api.core.config import settings
    from sag_api.sag.engine_manager import EngineManager, _Slot

    class FakeEngine:
        def __init__(self, fail_multi: bool, empty_multi: bool = False):
            self.fail_multi = fail_multi
            self.empty_multi = empty_multi
            self.calls: list[str] = []

        async def search(self, request):
            strategy = request.options.strategy
            self.calls.append(strategy)
            if strategy == "full_expand":
                if self.fail_multi:
                    raise RuntimeError("boom")
                if self.empty_multi:
                    return type("R", (), {"query": request.query, "sections": [], "stats": {}})()
            return type(
                "R",
                (),
                {
                    "query": request.query,
                    "sections": [
                        {
                            "chunk_id": "c1",
                            "source_id": "s",
                            "source_config_id": "scid",
                            "heading": "h",
                            "content": "x",
                            "rank": 1,
                            "score": 0.9,
                            "weight": 1,
                        }
                    ],
                    "stats": {},
                },
            )()

        async def aclose(self):
            pass

    async def run_case(engine):
        em = EngineManager(settings)
        em._slots["scid"] = _Slot(engine=engine, config=em._config_for(None))
        return await em.search("scid", "q", strategy="multi")

    # 失败回退
    eng = FakeEngine(fail_multi=True)
    out = await run_case(eng)
    assert eng.calls == ["full_expand", "vector"] and len(out.sections) == 1
    # 空结果回退
    eng2 = FakeEngine(fail_multi=False, empty_multi=True)
    out2 = await run_case(eng2)
    assert eng2.calls == ["full_expand", "vector"] and len(out2.sections) == 1

    # vector 直查失败不回退
    class FailVector(FakeEngine):
        async def search(self, request):
            self.calls.append(request.options.strategy)
            raise RuntimeError("vector down")

    em = EngineManager(settings)
    fv = FailVector(fail_multi=False)
    em._slots["scid"] = _Slot(engine=fv, config=em._config_for(None))
    with pytest.raises(RuntimeError, match="vector down"):
        await em.search("scid", "q", strategy="vector")
    assert fv.calls == ["vector"]
