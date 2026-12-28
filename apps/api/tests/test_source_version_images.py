import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aimlab.sag.multimodal.lance import LanceImageStore
from aimlab.sag.multimodal.types import IMAGE_DELETE_BATCH_SIZE

from sag_api.api.v1.search import _recall_images
from sag_api.core.config import Settings
from sag_api.core.errors import ValidationError
from sag_api.db.models import Document
from sag_api.enums import DocumentStatus
from sag_api.jobs import source_versions as worker
from sag_api.sag import image_vectors as images
from sag_api.sag import source_version_images as snapshots
from sag_api.services import source_snapshots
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
    parent = Path(settings.upload_dir) / "src" / document_id / "version"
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
    return parsed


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


@pytest.mark.parametrize("change", ["legacy", "caption", "pixels"])
async def test_restore_reembeds_unverified_image_inputs_without_updating_snapshot(
    configured, tmp_path, monkeypatch, change,
):
    original, restored = _document("original", "before"), _document("restored", "after")
    await _index(configured, original, _FIRST)
    assert await snapshots.capture_images(tmp_path, "src", [original])
    cache = tmp_path / snapshots._CACHE
    parsed = _files(configured, restored.id)
    if change == "legacy":
        with closing(sqlite3.connect(cache)) as db, db:
            db.execute("ALTER TABLE images DROP COLUMN input_fingerprint")
    elif change == "caption":
        parsed.write_text(_MARKDOWN.replace("Section view", "Section details"), encoding="utf-8")
    else:
        (parsed.parent / _ASSET / "images" / "diagram.png").write_bytes(_make_png(181, 121))
    sealed = cache.read_bytes()
    adapter = _FakeMultimodalAdapter({"Section": _SECOND})
    monkeypatch.setattr(images, "build_multimodal_embedding_adapter", lambda settings: adapter)
    await snapshots.restore_images(
        tmp_path, "src", {original.id: restored.id}, [restored], {restored.id: str(parsed)}, reuse_vectors=True,
    )
    assert len(adapter.calls) == 1
    assert cache.read_bytes() == sealed


async def test_restore_does_not_treat_missing_assets_as_an_empty_index(configured, tmp_path, monkeypatch):
    restored = _document("restored", "after")
    parsed = _files(configured, restored.id)
    (parsed.parent / _ASSET).rename(parsed.parent / "other.assets")
    adapter = _FakeMultimodalAdapter({})
    monkeypatch.setattr(images, "build_multimodal_embedding_adapter", lambda settings: adapter)
    with pytest.raises(images.ImageIndexError, match="IncompleteImageReferences"):
        await snapshots.restore_images(
            tmp_path, "src", {"original": restored.id}, [restored], {restored.id: str(parsed)}, reuse_vectors=True,
        )
    assert not adapter.calls


async def test_restoring_native_markdown_distinguishes_local_files_from_parser_images(configured, monkeypatch):
    doc = _document("restored", "after")
    raw = Path(configured.upload_dir) / "src" / doc.id / "version" / "original.md"
    monkeypatch.chdir(Path(configured.upload_dir).parent)
    doc.storage_path = str(raw.relative_to(Path.cwd()))
    for name in ("original.assets/images/diagram.png", "images/local.png"):
        image = raw.parent / name
        image.parent.mkdir(parents=True)
        image.write_bytes(_make_png(180, 120))
    raw.write_text(
        _MARKDOWN.replace(_ASSET, "original.assets") + '\n![](images/local.png)\n<img src="images/absent.png">',
        encoding="utf-8",
    )
    adapter = _FakeMultimodalAdapter({"Section": _SECOND})
    monkeypatch.setattr(images, "build_multimodal_embedding_adapter", lambda settings: adapter)
    for parsed in (str(raw), doc.storage_path):
        await snapshots.restore_images(
            raw.parent, "src", {"saved": doc.id}, [doc], {doc.id: parsed}, reuse_vectors=False,
        )
    assert sum(map(len, adapter.calls)) == 1
    row, = snapshots._source_images("src", {doc.id: doc.sag_source_id}, vectors=False)
    assert row["assets_dir"] == "original.assets" and row["image_path"] == "diagram.png"
    (raw.parent / "images/local.png").unlink()
    inputs = images.restored_image_inputs(
        configured, "src", doc.id, "after", raw, adapter, original_path=doc.storage_path,
    )
    assert images.prepare_image_index(**inputs).scan.missing_files == 1
    # Older snapshots omitted private attachments. The published sidecar is still mandatory.
    await snapshots.restore_images(
        raw.parent, "src", {"saved": doc.id}, [doc], {doc.id: str(raw)}, reuse_vectors=False,
    )
    (raw.parent / "original.assets/images/diagram.png").unlink()
    with pytest.raises(images.ImageIndexError, match="IncompleteImageReferences"):
        await snapshots.restore_images(
            raw.parent, "src", {"saved": doc.id}, [doc], {doc.id: str(raw)}, reuse_vectors=False,
        )


async def test_parked_image_does_not_consume_top_k(configured, monkeypatch):
    await _index(configured, _document("parked", "before"), _FIRST)
    await _index(configured, _document("active", "after"), _SECOND)
    monkeypatch.setattr(images, "embed_query_vector", AsyncMock(return_value=_FIRST))
    result = await _recall_images(
        SimpleNamespace(settings=configured),
        [
            SimpleNamespace(id="src", name="Manual", sag_source_config_id="cfg"),
            SimpleNamespace(id="other", name="Other", sag_source_config_id="other-cfg"),
        ],
        query="diagram", image_attachment_id=None, top_k=1,
        publications={"cfg": ("after",), "other-cfg": ("before",)},
    )
    assert result and [hit.document_id for hit in result.hits] == ["active"]


