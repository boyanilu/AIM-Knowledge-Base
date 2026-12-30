from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.db.base import Base
from sag_api.db.models import Document, Job, Source
from sag_api.enums import DocumentStatus, JobStatus, JobType
from sag_api.services.document_image_artifacts import (
    DocumentImageArtifacts,
    image_checkpoint_matches,
    resolve_document_image_artifacts,
)
from sag_api.services.document_service import published_asset_image


@pytest.fixture
async def publication(tmp_path):
    db = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with db.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with async_sessionmaker(db, expire_on_commit=False)() as session:
            source = Source(id="source", name="Manual", sag_source_config_id="config")
            raw = tmp_path / source.id / "doc_guide.pdf"
            raw.parent.mkdir()
            raw.write_bytes(b"%PDF")
            doc = Document(
                id="doc", source_id=source.id, filename="guide.pdf", storage_path=str(raw),
                status=DocumentStatus.EXTRACTING, sag_source_id="article", published_operation_id="current",
            )
            session.add_all([source, doc])
            await session.commit()
            manager = SimpleNamespace(get_document_markdown=AsyncMock(return_value="# Truncated"))

            async def resolve():
                return await resolve_document_image_artifacts(session, manager, source, doc, upload_dir=str(tmp_path))

            async def download(assets: str, publication_id="article"):
                return await published_asset_image(
                    session, source, publication_id, assets, "figure.jpg",
                    upload_dir=str(tmp_path), engine_manager=manager,
                )

            yield session, doc, raw, manager.get_document_markdown, resolve, download
    finally:
        await db.dispose()


def _job(parsed, *, operation="current", content=None, source="source", article="article"):
    request = {"context": {"operation_id": operation}}
    if content is not None:
        request["context"]["request_digest"] = hashlib.sha256(content.encode()).hexdigest()
        request["source"] = {
            "descriptor": {"source_id": article, "data_source_id": "config"},
            "content": content,
        }
    payload = {"process_request": request}
    if parsed:
        payload["parsed_artifact"] = {"path": str(parsed)}
    return Job(
        type=JobType.PROCESS_DOCUMENT, status=JobStatus.SUCCEEDED,
        source_id=source, document_id="doc", payload=payload,
    )


def _sidecar(path: Path):
    assets = path.with_suffix(".assets")
    image = assets / "images" / "figure.jpg"
    image.parent.mkdir(parents=True)
    image.write_bytes(b"IMAGE")
    markdown = f"![图]({assets.name}/images/figure.jpg)\n"
    path.write_bytes(markdown.encode())
    return markdown, assets.name, str(image)


async def test_restored_native_markdown_reports_no_formula_images(publication, tmp_path, monkeypatch):
    from sag_api.core.errors import NotFoundError
    from sag_api.sag.dto import ChunkInfo
    from sag_api.services import citation_preview

    session, doc, raw, _, resolve, _ = publication
    native = raw.parent / doc.id / "version" / "original.md"
    native.parent.mkdir(parents=True)
    native.write_text("$$x$$")
    doc.filename, doc.storage_path = "guide.md", str(native)
    session.add(_job(native))
    await session.commit()
    assert (await resolve()).native_markdown
    source = await session.get(Source, doc.source_id)
    chunk = ChunkInfo(chunk_id="part", publication_id=doc.sag_source_id, content="$$x$$")
    monkeypatch.setattr(citation_preview, "get_published_chunk", AsyncMock(return_value=chunk))
    monkeypatch.setattr(citation_preview.settings, "upload_dir", str(tmp_path))
    with pytest.raises(NotFoundError, match="该文档没有公式原图"):
        await citation_preview.read_formula_image(session, source, SimpleNamespace(), "part", 1)


def _image_job(raw, parsed, markdown):
    job = _job(parsed, content=markdown)
    job.id = "owner"
    job.status = JobStatus.RUNNING
    job.payload["control_revision"] = 1
    job.payload["process_request"]["source"]["original_file"] = {"path": str(raw)}
    job.image_checkpoint = {
        "version": 1, "phase": "image_indexing", "job_id": job.id, "document_id": job.document_id,
        "source_id": job.source_id, "operation_id": "current", "publication_id": "article", "control_revision": 1,
    }
    return job


