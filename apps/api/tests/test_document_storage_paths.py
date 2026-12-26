"""Upload names are metadata. Local image references stay relative to their own publication."""

import builtins
import errno
import io
import os
import sqlite3
from base64 import b32decode
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from sag_api.core.attachments import attachment_file_path, attachment_path
from sag_api.core.config import Settings, settings
from sag_api.core.paths import long_path, storage_id
from sag_api.db.base import Base
from sag_api.db.models import Source
from sag_api.parsing import service
from sag_api.parsing.document_paths import original_name, parser_cache_path
from sag_api.parsing.mineru_artifacts import MinerUResult, resolve_source_asset_image
from sag_api.sag import source_version, source_version_images
from sag_api.sag.image_vectors import prepare_image_index, restored_image_inputs
from sag_api.services import document_service, source_version_files
from sag_api.services.deletion_cleanup import remove_document_upload_prefix_files
from tests.test_image_vectors import _make_png


def test_attachment_ids_cannot_escape_the_directory_or_read_a_hard_link(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    image_id = uuid4().hex + ".png"
    external = tmp_path / image_id
    external.write_bytes(b"private")
    assert attachment_path("../" + image_id) is None
    assert not (tmp_path / "attachments").exists()
    with pytest.raises(ValueError):
        attachment_file_path("../" + image_id)
    linked = Path(attachment_file_path(image_id))
    try:
        linked.hardlink_to(external)
    except PermissionError:
        pytest.skip("The filesystem does not permit hard-link creation")
    assert attachment_path(image_id) is None


@pytest.mark.parametrize(("name", "provider"), [(".pdf", "mineru"), (".md", "original")])
def test_extension_only_upload_keeps_its_parser(name, provider):
    from sag_api.api.v1.documents import _check_extension, _upload_filename

    config = Settings(
        _env_file=None, document_parser="mineru", mineru_provider="self_hosted", mineru_base_url="https://example.invalid",
    )
    _check_extension(_upload_filename(name))
    assert service.document_parser_identity(original_name(name), config)["provider"] == provider


def test_base32_storage_id_keeps_all_uuid_bits_and_has_only_one_spelling():
    value = uuid4()
    name = storage_id(value.hex)
    assert len(name) == 26 and set(name) <= set("abcdefghijklmnopqrstuvwxyz234567")
    assert b32decode(name.upper() + "======") == value.bytes
    assert storage_id(str(value).upper()) == storage_id(name) == name
    # The final bits must survive shortening, including leading zero bytes.
    assert storage_id("0" * 32) == "a" * 26
    assert storage_id("0" * 31 + "1") == "a" * 25 + "e"


async def test_private_uploads_attempts_and_snapshots_preserve_originals_and_relative_links(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    config = Settings(
        _env_file=None, document_parser="mineru", mineru_provider="302",
        mineru_api_key="test", mineru_base_url="https://example.invalid",
    )
    png = _make_png(180, 120)
    result = MinerUResult("# Guide\n\n![](images/page.png)", {"images/page.png": png})
    client = AsyncMock()
    client.parse_result.return_value = result
    monkeypatch.setattr(service, "MinerUClient", lambda _: client)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            source = Source(name="Manual", sag_source_config_id=uuid4().hex)
            session.add(source)
            await session.commit()

            async def upload(name, data):
                doc, job = await document_service.create_document_from_upload(
                    session, source, filename=name, content_type="application/octet-stream", data=data,
                    upload_dir=settings.upload_dir, job_queue=AsyncMock(),
                )
                assert doc.filename == name
                assert Path(doc.storage_path).parent == tmp_path / storage_id(source.id) / storage_id(doc.id)
                assert long_path(doc.storage_path).read_bytes() == data
                return doc, job

            filename = "手册 （修订版）" * 36 + ".PDF"
            doc, job = await upload(filename, b"%PDF-first")
            peer, _ = await upload(filename, b"%PDF-second")
            raw = Path(doc.storage_path)
            assert raw.name == "original.pdf" and doc.id != peer.id
            parsed = Path((await service.prepare_document(str(raw), config)).path)
            signature = service.document_parser_identity(str(raw), config)["signature"]
            assert parsed == Path(parser_cache_path(str(raw), signature))
            assert parsed.name.startswith("parsed.") and len(parsed.name) == 26
            assert (await service.prepare_document(str(raw), config)).cached
            assert parser_cache_path(str(raw), "another-parser") != str(parsed)
            assets = parsed.with_suffix(".assets")
            assert f"({assets.name}/images/page.png)" in long_path(parsed).read_text(encoding="utf-8")
            assert long_path(assets / "images/page.png").read_bytes() == png
            attempt = uuid4().hex
            copied = document_service._snapshot_document_input(doc, attempt)
            assert Path(copied["path"]) == raw.parent / storage_id(attempt) / raw.name
            assert long_path(copied["path"]).read_bytes() == b"%PDF-first"
            assert not long_path(parser_cache_path(copied["path"], signature)).exists()

            doc.published_operation_id = "published"
            job.payload = {
                "process_request": {"context": {"operation_id": "published"}},
                "parsed_artifact": {"path": str(parsed)},
            }
            snapshot_id = uuid4().hex
            root = source_version_files.snapshot_dir(source.id, snapshot_id)
            assert root == tmp_path / storage_id(source.id) / ".versions" / storage_id(snapshot_id)
            long_path(root).mkdir(parents=True)
            inventory = source_version_files.capture_files(root, source.id, [doc], [job])
            assert long_path(root / "documents" / storage_id(doc.id) / raw.name).is_file()
            _, digest = source_version_files.seal(root)
            remove_document_upload_prefix_files(str(tmp_path), source.id, doc.id)
            assert not long_path(raw.parent).exists()
            assert long_path(peer.storage_path).read_bytes() == b"%PDF-second"
            source_version_files.verify(root, digest)
            new_id = uuid4().hex
            restored = source_version_files.restore_files(root, source.id, inventory, {doc.id: new_id})[doc.id]
            restored_md = Path(restored["parsed_path"])
            assert restored_md.parent == tmp_path / storage_id(source.id) / storage_id(new_id) / "version"
            assert long_path(restored_md.with_suffix(".assets") / "images/page.png").read_bytes() == png
            assert long_path(restored["storage_path"]).read_bytes() == b"%PDF-first"

            original = b"# Source\r\n![](images/page.png)\r\n"
            native, _ = await upload("原始文档" * 60 + ".md", original)
            md = Path(native.storage_path)
            assert md.name == "original.md"
            assert (await service.prepare_document(str(md), config)).path == str(md)
            long_path(md.parent / "images").mkdir()
            long_path(md.parent / "images/page.png").write_bytes(png)
            second = Path(document_service._snapshot_document_input(native, uuid4().hex)["path"])
            assert long_path(second).read_bytes() == original
            assert long_path(second.parent / "images/page.png").read_bytes() == png
    finally:
        await engine.dispose()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended path I/O")
def test_restored_image_scan_does_not_require_system_long_path_opt_in(tmp_path, monkeypatch):
    """Even on an opted-in machine, reject unprefixed calls for long paths in this fixture."""
    source, doc = uuid4().hex, uuid4().hex
    upload = tmp_path / ("深" * 100) / ("层" * 100)
    config = Settings(_env_file=None, data_dir=str(tmp_path / "db"), upload_dir=str(upload))
    raw = upload / storage_id(source) / storage_id(doc) / "original.pdf"
    parsed = Path(parser_cache_path(str(raw), "mineru"))
    assets = parsed.with_suffix(".assets")
    png = _make_png(200, 160)
    image = assets / "images" / "page.png"
    assert len(str(parsed)) >= 260

    def guarded(function):
        def check(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and str(path).startswith(str(tmp_path)) and len(str(path)) >= 260:
                raise FileNotFoundError(errno.ENOENT, "Simulated MAX_PATH limit", str(path))
            return function(path, *args, **kwargs)

        return check

    with monkeypatch.context() as guard:
        for module, name in ((os, "stat"), (os, "lstat"), (io, "open"), (builtins, "open"), (os.path, "isfile")):
            guard.setattr(module, name, guarded(getattr(module, name)))
        markdown = service._store_mineru_assets(str(parsed), "![](images/page.png)", {"images/page.png": png})
        service._write_markdown(str(parsed), markdown)
        assert not image.is_file() and long_path(image).is_file()
        inputs = restored_image_inputs(config, source, doc, "pub", parsed, object())
        plan = prepare_image_index(**inputs)
        assert plan.scan.complete and len(plan.fingerprints) == 1
        candidate, = plan.scan.candidates
        assert candidate.read_bytes() == png and candidate.image_url.endswith("/page.png?publication=pub")
        assert resolve_source_asset_image(
            str(upload), source, assets.name, "page.png", published_parent=parsed.parent,
        ) == str(image)
        long_path(image).unlink()
        assert not prepare_image_index(**inputs).scan.complete


async def test_deep_snapshot_sqlite_paths_keep_graph_and_vector_cache_read_only(tmp_path):
    # Cross MAX_PATH without exceeding SQLite's byte limit on Unix.
    root = tmp_path / ("a" * 120) / ("b" * 120) / "快照 100% #1"
    engine = root / "engine"
    long_path(engine).mkdir(parents=True)
    for path in (engine / "graph.sqlite3", root / "image-vectors.sqlite3"):
        assert len(str(path)) >= 260
        with closing(sqlite3.connect(long_path(path))) as db:
            db.execute("CREATE TABLE review AS SELECT 42 AS value")
            db.commit()

    async with source_version._open_archive(engine) as graph:
        assert await graph.execute_fetchall("SELECT value FROM review") == [(42,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            await graph.execute("DELETE FROM review")
    with source_version_images._read_cache(root / "image-vectors.sqlite3") as cache:
        assert cache.execute("SELECT value FROM review").fetchall() == [(42,)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            cache.execute("DELETE FROM review")
