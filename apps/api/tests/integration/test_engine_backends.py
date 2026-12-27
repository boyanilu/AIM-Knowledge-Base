"""Exercise the API's real engine adapter against disposable CI databases and a local model."""

import os
from uuid import uuid4

import pytest
from aimlab.sag.core.adapters import Filter, VectorQuery

from sag_api.core.config import Settings
from sag_api.sag import EngineManager
from sag_api.sag.config_builder import build_engine_config, require_storage_drivers
from sag_api.sag.partition import range_delete_request, require_delete_completion
from tests.document_models import local_models
from tests.document_requests import process_test_input

# Offline runs opt out before loading the optional drivers. A requested backend
# must connect, provision, write and read successfully, even if a service is down.
_BACKENDS = os.getenv("SAG_E2E_ENGINE_BACKENDS", "").split(",")
pytestmark = pytest.mark.skipif(_BACKENDS == [""], reason="requires dedicated engine backend services")


def _settings(backend, models, tmp_path):
    prefix = {"postgres": "pg", "mysql": "mysql", "oceanbase": "oceanbase"}[backend]
    database = os.environ["SAG_E2E_ENGINE_DATABASE"]
    port = int(os.environ[f"SAG_E2E_{backend.upper()}_PORT"])
    sql = {
        "host": "127.0.0.1",
        "port": port,
        "user": os.environ["SAG_E2E_ENGINE_USER"],
        "password": os.environ["SAG_E2E_ENGINE_PASSWORD"],
        "database": database,
    }
    es = backend != "oceanbase"
    options = {f"sag_{prefix}_{name}": value for name, value in sql.items()}
    if es:
        options["sag_es_hosts"] = [f"http://127.0.0.1:{int(os.environ['SAG_E2E_ES_PORT'])}"]
    settings = Settings(
        _env_file=None,
        data_dir=str(tmp_path),
        llm_provider="openai",
        llm_model="local",
        llm_base_url=models.base_url,
        llm_api_key="local",
        embedding_model="local",
        embedding_base_url=models.base_url,
        embedding_api_key="local",
        embedding_schema_dimensions=models.embedding_dimensions,
        sag_language="en",
        search_fallback_vector=False,
        sag_relational_provider=backend,
        sag_vector_provider="es" if es else "oceanbase",
        active_vector_generation=uuid4().hex if es else None,
        **options,
    )
    require_storage_drivers(settings)
    config = build_engine_config(settings)
    assert config.relational.provider == backend
    assert config.relational.host == "127.0.0.1" and config.relational.port == port
    assert config.relational.database == database
    if es:
        assert config.vector.provider == "elasticsearch"
        assert config.vector.hosts == options["sag_es_hosts"]
        assert config.vector.namespace == f"aim_vectors_{settings.active_vector_generation}"
    else:
        assert config.vector.provider == "oceanbase"
        assert config.vector.connection.host == "127.0.0.1" and config.vector.connection.port == port
        assert config.vector.connection.database == database
    return settings


@pytest.mark.parametrize("backend", _BACKENDS)
async def test_published_document_survives_restart_then_deletes(backend, tmp_path):
    source = uuid4().hex
    path = tmp_path / "migration.md"
    path.write_text("# Acme\nAcme Corporation completed the database migration.", encoding="utf-8")
    with local_models() as models:
        settings = _settings(backend, models, tmp_path)
        manager = EngineManager(settings)
        try:
            await manager.provision(source)
            receipt = await process_test_input(manager, source, path)
            assert receipt.status == "succeeded" and receipt.checkpoint == "ready"
            assert receipt.result["event_ref"]["event_ids"] and models.calls
        finally:
            await manager.aclose_all()

        manager = EngineManager(settings)
        try:
            await manager.provision(source)
            strategies = ("vector", "multi_es_fast") if backend != "oceanbase" else ("vector",)
            for strategy in strategies:
                result = await manager.search(
                    source,
                    "Acme database migration",
                    strategy=strategy,
                    source_ids=(receipt.source_id,),
                )
                assert result.stats["effective_strategy"] == strategy and not result.stats["fallback_used"]
                assert result.sections and result.sections[0].chunk_id in receipt.result["chunk_ref"]["chunk_ids"]
                assert "Acme Corporation" in result.sections[0].content
            hidden = await manager.search(source, "Acme", strategy="vector", source_ids=(uuid4().hex,))
            assert not hidden.sections

            # A manifest can hide live rows, so verify physical deletion after refresh as well.
            vector = await manager.get_vector_store(source)
            request = range_delete_request(source, "backend-e2e")
            require_delete_completion(request, await manager.delete_data(request))
            collections = ("source_chunks", "event_vectors_wide", "event_entity_vectors", "entity_vectors")
            await vector.publish(collections)
            query = VectorQuery(filters=Filter.eq("data_source_id", source), limit=1)
            for collection in collections:
                assert not await vector.query(collection, query), collection
        finally:
            await manager.aclose_all()
