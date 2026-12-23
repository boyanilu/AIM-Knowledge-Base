from __future__ import annotations

import hashlib
import json
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.core.config import settings
from sag_api.core.errors import ValidationError
from sag_api.core.paths import storage_id
from sag_api.db.base import Base
from sag_api.db.models import Document, Job, Source
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.sag.document_identity import _input_identity
from sag_api.services import source_version_files as versions
from sag_api.services.document_service import _snapshot_document_input, published_asset_image


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    root = versions.snapshot_dir("source", "version-a")
    assert not root.exists()
    root.mkdir(parents=True)
    return root


def _doc(path: Path, doc_id: str = "doc") -> Document:
    return Document(
        id=doc_id, source_id="source", filename="手册.pdf", storage_path=str(path),
        status=DocumentStatus.READY, sag_source_id="input", published_operation_id="published",
    )


def _job(path: Path, doc_id: str = "doc", operation: str = "published") -> Job:
    return Job(
        type=JobType.PROCESS_DOCUMENT, status=JobStatus.SUCCEEDED, source_id="source", document_id=doc_id,
        payload={"process_request": {"context": {"operation_id": operation}}, "parsed_artifact": {"path": str(path)}},
    )


async def test_restored_publication_has_its_own_download_parser_and_image(root):
    raw = root.parent.parent / "doc_手册 (2).pdf"
    raw.write_bytes(b"%PDF")
    # A bundle import places the cache in a separate per-document directory.
    parsed = raw.parent / "doc" / "original.pdf.parsed.mineru.md"
    assets = parsed.with_suffix(".assets")
    image = assets / "images" / "p1" / "figure.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"IMG")
    (assets / "headings.json").write_text("[]")
    parsed.write_text(f"![图]({assets.name}/images/p1/figure.jpg)", encoding="utf-8")
    jobs = [_job(parsed), _job(root / "never-published.md", operation="failed")]
    files = versions.capture_files(root, "source", [_doc(raw)], jobs)
    assert versions.seal(root)[0] == sum(p.stat().st_size for p in (raw, parsed, image, assets / "headings.json"))
    versions.verify_cached_files("source", files, {"doc": "doc"}, [_doc(raw)], jobs)

    raw.write_bytes(b"edit")  # Same length. A stale materialization must not be reused.
    image.write_bytes(b"bad")
    with pytest.raises(ValidationError):
        versions.verify_cached_files("source", files, {"doc": "doc"}, [_doc(raw)], jobs)
    mapping = {"doc": "restored"}
    restored = versions.restore_files(root, "source", json.loads(json.dumps(files)), mapping)["doc"]
    new_raw, new_parsed = Path(restored["storage_path"]), Path(restored["parsed_path"])
    assert new_raw.parent == root.parent.parent / "restored" / "version"
    assert new_raw.read_bytes() == b"%PDF" and restored["size_bytes"] == 4
    assert new_raw.parent == new_parsed.parent and new_parsed.read_bytes() == parsed.read_bytes()
    assert (new_parsed.with_suffix(".assets") / "headings.json").read_text() == "[]"
    doc, job = _doc(new_raw, "restored"), _job(new_parsed, "restored")
    assert versions.verify_cached_files("source", files, mapping, [doc], [job]) == {"restored": str(new_parsed)}
    with pytest.raises(ValidationError, match="唯一"):
        versions.verify_cached_files("source", files, mapping, [doc], [job, _job(new_parsed, "restored")])
    versions.remove_snapshot("source", "version-a")

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            source = Source(id="source", name="docs", sag_source_config_id="range")
            session.add_all([source, doc, job])
            await session.commit()
            path = await published_asset_image(
                session, source, "input", assets.name, "p1/figure.jpg",
                upload_dir=settings.upload_dir, engine_manager=None,
            )
            assert path and Path(path).read_bytes() == b"IMG"
    finally:
        await engine.dispose()


