"""Keep the chunk's identity separate from the source of a figure legend."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable
from zleap.sag.db.models import SourceChunk

from sag_api.parsing.image_captions import FigureCaption, image_captions
from sag_api.sag import RetrievedSection
from sag_api.sag.content_reader import ContentReader
from sag_api.sag.image_vectors import ImageSearchHit
from sag_api.services import image_evidence
from sag_api.services.document_image_artifacts import DocumentImageArtifacts

_ASSETS = "test book.assets"
_IMAGE = "![](test%20book.assets/images/chapter/panel_1.png)"
_TITLE = "图 2-1 两类样品"
_GROUP = f"{_IMAGE}\n(a)\n{_TITLE}"


def test_adjacent_images_cannot_borrow_the_same_marker_or_preceding_caption():
    def read(markdown):
        return image_captions(markdown, _ASSETS, "chapter/panel_1.png")

    other = _IMAGE.replace("panel_1", "panel_2")
    unrelated = _IMAGE.replace("test%20book", "different")
    assert read(f"{_IMAGE}\n(a)\n{unrelated}\n{_TITLE}\n(a) 蓝色样品") == [FigureCaption()]
    assert read(f"{other} {_GROUP}\n(a) 蓝色样品") == [FigureCaption()]
    assert read(f"{other}\n{_TITLE}\n\n\n{_IMAGE}") == [FigureCaption()]
    assert read(f"{_TITLE}\n\n\n{_IMAGE}") == [FigureCaption(_TITLE)]


@pytest.fixture
def lookup(monkeypatch):
    source = SimpleNamespace(id="kb", sag_source_config_id="cfg", name="Knowledge")
    doc = SimpleNamespace(id="doc", source_id=source.id, sag_source_id="pub", filename="book.pdf")
    hit = ImageSearchHit(
        id="image", source_id=source.id, document_id=doc.id, publication_id=doc.sag_source_id,
        image_url="/image", caption="", heading="", score=0.8, assets_dir=_ASSETS, image_path="chapter/panel_1.png",
    )
    monkeypatch.setattr(image_evidence, "_published_documents", AsyncMock(return_value={doc.id: doc}))
    artifact = AsyncMock(return_value=DocumentImageArtifacts())
    monkeypatch.setattr(image_evidence, "resolve_document_image_artifacts", artifact)
    manager = SimpleNamespace(image_reference_chunks=AsyncMock(return_value=[]))

    async def resolve(*sections):
        item, = await image_evidence.resolve_image_evidence(manager, [source], [hit], list(sections), upload_dir="")
        return item

    return manager, artifact, resolve


async def test_full_path_precedes_filename_limit_and_raw_completes_chunk(lookup):
    manager, artifact, resolve = lookup
    database = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with database.begin() as connection:
            await connection.execute(CreateTable(SourceChunk.__table__))
        sessions = async_sessionmaker(database)
        async with sessions() as session:
            for rank in range(15):
                body = _IMAGE if rank in (0, 14) else _IMAGE.replace("test%20book", f"other{rank}")
                session.add(SourceChunk(
                    id=f"chunk-{rank}", data_source_id="cfg", source_type="ARTICLE", rank=rank,
                    source_id="inactive" if rank == 0 else "pub",
                    content=body, raw_content=f"{body}\n{_TITLE}\n原文说明",
                ))
            await session.commit()
        access = SimpleNamespace(
            ensure_read_runtime=AsyncMock(), relational_session_factory=AsyncMock(return_value=sessions),
        )
        manager.image_reference_chunks = ContentReader(access).image_reference_chunks
        item = await resolve()
        assert item.status == "chunk" and item.section.chunk_id == "chunk-14"
        assert item.caption == FigureCaption(_TITLE) and item.caption_source == "raw"
        assert "原文说明" in item.section.content
        artifact.assert_not_awaited()
    finally:
        await database.dispose()


@pytest.mark.parametrize("body", [_IMAGE, _GROUP])
async def test_published_legend_can_complete_title_or_panel_without_changing_existing_section(lookup, body):
    manager, artifact, resolve = lookup
    section = RetrievedSection(chunk_id="original", source_config_id="cfg", source_id="pub", content=body, score=0.75)
    legend = "(a) 蓝色样品；(b) " + "说明" * 75 + "；(c) " + "注释" * 75
    artifact.return_value = DocumentImageArtifacts(_GROUP + "\n" * 20 + legend, None, _ASSETS, True, "parsed")
    item = await resolve(section)
    manager.image_reference_chunks.assert_awaited_once()
    assert item.status == "chunk" and item.section is section
    assert item.caption == FigureCaption(_TITLE, "(a) 蓝色样品") and item.caption_source == "artifact"


async def test_ambiguous_references_and_conflicting_panel_cannot_be_confirmed(lookup):
    manager, artifact, resolve = lookup
    first = RetrievedSection(chunk_id="one", source_config_id="cfg", source_id="pub", content=_GROUP)
    second = first.model_copy(update={"chunk_id": "two"})
    item = await resolve(first, second)
    assert item.status == "ambiguous" and item.section is None and not item.caption.title
    manager.image_reference_chunks.assert_not_awaited()
    artifact.assert_not_awaited()

    conflicting = f"{_IMAGE}\n(b)\n{_TITLE}\n(b) 黄色样品"
    artifact.return_value = DocumentImageArtifacts(conflicting, None, _ASSETS, True, "parsed")
    item = await resolve(first)
    assert item.status == "ambiguous" and item.caption_source is None
    assert not item.caption.panel and not item.caption.title


@pytest.mark.parametrize("unavailable", [True, False])
async def test_wrong_or_unavailable_artifact_leaves_exact_reference_intact(lookup, unavailable):
    _, artifact, resolve = lookup
    section = RetrievedSection(chunk_id="original", source_config_id="cfg", source_id="pub", content=_IMAGE)
    if unavailable:
        artifact.side_effect = OSError("unavailable")
    else:
        artifact.return_value = DocumentImageArtifacts(_GROUP, None, "different.assets", True, "parsed")
    item = await resolve(section)
    assert item.status == "chunk" and item.section is section
    assert not item.caption.title and item.caption_source is None