@pytest.mark.parametrize("vectors", [True, False])
async def test_hot_switch_requires_the_parked_publications_images(configured, tmp_path, vectors):
    original = _document("saved", "before")
    parked = _document("restored", "after")
    await _index(configured, original, _FIRST)
    assert await snapshots.capture_images(tmp_path, "src", [original], include_vectors=vectors)
    with snapshots._read_cache(tmp_path / snapshots._CACHE) as db:
        length, fingerprint = db.execute("SELECT length(vector), input_fingerprint FROM images").fetchone()
        assert bool(length) == vectors
        assert fingerprint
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


@pytest.mark.parametrize("case", ["missing", "partial", "archived", "foreign", "filtered", "text", "legacy"])
async def test_hot_switch_checks_verified_markdown_without_rebuilding_text(configured, monkeypatch, case):
    monkeypatch.setattr(worker, "settings", configured)
    monkeypatch.setattr(worker.files, "settings", configured)
    monkeypatch.setattr(source_snapshots, "settings", configured)
    monkeypatch.setattr(worker.engine, "verify_partition", AsyncMock())
    monkeypatch.setattr(worker.engine, "materialize", AsyncMock())
    adapter = _FakeMultimodalAdapter({"Section": _SECOND})
    monkeypatch.setattr(images, "build_multimodal_embedding_adapter", lambda settings: adapter)
    doc = _document("parked", "publication")
    indexed = case in {"partial", "archived"}
    parsed = await _index(configured, doc, _FIRST) if indexed else _files(configured, doc.id)
    if case == "partial":
        (parsed.parent / _ASSET / "images" / "extra.png").write_bytes(_make_png(150, 150))
        parsed.write_text(_MARKDOWN + f'\n<img src="{_ASSET}/images/extra.png">', encoding="utf-8")
    elif case == "foreign":
        parsed.write_text(_MARKDOWN.replace(_ASSET, "other.pdf.parsed.v1.assets"), encoding="utf-8")
    elif case == "filtered":
        (parsed.parent / _ASSET / "images" / "diagram.png").write_bytes(_make_png(24, 24))
    elif case == "text":
        configured.embedding_model = "local-test"
    elif case == "legacy":
        parsed.write_text(_MARKDOWN + "\n![](images/cached.png)\n![](images/omitted.png)", encoding="utf-8")
    doc.storage_path = str(parsed)
    doc.published_operation_id = "operation"
    doc.vector_identity = worker.configured_embedding_identity(configured)
    job = worker._artifact_job(doc, str(parsed), "snapshot")
    root = worker.files.snapshot_dir("src", "snapshot")
    root.mkdir(parents=True)
    files = worker.files.capture_files(root, "src", [doc], [job])
    captured = await snapshots.capture_images(root, "src", [doc], include_vectors=case == "archived")
    assert captured == indexed
    snapshot = SimpleNamespace(
        id="snapshot", manifest={"files": files, "has_images": captured},
        summary={"includes_vectors": case == "archived", "identity": doc.vector_identity},
        digest=worker.files.seal(root)[1],
    )
    if case == "archived":
        images.delete_by_documents(configured.effective_data_dir, [doc.id])
    elif case == "legacy":
        # Only the parked original still has this file. The old snapshot stored neither private image.
        (parsed.parent / "images").mkdir()
        (parsed.parent / "images/cached.png").write_bytes(_make_png(140, 140))
    doc.is_active = False
    cache = SimpleNamespace(
        documents={doc.id: doc.id}, generation=configured.active_vector_generation, partition_id="parked",
    )
    session = AsyncMock()
    session.scalar.return_value = cache
    session.scalars.side_effect = [[doc], [job], [doc], [job]]
    source = SimpleNamespace(id="src")
    if case == "foreign":
        with pytest.raises(images.ImageIndexError, match="IncompleteImageReferences"):
            await worker._prepare(session, source, snapshot, object(), object())
    else:
        for _ in range(2):
            prepared = await worker._prepare(session, source, snapshot, object(), object())
            assert prepared == (cache, [], {})
    worker.engine.materialize.assert_not_awaited()
    worker.files.verify(root, snapshot.digest)
    assert sum(map(len, adapter.calls)) == (1 if case in {"missing", "partial", "legacy"} else 0)
    rows = list(snapshots._source_images("src", {doc.id: doc.sag_source_id}, vectors=False))
    assert len(rows) == {"missing": 1, "partial": 2, "archived": 1, "legacy": 1}.get(case, 0)


async def test_retired_image_cleanup_opens_each_generation_once_and_preserves_neighbors(configured, monkeypatch):
    for doc in ("retired", "kept", "retired-last"):
        await _index(configured, _document(doc, f"pub-{doc}"), _FIRST)
    legacy = configured.model_copy(update={"active_vector_generation": None})
    await _index(legacy, _document("retired-legacy", "pub-legacy"), _FIRST)
    data_dir = configured.effective_data_dir
    open_table = Mock(wraps=LanceImageStore.open_table)
    monkeypatch.setattr(LanceImageStore, "open_table", lambda self: open_table(self))
    retired = ["retired", "retired-legacy", *(f"missing-{i}" for i in range(IMAGE_DELETE_BATCH_SIZE)), "retired-last"]
    images.delete_by_documents(data_dir, retired)
    # Each existing generation handles both batches through one table handle.
    assert open_table.call_count == 2
    assert not await images.search_images(data_dir, _FIRST, generation=None)
    hits = await images.search_images(data_dir, _FIRST, generation=configured.active_vector_generation)
    assert [hit.document_id for hit in hits] == ["kept"]
