"""Exercise the API's real engine adapter against disposable CI databases and a local model."""

import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest
from aimlab.sag.storage import Filter, VectorQuery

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
    prefix = "pg" if backend == "postgres" else backend
    database = os.environ["SAG_E2E_ENGINE_DATABASE"]
    port = int(os.environ[f"SAG_E2E_{backend.upper()}_PORT"])
    sql = {
        "host": "127.0.0.1",
        "port": port,
        "user": os.environ["SAG_E2E_ENGINE_USER"],
        "password": os.environ["SAG_E2E_ENGINE_PASSWORD"],
        "database": database,
    }
    es = backend in {"mysql", "postgres"}
    if backend == "oceanbase":
        vector = os.getenv("SAG_E2E_OCEANBASE_VECTOR_PROVIDER", "oceanbase")
        assert vector in {"oceanbase", "lancedb"}
    else:
        vector = "es" if es else "lancedb"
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
        sag_vector_provider=vector,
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
    elif vector == "lancedb":
        assert config.vector.provider == "lancedb"
        assert Path(config.vector.path) == tmp_path / "lancedb"
    else:
        assert config.vector.provider == "oceanbase"
        assert config.vector.connection.host == "127.0.0.1" and config.vector.connection.port == port
        assert config.vector.connection.database == database
    return settings


def _stored_images(settings, source):
    """Read the dedicated physical destination independently of ImageIndex."""
    if settings.sag_vector_provider == "es":
        from elasticsearch import Elasticsearch

        assert settings.active_vector_generation
        name = f"aim_vectors_{settings.active_vector_generation}-document_images"
        with Elasticsearch(settings.sag_es_hosts) as client:
            hits = client.search(index=name, source=["source_id", "id"], size=2)["hits"]["hits"]
        return [(hit["_source"]["source_id"], hit["_source"]["id"]) for hit in hits]

    if settings.sag_vector_provider == "lancedb":
        import lancedb

        directory = Path(build_engine_config(settings).vector.path)
        if not (directory / "document_images.lance").exists():
            return []
        table = lancedb.connect(directory).open_table("document_images")
        return [(row["source_id"], row["id"]) for row in table.to_arrow().to_pylist() if row["source_id"] == source]

    import pymysql

    with (
        pymysql.connect(
            host=settings.sag_oceanbase_host,
            port=settings.sag_oceanbase_port,
            user=settings.sag_oceanbase_user,
            password=settings.sag_oceanbase_password,
            database=settings.sag_oceanbase_database,
        ) as connection,
        connection.cursor() as cursor,
    ):
        cursor.execute("SELECT source_id, id FROM document_images WHERE source_id = %s", (source,))
        return list(cursor.fetchall())


def _check_image_publication(settings, source):
    from sag_api.sag.image_index_store import ImageScope, image_index

    publication = (source, "image-doc", "revision")
    width = settings.effective_embedding_schema_dimensions
    vector = [1.0] + [0.0] * (width - 1)
    row = {
        "source_id": source,
        "document_id": publication[1],
        "id": "image-doc:1",
        "assets_dir": "book.assets",
        "image_path": "a.png",
        "image_url": "/a.png?publication=revision",
        "input_fingerprint": "a",
        "vector": vector,
    }
    image_index(settings).merge(publication, width, [row])
    assert _stored_images(settings, source) == [(source, row["id"])]
    reopened = image_index(settings)
    scope = ImageScope(publication=publication)
    found = reopened.search(vector, scope=scope)
    assert found and found[0]["id"] == row["id"] and found[0]["score"] == pytest.approx(1.0)
    if settings.sag_vector_provider != "lancedb":
        assert not list(Path(settings.effective_data_dir).rglob("document_images.lance"))
    reopened.delete_source(source)
    assert not list(reopened.rows(scope))
    assert not _stored_images(settings, source)


@pytest.mark.parametrize("backend", _BACKENDS)
async def test_published_document_survives_restart_then_deletes(backend, tmp_path):
    source = uuid4().hex
    path = tmp_path / "migration.md"
    path.write_text(
        "# Acme\nAcme Corporation completed the database migration. 滑油泵检修记录已迁移。", encoding="utf-8"
    )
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
            capabilities = await manager.inspect_strategies(settings)
            assert "multi_es_fast" in capabilities["enabled"], capabilities
            for strategy in ("vector", "multi_es_fast"):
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

            # A hybrid search can still return vector hits when lexical recall is broken.
            vector = await manager.get_vector_store(source)
            filters = Filter.eq("data_source_id", source)
            lexical = VectorQuery(text="油泵", text_fields=("content",), filters=filters, limit=1)
            [hit] = await vector.query("source_chunks", lexical)
            assert hit.id and hit.score > 0 and "滑油泵" in hit.payload["content"]
            await asyncio.to_thread(_check_image_publication, settings, source)

            # A manifest can hide live rows, so verify physical deletion after refresh as well.
            request = range_delete_request(source, "backend-e2e")
            require_delete_completion(request, await manager.delete_data(request))
            collections = ("source_chunks", "event_vectors_wide", "event_entity_vectors", "entity_vectors")
            await vector.publish(collections)
            query = VectorQuery(filters=filters, limit=1)
            for collection in collections:
                assert not await vector.query(collection, query), collection
        finally:
            await manager.aclose_all()
