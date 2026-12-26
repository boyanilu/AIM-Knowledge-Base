"""Run the legacy LanceDB upgrade and image lifecycle against a fresh pgvector database."""

from __future__ import annotations

import os
import struct
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import lancedb
import pytest
from sqlalchemy import text

from sag_api.core.config import settings
from sag_api.sag import bundle_image_vectors as bundle
from sag_api.sag import image_vectors as images
from sag_api.sag import source_version_images as snapshots
from sag_api.sag.embedding_adapters import DashScopeEmbeddingAdapter
from sag_api.sag.image_index_store import DatabaseError, ImageScope, image_index
from sag_api.services.image_retrieval import ImageQuery, image_index_problem, recall_images
from tests.test_image_vectors import _make_png
from tests.test_source_version_images import _ASSET, _MARKDOWN, _document, _files

_DATABASE = "sag_image_e2e"
_URL = urlsplit(settings.database_url)
pytestmark = pytest.mark.skipif(
    os.getenv("SAG_E2E_POSTGRES") != "1" or _URL.path != f"/{_DATABASE}"
    or settings.sag_pg_database != _DATABASE or _URL.hostname != settings.sag_pg_host
    or _URL.hostname not in {"localhost", "127.0.0.1", "::1"} or _URL.port != settings.sag_pg_port,
    reason="requires a dedicated local PostgreSQL image E2E database",
)

# Match the Compose preset. Values that cannot round-trip via float16 detect lossy storage.
_WIDTH = 2560
_LEGACY = [0.81234567, 0.58456789] + [0.0] * (_WIDTH - 2)
_FRESH = [0.0, 1.0] + [0.0] * (_WIDTH - 3) + [1.23456789e-8]


async def _pg_row(document_id, expected):
    from sag_api.core.db import engine

    async with engine.connect() as connection:
        result = await connection.execute(text(
            "SELECT image_url, input_fingerprint, vector_dims(vector) AS width, vector_send(vector) AS data "
            "FROM document_images WHERE document_id = :id"
        ), {"id": document_id})
        row = result.one()
    assert row.width == _WIDTH
    # pgvector's wire format starts with a dimension and reserved field, followed by float32s.
    assert row.data == struct.pack(f"!hh{_WIDTH}f", _WIDTH, 0, *expected)
    return row


async def _index(config, document, parsed):
    assert await images.index_document_images_if_enabled(
        settings=config, source_id=document.source_id, document_id=document.id,
        publication_id=document.sag_source_id, markdown=_MARKDOWN, published_parent=parsed.parent,
    ) == 1


def _check_bundle(document, parsed, vector_bytes):
    # Use only the parsed file and its sidecar, as in an extracted knowledge ZIP.
    root = parsed.parent
    documents = [{
        "id": document.id, "snapshot_document_id": "snapshot", "filename": "manual.pdf",
        "original": {"parser_artifact": {"path": parsed.name, "assets_path": _ASSET, "assets_filename": _ASSET}},
    }]
    info, missing = bundle.export_images(
        root, document.source_id, documents, {document.id: document.sag_source_id}, settings, Event(),
    )
    assert not missing and info and info["count"] == 1 and info["dimensions"] == _WIDTH
    cache = bundle.inspect_cache(root, {"image_vectors": info}, documents, allowed=True, max_rows=1)
    assert cache is not None
    vector = cache.load("snapshot")[_ASSET, "diagram.png"]
    assert struct.pack(f"!{_WIDTH}f", *vector) == vector_bytes
    preview, _, _ = bundle.preview_images(root, document.source_id, documents, cache, settings, originals=True)
    assert preview == {"status": "enabled", "total": 1, "reused": 1, "rebuilt": 0}