@pytest.mark.parametrize("status", list(JobStatus))
async def test_published_image_checkpoint_keeps_old_artifacts_readable_during_reprocessing(publication, status):
    session, doc, raw, get_sag, resolve, download = publication
    parsed = Path(f"{raw}.parsed.v1.md")
    markdown, assets, image = _sidecar(parsed)
    job = _image_job(raw, parsed, markdown)
    job.status = status
    if status == JobStatus.SUCCEEDED:
        job.image_checkpoint["phase"] = "completed"
    doc.control_revision += 1
    candidate = _job(None, operation="pending", content="# Pending", article="unpublished")
    candidate.status = JobStatus.RUNNING
    session.add_all([job, candidate])
    await session.commit()
    raw.unlink()

    assert image_checkpoint_matches(doc, job)
    assert await resolve() == DocumentImageArtifacts(markdown, parsed.parent, assets, True, "parsed")
    assert await download(assets) == image
    assert await download(assets, "unpublished") is None
    get_sag.assert_not_awaited()


@pytest.mark.parametrize("invalid", [
    "missing", "version", "phase", "job_id", "document_id", "source_id", "operation_id", "publication_id",
    "control_revision", "boolean_revision", "config", "original",
])
async def test_unconfirmed_image_checkpoint_never_authorizes_an_artifact(publication, invalid):
    session, doc, raw, get_sag, resolve, download = publication
    parsed = Path(f"{raw}.parsed.v1.md")
    markdown, assets, _ = _sidecar(parsed)
    job = _image_job(raw, parsed, markdown)
    request_source = job.payload["process_request"]["source"]
    if invalid == "missing":
        job.image_checkpoint = None
    elif invalid == "config":
        request_source["descriptor"]["data_source_id"] = "another"
    elif invalid == "original":
        request_source["original_file"]["path"] = str(raw.with_name("other.pdf"))
    elif invalid in {"control_revision", "boolean_revision"}:
        job.payload["control_revision"] = 2 if invalid == "control_revision" else True
    else:
        job.image_checkpoint[invalid] = {"version": True, "phase": "pending"}.get(invalid, "another")
    session.add(job)
    await session.commit()

    if invalid not in {"config", "original"}:
        assert not image_checkpoint_matches(doc, job)
    assert await resolve() == DocumentImageArtifacts()
    assert await download(assets) is None
    get_sag.assert_not_awaited()


@pytest.mark.parametrize(("suffix", "content", "accepted"), [
    (".txt", "A plain text document.", True),
    (".txt", "![img](peer.assets/images/figure.jpg)", False),
    (".pdf", "Not a plain text upload.", False),
])
async def test_unconverted_text_uses_only_the_bound_request_and_never_a_sidecar(publication, suffix, content, accepted):
    session, doc, raw, get_sag, resolve, download = publication
    path = raw.with_suffix(suffix)
    doc.storage_path = str(path)
    session.add(_image_job(path, path, content))
    await session.commit()

    result = await resolve()
    if accepted:
        assert result == DocumentImageArtifacts(content, path.parent, None, True, "operation")
    else:
        assert result == DocumentImageArtifacts()
    assert await download("peer.assets") is None
    get_sag.assert_not_awaited()


async def test_image_checkpoint_without_cache_or_request_body_cannot_certify_zero_images(publication):
    session, _, raw, get_sag, resolve, _ = publication
    job = _image_job(raw, Path(f"{raw}.parsed.v1.md"), "# Lost")
    del job.payload["process_request"]["source"]["content"]
    session.add(job)
    await session.commit()
    assert await resolve() == DocumentImageArtifacts()
    get_sag.assert_not_awaited()


@pytest.mark.parametrize("layout", ["upload", "retry", "bundle", "snapshot"])
async def test_published_cache_is_shared_by_index_and_image_route(publication, layout):
    session, doc, raw, get_sag, resolve, download = publication
    root = raw.parent
    if layout in {"retry", "snapshot"}:
        job = "version" if layout == "snapshot" else "job"
        raw = root / ".document-candidates" / doc.id / job / "guide.pdf"
        raw.parent.mkdir(parents=True)
        raw.write_bytes(b"%PDF")
        doc.storage_path = str(raw)
    parsed = Path(f"{raw}.parsed.v1.md")
    if layout == "bundle":
        parsed = root / doc.id / "imported.parsed.v1.md"
    elif layout == "snapshot":
        parsed = raw.parent / "old-doc_guide.pdf.parsed.v1.md"
    markdown, assets, image = _sidecar(parsed)
    session.add(_job(parsed))
    # A newer attempt can have a perfectly readable cache and the exact same basename.
    pending = root / ".document-candidates" / doc.id / "pending" / parsed.name
    _sidecar(pending)
    session.add(_job(pending, operation="pending"))
    await session.commit()

    assert await resolve() == DocumentImageArtifacts(markdown, parsed.parent, assets, True, "parsed")
    assert await download(assets) == image
    assert await download(assets, None) == (image if layout == "upload" else None)
    assert await download("another.parsed.v1.assets") is None
    get_sag.assert_not_awaited()