def test_native_markdown_images_survive_reprocessing_and_snapshot_switches(root):
    doc_id = uuid4().hex
    raw = root.parent.parent / storage_id(doc_id) / "original.md"
    raw.parent.mkdir()
    body = (
        "\ufeff# 配图\r\n![一](original.assets/images/one.png)\r\n"
        "![二](images/two.png)\r\n![重复](./images/two.png)\r\n"
        '![图 [三]](<图表/装配 (a).jpg> "标题")\r\n<img src="figures/panel%204.webp">\r\n'
        "![五](images/part\\)#5.png)\r\n"
    ).encode()
    raw.write_bytes(body)
    images = [
        "original.assets/images/one.png", "images/two.png", "图表/装配 (a).jpg",
        "images/part)#5.png", "figures/panel 4.webp",
    ]
    for name in images:
        (raw.parent / name).parent.mkdir(parents=True, exist_ok=True)
        (raw.parent / name).write_bytes(name.encode())
    doc = _doc(raw, doc_id)
    doc.filename = "配图.md"
    identity = _input_identity(str(raw), settings.upload_dir)
    assert identity["images"]["figures/panel 4.webp"] == hashlib.sha256(images[-1].encode()).hexdigest()
    candidate = Path(_snapshot_document_input(doc, uuid4().hex)["path"])
    doc.storage_path = str(candidate)
    jobs = [_job(candidate, doc_id)]
    (candidate.parent / "images/unrelated.png").write_bytes(b"not part of this document")
    files = versions.capture_files(root, "source", [doc], jobs)
    versions.verify_cached_files("source", files, {doc_id: doc_id}, [doc], jobs)
    _, digest = versions.seal(root)
    (candidate.parent / "images/two.png").write_bytes(b"edited")
    versions.verify(root, digest)
    restored_id = uuid4().hex
    mapping = {doc_id: restored_id}
    restored = versions.restore_files(root, "source", json.loads(json.dumps(files)), mapping)[doc_id]
    copy = Path(restored["storage_path"])
    assert copy == Path(restored["parsed_path"]) and copy.read_bytes() == body
    assert _input_identity(str(copy), settings.upload_dir) == identity
    for name in images:
        assert (copy.parent / name).read_bytes() == name.encode()
    assert not (copy.parent / "images/unrelated.png").exists()
    # Earlier builds stored the hash inline. Their parked files must still match it.
    inline, legacy = versions.read_file_manifest({"files": files})
    with pytest.raises(ValidationError):
        versions.verify_cached_files("source", inline, {doc_id: doc_id}, [doc], jobs, legacy=legacy)
    docs, jobs = [_doc(copy, restored_id)], [_job(copy, restored_id)]
    versions.verify_cached_files("source", files, mapping, docs, jobs)
    (copy.parent / "images/two.png").unlink()
    with pytest.raises(ValidationError):
        versions.verify_cached_files("source", files, mapping, docs, jobs)


def test_markdown_keeps_literal_filenames_distinct_from_html_urls(root):
    doc_id = uuid4().hex
    raw = root.parent.parent / storage_id(doc_id) / "original.md"
    (raw.parent / "images").mkdir(parents=True)
    raw.write_text(
        "![literal](images/part%20A.png)\n"
        '<img src="images/part%20A.png?size=1&amp;x=2#preview">\n'
        "![windows](images\\two.png)\n![slashes](./images//three.png)\n"
    )
    names = ["images/part%20A.png", "images/part A.png", "images/two.png", "images/three.png"]
    for name in names:
        (raw.parent / name).write_bytes(name.encode())
    doc = _doc(raw, doc_id)
    doc.filename = "drawing.md"
    identity = _input_identity(str(raw), settings.upload_dir)
    assert set(identity["images"].values()) == {hashlib.sha256(name.encode()).hexdigest() for name in names}
    candidate = Path(_snapshot_document_input(doc, uuid4().hex)["path"])
    doc.storage_path = str(candidate)
    files = versions.capture_files(root, "source", [doc], [_job(candidate, doc_id)])
    restored = versions.restore_files(root, "source", files, {doc_id: "copy"})[doc_id]
    for copy in (candidate, Path(restored["storage_path"])):
        assert _input_identity(str(copy), settings.upload_dir) == identity
        assert all((copy.parent / name).read_bytes() == name.encode() for name in names)


