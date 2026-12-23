from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from sag_api.core.paths import storage_id
from sag_api.enums import JobStatus, JobType
from sag_api.sag.image_vectors import (
    delete_by_document,
    delete_by_source,
    index_document_images,
    search_images,
)
from sag_api.schemas.job import JobOut
from sag_api.services.deletion_cleanup import (
    DeletionCleanupError,
    octx_document_workspace_dir,
    octx_source_workspace_dir,
    octx_transfer_staging_dir,
    remove_document_upload_prefix_files,
    remove_path_strict,
)


def _make_png(width: int = 240, height: int = 180) -> bytes:
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


class _FakeAdapter:
    async def batch_generate_multimodal(self, inputs: list[dict], *, dimensions: int | None = None):
        return [[1.0, 0.0, 0.0, 0.0] for _ in inputs]


@pytest.mark.asyncio
async def test_multi_generation_image_vector_delete_preserves_neighbors(tmp_path: Path):
    data_dir = str(tmp_path / "engine")
    upload_dir = tmp_path / "uploads"
    assets_dir = "book.pdf.parsed.mineru-v1.assets"
    for src, img_name in (("src-1", "a.png"), ("src-1", "b.png"), ("src-2", "c.png")):
        img = upload_dir / src / assets_dir / "images" / img_name
        img.parent.mkdir(parents=True, exist_ok=True)
        img.write_bytes(_make_png())

    gen_a = str(uuid4())
    adapter = _FakeAdapter()
    for gen in (None, gen_a):
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-1",
            document_id="doc-1",
            markdown=f"![]({assets_dir}/images/a.png)\n图1\n",
            adapter=adapter,
            generation=gen,
        )
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-1",
            document_id="doc-2",
            markdown=f"![]({assets_dir}/images/b.png)\n图2\n",
            adapter=adapter,
            generation=gen,
        )
        await index_document_images(
            data_dir=data_dir,
            upload_dir=str(upload_dir),
            source_id="src-2",
            document_id="doc-3",
            markdown=f"![]({assets_dir}/images/c.png)\n图3\n",
            adapter=adapter,
            generation=gen,
        )

    # Deleting doc-1 across all generations removes doc-1 everywhere while keeping doc-2 & src-2.
    delete_by_document(data_dir, "doc-1", generation=gen_a, all_generations=True, strict=True)
    for gen in (None, gen_a):
        hits = await search_images(data_dir, [1.0, 0.0, 0.0, 0.0], top_k=10, generation=gen)
        assert {h.document_id for h in hits} == {"doc-2", "doc-3"}

    # Deleting src-1 across all generations removes remaining src-1 rows while keeping src-2.
    delete_by_source(data_dir, "src-1", generation=gen_a, all_generations=True, strict=True)
    for gen in (None, gen_a):
        hits = await search_images(data_dir, [1.0, 0.0, 0.0, 0.0], top_k=10, generation=gen)
        assert {h.document_id for h in hits} == {"doc-3"}


def test_remove_document_upload_prefix_files_is_scoped_and_cleans_empty_candidates(tmp_path: Path):
    upload_dir = tmp_path / "uploads"
    src_dir = upload_dir / "src-1"
    src_dir.mkdir(parents=True)
    (src_dir / "doc1_old.pdf").write_bytes(b"pdf")
    (src_dir / "doc1_old.pdf.parsed.mineru.md").write_text("md", encoding="utf-8")
    assets = src_dir / "doc1_old.pdf.parsed.mineru.assets"
    assets.mkdir()
    (assets / "img.png").write_bytes(b"png")
    neighbor = src_dir / "doc2_keep.pdf"
    neighbor.write_bytes(b"keep")
    candidates = src_dir / ".document-candidates"
    candidates.mkdir()

    remove_document_upload_prefix_files(str(upload_dir), "src-1", "doc1")

    assert not (src_dir / "doc1_old.pdf").exists()
    assert not (src_dir / "doc1_old.pdf.parsed.mineru.md").exists()
    assert not assets.exists()
    assert not candidates.exists()
    assert neighbor.exists()