@pytest.mark.parametrize("missing", [True, False])
async def test_missing_or_replaced_cache_recovers_bound_request_content(publication, missing):
    session, _, raw, get_sag, resolve, download = publication
    parsed = Path(f"{raw}.parsed.v1.md")
    markdown, assets, image = _sidecar(parsed)
    session.add(_job(parsed, content=markdown))
    await session.commit()
    if missing:
        parsed.unlink()
    else:
        parsed.write_bytes(b"# Not this publication")

    assert await resolve() == DocumentImageArtifacts(markdown, raw.parent, assets, True, "operation")
    assert await download(assets) == image
    get_sag.assert_not_awaited()


async def test_empty_restored_cache_cannot_authorize_replacing_prior_images(publication):
    session, _, raw, get_sag, resolve, download = publication
    parsed = Path(f"{raw}.parsed.v1.md")
    markdown, assets, image = _sidecar(parsed)
    parsed.write_bytes(b"\n")
    session.add(_job(parsed))
    await session.commit()

    assert not (await resolve()).complete
    get_sag.return_value = markdown
    assert await resolve() == DocumentImageArtifacts(markdown, raw.parent, assets, False, "published")
    assert await download(assets) == image


async def test_lookup_never_flushes_a_candidate_as_the_published_document(publication):
    session, doc, raw, get_sag, resolve, download = publication
    parsed = Path(f"{raw}.parsed.v1.md")
    _, assets, image = _sidecar(parsed)
    session.add(_job(parsed))
    await session.commit()
    doc.sag_source_id = "unpublished"

    assert await resolve() == DocumentImageArtifacts()
    assert await download(assets) == image
    assert await download(assets, doc.sag_source_id) is None
    assert doc in session.dirty
    get_sag.assert_not_awaited()


async def test_legacy_never_guesses_between_parser_versions(publication):
    session, doc, raw, get_sag, resolve, download = publication
    doc.published_operation_id = None
    await session.commit()
    assert await resolve() == DocumentImageArtifacts("# Truncated", raw.parent, None, True, "published")
    parsed = Path(f"{raw}.parsed.v1.md")
    markdown, assets, image = _sidecar(parsed)
    assert await resolve() == DocumentImageArtifacts(markdown, raw.parent, assets, True, "legacy")
    assert await download(assets, None) == image

    _, other, _ = _sidecar(Path(f"{raw}.parsed.v2.md"))
    assert not (await resolve()).complete
    assert await download(assets) is None
    get_sag.return_value = markdown
    assert await resolve() == DocumentImageArtifacts(markdown, raw.parent, assets, False, "published")
    assert await download(assets) == image
    assert await download(other) is None
    get_sag.return_value = f"![]({other.replace('doc_', 'peer_')}/images/figure.jpg)"
    assert await resolve() == DocumentImageArtifacts()


async def test_single_cache_owned_by_another_attempt_is_not_legacy_evidence(publication):
    session, _, raw, get_sag, resolve, download = publication
    parsed = Path(f"{raw}.parsed.v1.md")
    markdown, assets, _ = _sidecar(parsed)
    job = _job(parsed, operation="unpublished")
    job.status = JobStatus.FAILED
    session.add(job)
    await session.commit()
    get_sag.return_value = markdown

    assert await resolve() == DocumentImageArtifacts()
    assert await download(assets) is None
    get_sag.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["duplicate", "article", "source", "candidate", "peer", "outside", "link"])
async def test_invalid_owner_fails_closed_even_when_sag_has_images(publication, invalid):
    session, _, raw, get_sag, resolve, download = publication
    parsed = Path(f"{raw}.parsed.v1.md")
    if invalid == "candidate":
        parsed = raw.parent / ".document-candidates" / "doc" / "other" / parsed.name
    elif invalid == "peer":
        parsed = parsed.with_name("peer_guide.pdf.parsed.v1.md")
    elif invalid == "outside":
        parsed = raw.parent.parent / "another-source" / parsed.name
    markdown, assets, _ = _sidecar(parsed)
    if invalid == "link":
        try:
            parsed.with_name("peer.md").hardlink_to(parsed)
        except PermissionError:
            pytest.skip("The filesystem does not permit hard-link creation")
    if invalid == "duplicate":
        session.add(_job(parsed))
    session.add(_job(
        parsed, content=markdown, source="peer" if invalid == "source" else "source",
        article="peer" if invalid == "article" else "article",
    ))
    await session.commit()
    get_sag.return_value = markdown
    assert await resolve() == DocumentImageArtifacts()
    assert await download(assets) is None
    get_sag.assert_not_awaited()
