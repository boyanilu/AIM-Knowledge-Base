"""Keep the chunk's identity separate from the source of a figure legend."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aimlab.sag.db.models import SAGDataSourceManifest, SAGSourceManifest, SourceChunk
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateTable

from sag_api.parsing.image_captions import FigureCaption, image_captions
from sag_api.parsing.mineru_artifacts import (
    iter_api_image_references,
    iter_asset_image_references,
    parse_source_asset_url,
    rewrite_api_image_links,
    source_asset_url,
)
from sag_api.sag import RetrievedSection
from sag_api.sag.content_reader import ContentReader, ImageReferenceChunks
from sag_api.sag.dto import ChunkInfo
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
    manager = SimpleNamespace(
        image_reference_chunks=AsyncMock(return_value=ImageReferenceChunks([], True)), source=source, doc=doc, hit=hit,
    )

    async def resolve(*sections, **kwargs):
        item, = await image_evidence.resolve_image_evidence(
            manager, [source], [manager.hit], list(sections), upload_dir="", **kwargs,
        )
        return item

    return manager, artifact, resolve


@pytest.fixture
async def chunk_store(lookup):
    manager, _, _ = lookup
    database = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with database.begin() as connection:
            for model in (SourceChunk, SAGDataSourceManifest, SAGSourceManifest):
                await connection.execute(CreateTable(model.__table__))
        sessions = async_sessionmaker(database)
        access = SimpleNamespace(
            ensure_read_runtime=AsyncMock(), relational_session_factory=AsyncMock(return_value=sessions),
        )
        manager.image_reference_chunks = ContentReader(access).image_reference_chunks
        async with sessions() as session:
            yield session
    finally:
        await database.dispose()


def _row(rank, content, raw="", publication="pub"):
    return SourceChunk(
        id=f"chunk-{rank}", data_source_id="cfg", source_type="ARTICLE", rank=rank,
        source_id=publication, content=content, raw_content=raw,
    )


async def test_full_path_precedes_filename_limit_and_raw_completes_chunk(lookup, chunk_store):
    _, artifact, resolve = lookup
    for rank in range(15):
        body = _IMAGE if rank in (0, 14) else _IMAGE.replace("test%20book", f"other{rank}")
        chunk_store.add(_row(rank, body, f"{body}\n{_TITLE}\n原文说明", "inactive" if rank == 0 else "pub"))
    await chunk_store.commit()
    item = await resolve()
    assert item.status == "chunk" and item.section.chunk_id == "chunk-14"
    assert item.caption == FigureCaption(_TITLE) and item.caption_source == "raw"
    assert "原文说明" in item.section.content
    artifact.assert_not_awaited()


async def test_reference_bound_never_declares_uniqueness_on_unread_rows(lookup, chunk_store):
    manager, _, resolve = lookup
    chunk_store.add_all([_row(i, _IMAGE.replace("chapter", f"other{i}")) for i in range(63)])
    chunk_store.add(_row(100, _IMAGE + "\n" + _TITLE))
    await chunk_store.commit()
    assert (await resolve()).section.chunk_id == "chunk-100"

    chunk_store.add(_row(63, _IMAGE.replace("chapter", "wrong")))
    await chunk_store.commit()
    page = await manager.image_reference_chunks(
        "cfg", "pub", [f"{_ASSETS}/images/{manager.hit.image_path}"], source=manager.source,
    )
    assert not page.complete and len(page.chunks) == 64 and page.chunks[0].chunk_id == "chunk-100"
    item = await resolve()
    assert item.status == "incomplete" and not item.section and item.reason == "reference_limit"
    assert not image_evidence.snapshot_image_locations([item], [manager.source])

    chunk_store.add(_row(101, "清洗后无图", _IMAGE))
    await chunk_store.commit()
    item = await resolve()
    assert item.status == "ambiguous" and not item.section


@pytest.mark.parametrize("body", [
    "![](test%20book.assets/images/chapter/panel+1%20a.png)",
    '<img src="test book.assets/images/chapter/panel&#43;1 a.png">',
])
async def test_partially_escaped_and_html_raw_only_references(lookup, chunk_store, body):
    manager, _, resolve = lookup
    manager.hit = replace(manager.hit, image_path="chapter/panel+1 a.png")
    chunk_store.add(_row(1, "正文", body + "\n" + _TITLE))
    await chunk_store.commit()
    item = await resolve()
    assert item.status == "chunk" and item.caption_source == "raw" and body in item.section.content
    assert item.caption.title == _TITLE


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


async def test_multiple_chunks_revoke_location_but_panel_disagreement_only_revokes_panel(lookup):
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
    assert item.status == "chunk" and item.section is first and item.reason == "caption_conflict"
    assert not item.caption.panel and not item.caption.marker and item.caption.title == _TITLE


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


async def test_even_a_complete_ranked_caption_needs_the_publication_check(lookup):
    manager, artifact, resolve = lookup
    section = RetrievedSection(
        chunk_id="ranked", source_config_id="cfg", source_id="pub", content=f"{_IMAGE}\n{_TITLE}",
    )
    raw = ChunkInfo(chunk_id="another", publication_id="pub", content="原文", raw_content=_IMAGE)
    manager.image_reference_chunks.return_value = ImageReferenceChunks([raw], True)
    item = await resolve(section)
    assert item.status == "ambiguous" and not item.section
    artifact.assert_not_awaited()
    manager.image_reference_chunks.side_effect = OSError("private")
    artifact.return_value = DocumentImageArtifacts(_GROUP, None, _ASSETS, True, "parsed")
    item = await resolve(section)
    assert item.status == "unavailable" and item.caption.title == _TITLE and item.section is None
    record, = image_evidence.image_source_records([item], [manager.source])
    assert record["chunk_id"] is None and "citation" not in record


async def test_same_block_conflict_cannot_be_overwritten_by_another_reference_or_cached_label(lookup):
    manager, _, resolve = lookup
    manager.hit = replace(manager.hit, caption="有争议的索引标题", heading="有争议的章节标题")
    clean = f"{_IMAGE}\n{_TITLE}"
    raw = f"{_IMAGE}\n图 3 另一份图题\n{clean}"
    chunk = ChunkInfo(chunk_id="same", publication_id="pub", content=clean, raw_content=raw)
    manager.image_reference_chunks.return_value = ImageReferenceChunks([chunk], True)
    item = await resolve()
    assert item.status == "chunk" and item.caption.conflicts == {"title"}
    locations = image_evidence.snapshot_image_locations([item], [manager.source])
    manager.hit = replace(manager.hit, score=0.55)
    item = await resolve(locations=locations)
    manager.image_reference_chunks.assert_awaited_once()
    assert item.hit.score == 0.55 and item.reason == "caption_conflict"
    output, details = image_evidence.format_image_evidence([item], [], offset=8, mode="image_only", error=None)
    match, = details["image_matches"]
    assert match["chunk_id"] == "same" and match["n"] is None and match["reason"] == "caption_conflict"
    assert not match["caption"] and not match["heading"] and "冲突" in output and "有争议的索引" not in output
    assert "可引用本图" in output and f"]({item.hit.image_url})" in output


async def test_batch_lookup_shares_one_scan_and_revokes_a_cached_location_without_title(lookup, monkeypatch):
    manager, artifact, resolve = lookup
    first = manager.hit
    second = replace(first, id="second", image_path="chapter/panel_2.png", image_url="/second")
    chunk = ChunkInfo(chunk_id="original", publication_id="pub", content=_IMAGE)
    manager.image_reference_chunks.return_value = ImageReferenceChunks([chunk], True)
    markdown = f"{_IMAGE}\n\n" + _IMAGE.replace("panel_1", "panel_2") + f"\n{_TITLE}"
    artifact.return_value = DocumentImageArtifacts(markdown, None, _ASSETS, True, "parsed")
    scan = Mock(wraps=image_evidence.image_captions_by_path)
    monkeypatch.setattr(image_evidence, "image_captions_by_path", scan)
    evidence = await image_evidence.resolve_image_evidence(
        manager, [manager.source], [first, second], [], upload_dir="", documents={"doc": manager.doc},
    )
    assert [item.status for item in evidence] == ["chunk", "artifact"]
    assert not evidence[0].caption.title and evidence[1].caption.title == _TITLE
    assert scan.call_count == 2 and scan.call_args.args == (markdown, _ASSETS, {first.image_path, second.image_path})
    locations = image_evidence.snapshot_image_locations(evidence, [manager.source])
    assert len(locations) == 2
    ranked = RetrievedSection(chunk_id="original", source_config_id="cfg", source_id="pub", content=_IMAGE + "\n新文")
    item = await resolve(ranked, locations=locations)
    assert item.section is ranked
    _, details = image_evidence.format_image_evidence(
        [item], [ranked, ranked], offset=7, mode="image_only", error=None,
    )
    assert details["image_matches"][0]["n"] == 8
    other = RetrievedSection(chunk_id="different", source_config_id="cfg", source_id="pub", content=_IMAGE)
    assert (await resolve(other, locations=locations)).status == "ambiguous"
    assert not await image_evidence.resolve_image_evidence(
        manager, [manager.source], [first], [], upload_dir="", locations=locations, documents={},
    )
    manager.image_reference_chunks.assert_awaited_once()
    artifact.assert_awaited_once()


async def test_verified_alias_and_bounded_unnumbered_figure_citation(lookup):
    manager, _, resolve = lookup
    expected = "test%20book.assets"
    canonical = _IMAGE.replace("%20", "%2520")
    section = RetrievedSection(
        chunk_id="original", source_config_id="cfg", source_id="pub", score=0.88, metadata={"event_ids": ["event"]},
        content="前" * 1100 + f"{canonical}\n{_TITLE}",
    )
    item = await resolve(section, assets_dirs={"doc": expected})
    assert item.section is section
    record, = image_evidence.image_source_records([item], [manager.source])
    assert record["chunk_id"] == "original" and record["source_config_id"] == "cfg"
    citation = record["citation"]
    assert citation["source_id"] == "kb" and citation["score_source"] == "image_reference" and citation["score"] == 0
    assert "event_refs" not in citation and "n" not in citation
    assert canonical in citation["snippet"] and len(citation["snippet"]) <= 1000
    assert section.score == 0.88 and section.metadata == {"event_ids": ["event"]}


def test_local_url_roundtrip_and_published_alias():
    canonical = "test%20book.assets"
    path = "chapter/panel+1 中文.png"
    url = source_asset_url("kb", "v+1", canonical, path)
    assert parse_source_asset_url(url) == ("kb", "v+1", canonical, path)
    for wrong in (
        "https://other.example" + url, url + "&publication=v2", url + "#source", url + "&x=1",
        url.replace("chapter/", "%2e%2e/"), url.replace("chapter", "%FF"), url.replace("chapter", "%zz"),
    ):
        assert parse_source_asset_url(wrong) is None
    html = '<img src="test%20book.assets/images/chapter/panel_1.png">'
    assert [ref.html for ref in iter_asset_image_references(_IMAGE + "\n" + html)] == [False, True]
    rewritten = rewrite_api_image_links(html, "kb", "pub", expected_assets_dir=canonical)
    canonical_url = source_asset_url("kb", "pub", canonical, "chapter/panel_1.png")
    markdown = f"{rewritten}\n![插图]({url})\n`![示例]({url})`\n![外部](https://elsewhere{url})\n![残缺]({url}"
    assert list(iter_api_image_references(markdown)) == [("", canonical_url), ("插图", url)]


def test_image_context_budget_is_shared_and_only_explanations_use_partial_matches(lookup):
    manager, _, _ = lookup

    def match(kind):
        section = RetrievedSection(chunk_id=kind, source_config_id="cfg", source_id="pub", content=_IMAGE)
        return image_evidence.ImageEvidence(manager.hit, "KB", "book", status="chunk", match_kind=kind, section=section)

    evidence = [match(kind) for kind in ("similar", "partial_match", "near_duplicate", "exact")]
    ranked = [RetrievedSection(chunk_id="existing", content="原有正文", score=0.8)]
    result = image_evidence.include_image_sections(ranked, evidence, include_partial=True)
    assert result[0] is ranked[0] and [s.chunk_id for s in result[1:]] == ["exact", "near_duplicate"]
    assert image_evidence.include_image_sections([], evidence[:2]) == []
    result = image_evidence.include_image_sections([], evidence[:3], include_partial=True)
    assert [s.chunk_id for s in result] == ["near_duplicate", "partial_match"]


def test_distinct_uploads_remain_visible_in_compact_output_and_errors_have_explanations(lookup):
    manager, _, _ = lookup
    kinds = ("exact", "near_duplicate", "partial_match", "unverified")
    evidence = [
        image_evidence.ImageEvidence(manager.hit, "KB", "book.pdf", input_index=i, match_kind=kind)
        for i, kind in enumerate(kinds, 1)
    ]
    evidence[-1].reason = "query_pixel_limit"
    text, data = image_evidence.format_image_evidence(
        evidence, [], offset=0, mode="image_text", error=None, compact=True,
    )
    assert [m["input_index"] for m in data["image_matches"]] == [1, 2, 3, 4]
    assert all("chunk_id" not in m for m in data["image_matches"])
    assert all(label in text for label in ("第 1 张图", "全图高度匹配", "仅局部匹配", "像素数超限"))
    text, _ = image_evidence.format_image_evidence([], [], offset=0, mode="image_only", error="index_incomplete")
    assert "索引尚未建完" in text and "没有命中" not in text
