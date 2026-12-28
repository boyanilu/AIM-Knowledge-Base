"""Uploaded-image search uses the same publication evidence in Web, SSE and DSH."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aimlab.sag.db.models import SourceChunk
from fastapi import Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from sag_api.api.v1 import search
from sag_api.core.config import settings
from sag_api.core.db import SessionLocal
from sag_api.core.paths import storage_id
from sag_api.db.models import Document, Source
from sag_api.main import create_app
from sag_api.sag import SearchOutcome, image_vectors
from sag_api.services import universe_service
from sag_api.services.image_retrieval import ImageQuery, ImageRecall
from tests.test_document_published_content import publication_body as publication_body
from tests.test_dsh_integration import _register
from tests.test_image_vectors import _make_png
from tests.test_search_stream import StreamingLLM, _events, _search

_URL = "/api/v1/search/image"


@pytest.fixture
async def image_client(publication_body, tmp_path, monkeypatch):
    manager, source, doc = publication_body
    updates = {
        "upload_dir": str(tmp_path),
        "embedding_model": "qwen3-vl-embedding",
        "embedding_base_url": "https://embedding.invalid/v1",
    }
    for key, value in updates.items():
        monkeypatch.setattr(settings, key, value)
    # publication_body already provisioned the source using the original embedding model.
    await manager.apply_settings(manager.settings.model_copy(update=updates), reset_engines=True)
    app = create_app()
    app.state.engine_manager = manager
    app.state.llm = None
    monkeypatch.setattr(image_vectors, "embed_query_vector", AsyncMock(return_value=[1.0, 0.0]))
    monkeypatch.setattr(image_vectors, "search_images", AsyncMock(return_value=[]))
    empty = SearchOutcome(query="", sections=[])
    monkeypatch.setattr(manager, "search_chunk_vectors_by_vector", AsyncMock(return_value=empty))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        jwt = await _register(client)
        connection = await client.get("/api/v1/system/dsh-connection")
        connector = {"Authorization": f"Bearer {connection.json()['accessToken']}"}
        yield client, jwt, connector, manager, source, doc


async def test_same_publication_and_image_only_search_across_transports(image_client, tmp_path):
    client, jwt, connector, manager, source, doc = image_client
    raw = tmp_path / storage_id(source.id) / f"{doc.id}_book.pdf"
    raw.parent.mkdir()
    raw.write_bytes(b"%PDF")
    parsed = raw.with_name(raw.name + ".parsed.v1.md")
    assets = parsed.with_suffix(".assets")
    (assets / "images").mkdir(parents=True)
    async with SessionLocal() as session:
        stored = await session.get(Document, doc.id)
        stored.storage_path = str(raw)
        await session.commit()
    hits = []
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory() as session:
        for i in range(10):
            name = f"p{i}.png"
            (assets / "images" / name).write_bytes(_make_png(128 + i, 128))
            path = f"{assets.name}/images/{name}"
            hits.append(image_vectors.ImageSearchHit(
                id=str(i), source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
                assets_dir=assets.name, image_path=name, caption="Unverified index caption", heading="Example",
                image_url=f"/api/v1/sources/{source.id}/assets/{path}?publication={doc.sag_source_id}", score=0.1,
            ))
            marker = f"![]({path})\n图 2-{i} 样品"
            for suffix in ("", "-copy") if i == 1 else ("",):
                session.add(SourceChunk(
                    id=f"section-{i}{suffix}", source_type="ARTICLE", source_id=doc.sag_source_id, rank=i,
                    data_source_id=source.sag_source_config_id, content="Example", raw_content=marker,
                ))
        await session.commit()
    parsed.write_text(marker, encoding="utf-8")
    image_vectors.search_images.side_effect = lambda *a, top_k, **kw: hits[:top_k]
    upload = {"file": ("input.png", _make_png(133, 128), "image/png")}
    fields = {"query": "", "source_ids": json.dumps([source.id]), "top_k": "2", "image_top_k": "10"}
    connector_response = await client.post(_URL, headers=connector, files=upload, data=fields)
    assert connector_response.status_code == 200, connector_response.text
    data = connector_response.json()
    assert data["query"] == data["summary"] == "" and not data["sections"] and not data["exploration_id"]
    assert len(data["images"]) == 10
    first = data["images"][0]
    assert (first["match_kind"], first["context_status"], first["chunk_id"]) == ("exact", "chunk", "section-5")
    assert first["image_url"] == hits[5].image_url and first["caption"] == "图 2-5 样品"
    assert first["citation"]["document_id"] == doc.id and len(first["citation"]["revision"]) == 64
    assert not {"n", "publication_id", "image_path", "assets_dir"} & first.keys()
    ambiguous = next(item for item in data["images"] if item["id"] == "1")
    assert ambiguous["context_status"] == "ambiguous" and ambiguous["reason"] == "multiple_chunks"
    assert not ambiguous.get("chunk_id") and not ambiguous["caption"] and not ambiguous["heading"]
    invocation = image_vectors.embed_query_vector.await_args.kwargs
    assert invocation["text"] == "" and not Path(invocation["image_path"]).parent.exists()
    assert manager.search_chunk_vectors_by_vector.await_args.kwargs["top_k"] == 2
    assert image_vectors.search_images.await_args.kwargs["top_k"] == 10

    stored = await client.post("/api/v1/attachments", headers=jwt, files=upload)
    body = {"image_attachment_id": stored.json()["id"], "image_top_k": 1}
    single = await client.post(f"/api/v1/sources/{source.id}/search", headers=jwt, json=body)
    assert single.json()["images"] == [first]
    assert image_vectors.search_images.await_args.kwargs["top_k"] == 6
    body["source_ids"] = [source.id]
    stream = await client.post("/api/v1/search/stream", headers=jwt, json=body)
    assert [(name, item["images"]) for name, item in _events(stream.text)] == [
        ("result", [first]), ("completed", [first]),
    ]
    body["image_top_k"] = 0
    no_cards = await client.post("/api/v1/search", headers=jwt, json=body)
    assert no_cards.json()["images"] == []
    assert image_vectors.search_images.await_count == 3
    assert image_vectors.embed_query_vector.await_count == manager.search_chunk_vectors_by_vector.await_count == 4
    async with SessionLocal() as session:
        stored_doc = await session.get(Document, doc.id)
        stored_doc.processing_stage = "image_indexing"
        await session.commit()
    query = {"file": ("other.png", _make_png(150, 128), "image/png")}
    partial = await client.post(_URL, headers=connector, files=query, data=fields)
    assert partial.json()["stats"]["image_error"] == "index_incomplete"
    assert len(partial.json()["images"]) == 10 and partial.json()["images"][0]["match_kind"] == "similar"


async def test_connector_fused_request_keeps_user_words_and_rechecks_the_source(image_client, monkeypatch):
    client, _, connector, _, source, doc = image_client
    query = "图中是什么？"
    files = {"file": ("input.png", _make_png(128, 128), "image/png")}
    fields = {"query": query, "source_ids": json.dumps([source.id]), "strategy": "multi_jev"}
    text = AsyncMock(return_value=SearchOutcome(query=query, sections=[]))
    monkeypatch.setattr(search, "retrieve_relevant_sections", text)
    monkeypatch.setattr(search.image_retrieval, "image_index_problem", AsyncMock(return_value="index_incomplete"))
    response = await client.post(_URL, headers=connector, files=files, data=fields)
    assert response.json()["stats"]["image_error"] == "index_incomplete"
    assert text.await_args.args[2] == image_vectors.embed_query_vector.await_args.kwargs["text"] == query
    assert image_vectors.search_images.await_args.kwargs["publications_by_source"] == {source.id: (doc.sag_source_id,)}

    async def switch_partition(*args, **kwargs):
        async with SessionLocal() as session:
            await session.execute(update(Source).where(Source.id == source.id).values(sag_source_config_id="changed"))
            await session.commit()
        return []

    image_vectors.search_images.side_effect = switch_partition
    stale = await client.post(_URL, headers=connector, files=files, data=fields)
    assert stale.json()["stats"] == {"image_error": "publication_changed"}
    assert not stale.json()["sections"] and not stale.json()["images"]


async def test_connector_image_fields_authority_and_size_limits(image_client, monkeypatch):
    client, jwt, connector, manager, *_ = image_client
    upload = {"file": ("q.png", _make_png(128, 128), "image/png")}
    assert (await client.post(_URL, files=upload)).status_code == 401
    assert (await client.post(_URL, headers=jwt, files=upload)).status_code == 403
    assert (await client.post("/api/v1/attachments", headers=connector, files=upload)).status_code == 401
    denied = await client.post("/api/v1/search", headers=connector, json={"image_attachment_id": "private.png"})
    assert denied.status_code == 403
    for fields in ({"source_ids": "[]"}, {"image_top_k": "11"}, {"save_exploration": "true"}):
        assert (await client.post(_URL, headers=connector, files=upload, data=fields)).status_code == 422
    for file in (
        ("q.png", b"invalid", "image/png"), ("q.jpg", upload["file"][1], "image/jpeg"),
        ("oversized.png", _make_png(4096, 2049), "image/png"),
    ):
        assert (await client.post(_URL, headers=connector, files={"file": file})).status_code == 422
    monkeypatch.setattr(search, "_IMAGE_BYTES", 32)
    assert (await client.post(_URL, headers=connector, files=upload)).status_code == 413
    monkeypatch.setattr(search, "_FORM_BYTES", 128)
    assert (await client.post(_URL, headers=connector, files=upload)).status_code == 413
    capability = "/api/v1/system/dsh"
    assert "knowledge.search.image" in (await client.get(capability, headers=connector)).json()["capabilities"]
    for config in (settings, manager.settings):
        monkeypatch.setattr(config, "embedding_model", "text-only")
    assert "knowledge.search.image" not in (await client.get(capability, headers=connector)).json()["capabilities"]
    assert (await client.post(_URL, headers=connector, files=upload)).status_code == 422
    image_vectors.embed_query_vector.assert_not_awaited()


@pytest.mark.parametrize("failure", ["disconnect", "cancel", "error"])
async def test_connector_request_lifetime_cleans_temporary_image(failure, monkeypatch):
    entered = asyncio.Event()
    finished = asyncio.Event()
    disconnect = asyncio.Event()
    paths = []

    async def receive():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def prepare(*args, image_file):
        paths.append(Path(image_file))
        entered.set()
        try:
            if failure == "error":
                raise ValueError("offline retrieval failed")
            await asyncio.Event().wait()
        finally:
            finished.set()

    request = Request({"type": "http", "state": {"auth_kind": "connector"}}, receive)
    monkeypatch.setattr(search, "is_image_embedding_enabled", lambda _: True)
    monkeypatch.setattr(search, "_connector_image_form", AsyncMock(return_value=(None, ".png", b"test")))
    monkeypatch.setattr(search, "_prepare_global_search", prepare)
    task = asyncio.create_task(search.connector_image_search(request, None, AsyncMock(), SimpleNamespace()))
    await asyncio.wait_for(entered.wait(), timeout=2)
    if failure == "disconnect":
        disconnect.set()
    elif failure == "cancel":
        task.cancel()
    if failure == "disconnect":
        assert (await asyncio.wait_for(task, timeout=2)).status_code == 499
    else:
        with pytest.raises(asyncio.CancelledError if failure == "cancel" else ValueError):
            await asyncio.wait_for(task, timeout=2)
    assert finished.is_set() and not paths[0].parent.exists()


@pytest.mark.parametrize("reason", ["generation_changed", "publication_changed"])
async def test_image_stream_rechecks_before_saving_and_clears_stale_summary(monkeypatch, published_inputs, reason):
    class SwitchingModel(StreamingLLM):
        async def stream_complete(self, _messages):
            yield "已过期的说明 [1]"
            if reason == "generation_changed":
                monkeypatch.setattr(settings, "active_vector_generation", "a" * 32)
            else:
                async with SessionLocal() as session:
                    await session.execute(
                        update(Document).where(Document.sag_source_id == "stream-document")
                        .values(published_operation_id="republished")
                    )
                    await session.commit()

    recall = ImageRecall(ImageQuery("骑手技能", "image.png", {}, None, 0), vector=[1.0])
    monkeypatch.setattr(search, "_recall_images", AsyncMock(return_value=recall))
    save = AsyncMock()
    monkeypatch.setattr(universe_service, "save_exploration", save)
    events = await _search(SwitchingModel([]), published_inputs, request_overrides={
        "image_attachment_id": "image.png", "image_top_k": 0, "save_exploration": True,
    })
    assert events[0][1]["sections"][0]["citation"]["revision"] and events[-1][0] == "completed"
    final = events[-1][1]
    assert final["stats"]["image_error"] == reason and final["summary"] == ""
    assert not any(final[key] for key in ("sections", "events", "images", "source_hits", "exploration_id"))
    save.assert_not_awaited()
