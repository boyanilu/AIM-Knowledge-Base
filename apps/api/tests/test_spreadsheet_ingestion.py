"""The application must retain spreadsheet record boundaries at the engine seam."""

from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aimlab.sag.db.models import SourceChunk
from aimlab.sag.pipeline import ChunkStage, DocumentSource, ParseStage
from document_requests import document_request
from openpyxl import Workbook

from sag_api.api.v1.knowledge import grep
from sag_api.core.config import Settings
from sag_api.core.db import SessionLocal
from sag_api.parsing import anydoc as anydoc_parser
from sag_api.parsing import prepare_document
from sag_api.parsing.document_paths import parser_cache_path
from sag_api.sag import SearchOutcome
from sag_api.sag.incremental_processor import IncrementalDocumentProcessor
from sag_api.schemas.search import SectionOut
from sag_api.services.retrieval_service import retrieve_relevant_sections
from tests.test_document_published_content import publication_body as publication_body

_LOCATION = {
    "sheet_name": "cost", "table_index": 0, "record_group_id": "group-1",
    "cell_range": {"row_start": 2, "row_end": 5, "column_start": 2, "column_end": 6},
}


def test_search_keeps_sheet_coordinates_without_inventing_them_for_legacy_sections():
    result = SimpleNamespace(sections=[
        {"id": "tabular", "metadata": {**_LOCATION, "heading": "Cost"}},
        {"id": "legacy", "content": "plain text", "metadata": {"sheet_name": None, "table_index": None}},
    ])

    current, legacy = [
        SectionOut(**section.model_dump()) for section in SearchOutcome.from_result(result).sections
    ]
    assert current.metadata == _LOCATION
    assert current.heading == "Cost"
    assert legacy.metadata == {}


async def test_lexical_only_table_match_preserves_coordinates_outside_vector_top_k(publication_body, monkeypatch):
    manager, source, doc = publication_body
    factory = await manager.get_sag_session_factory(source.sag_source_config_id)
    async with factory.begin() as session:
        for text, metadata in (
            ("windproof-60", {**_LOCATION, "chunk_type": "TABLE", "display_rows": [["internal"]]}),
            ("legacy", None),
        ):
            session.add(SourceChunk(
                data_source_id=source.sag_source_config_id, source_type="ARTICLE",
                source_id=doc.sag_source_id, content=text, extra_data=metadata,
            ))
    empty = SearchOutcome(query="windproof-60", sections=[])
    monkeypatch.setattr(manager, "search_many", AsyncMock(return_value=empty))
    result = await retrieve_relevant_sections(manager, [source], "windproof-60", strategy="vector", top_k=1)
    [table] = result.sections
    assert table.metadata == _LOCATION
    async with SessionLocal() as session:
        for text, location in (("windproof-60", _LOCATION), ("legacy", None)):
            response = await grep(source.id, text, limit=1, session=session, engine_manager=manager)
            [hit] = response.matches
            assert hit.model_dump().get("metadata") == location


async def test_excel_markdown_preserves_empty_cells_literal_missing_values_and_codes(tmp_path):
    original = tmp_path / "records.XLSX"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(("编号", None, "备注", "金额", "编号"))
    sheet.append(("001", "Done", None, 3100, "00072"))
    sheet.append(("002", "Done", "NaN", 2200, "00000"))
    sheet.append(("003", "NA", "N/A", 0, "NULL"))
    workbook.create_sheet("说明").append(("单个标题",))
    workbook.save(original)
    settings = Settings(_env_file=None)
    prepared = await prepare_document(str(original), settings)
    content = Path(prepared.path).read_text(encoding="utf-8")
    assert "| 编号 |  | 备注 | 金额 | 编号 |" in content
    assert "| 001 | Done |  | 3100 | 00072 |" in content
    assert "| 002 | Done | NaN | 2200 | 00000 |" in content
    assert "| 003 | NA | N/A | 0 | NULL |" in content
    assert "## 说明\n| 单个标题 |" in content
    assert (await prepare_document(str(original), settings)).cached