def test_missing_html_image_does_not_block_input_verification(root):
    raw = root.parent.parent / "doc" / "original.md"
    raw.parent.mkdir()
    raw.write_text('<img src="figures/nonexistent.png">')
    assert _input_identity(str(raw), settings.upload_dir)["images"] == {}


def test_markdown_never_collects_another_publication_or_unreferenced_files(root):
    source = root.parent.parent
    doc_id, attempt = uuid4().hex, storage_id(uuid4().hex)
    raw = source / storage_id(doc_id) / "original.markdown"
    raw.parent.mkdir()
    for path in ("images/example.jpg", "original.pdf", "version/p.png", f"{attempt}/p.png", "other.assets/p.png"):
        file = raw.parent / path
        file.parent.mkdir(exist_ok=True)
        file.write_bytes(b"private")
    shared = source / "images/shared.png"
    shared.parent.mkdir()
    shared.write_bytes(b"shared")
    legacy = source / "old_chapter.md"
    legacy.write_text("![](images/shared.png)")
    raw.write_text(
        f"![](version/p.png)\n![]({attempt}/p.png)\n![](other.assets/p.png)\n"
        "![](../images/shared.png)\n![](%2e%2e/images/shared.png)\n![](original.pdf)\n"
        "![](..\\images\\shared.png)\n![](version\\p.png)\n"
        '<img src="%2e%2e%5cimages%5cshared.png">\n'
        "![](https://example.invalid/images/example.jpg)\n```md\n![](images/example.jpg)\n```\n"
        "![](images/not-uploaded.png)\n![](cover.png)\n"
    )
    (raw.parent / "cover.png").write_bytes(b"cover")
    docs = [_doc(raw, doc_id), _doc(legacy, "old")]
    files = versions.capture_files(root, "source", docs, [_job(raw, doc_id), _job(legacy, "old")])
    assert versions.seal(root)[0] == raw.stat().st_size + legacy.stat().st_size + len(b"cover")
    copied = root / "documents" / storage_id(doc_id) / "cover.png"
    assert copied.read_bytes() == b"cover"
    copied.write_bytes(b"other")
    with pytest.raises(ValidationError, match="损坏"):
        versions.restore_files(root, "source", files, {doc_id: "new", "old": "copy"})


def test_markdown_rejects_linked_images_before_copying(root):
    doc_id = uuid4().hex
    raw = root.parent.parent / storage_id(doc_id) / "original.md"
    raw.parent.mkdir()
    raw.write_text("![](cover.png)")
    outside = raw.parent.parent / "private.png"
    outside.write_bytes(b"private")
    try:
        (raw.parent / "cover.png").hardlink_to(outside)
    except PermissionError:
        pytest.skip("The filesystem does not permit hard-link creation")
    with pytest.raises(ValidationError, match="链接"):
        versions.capture_files(root, "source", [_doc(raw, doc_id)], [_job(raw, doc_id)])
    assert not (root / "documents" / storage_id(doc_id) / "cover.png").exists()