def test_document_cleanup_covers_old_and_current_directories_without_touching_snapshots(tmp_path: Path):
    source, doc, other = (uuid4().hex for _ in range(3))
    legacy, current = tmp_path / source, tmp_path / storage_id(source)
    owned = [
        legacy / f"{doc}_original.pdf",
        legacy / doc / "parsed.md",
        legacy / ".document-candidates" / doc / "version" / "original.pdf",
        current / storage_id(doc) / "original.pdf",
    ]
    kept = [
        legacy / ".versions" / doc / "archive",
        legacy / ".document-candidates" / other / "document.md",
        legacy / other / "parsed.md",
        current / storage_id(other) / "original.pdf",
        tmp_path / other / f"{doc}_original.pdf",
    ]
    for path in owned + kept:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"data")
    remove_document_upload_prefix_files(str(tmp_path), source, doc)
    assert all(not path.exists() for path in owned)
    assert all(path.read_bytes() == b"data" for path in kept)


def test_remove_path_strict_handles_missing_and_raises_on_persistent_lock(tmp_path: Path, monkeypatch):
    missing = tmp_path / "does-not-exist"
    assert remove_path_strict(missing) is False

    locked = tmp_path / "locked.txt"
    locked.write_text("busy", encoding="utf-8")

    def fail_unlink(_path):
        raise PermissionError("file in use")

    monkeypatch.setattr("os.unlink", fail_unlink)
    with pytest.raises(DeletionCleanupError) as excinfo:
        remove_path_strict(locked, retries=2, delay=0.001)
    assert excinfo.value.retryable is True
    assert isinstance(excinfo.value.__cause__, PermissionError)


def test_readonly_retry_does_not_change_a_linked_release(tmp_path: Path, monkeypatch):
    release = tmp_path / "published.octx"
    release.write_bytes(b"immutable")
    staged = tmp_path / "input.octx"
    staged.hardlink_to(release)
    release.chmod(0o400)
    mode = release.stat().st_mode

    def deny_unlink(path):
        raise PermissionError("read-only")

    monkeypatch.setattr("os.unlink", deny_unlink)
    with pytest.raises(DeletionCleanupError):
        remove_path_strict(staged, retries=1)
    assert release.stat().st_mode == mode
    assert release.read_bytes() == b"immutable"


def test_octx_workspace_path_helpers_reject_traversal(tmp_path: Path):
    data_dir = str(tmp_path / "engine")
    expected_doc_ws = tmp_path / "engine" / "octx" / "document-workspaces" / "doc-1"
    assert octx_document_workspace_dir(data_dir, "doc-1") == expected_doc_ws
    assert octx_source_workspace_dir(data_dir, "src-1") == tmp_path / "engine" / "octx" / "workspaces" / "src-1"
    assert octx_transfer_staging_dir(data_dir, "tr-1") == tmp_path / "engine" / "octx" / "staging" / "tr-1"
    assert octx_document_workspace_dir(data_dir, "../escape") is None
    assert octx_source_workspace_dir(data_dir, "..") is None
    assert octx_transfer_staging_dir(data_dir, "a/b") is None


def test_job_out_extracts_delete_stage_from_payload():
    now = datetime.now(UTC)
    orm_like = SimpleNamespace(
        id="job-1",
        type=JobType.DELETE_SOURCE,
        status=JobStatus.RUNNING,
        source_id="src-1",
        document_id=None,
        progress=0.75,
        attempts=1,
        error=None,
        payload={"delete_stage": "files"},
        created_at=now,
        started_at=now,
        finished_at=None,
    )
    out = JobOut.model_validate(orm_like)
    assert out.stage == "files"
    assert out.progress == 0.75

    legacy = SimpleNamespace(**{**orm_like.__dict__, "payload": {}})
    assert JobOut.model_validate(legacy).stage is None

    unrelated = SimpleNamespace(**{**orm_like.__dict__, "payload": {"stage": "queued"}})
    assert JobOut.model_validate(unrelated).stage is None
