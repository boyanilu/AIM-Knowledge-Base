from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from sag_api.api.v1.search import _recall_images
from sag_api.core.config import Settings
from sag_api.core.errors import ValidationError
from sag_api.db.models import Document
from sag_api.enums import DocumentStatus
from sag_api.sag import image_vectors as images
from sag_api.sag import source_version_images as snapshots
from tests.test_image_vectors import _FakeMultimodalAdapter, _make_png

_ASSET = "manual.pdf.parsed.v1.assets"
_MARKDOWN = f"## Assembly\n![Figure]({_ASSET}/images/diagram.png)\nFigure 1. Section view"
_FIRST = [1.0, 0.0, 0.0, 0.0]
_SECOND = [0.8, 0.6, 0.0, 0.0]


@pytest.fixture
def configured(tmp_path, monkeypatch):
    settings = Settings(
        _env_file=None,
        embedding_model="qwen3-vl-embedding",
        embedding_base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        embedding_schema_dimensions=4,
        data_dir=str(tmp_path / "engine"),
        upload_dir=str(tmp_path / "uploads"),
        active_vector_generation=uuid4().hex,
    )
    monkeypatch.setattr(snapshots, "settings", settings)
    return settings


def _document(document_id, publication):
    return Document(
        id=document_id, source_id="src", sag_source_id=publication, control_revision=1,
        status=DocumentStatus.READY, is_active=True,
    )


def _files(settings, document_id):
    parent = Path(settings.upload_dir) / "src" / ".document-candidates" / document_id / "version"
    diagram = parent / _ASSET / "images" / "diagram.png"
    diagram.parent.mkdir(parents=True)
    diagram.write_bytes(_make_png(180, 120))
    parsed = parent / "manual.pdf.parsed.v1.md"
    parsed.write_text(_MARKDOWN, encoding="utf-8")
    return parsed


async def _index(settings, document, vector):
    parsed = _files(settings, document.id)
    assert await images.index_document_images(
        data_dir=settings.effective_data_dir, upload_dir=settings.upload_dir,
        source_id=document.source_id, document_id=document.id, publication_id=document.sag_source_id,
        markdown=_MARKDOWN, adapter=_FakeMultimodalAdapter({"Section": vector}),
        generation=settings.active_vector_generation, published_parent=parsed.parent,
    ) == 1


@pytest.mark.parametrize(("reuse", "stale"), [(True, False), (False, False), (True, True)])
async def test_image_restore_remaps_publication_and_only_reuses_compatible_vectors(
    configured, tmp_path, monkeypatch, reuse, stale,
):
    original = _document("original", "before")
    await _index(configured, original, _FIRST)
    if stale:
        # Reprocessing published the text but the previous image row still exists.
        original.sag_source_id = "republished"
    await snapshots.capture_images(tmp_path, "src", [original])
    restored = _document("restored", "after")
    parsed = _files(configured, restored.id)
    adapter = _FakeMultimodalAdapter({"Section": _SECOND})
    monkeypatch.setattr(images, "build_multimodal_embedding_adapter", lambda settings: adapter)
    await snapshots.restore_images(
        tmp_path, "src", {original.id: restored.id}, [restored], {restored.id: str(parsed)}, reuse_vectors=reuse,
    )
    reused = reuse and not stale
    assert len(adapter.calls) == (0 if reused else 1)
    hits = await images.search_images(
        configured.effective_data_dir, _FIRST,
        source_ids=["src"], generation=configured.active_vector_generation,
    )
    assert {hit.document_id for hit in hits} == {"original", "restored"}
    new = next(hit for hit in hits if hit.document_id == "restored")
    assert new.publication_id == "after"
    assert new.image_url == f"/api/v1/sources/src/assets/{_ASSET}/images/diagram.png?publication=after"
    assert new.score == pytest.approx(1.0 if reused else 0.8)


async def test_parked_image_does_not_consume_top_k(configured, monkeypatch):
    await _index(configured, _document("parked", "before"), _FIRST)
    await _index(configured, _document("active", "after"), _SECOND)
    monkeypatch.setattr(images, "embed_query_vector", AsyncMock(return_value=_FIRST))
    hits, _ = await _recall_images(
        SimpleNamespace(_settings=configured),
        [
            SimpleNamespace(id="src", name="Manual", sag_source_config_id="cfg"),
            SimpleNamespace(id="other", name="Other", sag_source_config_id="other-cfg"),
        ],
        query="diagram", image_attachment_id=None, top_k=1,
        publications={"cfg": ("after",), "other-cfg": ("before",)},
    )
    assert [hit.document_id for hit in hits] == ["active"]


@pytest.mark.parametrize("vectors", [True, False])
async def test_hot_switch_requires_the_parked_publications_images(configured, tmp_path, vectors):
    original = _document("saved", "before")
    parked = _document("restored", "after")
    await _index(configured, original, _FIRST)
    assert await snapshots.capture_images(tmp_path, "src", [original], include_vectors=vectors)
    with snapshots._read_cache(tmp_path / snapshots._CACHE) as db:
        assert bool(db.execute("SELECT length(vector) FROM images").fetchone()[0]) == vectors
    await _index(configured, parked, _FIRST)
    parked.is_active = False
    mapping = {original.id: parked.id}
    snapshots.verify_cached_images(tmp_path, "src", [parked], document_ids=mapping)

    images.delete_by_documents(configured.effective_data_dir, [parked.id])
    with pytest.raises(ValidationError, match="图片向量不完整"):
        snapshots.verify_cached_images(tmp_path, "src", [parked], document_ids=mapping)
    (tmp_path / snapshots._CACHE).unlink()
    with pytest.raises(ValidationError, match="缺少图片索引清单"):
        snapshots.verify_cached_images(tmp_path, "src", [parked], document_ids=mapping, required=True)


async def test_retired_image_cleanup_opens_each_generation_once_and_preserves_neighbors(configured, monkeypatch):
    for doc in ("retired", "kept", "retired-last"):
        await _index(configured, _document(doc, f"pub-{doc}"), _FIRST)
    data_dir = configured.effective_data_dir
    open_table = Mock(wraps=images._open_image_table)
    monkeypatch.setattr(images, "_open_image_table", open_table)
    retired = ["retired", *(f"missing-{i}" for i in range(images._DELETE_BATCH_SIZE)), "retired-last"]
    images.delete_by_documents(data_dir, retired)
    # Default generation has no image table. The populated generation takes two batches.
    assert open_table.call_count == 2
    hits = await images.search_images(data_dir, _FIRST, generation=configured.active_vector_generation)
    assert [hit.document_id for hit in hits] == ["kept"]