async def test_postgres_migrates_and_reuses_images_across_snapshots_and_restarts(tmp_path, monkeypatch):
    from sag_api.core.db import engine
    from sag_api.main import app

    assert settings.sag_relational_provider == "postgres" and settings.sag_vector_provider == "pgvector"
    monkeypatch.setattr(settings, "data_dir", str(tmp_path / "engine"))
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "active_vector_generation", None)
    monkeypatch.setattr(settings, "embedding_model", "qwen3-vl-embedding")
    monkeypatch.setattr(settings, "embedding_schema_dimensions", _WIDTH)
    monkeypatch.setattr(settings, "embedding_base_url", "https://example.invalid/compatible-mode/v1")
    monkeypatch.setattr(settings, "embedding_api_key", "offline")
    encode = AsyncMock(side_effect=[[_LEGACY], [_FRESH]])
    monkeypatch.setattr(DashScopeEmbeddingAdapter, "batch_generate_multimodal", encode)

    # Older PostgreSQL deployments kept only their image vectors in data_dir/lancedb.
    original = _document("legacy", "v1+archive")
    parsed = _files(settings, original.id)
    image = parsed.parent / _ASSET / "images" / "diagram.png"
    image.write_bytes(_make_png(240, 160))
    await _index(settings.model_copy(update={"sag_vector_provider": "lancedb"}), original, parsed)
    directory = settings.effective_data_dir
    lance = lancedb.connect(str(Path(directory) / "lancedb"))
    [legacy] = lance.open_table("document_images").to_arrow().to_pylist()
    async with engine.begin() as connection:
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        assert await connection.scalar(text("SELECT to_regclass('document_images')")) is None

    # One corrupt old publication must not take the whole platform down. A
    # normal writer must not create a table that would suppress the next retry.
    table = lance.open_table("document_images")
    table.add([{**legacy, "id": "migration-conflict"}])
    async with app.router.lifespan_context(app):
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT to_regclass('document_images')")) is None
        with pytest.raises(DatabaseError, match="迁移未完成"):
            image_index(settings)
        assert encode.await_count == 1
    table.delete("id = 'migration-conflict'")

    async with app.router.lifespan_context(app):
        # Check persisted bytes before the first image API call could trigger a lazy migration.
        row = await _pg_row(original.id, legacy["vector"])
        assert row.input_fingerprint == legacy["input_fingerprint"]
        assert row.image_url == legacy["image_url"]
        await _index(settings, original, parsed)
        assert encode.await_count == 1

        fresh = _document("fresh", "v2")
        fresh_parsed = _files(settings, fresh.id)
        await _index(settings, fresh, fresh_parsed)
        written = await _pg_row(fresh.id, _FRESH)
        _check_bundle(fresh, fresh_parsed, written.data[4:])
        assert encode.await_count == 2

        async def search(**scope):
            return await images.search_images(directory, _FRESH, settings=settings, top_k=1, **scope)

        [best] = await search(source_ids=["src"])
        assert best.document_id == fresh.id and best.score == pytest.approx(1)
        # A text-only request has no upload path. It must still hit the selected backend.
        visible_versions = {"src": (fresh.sag_source_id,)}
        query = ImageQuery("diagram", None, visible_versions, None)
        recall = await recall_images(settings, query, strict=True, vector=_FRESH)
        assert [hit.document_id for hit in recall.hits] == [fresh.id]
        assert await image_index_problem(settings, visible_versions) is None
        assert await search(source_ids=["hidden"]) == []
        [visible] = await search(publications_by_source={"src": (original.sag_source_id,)})
        assert visible.document_id == original.id and visible.image_url == legacy["image_url"]
        [limited] = await search(publications_by_source={"src": (fresh.sag_source_id,)}, image_path=str(image))
        assert limited.document_id == fresh.id and limited.recall_origin == "vector"
        [matched] = await search(
            publications_by_source={"src": (original.sag_source_id, fresh.sag_source_id)}, image_path=str(image),
        )
        assert matched.document_id == original.id and matched.recall_origin == "fingerprint"

        # Capture a PostgreSQL-only row and reuse it under new document and publication IDs.
        assert await snapshots.capture_images(tmp_path, "src", [fresh])
        restored = _document("restored", "v3")
        mapping = {fresh.id: restored.id}
        await snapshots.restore_images(
            tmp_path, "src", mapping, [restored], {restored.id: str(_files(settings, restored.id))}, reuse_vectors=True,
        )
        snapshots.verify_cached_images(tmp_path, "src", [restored], document_ids=mapping, required=True)
        reused = await _pg_row(restored.id, _FRESH)
        assert reused.image_url.endswith("?publication=v3") and reused.input_fingerprint == written.input_fingerprint
        assert encode.await_count == 2

        images.delete_by_document(directory, original.id, settings=settings, strict=True, all_generations=False)

    # The retained LanceDB backup must not repopulate a deleted document on restart.
    assert lance.open_table("document_images").to_arrow().to_pylist() == [legacy]
    async with app.router.lifespan_context(app):
        hits = await images.search_images(directory, _LEGACY, settings=settings, source_ids=["src"], top_k=10)
        assert sorted(hit.document_id for hit in hits) == [fresh.id, restored.id]
        images.delete_by_source(directory, "src", settings=settings, strict=True, all_generations=False)

    # An empty, already migrated table must not be mistaken for a fresh deployment.
    assert lance.open_table("document_images").count_rows() == 1
    async with app.router.lifespan_context(app):
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT count(*) FROM document_images")) == 0
        assert encode.await_count == 2

    await _check_generation(directory, legacy, original)


async def _check_generation(directory, legacy, original):
    from sag_api.sag.config_builder import build_engine_config
    from sag_api.sag.image_index_store import generation_exists, migrate_legacy_images, resume_image_generation
    from sag_api.sag.vector_generation import discard_destination, prepare_sql_destination

    generation = str(uuid4())
    target = settings.model_copy(update={"active_vector_generation": generation})
    base = build_engine_config(settings)
    # A reset preview runs before creation. It must leave the destination absent.
    assert not generation_exists(settings, generation)
    resume_image_generation(settings, generation)
    assert not generation_exists(settings, generation)
    local = image_index(data_dir=directory, generation=generation)
    publication = ("src", original.id, original.sag_source_id)
    local.merge(publication, _WIDTH, [legacy])
    await prepare_sql_destination(base, build_engine_config(target))
    try:
        assert generation_exists(settings, generation)
        # An interrupted full reset owns a private database, even before activation.
        resume_image_generation(settings, generation)
        assert migrate_legacy_images(target) == 0
        scope = ImageScope(publication=publication)
        assert list(image_index(target).rows(scope)) == [legacy]
        assert not list(image_index(settings).rows(scope))
        assert not list(image_index(target, generation=None).rows(scope))
        # Simulate retirement without a successful DROP DATABASE. A strict
        # deletion still owns this generation even when it is no longer active.
        images.delete_by_source(directory, "src", settings=settings, strict=True, all_generations=True)
        assert not list(image_index(target).rows(scope))
        assert not list(local.rows(scope))
        assert not list(image_index(data_dir=directory).rows(scope))
    finally:
        await discard_destination(base, generation, [directory])
    assert not generation_exists(settings, generation)