def test_original_markdown_and_octx_body_are_preserved_without_fake_originals(root):
    raw = root.parent.parent / ".document-candidates" / "doc" / "job" / "readme.md"
    raw.parent.mkdir(parents=True)
    raw.write_bytes(b"# Introduction")
    body = root.parent.parent / "octx-install" / "00000000.md"
    body.parent.mkdir()
    body.write_bytes(b"# Body")
    imported = _doc(body, "octx")
    imported.octx_installation_id = "install"
    fallback = root.parent.parent / "zip_snapshot.md"
    fallback.write_bytes(b"# Imported without original")
    bundle = _doc(fallback, "zip")
    bundle.octx_document_id = "octx-id"
    # An actual original can also be named snapshot.md in an imported bundle.
    original = fallback.with_name("native_snapshot.md")
    original.write_bytes(b"# Actual Markdown upload")
    native = _doc(original, "native")
    native.octx_document_id, native.filename = "native-id", "snapshot.md"
    files = versions.capture_files(root, "source", [_doc(raw), imported, bundle, native], [_job(raw)])
    assert not files["doc"]["markdown_only"] and files["octx"]["markdown_only"] and files["zip"]["markdown_only"]
    assert not files["native"]["markdown_only"]
    mapping = {"doc": "new", "octx": "other", "zip": "copy", "native": "original"}
    result = versions.restore_files(root, "source", files, mapping)
    assert result["doc"]["storage_path"] == result["doc"]["parsed_path"]
    assert Path(result["octx"]["storage_path"]).read_bytes() == body.read_bytes()
    assert not result["octx"]["parsed_path"]
    assert Path(result["zip"]["storage_path"]).read_bytes() == fallback.read_bytes()
    versions.remove_restored_files("source", ["new"])
    versions.remove_restored_files("source", ["new"])
    assert not Path(result["doc"]["storage_path"]).exists()
    assert Path(result["octx"]["storage_path"]).is_file() and raw.is_file() and body.is_file()
    body.unlink()
    other = versions.snapshot_dir("source", "missing")
    other.mkdir()
    with pytest.raises(FileNotFoundError):
        versions.capture_files(other, "source", [imported], [])


def test_seal_covers_engine_bytes_names_and_exclusive_cleanup(root, monkeypatch):
    engine = root / "engine"
    engine.mkdir()
    file = engine / "state"
    file.write_bytes(b"abcd")
    size, digest = versions.seal(root)
    assert size == 4
    versions.verify(root, digest)
    file.write_bytes(b"abce")
    with pytest.raises(ValidationError):
        versions.verify(root, digest)
    file.write_bytes(b"abcd")
    file.rename(file.with_name("renamed"))
    with pytest.raises(ValidationError):
        versions.verify(root, digest)
    neighbor = versions.snapshot_dir("source", "version-b")
    neighbor.mkdir()
    with (neighbor / "in-progress").open("wb") as writer:
        with monkeypatch.context() as m:
            def fail(_path):
                raise PermissionError("busy")

            m.setattr(versions, "remove_path_strict", fail)
            with pytest.raises(PermissionError):
                versions.remove_snapshot("source", "version-a")
        versions.remove_snapshot("source", "version-a")
        versions.remove_snapshot("source", "version-a")
        writer.write(b"active")
    assert not root.exists() and (neighbor / "in-progress").read_bytes() == b"active"


def test_capture_rejects_other_documents_and_missing_parser_assets(root):
    raw = root.parent.parent / "doc_paper.pdf"
    raw.write_bytes(b"doc")
    other = raw.with_name("other_paper.pdf")
    other.write_bytes(b"other")
    with pytest.raises(ValidationError):
        versions.capture_files(root, "source", [_doc(other)], [])
    with pytest.raises(ValidationError):
        versions.capture_files(root, "source", [_doc(raw)], [_job(other)])
    parsed = raw.with_name(raw.name + ".parsed.signature.md")
    parsed.write_text(f"![]({parsed.with_suffix('.assets').name}/images/page.png)")
    (parsed.with_suffix(".assets") / "images").mkdir(parents=True)
    with pytest.raises(ValidationError, match="图片文件"):
        versions.capture_files(root, "source", [_doc(raw)], [_job(parsed)])


