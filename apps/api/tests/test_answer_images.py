"""Image provenance at the trusted search adapter and answer boundary."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from sqlalchemy import select

from sag_api.core.db import SessionLocal
from sag_api.core.paths import storage_id
from sag_api.db.models import Document
from sag_api.generation.prompt import build_citations
from sag_api.parsing.mineru_artifacts import source_asset_url
from sag_api.sag import RetrievedSection
from sag_api.sag.dto import ChunkInfo
from sag_api.services import answer_images
from sag_api.services.agent_tooling import _adapt_tool, _finalize_answer_citations
from sag_api.services.document_image_artifacts import DocumentImageArtifacts
from sag_api.tools import ToolContext, ToolResult, builtin

_URL = source_asset_url("book", "p", "book.assets", "p.jpg")
_SRC = {
    "image_url": _URL, "source_id": "book", "source_config_id": "config", "publication_id": "p",
    "document_id": "doc", "context_status": "chunk", "chunk_id": "B", "match_kind": "similar",
    "citation": {"source_id": "book", "chunk_id": "B", "score_source": "image_reference", "score": 0.0},
}


def test_unnumbered_source_uses_high_water_mark_and_keeps_prose_separate():
    text = {"n": 1, "source_id": "book", "chunk_id": "A", "score": 0.8}
    old = {"n": 8, "source_id": "book", "chunk_id": "B"}
    issued = [text, old, {"n": 12, "chunk_id": None}]
    answer, citations = _finalize_answer_citations(
        f"章节说明 [1]，虚构号 [13]。\n![图 1.1-2]({_URL}) [1]", issued,
        image_sources=[_SRC], image_section_numbers={("config", "different-publication", "B"): [8]},
    )
    assert answer == f"章节说明 [1]，虚构号。\n![图 1.1-2]({_URL})"
    assert [(c["n"], c["chunk_id"], c["mapped"]) for c in citations] == [(1, "A", True), (13, "B", False)]
    assert citations[1]["image_refs"] == [{"image_url": _URL, "match_kind": "similar"}]
    assert citations[1]["score_source"] == "image_reference" and citations[1]["claim_level"] == "run"
    assert "image_refs" not in old and "n" not in _SRC["citation"]


def test_later_explicit_number_wins_and_conflicting_location_revokes_only_image():
    refs = [{"n": n, "source_id": "book", "chunk_id": "B"} for n in (4, 11)]
    numbers = {("config", "p", "B"): [4, 11]}
    answer = f"正文说明 [11]。\n[查看图源]({_URL}#source)"
    sources = [{**_SRC, "input_index": 1}, {**_SRC, "input_index": 2, "match_kind": "exact"}]
    _, citations = _finalize_answer_citations(
        f"{answer}\n![重复]({_URL})", refs, image_sources=[*sources, *sources], image_section_numbers=numbers,
    )
    assert len(citations) == 1 and citations[0]["n"] == 11 and citations[0]["mapped"]
    assert citations[0]["image_refs"] == [
        {"image_url": _URL, "match_kind": "similar", "input_index": 1},
        {"image_url": _URL, "match_kind": "exact", "input_index": 2},
    ]
    _, removed = _finalize_answer_citations(
        answer, refs, image_sources=[*sources, {**_SRC, "chunk_id": "C"}], image_section_numbers=numbers,
    )
    assert removed == [{**refs[1], "mapped": True, "claim_level": "claim", "kind": "internal"}]


def test_only_displayed_images_or_explicit_source_links_select_a_resource():
    figure = f"![示例]({_URL})"
    examples = (
        f"`{figure}`\n`分行\n{figure}`\n    {figure}\n```markdown\n{figure}\n```\n"
        f"\\{figure}\n[预览]({_URL})\n![其他](https://example.org{_URL})\n{figure[:-1]}"
    )
    answer, citations = _finalize_answer_citations(examples, [], image_sources=[_SRC])
    assert answer == examples and not citations
    link = f"[查看图源]({_URL}#source)"
    answer, citations = _finalize_answer_citations(link, [], image_sources=[_SRC])
    assert answer == link
    assert citations[0]["image_refs"] == [{"image_url": _URL, "match_kind": "similar"}]
    assert _finalize_answer_citations(f"![示例]({_URL}#source)", [], image_sources=[_SRC]) == (figure, citations)


async def test_adapter_keeps_only_emitted_consistent_card_records_private(monkeypatch, publication_source):
    source = await publication_source("Book", "config-card", "p")
    async with SessionLocal() as session:
        doc_id = await session.scalar(select(Document.id).where(Document.source_id == source.id))
    displayed, hidden = [source_asset_url(source.id, "p", "book.assets", name) for name in ("one.jpg", "two.jpg")]
    record = {
        **_SRC, "source_id": source.id, "source_config_id": source.sag_source_config_id,
        "document_id": doc_id, "image_url": displayed, "citation": {**_SRC["citation"], "source_id": source.id},
    }
    example = f"原址 {displayed} · `![示例]({displayed})`"
    result = ToolResult(content=f"![图]({displayed})\n{example}", data={
        "sections": [], "image_mode": "image_only",
        "_image_sources": [record, {**record, "image_url": hidden}, {**record, "source_config_id": "wrong"}],
    })
    context = ToolContext(
        engine_manager=SimpleNamespace(settings=SimpleNamespace(search_strategy="vector")), sources=[source],
    )
    tool = builtin.SearchContextTool()
    monkeypatch.setattr(tool, "invoke", AsyncMock(return_value=result))
    runtime = SimpleNamespace(cancellation=SimpleNamespace(raise_if_cancelled=lambda: None))
    observed = await _adapt_tool(tool, context, []).execute({}, runtime)
    assert context.image_sources == [record] and context.image_links == {displayed: "#fig-1"}
    assert observed.content == f"![图](#fig-1)\n{example}"
    assert "_image_sources" not in observed.details and "output_preview" not in observed.details
    assert observed.artifacts == {"citations": []}
    assert _finalize_answer_citations(f"![未展示]({hidden})", [], image_sources=context.image_sources) == ("未展示", [])


async def test_short_image_links_keep_bracketed_units_and_escaped_labels():
    context = ToolContext(engine_manager=None, image_sources=[_SRC], image_links={_URL: "#fig-1"})
    for label in ("载荷 [kN]", r"载荷 \[kN\]", "载荷 [1]"):
        short = await answer_images.resolve_answer_images(f"![{label}](#fig-1)", context)
        answer, citations = _finalize_answer_citations(
            short, [{"n": 1, "chunk_id": "A", "source_id": "book"}], image_sources=context.image_sources,
        )
        assert answer == f"![{label}]({_URL})"
        assert [ref["chunk_id"] for ref in citations] == ["B"]
        assert citations[0]["image_refs"] == [{"image_url": _URL, "match_kind": "similar"}]


async def test_short_model_links_are_scoped_to_emitted_cards_and_preserve_claims():
    refs = [{"source_id": "book", "chunk_id": "A", "n": 1}]
    context = ToolContext(engine_manager=None, image_sources=[_SRC], image_links={_URL: "#fig-1"})
    short = await answer_images.resolve_answer_images(
        "正文［1］，虚构［2］。\n[查原文](#fig-1) [1]\n`![示例](#fig-1)`", context,
    )
    answer, citations = _finalize_answer_citations(short, refs, image_sources=context.image_sources)
    assert answer == f"正文[1]，虚构。\n[查原文]({_URL}#source) \n`![示例](#fig-1)`"
    assert [(c["n"], c["mapped"], c["chunk_id"]) for c in citations] == [(1, True, "A"), (2, False, "B")]
    escaped = await answer_images.resolve_answer_images(r"![](\#fig-1) [](#fig-1) [](\#fig-2)", context)
    assert escaped == f"![]({_URL}) [查看图源]({_URL}#source) （图源未核实）"
    for target in (
        "#fig-2", "https://example.invalid/placeholder#source", "https://kms.example" + _URL, "原资源URL#source",
    ):
        assert _finalize_answer_citations(
            f"[查看图源]({target})", refs, image_sources=context.image_sources,
        ) == ("（图源未核实）", [])
    assert _finalize_answer_citations("未能确定出处。", refs, image_sources=[]) == ("未能确定出处。", [])
    assert _finalize_answer_citations("文字［1］", refs)[0] == "文字［1］"


async def test_only_used_body_images_are_resolved_together_and_reuse_existing_number(
    monkeypatch, publication_source, tmp_path,
):
    source = await publication_source("Book", "config-body", "p-body")
    config, publication = source.sag_source_config_id, "p-body"
    root = tmp_path / storage_id(source.id)
    images = root / "book.assets" / "images"
    images.mkdir(parents=True)
    for file in ("one.jpg", "two.jpg"):
        (images / file).write_bytes(b"file")
    assets = AsyncMock(return_value=DocumentImageArtifacts("", root, "book.assets", True, "parsed"))
    monkeypatch.setattr(answer_images, "published_image_assets", assets)
    body = '![](book.assets/images/one.jpg)\n<img src="book.assets/images/two.jpg">\n图 1-2 标题'
    chunk = ChunkInfo(chunk_id="B", publication_id=publication, content=body)
    locate = AsyncMock(return_value=([chunk], True))
    manager = SimpleNamespace(
        settings=SimpleNamespace(upload_dir=str(tmp_path), search_strategy="vector"), image_reference_chunks=locate,
    )
    context = ToolContext(engine_manager=manager, sources=[source], attachments=[{"media_type": "image/png"}])
    sections = [RetrievedSection(source_config_id=config, source_id=publication, chunk_id="B", content=body)]
    refs = {config: {"id": source.id, "name": source.name}}
    first, second = [source_asset_url(source.id, publication, "book.assets", name) for name in ("one.jpg", "two.jpg")]
    result = ToolResult(
        content=builtin._format_sections(sections, source_refs=refs),
        citations=build_citations(sections, refs), data={"sections": sections, "image_mode": "image_only"},
    )
    tool = builtin.SearchContextTool()
    monkeypatch.setattr(tool, "invoke", AsyncMock(return_value=result))
    citations = []
    runtime = SimpleNamespace(cancellation=SimpleNamespace(raise_if_cancelled=lambda: None))
    observed = await _adapt_tool(tool, context, citations).execute({}, runtime)
    assert context.image_links == {first: "#fig-1", second: "#fig-2"}
    assert "#fig-1" in observed.content and "#fig-2" in observed.content and "/api/v1/sources/" not in observed.content
    await answer_images.resolve_answer_images(f"[预览]({first})", context)
    context.image_sources.append({**_SRC, "image_url": first.replace("p-body", "other")})
    ambiguous = await answer_images.resolve_answer_images(f"![示例]({first.split('?')[0]})", context)
    assert ambiguous == "示例"
    assets.assert_not_awaited()
    locate.assert_not_awaited()
    answer = f"![第一张]({first})\n[查看图源]({second}#source)"
    assert await answer_images.resolve_answer_images("![第一张](#fig-1)\n[查看图源](#fig-2)", context) == answer
    assets.assert_awaited_once()
    locate.assert_awaited_once_with(
        config, publication, ["book.assets/images/one.jpg", "book.assets/images/two.jpg"], source=source,
    )
    _, bound = _finalize_answer_citations(
        answer, citations, image_sources=context.image_sources, image_section_numbers=context.image_section_numbers,
    )
    assert len(bound) == 1 and bound[0]["n"] == 1 and not bound[0]["mapped"]
    assert bound[0]["image_refs"] == [{"image_url": url, "match_kind": "unverified"} for url in (first, second)]
    assert "image_refs" not in citations[0]
