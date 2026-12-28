"""Real isolated SQLite and LanceDB profiles. No model provider or live workspace."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import lancedb
import pyarrow as pa
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.api.v1 import system
from sag_api.core.chatbot_config import EmbeddingModelDraft
from sag_api.core.config import Settings
from sag_api.core.errors import ConflictError, ValidationError
from sag_api.core.paths import long_path
from sag_api.db.base import Base, new_id
from sag_api.db.models import Document, Job, OctxOperationLease, OctxTransfer, Setting, Source, SourceSnapshot
from sag_api.enums import JobStatus, JobType, OctxTransferDirection, OctxTransferStatus
from sag_api.runtime import KnowledgeRuntime
from sag_api.sag import EngineManager, image_index_store, vector_schema
from sag_api.sag.octx_vector_protocol import ROLE_STORAGE
from sag_api.schemas.system import DeepSeekQuickModelSetupRequest, ModelConfigUpdate, QuickModelSetupRequest
from sag_api.services import embedding_reset, settings_service
from sag_api.services import vector_schema as indexes


@pytest.fixture
async def profile(tmp_path, monkeypatch):
    database = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'application.db'}")
    async with database.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(database, expire_on_commit=False)
    root = tmp_path / "engine"
    settings = Settings(_env_file=None, data_dir=str(root), embedding_dimensions=1024,
                        embedding_api_key=None, llm_api_key=None)
    runtime = KnowledgeRuntime(settings, sessions, active_path=root)
    manager = runtime._engine_manager = EngineManager(runtime._settings)
    runtime._ready = True
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(knowledge_runtime=runtime)), query_params={})
    probe = AsyncMock(side_effect=AssertionError("Empty indexes must never probe a provider"))
    monkeypatch.setattr(embedding_reset, "probe_embedding_connection", probe)
    monkeypatch.setattr(embedding_reset, "settings", settings)
    monkeypatch.setattr(settings_service, "_settings", settings)
    monkeypatch.setattr(settings_service, "_MODEL_CONFIG_SAVE_LOCK", asyncio.Lock())
    monkeypatch.setattr(settings_service, "_MODEL_CONFIG_SOURCES", dict(settings_service._MODEL_CONFIG_SOURCES))
    monkeypatch.setattr(system, "settings", settings)
    monkeypatch.setattr(system, "_capabilities", AsyncMock(return_value={}))
    try:
        async with sessions() as session:
            yield SimpleNamespace(root=root, settings=settings, manager=manager, request=request,
                                  runtime=runtime, session=session, sessions=sessions)
        probe.assert_not_awaited()
    finally:
        await manager.aclose_all()
        await database.dispose()


@pytest.mark.parametrize("entry", ["save", "302", "deepseek", "repair"])
async def test_empty_index_cutover_is_offline_and_survives_restart(profile, entry):
    p = profile
    await p.manager.provision(new_id())
    old = p.root / "lancedb"
    assert vector_schema.inspect_lancedb((str(p.root),), None).dimensions == {1024}
    args = (p.request, object(), p.session)
    if entry == "save":
        await system.update_model_config(ModelConfigUpdate(embedding_dimensions=2560), *args)
    elif entry == "repair":
        # A previous installation persisted the new width before switching its old empty tables.
        p.settings.embedding_dimensions = 2560
        p.manager.settings.embedding_dimensions = 2560
        p.session.add(Setting(scope="global", key="model_config", value={"embedding_dimensions": 2560}))
        await p.session.commit()
        status = await system.get_vector_schema(object(), p.session)
        assert (status.status, status.index_dimensions, status.expected_dimensions) == ("repairable", [1024], 2560)
        assert (await system.reinitialize_vector_schema(*args)).status == "compatible"
    else:
        fields = dict(api_key="test-llm", embedding_provider="bailian_vl", embedding_api_key="test-embedding")
        if entry == "302":
            await system.quick_setup_302(QuickModelSetupRequest(**fields), *args)
        else:
            await system.quick_setup_deepseek(DeepSeekQuickModelSetupRequest(**fields), *args)

    generation = p.settings.active_vector_generation
    assert generation and p.manager.settings.active_vector_generation == generation
    assert not p.manager._slots and not p.manager._schema_ready
    await system.reinitialize_vector_schema(*args)
    assert p.settings.active_vector_generation == generation
    assert old.is_dir() and vector_schema.inspect_lancedb((str(p.root),), None).dimensions == {1024}
    async with p.sessions() as restarted:
        saved = await settings_service.load_overrides(restarted)
    if entry in {"302", "deepseek"}:
        assert saved["llm_api_key"] == "test-llm" and saved["embedding_api_key"] == "test-embedding"
        assert saved.get("mineru_api_key") == ("test-llm" if entry == "302" else None)
    cold = Settings(_env_file=None, data_dir=str(p.root))
    settings_service.apply_overrides(cold, saved)
    assert cold.active_vector_generation == generation and cold.effective_embedding_schema_dimensions == 2560
    manager = EngineManager(cold)
    try:
        await manager.provision(new_id())
        db = lancedb.connect(str(image_index_store._lancedb_dir(cold.data_dir, generation)))
        for name, column in ROLE_STORAGE.values():
            table = db.open_table(name)
            assert table.schema.field(column).type.list_size == 2560
            assert table.count_rows() == 0
        if entry == "save":
            table = db.open_table("entity_vectors")
            vector = [1.0] + [0.0] * 2559
            table.add(pa.Table.from_pylist([{"id": "sentinel", "vector": vector}], schema=table.schema))
            assert table.search(vector).limit(1).to_list()[0]["id"] == "sentinel"
    finally:
        await manager.aclose_all()


async def test_diagnostics_never_create_an_absent_database_or_repair_a_broken_manifest(profile):
    p = profile
    assert (await system.get_vector_schema(object(), p.session)).status == "missing"
    with pytest.raises(ValidationError):
        await system.reinitialize_vector_schema(
            p.request, object(), p.session, body={"active_vector_generation": "bad"},
        )
    assert not p.root.exists()
    root = p.root / "lancedb"
    (root / "source_chunks.lance").mkdir(parents=True)
    assert (await system.get_vector_schema(object(), p.session)).status == "unknown"
    with pytest.raises(ConflictError):
        await system.reinitialize_vector_schema(p.request, object(), p.session)
    assert not (root / "__manifest").exists() and not (p.root / "sag.db").exists()


async def test_empty_wrong_width_image_index_in_custom_source_directory(profile, tmp_path):
    p = profile
    custom = tmp_path / "custom"
    db = lancedb.connect(str(custom / "lancedb"))
    db.create_table("document_images", schema=image_index_store.image_table_schema(2))
    p.session.add(Source(name="empty", sag_source_config_id=new_id(), config={"engine": {"data_dir": str(custom)}}))
    # Only a staged plan exists. A new upload can safely regenerate it.
    p.session.add(OctxTransfer(direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.FAILED,
                               checkpoint={"restore_state": {"0": {"building_plan": {"completed": 1}}}}))
    await p.session.commit()
    with pytest.raises(ConflictError):
        await indexes.check_reset_scope(p.session, p.settings, "images_only")
    assert (await system.reinitialize_vector_schema(p.request, object(), p.session)).status == "compatible"
    for root in [p.root, custom]:
        check = vector_schema.inspect_lancedb((str(root),), p.settings.active_vector_generation)
        assert check.dimensions == {1024} and not check.populated


async def test_orphan_image_vector_is_never_switched_or_removed(profile):
    p = profile
    db = lancedb.connect(str(p.root / "lancedb"))
    table = db.create_table("document_images", schema=image_index_store.image_table_schema(2))
    table.add(pa.Table.from_pylist([{"id": "retain", "vector": [0.1, 0.2]}], schema=table.schema))
    assert (await system.get_vector_schema(object(), p.session)).status == "protected"
    with pytest.raises(ConflictError):
        await system.reinitialize_vector_schema(p.request, object(), p.session)
    with pytest.raises(ConflictError):
        await embedding_reset.preview(p.session, "user", EmbeddingModelDraft(), scope="all", engine_manager=p.manager)
    assert p.settings.active_vector_generation is None
    assert table.to_arrow().column("id").to_pylist() == ["retain"]


def mismatched(monkeypatch):
    monkeypatch.setattr(vector_schema, "inspect_lancedb", lambda *_: vector_schema.VectorSchema(frozenset({2}), False))


@pytest.mark.parametrize(("blocker", "status"), [
    ("publication", "rebuild_required"), ("snapshot", "protected"), ("import", "protected"),
    ("paused", "busy"), ("lease", "busy"), ("shadow", "protected"),
])
async def test_blockers_prevent_empty_index_repair(profile, monkeypatch, blocker, status):
    import sqlite3
    from contextlib import closing
    from datetime import UTC, datetime, timedelta

    mismatched(monkeypatch)
    p = profile
    p.session.add(Source(id="s", name="empty", sag_source_config_id=new_id()))
    if blocker == "publication":
        p.session.add(Document(source_id="s", filename="d", storage_path="d", control_revision=1, sag_source_id="d"))
    elif blocker == "snapshot":
        p.session.add(SourceSnapshot(source_id="s", name="saved", size_bytes=1, digest="d", summary={}, manifest={}))
    elif blocker == "paused":
        p.session.add(Job(type=JobType.PROCESS_DOCUMENT, status=JobStatus.PAUSED))
    elif blocker == "lease":
        now = datetime.now(UTC)
        p.session.add(OctxOperationLease(
            resource_key="source:s:processor:serial", owner_token="active",
            heartbeat_at=now, expires_at=now + timedelta(seconds=60),
        ))
    elif blocker == "import":
        p.session.add(OctxTransfer(direction=OctxTransferDirection.IMPORT, status=OctxTransferStatus.FAILED,
                                   checkpoint={"restore_state": {"0": {"restoring_structure": {"completed": 1}}}}))
    elif blocker == "shadow":
        p.root.mkdir()
        with closing(sqlite3.connect(p.root / "sag.db")) as db:
            db.executescript("CREATE TABLE source_chunk(id TEXT); INSERT INTO source_chunk VALUES ('shadow');")
        assert vector_schema.has_relational_content((str(long_path(p.root)),))
    await p.session.commit()
    assert (await system.get_vector_schema(object(), p.session)).status == status
    with pytest.raises(ConflictError):
        await system.reinitialize_vector_schema(p.request, object(), p.session)
    assert p.settings.active_vector_generation is None and not (p.root / "vector-generations").exists()
    assert await p.session.scalar(select(Setting.id)) is None


@pytest.mark.parametrize("failure", ["prepare", "writer", "lease", "config", "commit"])
async def test_failed_or_racing_cutover_preserves_model_and_releases_its_lease(profile, monkeypatch, failure):
    mismatched(monkeypatch)
    p = profile

    async def prepare(*_):
        async with p.sessions() as concurrent:
            assert await settings_service.embedding_reset_pending(concurrent)
            if failure == "writer":
                concurrent.add(Job(type=JobType.OCTX_IMPORT, status=JobStatus.QUEUED))
                await concurrent.commit()
            elif failure == "lease":
                await concurrent.delete(await concurrent.get(OctxOperationLease, indexes.INDEX_LEASE))
                await concurrent.commit()
            elif failure == "config":
                concurrent.add(Setting(scope="global", key="model_config", value={"search_top_k": 42}))
                await concurrent.commit()
            elif failure == "prepare":
                raise OSError("test internal details")

    monkeypatch.setattr(vector_schema, "prepare_empty_indexes", prepare)
    if failure == "commit":
        monkeypatch.setattr(p.session, "commit", AsyncMock(side_effect=OSError("commit failed")))
    with pytest.raises(OSError if failure == "commit" else ConflictError):
        await settings_service.save_302_quick_setup(p.session, "draft", "draft", "bailian_vl", runtime=p.runtime)
    assert p.settings.active_vector_generation is None and p.manager.settings.active_vector_generation is None
    assert p.settings.effective_embedding_schema_dimensions == 1024 and not p.settings.llm_api_key
    async with p.sessions() as current:
        assert await current.scalar(select(Setting.value)) == ({"search_top_k": 42} if failure == "config" else None)
        assert not await settings_service.embedding_reset_pending(current)


async def test_engine_reports_only_verified_physical_dimensions(profile):
    from sag_api.core.errors import VectorSchemaConflict

    manager = profile.manager
    await manager.provision(new_id())
    changed = manager.settings.model_copy(update={"embedding_dimensions": 2560})
    await manager.apply_settings(changed, reset_engines=True)
    with pytest.raises(VectorSchemaConflict) as failure:
        await manager.provision(new_id())
    error = failure.value.to_envelope()["error"]
    assert error["code"] == "vector_schema_dimension_mismatch"
    assert error["details"] == {"index_dimensions": 1024, "expected_dimensions": 2560}
    assert str(profile.root) not in str(error)

    # A structural change cannot be diagnosed by extracting numbers from SAG's diffs.
    db = lancedb.connect(str(profile.root / "lancedb"))
    db.open_table("source_chunks").drop_columns(["heading_vector"])
    with pytest.raises(VectorSchemaConflict) as failure:
        await manager.provision(new_id())
    error = failure.value.to_envelope()["error"]
    assert error["code"] == "vector_schema_incompatible" and "details" not in error


@pytest.mark.parametrize("provider", ["pgvector", "es", "oceanbase"])
async def test_server_dimensions_follow_the_active_generation_and_block_local_repair(profile, provider, monkeypatch):
    from sag_api.sag.vector_generation import generation_name

    p = profile
    generation = new_id()
    target = p.settings.model_copy(update={"sag_vector_provider": provider, "active_vector_generation": generation})
    main = AsyncMock(return_value=frozenset({1024}))
    monkeypatch.setattr(vector_schema, "inspect_vector_dimensions", main)
    image = SimpleNamespace(dimensions=lambda *, strict: None)
    monkeypatch.setattr(vector_schema, "image_index", lambda _: image)
    assert (await indexes.inspect(p.session, target))[0].status == "compatible"
    config = main.await_args.args[0].vector
    assert (config.namespace if provider == "es" else config.connection.database) == generation_name(generation)

    image.dimensions = lambda *, strict: 16
    status, roots = await indexes.inspect(p.session, target)
    assert (status.status, status.index_dimensions, roots) == ("rebuild_required", [16, 1024], ())
    with pytest.raises(ConflictError):
        await indexes.check_reset_scope(p.session, target, "images_only")
    await indexes.check_reset_scope(p.session, target, "all")
    with pytest.raises(ConflictError):
        await indexes.initialize_if_needed(p.session, target, p.runtime, AsyncMock(), repair_only=True)
    assert not p.root.exists()


async def test_unreadable_server_schema_does_not_look_like_a_missing_index(profile, monkeypatch):
    p = profile
    target = p.settings.model_copy(update={"sag_vector_provider": "pgvector"})
    read = AsyncMock(side_effect=PermissionError("private details"))
    monkeypatch.setattr(vector_schema, "inspect_vector_dimensions", read)
    assert (await indexes.inspect(p.session, target))[0].status == "unknown"
    with pytest.raises(ConflictError):
        await indexes.check_reset_scope(p.session, target, "all")
    assert not p.root.exists()
