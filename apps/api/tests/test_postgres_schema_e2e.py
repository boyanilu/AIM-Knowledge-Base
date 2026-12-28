from __future__ import annotations

import os
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, inspect, select, text

from tests.document_models import local_models
from tests.document_requests import process_test_input

pytestmark = pytest.mark.skipif(
    os.getenv("SAG_E2E_POSTGRES") != "1",
    reason="requires the dedicated PostgreSQL E2E environment",
)


async def _table_names(async_engine) -> set[str]:
    async with async_engine.connect() as connection:
        return await connection.run_sync(lambda sync: set(inspect(sync).get_table_names()))


@pytest.fixture
def offline_models(monkeypatch):
    from sag_api.core.config import settings

    # Exercise the Compose preset, above pgvector's full-precision HNSW limit.
    with local_models(embedding_dimensions=2560) as models:
        for prefix in ("llm", "embedding"):
            monkeypatch.setattr(settings, f"{prefix}_model", "local")
            monkeypatch.setattr(settings, f"{prefix}_base_url", models.base_url)
            monkeypatch.setattr(settings, f"{prefix}_api_key", "local")
        monkeypatch.setattr(settings, "llm_provider", "openai")
        monkeypatch.setattr(settings, "embedding_schema_dimensions", models.embedding_dimensions)
        monkeypatch.setattr(settings, "sag_language", "en")
        monkeypatch.setattr(settings, "search_strategy", "multi")
        monkeypatch.setattr(settings, "search_fallback_vector", False)
        yield models


@pytest.mark.asyncio
async def test_fresh_postgres_bootstraps_engine_schema_before_first_source(tmp_path, offline_models):
    from sag_api.core.db import SessionLocal
    from sag_api.core.db import engine as application_engine
    from sag_api.db.models import Source
    from sag_api.main import app

    async with application_engine.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    assert "data_source" not in await _table_names(application_engine)

    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            register = await client.post(
                "/api/v1/auth/register",
                json={"email": "postgres-e2e@example.com", "password": "password123"},
            )
            assert register.status_code == 201, register.text
            headers = {"Authorization": f"Bearer {register.json()['access_token']}"}
            created = await client.post(
                "/api/v1/sources",
                headers=headers,
                json={"name": "PostgreSQL 首个信源"},
            )
            assert created.status_code == 201, created.text

        async with SessionLocal() as session:
            source = await session.get(Source, created.json()["id"])
            assert source is not None
            source_config_id = source.sag_source_config_id

        # Before the fix this call fails with PostgreSQL UndefinedTable:
        # relation "source_config" does not exist.
        await app.state.engine_manager.provision(source_config_id, source)

        from aimlab.sag.db.models import DataSource, EntityType

        slot = await app.state.engine_manager._slot(source_config_id, source)
        assert slot.config.vector.provider == "pgvector"
        engine_tables = await _table_names(slot.engine.resources.relational.engine())
        assert {"data_source", "source_chunk", "source_event"} <= engine_tables
        session_factory = await app.state.engine_manager.get_sag_session_factory(
            source_config_id, source
        )
        async with session_factory() as session:
            parent = await session.get(DataSource, source_config_id)
            entity_type_count = await session.scalar(
                select(func.count()).select_from(EntityType).where(EntityType.scope == "global")
            )
        assert parent is not None
        assert parent.name == "PostgreSQL 首个信源"
        assert entity_type_count is not None and entity_type_count > 0

        path = tmp_path / "migration.md"
        path.write_text("# Acme\nAcme Corporation completed the database migration.", encoding="utf-8")
        receipt = await process_test_input(app.state.engine_manager, source_config_id, path)
        assert receipt.status == "succeeded" and receipt.checkpoint == "ready"
        assert receipt.result["event_ref"]["event_ids"] and offline_models.calls
        async with application_engine.connect() as connection:
            width = await connection.scalar(
                text("SELECT vector_dims(content_vector) FROM source_chunks LIMIT 1")
            )
        assert width == offline_models.embedding_dimensions
        extracted = offline_models.calls.copy()

    # A new manager lifecycle must safely repeat the idempotent bootstrap.
    async with app.router.lifespan_context(app):
        async with SessionLocal() as session:
            source = await session.get(Source, created.json()["id"])
            assert source is not None
        manager = app.state.engine_manager
        await manager.provision(source.sag_source_config_id, source)
        # Bare pgvector lacks BM25. Resolve both modes before invoking the
        # engine, even with the runtime retry on failure disabled.
        query = "Acme database migration"
        for strategy in (None, "multi_es_fast"):
            found = await manager.search(
                source_config_id, query, strategy=strategy, source_ids=(receipt.source_id,),
            )
            assert found.stats["requested_strategy"] == (strategy or "multi")
            assert found.stats["effective_strategy"] == "vector"
            assert found.stats["fallback_used"] is True
            assert found.sections and "Acme Corporation" in found.sections[0].content
            assert found.sections[0].chunk_id in receipt.result["chunk_ref"]["chunk_ids"]
            assert found.sections[0].source_id == receipt.source_id
        batch = await manager.search_many(
            [(source_config_id, source)], query, strategy="multi",
            source_ids_by_config={source_config_id: (receipt.source_id,)},
        )
        assert batch.stats["chunk_recall"] == "batch-vector"
        assert batch.stats["requested_strategy"] == "multi"
        assert batch.stats["effective_strategy"] == "vector" and batch.stats["fallback_used"]
        assert batch.sections and batch.sections[0].source_id == receipt.source_id
        hidden = await manager.search(source_config_id, query, strategy="vector", source_ids=(uuid4().hex,))
        assert not hidden.sections
        assert offline_models.calls == extracted

        # Knowledge bundles restore graph vectors before images. Exercise that
        # writer against the schema provisioned by the engine on a fresh database.
        from sag_api.sag.octx_vector_rebuilder import rebuild_vectors

        counts = await rebuild_vectors(
            source_config_id, {},
            session_factory=await manager.get_sag_session_factory(source_config_id),
            embedding_client=await manager.get_sag_embedding(source_config_id),
            vector_store=await manager.get_vector_store(source_config_id),
        )
        assert counts["event_entities"] > 0