@pytest.mark.parametrize("extension", ["xls", "xlsx"])
async def test_excel_does_not_reuse_inferred_cell_cache(tmp_path, extension):
    original = tmp_path / f"records.{extension}"
    if extension == "xls":
        original.write_bytes((Path(__file__).parent / "fixtures" / "costs-general.xls").read_bytes())
    else:
        workbook = Workbook()
        workbook.active.append(("金额", "备注"))
        workbook.active.append((3100, None))
        workbook.save(original)
    old = Path(parser_cache_path(str(original), "markitdown"))
    old.write_text("旧版推断的 NaN", encoding="utf-8")
    prepared = await prepare_document(str(original), Settings(_env_file=None))
    assert not prepared.cached and prepared.provider == "markitdown"
    assert Path(prepared.path) != old
    assert "NaN" not in Path(prepared.path).read_text(encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_mode", ["standard", "heading_strict"])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("amounts", [(10, 20), (100, -20), (10.5, -20.25)])
async def test_prepared_spreadsheet_reaches_parser_with_original_records(tmp_path, cached, chunk_mode, amounts):
    original = tmp_path / "costs.XLSX"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "成本"
    for row in [
        ("产品A", None),
        ("项目", "金额"),
        ("材料", amounts[0]),
        ("以上成本合计", amounts[0]),
        ("产品B", None),
        ("项目", "金额"),
        ("材料", amounts[1]),
        ("以上成本合计", amounts[1]),
    ]:
        sheet.append(row)
    workbook.save(original)
    prepared = await prepare_document(str(original), Settings())
    if cached:
        prepared = await prepare_document(str(original), Settings())
        assert prepared.cached
    parsed_documents = []

    async def inspect_source(source, *, chunk_options):
        assert isinstance(source, DocumentSource)
        assert source.content == Path(prepared.path).read_text(encoding="utf-8")
        assert source.original_sha256 == sha256(original.read_bytes()).hexdigest()
        parsed_documents.append(await ParseStage().run(source))
        chunks = await ChunkStage().run(parsed_documents[-1], chunk_options)
        assert {c.metadata.get("record_group_id") for c in chunks.chunks} - {None} == {
            group.record_group_id for group in parsed_documents[-1].table_structure.groups
        }

    processor = IncrementalDocumentProcessor(
        SimpleNamespace(resources=SimpleNamespace(prompts=SimpleNamespace(language="en"))),
        "source",
        max_concurrency=1,
        chunk_mode=chunk_mode,
    )

    request = await processor.build_request(
        prepared.path, context=document_request("source").context, input_id="article", original_path=original
    )
    assert request.chunk_options.strategy == "standard"
    await inspect_source(request.source, chunk_options=request.chunk_options)
    groups = parsed_documents[0].table_structure.groups
    assert [g.metadata["identity_value"] for g in groups] == ["产品A", "产品B"]
    assert [(g.cell_range.row_start, g.cell_range.row_end) for g in groups] == [(1, 4), (5, 8)]
    # General-format numbers must reach the engine's record groups without losing zeroes (#217).
    assert [g.metadata["display_rows"][2][1] for g in groups] == [str(amount) for amount in amounts]


@pytest.mark.asyncio
async def test_missing_spreadsheet_original_does_not_silently_ingest_flattened_text(tmp_path):
    markdown = tmp_path / "costs.md"
    markdown.write_text("# Costs\n", encoding="utf-8")

    processor = IncrementalDocumentProcessor(
        SimpleNamespace(resources=SimpleNamespace(prompts=SimpleNamespace(language="en"))),
        "source",
        max_concurrency=1,
    )
    with pytest.raises(FileNotFoundError):
        await processor.build_request(
            markdown,
            context=document_request("source").context,
            input_id="article",
            original_path=tmp_path / "missing.xls",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,expected", [("standard", 1), ("heading_strict", 3)])
@pytest.mark.parametrize("extension", ["pdf", "docx", "md"])
async def test_non_spreadsheet_keeps_existing_markdown_input(tmp_path, extension, mode, expected):
    markdown = tmp_path / "document.md"
    markdown.write_text("# Alpha\nFirst.\n\n# Beta\nSecond.\n\n# Gamma\nThird.\n", encoding="utf-8")
    original = tmp_path / f"original.{extension}"
    original.write_bytes(b"original source bytes")
    processor = IncrementalDocumentProcessor(
        SimpleNamespace(resources=SimpleNamespace(prompts=SimpleNamespace(language="en"))),
        "source",
        max_concurrency=1,
        chunk_mode=mode,
    )
    request = await processor.build_request(
        markdown, context=document_request("source").context, input_id="article", original_path=original
    )
    assert isinstance(request.source, DocumentSource)
    assert request.source.content == markdown.read_text()
    assert request.source.original_sha256 == sha256(original.read_bytes()).hexdigest()
    parsed = await ParseStage().run(request.source)
    assert parsed.body.strip() == markdown.read_text().strip()
    assert parsed.table_structure is None
    assert request.chunk_options.strategy == mode
    assert len((await ChunkStage().run(parsed, request.chunk_options)).chunks) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_mode", ["standard", "heading_strict"])
@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("extension", ["xlsx", "xls"])
async def test_anydoc_spreadsheets_keep_existing_engine_behavior(tmp_path, cached, chunk_mode, extension, monkeypatch):
    """AnyDoc mode retains the existing Excel route, original file and record groups."""
    from aimlab.sag.pipeline import FileSource

    original = tmp_path / f"costs.{extension.upper()}"
    if extension == "xls":
        original.write_bytes((Path(__file__).parent / "fixtures" / "costs-general.xls").read_bytes())
    else:
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "成本"
        for row in [
            ("产品A", None),
            ("项目", "金额"),
            ("材料", 10),
            ("以上成本合计", 10),
            ("产品B", None),
            ("项目", "金额"),
            ("材料", 20),
            ("以上成本合计", 20),
        ]:
            sheet.append(row)
        workbook.save(original)
    original_bytes = original.read_bytes()

    def unexpected_anydoc(path):
        pytest.fail(f"Excel must stay on MarkItDown: {path}")

    monkeypatch.setattr(anydoc_parser, "convert", unexpected_anydoc)
    prepared = await prepare_document(str(original), Settings(_env_file=None, document_parser="anydoc"))
    assert prepared.provider == "markitdown" and prepared.fallback_from is None
    if cached:
        prepared = await prepare_document(str(original), Settings(_env_file=None, document_parser="anydoc"))
        assert prepared.cached
    baseline_original = tmp_path / f"baseline.{extension.upper()}"
    baseline_original.write_bytes(original_bytes)
    baseline_prepared = await prepare_document(
        str(baseline_original), Settings(_env_file=None, document_parser="markitdown")
    )
    assert baseline_prepared.provider == "markitdown"
    results = []

    async def inspect_source(source, *, chunk_options):
        assert isinstance(source, DocumentSource)
        assert source.content == Path(prepared.path).read_text(encoding="utf-8")
        assert source.original_file is not None
        assert source.original_sha256 == sha256(original_bytes).hexdigest()
        parsed = await ParseStage().run(source)
        chunks = await ChunkStage().run(parsed, chunk_options)
        # Compare with the unmodified engine, including its existing limitations.
        # This feature must preserve the Excel pipeline rather than fix its output.
        baseline_source = DocumentSource(
            content=Path(baseline_prepared.path).read_text(encoding="utf-8"),
            original_file=FileSource(path=str(baseline_original)),
            original_sha256=sha256(original_bytes).hexdigest(),
            descriptor=source.descriptor,
        )
        baseline_parsed = await ParseStage().run(baseline_source)
        baseline_chunks = await ChunkStage().run(baseline_parsed, chunk_options)
        assert parsed.body == baseline_parsed.body
        assert [chunk.content for chunk in chunks.chunks] == [chunk.content for chunk in baseline_chunks.chunks]
        results.append((parsed, chunks))

    processor = IncrementalDocumentProcessor(
        SimpleNamespace(resources=SimpleNamespace(prompts=SimpleNamespace(language="en"))),
        "source",
        max_concurrency=1,
        chunk_mode=chunk_mode,
    )
    request = await processor.build_request(
        prepared.path, context=document_request("source").context, input_id="article", original_path=original
    )
    await inspect_source(request.source, chunk_options=request.chunk_options)
    parsed, chunks = results[0]
    assert parsed.table_structure is not None
    groups = list(parsed.table_structure.groups or [])
    assert [group.metadata["identity_value"] for group in groups] == ["产品A", "产品B"]
    assert [(group.cell_range.row_start, group.cell_range.row_end) for group in groups] == [(1, 4), (5, 8)]
    assert chunks.chunks
    assert {chunk.metadata.get("record_group_id") for chunk in chunks.chunks} - {None} == {
        group.record_group_id for group in groups
    }
    assert original.read_bytes() == original_bytes