def test_seal_rejects_hard_links(root):
    outside = root.parent.parent / "private.txt"
    outside.write_bytes(b"private")
    try:
        (root / "linked").hardlink_to(outside)
    except PermissionError:
        pytest.skip("The filesystem does not permit hard-link creation")
    with pytest.raises(ValidationError):
        versions.seal(root)
    alias = outside.parent / "octx-install" / "00000000.md"
    alias.parent.mkdir()
    alias.hardlink_to(outside)
    imported = _doc(alias)
    imported.octx_installation_id = "install"
    with pytest.raises(ValidationError, match="链接"):
        versions.capture_files(root, "source", [imported], [])
    assert outside.read_bytes() == b"private"


def test_parallel_file_digests_match_serial_for_empty_tiny_and_multiblock_files(root):
    expected = {}
    docs = []
    for index, size in enumerate((0, 1, 1024 * 1024 - 1, 1024 * 1024, 2 * 1024 * 1024 + 1)):
        doc_id = f"item-{index}"
        raw = root.parent.parent / f"{doc_id}_原件.pdf"
        payload = bytes([index]) * size
        raw.write_bytes(payload)
        expected[doc_id] = hashlib.sha256(payload).hexdigest()
        docs.append(_doc(raw, doc_id))
    files = versions.capture_files(root, "source", docs, [])
    assert {key: item["sha256"] for key, item in files.items()} == expected
    assert versions.seal(root) == versions._tree(root)

    mapping = {key: f"copy-{key}" for key in files}
    restored = versions.restore_files(root, "source", files, mapping)
    copies = [_doc(Path(record["storage_path"]), mapping[key]) for key, record in restored.items()]
    versions.verify_cached_files("source", files, mapping, copies, [])
    with Path(copies[-1].storage_path).open("r+b") as stream:
        stream.seek(-1, 2)
        stream.write(b"!")
    with pytest.raises(ValidationError, match="已损坏"):
        versions.verify_cached_files("source", files, mapping, copies, [])


def test_failed_parallel_save_waits_for_another_writer_before_cleanup(root, monkeypatch):
    docs = []
    for index in range(versions._WORKERS):
        raw = root.parent.parent / f"{index}_document.pdf"
        raw.write_bytes(b"payload")
        docs.append(_doc(raw, str(index)))
    writing = Barrier(2, timeout=15)
    completed = Event()
    copy = versions._file

    def fail_one(path, destination):
        if path.name.startswith("0_"):
            writing.wait()
            raise PermissionError("write failed")
        if path.name.startswith("1_"):
            writing.wait()
            result = copy(path, destination)
            completed.set()
            return result
        return copy(path, destination)

    monkeypatch.setattr(versions, "_file", fail_one)
    with pytest.raises(PermissionError, match="write failed"):
        versions.capture_files(root, "source", docs, [])
    assert completed.is_set()
    versions.remove_snapshot("source", "version-a")
    assert not root.exists()


def test_legacy_publication_keeps_its_cache_but_never_guesses_between_versions(root):
    raw = root.parent.parent / "doc_guide.pdf"
    raw.write_bytes(b"file")
    parsed = raw.with_name(raw.name + ".parsed.test.md")
    parsed.write_text("# parsed")
    document = _doc(raw)
    files = versions.capture_files(root, "source", [document], [])
    assert files["doc"]["parsed"] == parsed.name
    document.published_operation_id = None
    versions.verify_cached_files("source", files, {"doc": "doc"}, [document], [])
    raw.with_name(raw.name + ".parsed.other.md").write_text("# stale")
    with pytest.raises(ValidationError, match="多个解析结果"):
        versions.verify_cached_files("source", files, {"doc": "doc"}, [document], [])


def test_no_path_escape_from_database_identifiers_or_manifest(root):
    for unsafe in ("", "..", "../other", r"..\other", "C:other", ".versions", "nul"):
        with pytest.raises(ValidationError):
            versions.remove_snapshot("source", unsafe)
    with pytest.raises(ValidationError):
        versions.capture_files(root, "wrong", [], [])
    with pytest.raises(ValidationError):
        versions.restore_files(root, "source", {"doc": {"name": "../outside"}}, {"doc": "new"})
    assert root.is_dir()
