"""Production rows, precise identifiers and publication boundaries."""

import asyncio
import hashlib
import json
import sqlite3
from contextlib import closing, nullcontext
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from PIL import Image, ImageDraw
from pydantic import ValidationError
from sqlalchemy import delete, event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_api.core.config import settings
from sag_api.core.db import SessionLocal, init_db
from sag_api.core.error_taxonomy import ErrorCode
from sag_api.core.errors import ConflictError, NotFoundError
from sag_api.core.errors import ValidationError as ArtifactValidationError
from sag_api.core.paths import storage_id
from sag_api.db.base import Base
from sag_api.db.models import Document, Job, Source
from sag_api.db.models.pcd import PcdCondition, PcdIndex, PcdIndexProgress, PcdReference
from sag_api.enums import DocumentStatus, JobStatus, JobType, SourceStatus
from sag_api.parsing.pcd import _ocr_sheet, _scan_boxes, _text_sheet, extract_sheet
from sag_api.sag import RetrievedSection
from sag_api.schemas.pcd import PcdIndexRequest, PcdSearchRequest
from sag_api.services import pcd_service
from sag_api.services.agent_tooling import _finalize_answer_citations
from sag_api.services.pcd_service import (
    index_pcd_batch,
    pcd_document,
    pcd_page,
    prepare_pcd_index,
    replace_pcd_index,
    search_pcd,
)
from sag_api.services.retrieval_service import publication_snapshot
from sag_api.tools.base import ToolContext
from sag_api.tools.builtin import _format_sections
from sag_api.tools.pcd import SearchPcdConditionsTool, is_pcd_lookup
from sag_api.upgrades.backup import create_sqlite_backup
from sag_api.upgrades.fresh_workspace import clear_knowledge_domain

CODE = "PCD-T1-FX5-RI-07-001-B"
FILE = f"{CODE}.pdf"
TABLE = f"""<table>
<tr><td colspan="8">生产控制文件-（{CODE}）</td></tr>
<tr><td>机型</td><td>T1</td><td>产品图号/工艺组件号</td><td>1234C56789U01，1234C56789G02</td></tr>
<tr><td rowspan="2">紧固件牌号</td><td>FX5-5</td><td>产品夹层厚度范围</td><td>3.0mm~4mm</td></tr>
<tr><td>适用工况</td><td>入刀侧材料(厚度mm)</td><td>中间层材料</td><td>出刀侧材料</td><td>总厚度(mm)</td></tr>
<tr><td>（1）</td><td>2060-T8E30 (1.8)</td><td>/</td><td>2099-T83（1.6）</td><td>3.4</td></tr>
<tr><td>(2)</td><td>2060-T8E30(2.2)</td><td>/</td><td>2099-T83(1.6)</td><td>3.8</td></tr>
<tr><td>(3)</td><td>2060-T8E30(1.8)</td><td>/</td><td>2099-T83(1.2)</td><td>3</td></tr>
<tr><td>(4)</td><td>2060-T8E30(1.8)</td><td>2524-T3(ML)(1)</td><td>2099-T83(1.6)</td><td>4.4</td></tr>
<tr><td>(5)</td><td>7050-T74511(2)</td><td>/</td><td>2024(包铝)-O-T42(1.27)</td><td>3.27</td></tr>
<tr><td>(6)</td><td>2060-T8E30(1.8)</td><td>/</td><td>2099-T83(1.6)</td><td>3.4</td></tr>
<tr><td>标准试件</td><td>X10-T2(1)</td><td>X10-T2(2)</td><td>3</td></tr>
<tr><td>设备编号</td><td>R-020-L01</td></tr>
<tr><td>窝径</td><td>见备注</td><td>相应CPS</td><td>CPS 2003，见备注</td></tr>
<tr><td>同轴度</td><td>见备注</td><td>相应CPS</td><td>CPS2010</td></tr></table>"""


def test_ocr_keeps_physical_rows_and_rejects_unreadable_or_inconsistent_cells():
    damaged = TABLE.replace("<td>/</td>", "<td></td>", 1).replace("<td>3.8</td>", "<td>3.7</td>")
    sheet = _ocr_sheet(damaged, FILE, "")
    assert sheet.method == "ocr" and sheet.incomplete
    assert sheet.rejected_rows == [1, 2]
    assert [row.row_no for row in sheet.rows] == [3, 4, 5, 6]
    assert sheet.rows[1].outside_range
    assert sheet.rows[1].layers[1].material == "2524-T3(ML)"
    assert sheet.rows[2].layers[-1].material == "2024(包铝)-O-T42"
    assert sheet.rows[2].layers[-1].um == 1270
    with pytest.raises(ValueError, match="Conflicting"):
        _ocr_sheet(TABLE.replace("-RI-", "-R1-"), FILE, "")
    with pytest.raises(ValueError, match="column order"):
        _ocr_sheet(TABLE.replace("入刀侧", "出刀侧"), FILE, "")
    assert extract_sheet("missing", "ordinary.pdf", "引用 CPS2003") is None
    assert extract_sheet("missing", FILE, TABLE).method == "unreadable"


def test_ocr_recovers_only_complete_drawing_numbers_joined_in_the_drawing_cell():
    joined = "1234C56789U011234C56789G02"
    table = TABLE.replace("1234C56789U01，1234C56789G02", f"4321C00001，{joined}")
    assert _ocr_sheet(table, FILE, "").drawings == {"4321C00001", "1234C56789U01", "1234C56789G02"}

    damaged = table.replace(joined, joined + "0").replace("<td>T1</td>", f"<td>{joined}</td>")
    assert _ocr_sheet(damaged, FILE, "").drawings == {"4321C00001"}


def test_nominal_thickness_only_flags_outliers_and_failed_rows_keep_their_numbers():
    sheet = _ocr_sheet(TABLE.replace("3.0mm~4mm", "3.4mm"), FILE, "")
    assert [row.row_no for row in sheet.rows if not row.outside_range] == [1, 6]
    damaged = TABLE.replace("2099-T83", "?").replace("7050-T74511", "?")
    failed = _ocr_sheet(damaged, FILE, "")
    assert failed.incomplete and failed.method == "unreadable"
    assert failed.rejected_rows == [1, 2, 3, 4, 5, 6]


def test_merged_control_reference_only_extends_within_its_two_spanned_columns():
    merged = TABLE.replace(
        "<td>相应CPS</td><td>CPS 2003，见备注</td></tr>",
        '<td rowspan="2">相应CPS</td><td rowspan="2">CPS 2003</td></tr><tr><td>孔径</td><td>见备注</td></tr>',
    )
    sheet = _ocr_sheet("<!-- page 1 of 3 -->\n" + merged, FILE, "")
    assert sheet.references == {("孔径", "CPS2003"), ("窝径", "CPS2003"), ("同轴度", "CPS2010")}
    with pytest.raises(ValueError, match="leading"):
        _ocr_sheet("<!-- page 2 of 3 -->\n" + merged, FILE, "")


@pytest.mark.parametrize("separate_rows", [True, False])
async def test_conflicting_control_refs_require_review_without_losing_unrelated_matches(published, separate_rows):
    session, source, doc = published
    extra = "<tr><td>窝径</td><td>见备注</td><td>相应CPS</td><td>CPS 2010</td></tr>"
    table = TABLE.replace("</table>", extra + "</table>") if separate_rows else TABLE.replace(
        "CPS 2003，见备注", "CPS 2003，CPS 2010"
    )
    sheet = _ocr_sheet(table, FILE, "abc")
    assert sheet.incomplete and sheet.references == {("同轴度", "CPS2010")}
    await replace_pcd_index(session, source, doc, sheet)
    await session.commit()
    for ref in ("CPS2003", "CPS2010"):
        query = PcdSearchRequest(source_ids=[source.id], item="窝径", ref=ref)
        assert (await search_pcd(session, query)).row_count == 0
    remaining = await search_pcd(session, PcdSearchRequest(source_ids=[source.id], ref="CPS2010"))
    assert (remaining.incomplete_documents, remaining.row_count) == (1, 6)
    assert remaining.hits[0].references == {"同轴度": "CPS2010"}


async def test_old_conflicting_index_never_displays_a_different_control_reference(published):
    session, source, _ = published
    query = PcdSearchRequest(source_ids=[source.id], item="窝径", ref="CPS2003")
    old = (await search_pcd(session, query)).hits[0]
    session.add(PcdReference(index_id=old.index_id, item="窝径", identifier="CPS2010"))
    await session.commit()
    for group in ("document", "item", "ref"):
        with pytest.raises(ConflictError, match="补建") as conflict:
            await search_pcd(session, query.model_copy(update={"group_by": group}))
        assert conflict.value.code == "pcd_index_review_required"


def test_any_single_pcd_keyword_triggers_lookup_without_an_identifier():
    for keyword in ("PCD", "生产控制文件", "钻铆", "工况", "紧固件", "设备", "入刀", "出刀"):
        assert is_pcd_lookup(keyword), keyword
    assert is_pcd_lookup("说明 ｐｃｄ 的含义")
    assert is_pcd_lookup("查设备 R-020-L01")
    assert is_pcd_lookup("哪些 PCD 的紧固件要求引用 CPS 2003？")
    assert not is_pcd_lookup("CPS 2003 中对设备和紧固件有什么要求？")
    assert not is_pcd_lookup("在 CPS 2003 中查 PCD 对应的窝径要求")
    assert is_pcd_lookup("查设备 RCPS-002")
    assert not is_pcd_lookup("查 R-020-L01")
    assert not is_pcd_lookup("如何避免 2024-T3 层板腐蚀")


def test_scanned_grid_requires_matching_header_and_specimen_boundaries(monkeypatch):
    image = Image.new("L", (400, 600), "white")
    draw = ImageDraw.Draw(image)
    for i, columns in enumerate((1, 4, 4, 4, 4, 4, 6, 4)):
        for j in range(columns):
            x, y = 20 + j * 360 // columns, 60 + i * 60
            draw.rectangle((x, y, x + 360 // columns, y + 60), outline=0)
    expected = [(0.05, 0.5, 0.95, 0.6), (0.05, 0.6, 0.95, 0.7)]
    assert _scan_boxes(image, 2, 4) == expected
    assert not _scan_boxes(image, 1, 4)
    assert not _scan_boxes(image, 2, 5)

    monkeypatch.setattr("sag_api.parsing.pcd.page_image", lambda _: image)
    table = TABLE.split("<tr><td>(3)")[0] + "<tr><td>标准试件" + TABLE.split("<tr><td>标准试件")[1]
    table = table.replace("<td>中间层材料</td>", "").replace("<td>/</td>", "")
    for extra in ("", "<tr><td>机型 T1</td></tr>"):
        for space in ("", " ", "\n"):
            html = table.replace("<table>", "<table>" + extra).replace("总厚度(", f"总厚度{space}(")
            assert [row.bbox for row in _ocr_sheet(html, FILE, "", object()).rows] == expected
    skipped = _ocr_sheet(table.replace("(2)", "(3)", 1), FILE, "", object())
    assert all(row.bbox is None for row in skipped.rows)
    with pytest.raises(ValueError, match="header"):
        _ocr_sheet(table.replace("总厚度(mm)", "总厚度 (cm)"), FILE, "")
    with pytest.raises(ValueError, match="header"):
        _ocr_sheet(table.replace("总厚度(mm)", "总厚度</td><td>(mm)"), FILE, "")


@pytest.fixture
def text_pdf():
    words = [
        dict(text=name, x0=x, x1=x + 10, top=y, height=10)
        for name, x, y in (
            ("紧固件牌号", 10, 10),
            ("FX5-5", 25, 10),
            ("设备编号", 55, 80),
            ("R-020-L01", 75, 83),
            ("入刀侧材料", 25, 20),
            ("出刀侧材料", 55, 20),
            ("总厚度（mm）", 80, 20),
        )
    ]
    lines = [
        f"模拟数据 生产控制文件 - （{CODE}）",
        "紧固件牌号 FX5-5",
        "适用工况 入刀侧材料 出刀侧材料 总厚度（mm）",
        "（1） 2060-T8E30 (1.8) 2099-T83（1.6） 3.4",
        "标准试件",
        "设备编号",
        "R-020-L01",
    ]
    page = SimpleNamespace(
        height=100,
        width=100,
        lines=[],
        extract_words=lambda: words,
        extract_text=lambda: "\n".join(lines),
        extract_text_lines=lambda: [
            dict(text=text, chars=[], x0=10, x1=90, top=i * 10, bottom=i * 10 + 8) for i, text in enumerate(lines)
        ],
    )
    return SimpleNamespace(pages=[page, SimpleNamespace(extract_text=lambda: "档案状态 历史记录（已替代）")])


def test_text_overlay_preserves_location_and_uses_explicit_archive_status(text_pdf):
    pdf = text_pdf
    page = pdf.pages[0]
    words = page.extract_words()
    sheet = _text_sheet(pdf, "renamed.pdf", "")
    assert sheet.simulated and sheet.revision_state == "historical"
    assert sheet.rows[0].bbox == (0.1, 0.3, 0.9, 0.38)
    page_lines = page.extract_text_lines()
    assert sheet.rows[0].raw == page_lines[3]["text"]
    for y, ref in ((70, "CPS2003"), (90, "CPS2010")):
        words.append(dict(text="窝径", x0=10, x1=20, top=y, height=8))
        page_lines.append(dict(text=ref, chars=[dict(x0=80, text=ref)], top=y, bottom=y + 8))
    page.extract_text_lines = lambda: page_lines
    sheet = _text_sheet(pdf, "renamed.pdf", "")
    assert sheet.incomplete and not sheet.references and len(sheet.rows) == 1


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ("档案状态\n\t当前记录", "current"),
        ("历史记录\t\n（已替代）", "historical"),
        ("档案状态 当前记录\n历史记录（已替代）", "unknown"),
        ("历史记录", "unknown"),
    ],
)
def test_text_header_spacing_and_unambiguous_archive_status(text_pdf, history, expected):
    page, archive = text_pdf.pages
    archive.extract_text = lambda: history
    lines = page.extract_text_lines()
    page.extract_text_lines = lambda: lines
    for space in (" ", "\n"):
        lines[2]["text"] = f"适用工况 入刀侧材料 出刀侧材料 总厚度{space}（mm）"
        sheet = _text_sheet(text_pdf, FILE, "abc")
        assert sheet.revision_state == expected
        assert len(sheet.rows) == 1 and sheet.rows[0].total_um == 3400


def test_split_text_label_recovers_only_a_matching_first_page_table(tmp_path, monkeypatch, text_pdf):
    raw = tmp_path / "renamed.pdf"
    raw.write_bytes(b"synthetic PDF")
    monkeypatch.setattr("pdfplumber.open", lambda *args, **kwargs: nullcontext(text_pdf))
    monkeypatch.setattr("sag_api.parsing.pcd._scan_boxes", lambda *args: [])
    monkeypatch.setattr("sag_api.parsing.pcd.page_image", lambda _: object())
    page = text_pdf.pages[0]
    page.extract_words()[0]["text"] = "紧固件"
    recovered = extract_sheet(str(raw), raw.name, TABLE)
    assert recovered.method == "ocr" and len(recovered.rows) == 6
    assert recovered.revision_state == "historical"
    for markdown in (TABLE.replace("-RI-", "-R1-"), "<!-- page 2 of 2 -->\n" + TABLE):
        failed = extract_sheet(str(raw), raw.name, markdown)
        assert failed.incomplete and not failed.rows
    page.extract_text = lambda: f"{CODE} {CODE.replace('-RI-', '-R1-')}"
    assert extract_sheet(str(raw), raw.name, TABLE).method == "unreadable"


@pytest.fixture
async def published(tmp_path, monkeypatch):
    await init_db()
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
    async with SessionLocal() as session:
        source = Source(name="PCD test", sag_source_config_id=uuid4().hex)
        session.add(source)
        await session.flush()
        doc_id = uuid4().hex
        directory = tmp_path / storage_id(source.id) / storage_id(doc_id)
        directory.mkdir(parents=True)
        doc = Document(
            id=doc_id,
            source_id=source.id,
            filename=FILE,
            storage_path=str(directory / "original.pdf"),
            status=DocumentStatus.READY,
            sag_source_id=uuid4().hex,
            published_operation_id=uuid4().hex,
        )
        session.add(doc)
        await session.flush()
        await replace_pcd_index(session, source, doc, _ocr_sheet(TABLE, FILE, "abc"))
        await session.commit()
        source_id = source.id
        try:
            yield session, source, doc
        finally:
            await session.rollback()
            await session.execute(delete(Source).where(Source.id == source_id))
            await session.commit()


async def test_standard_evidence_names_its_own_file_even_when_the_text_lists_other_references(published):
    session, source, doc = published
    doc.filename = "CPS1234-standard.pdf"
    await session.commit()
    scope = await publication_snapshot([source])
    section = RetrievedSection(
        source_config_id=source.sag_source_config_id, source_id=doc.sag_source_id,
        chunk_id="section", heading="9.3 检验", content="引用 CPS5678",
    )
    names = await scope.evidence_filenames([section])
    event = SimpleNamespace(source_config_id=source.sag_source_config_id, chunk_id="section", title="抽取摘要")
    block = _format_sections([section], events=[event], source_refs={}, filenames=names)
    assert block == "[1] 所属文件《CPS1234-standard.pdf》 · 9.3 检验\n引用 CPS5678"
    assert "抽取摘要" in _format_sections([section], events=[event], source_refs={})
    assert not await scope.evidence_filenames([section.model_copy(update={"source_config_id": "other"})])
    doc.published_operation_id = uuid4().hex
    await session.commit()
    assert not await scope.evidence_filenames([section])


async def test_exact_filters_never_join_conditions_or_control_items(published):
    session, source, _ = published

    async def rows(**fields):
        result = await search_pcd(session, PcdSearchRequest(source_ids=[source.id], group_by="row", **fields))
        return [hit.row_no for hit in result.hits]

    exact = dict(fastener="Ｆｘ５－５", device="R-020-L01", layer_count=2, entry="2060‑t8e30", exit="2099-T83")
    assert await rows(**exact, entry_mm="1.800", exit_mm="1.6", total_mm="3.4") == [1, 6]
    assert not await rows(**exact, entry_mm="2.2", exit_mm="1.2", total_mm="3.4")
    assert not await rows(**exact, entry_mm="1.799")
    assert await rows(**exact, item="窝径", ref="CPS 2003") == [1, 2, 3, 6]
    assert not await rows(item="窝径", ref="CPS2010")
    assert not await rows(item="窝径", identifier="CPS2010")
    assert await rows(drawing="1234C56789U01", middle="2524-T3（ML）", total_mm="4.4") == [4]
    assert await rows(identifier="2024（包铝）-O-T42") == [5]
    assert not await rows(entry="2099-T83", exit="2060-T8E30")
    for term in ("7050-T7451", "FX55", "R-020-L1", "R-020-%", "X10-T2", "2524-T3", "1234C56789"):
        assert not await rows(identifier=term)
    for term in (CODE, CODE[:-2], "FX5-5", "R-020-L01", "1234C56789U01", "CPS2003"):
        assert await rows(identifier=term) == list(range(1, 7))
    assert not await rows(revision_mode="current")
    assert not await rows(revision="A")
    assert await rows(revision="B", offset=3, page_size=2) == [4, 5]
    assert await rows(identifier=CODE, row_no=6) == [6]


async def test_documents_page_by_publication_and_only_include_matching_rows(published):
    session, source, doc = published
    other = Document(
        id=uuid4().hex, source_id=source.id, filename="other.pdf", storage_path=doc.storage_path,
        status=DocumentStatus.READY, sag_source_id=uuid4().hex, published_operation_id=uuid4().hex,
    )
    session.add(other)
    await session.flush()
    await replace_pcd_index(session, source, other, _ocr_sheet(TABLE.replace("FX5-5", "FX5-6"), FILE, "abc"))
    await session.commit()
    query = PcdSearchRequest(source_ids=[source.id], total_mm="3.4", page_size=1)
    first = await search_pcd(session, query)
    assert (first.group_by, first.result_count, first.document_count, first.row_count) == ("document", 2, 2, 4)
    assert first.next_offset == 1
    second = await search_pcd(session, query.model_copy(update={"offset": first.next_offset}))
    assert second.next_offset is None
    assert [page.hits[0].document_id for page in (first, second)] == sorted([doc.id, other.id])
    for page in (first, second):
        assert len(page.hits) == 1 and page.hits[0].code == CODE
        assert [r.row_no for r in page.hits[0].rows] == [1, 6]
    values = await search_pcd(session, query.model_copy(update={"group_by": "device"}))
    assert values.result_count == 1 and values.next_offset is None
    hit = values.hits[0]
    assert (hit.value, hit.document_count, hit.row_count, hit.row_no) == ("R-020-L01", 2, 4, 1)

    # Row 1 still matches in the second index. The first index must supply its own sample.
    await session.execute(delete(PcdCondition).where(PcdCondition.index_id == hit.index_id, PcdCondition.row_no == 1))
    await session.commit()
    updated = await search_pcd(session, query.model_copy(update={"group_by": "device"}))
    sample = updated.hits[0]
    assert (sample.index_id, sample.row_no, sample.document_count, sample.row_count) == (hit.index_id, 6, 2, 3)


@pytest.mark.parametrize(("group", "offset"), [("document", 0), ("row", 3), ("device", 0)])
async def test_pcd_page_cannot_mix_counts_with_a_new_publication(published, monkeypatch, group, offset):
    session, source, doc = published
    query = PcdSearchRequest(source_ids=[source.id], group_by=group, offset=offset)
    assert (await search_pcd(session, query)).row_count == 6
    page = pcd_service._parameter_page if group == "device" else pcd_service._file_page

    async def republish_before_page(*args, **kwargs):
        async with SessionLocal() as writer:
            current = await writer.get(Document, doc.id)
            current.published_operation_id = uuid4().hex
            replacement = _ocr_sheet(TABLE, FILE, "def")
            replacement.rows = replacement.rows[:2]
            await replace_pcd_index(writer, source, current, replacement)
            await writer.commit()
        return await page(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(pcd_service, page.__name__, republish_before_page)
        with pytest.raises(ConflictError) as changed:
            await search_pcd(session, query)
        assert changed.value.code == ErrorCode.PCD_PUBLICATION_CHANGED and changed.value.retryable

    retry = await search_pcd(session, query)
    assert retry.row_count == 2 and retry.next_offset is None
    assert len(retry.hits) == (0 if offset else 1)


async def test_distinct_values_page_across_all_matches_with_exact_examples(published):
    session, source, _ = published

    async def values(group_by, **filters):
        return await search_pcd(session, PcdSearchRequest(source_ids=[source.id], group_by=group_by, **filters))

    result = await values("total_mm", page_size=2, offset=2)
    assert (result.result_count, result.row_count, result.next_offset) == (5, 6, 4)
    assert [(h.value, h.row_count, h.row_no) for h in result.hits] == [("3.4", 2, 1), ("3.8", 1, 2)]
    past = await values("total_mm", offset=5)
    assert (past.hits, past.result_count, past.next_offset) == ([], 5, None)
    assert [h.value for h in (await values("material", total_mm="3.4")).hits] == ["2060-T8E30", "2099-T83"]
    assert [h.value for h in (await values("thickness_mm", row_no=5)).hits] == ["1.27", "2"]
    assert [h.value for h in (await values("layer_count")).hits] == ["2", "3"]
    assert [h.row_no for h in (await values("middle")).hits] == [4]
    missing = await values("middle_mm", layer_count=2)
    assert (missing.document_count, missing.row_count, missing.result_count, missing.hits) == (1, 5, 0, [])
    assert [h.value for h in (await values("ref", item="窝径")).hits] == ["CPS2003"]
    assert [h.value for h in (await values("item", ref="CPS2010")).hits] == ["同轴度"]
    assert [h.value for h in (await values("item", identifier="CPS2010")).hits] == ["同轴度"]
    assert (await values("item", identifier=CODE)).result_count == 2
    assert (await values("drawing", identifier=CODE)).result_count == 2
    assert (await values("device", entry_mm="2.2", exit_mm="1.2")).result_count == 0


async def test_agent_accepts_keyword_only_and_preserves_explicit_filters(published):
    _, source, _ = published
    tool = SearchPcdConditionsTool()
    ctx = ToolContext(engine_manager=None, sources=[source], original_query="有哪些设备？")
    result = await tool.invoke({"group_by": "device"}, ctx)
    by_device = json.loads(result.content)
    assert by_device["result_count"] == 1 and by_device["hits"][0]["value"] == "R-020-L01"
    assert "row_no" not in by_device["hits"][0] and result.citations[0]["pcd"]["row_no"] == 1
    # A file-level result can anchor to an out-of-range row. That row's
    # thickness warning applies to the row detail, not to the device.
    ctx.original_query = "查 PCD 总厚 4.4 mm 的设备"
    device = await tool.invoke({"group_by": "device"}, ctx)
    assert device.citations[0]["pcd"]["row_no"] == 4
    assert "超出表头范围" not in json.loads(device.content)["hits"][0]["notes"]
    detail = await tool.invoke({"group_by": "row"}, ctx)
    assert "第 4 行超出表头范围" in json.loads(detail.content)["hits"][0]["notes"]

    ctx.original_query = "查 PCD 总厚 3.4 mm"
    result = await tool.invoke({}, ctx)
    document, = json.loads(result.content)["hits"]
    assert document["row_numbers"] == [1, 6] and "layers" not in document
    assert len(result.citations) == 1 and result.citations[0]["pcd"]["row_no"] == 1

    ctx.original_query = "查设备 R-020-L01"
    assert "pcd_row_count" not in (await tool.invoke({}, ctx)).data
    assert (await tool.invoke({"device": "R-020-L01"}, ctx)).data["pcd_row_count"] == 6


async def test_chat_cites_physical_rows_across_pages_without_guessing_from_rank(published):
    _, source, _ = published
    ctx = ToolContext(engine_manager=None, sources=[source], original_query="查设备 R-020-L01 的工况明细")
    tool = SearchPcdConditionsTool()
    first = await tool.invoke({"device": "R-020-L01", "group_by": "row", "page_size": 4}, ctx)
    assert json.loads(first.content)["page_document_count"] == 1
    ctx.citation_offset = len(first.citations)
    page = await tool.invoke({"device": "R-020-L01", "group_by": "row", "offset": 4}, ctx)
    hits = json.loads(page.content)["hits"]
    assert [hit["citation"] for hit in hits] == ["[5]", "[6]"]
    assert "index_id" not in page.content and "bbox" not in page.content
    assert page.citations[1]["pcd"] == {
        "index_id": first.citations[0]["pcd"]["index_id"], "filename": FILE, "code": CODE, "page": 1, "row_no": 6,
    }
    assert page.citations[1]["source_id"] == source.id and page.citations[1]["chunk_id"] is None

    def finalize(text, examples):
        return _finalize_answer_citations(text, first.citations + page.citations, pcd_examples=examples)

    answer, refs = finalize("第六行 [6] [999]", page.citations)
    assert "[999]" not in answer and "[6]" in answer and "工况原页示例" not in answer
    assert [(r["n"], r["mapped"]) for r in refs] == [(6, True)]
    answer, refs = finalize("共 6 行。", page.citations)
    assert "工况 5 [5]" in answer and "工况 6 [6]" in answer
    assert [(r["n"], r["mapped"]) for r in refs] == [(5, False), (6, False)]
    assert finalize("未找到。", []) == ("未找到。", [])
    assert not (await tool.invoke({"device": "R-020-L1"}, ctx)).citations

    # A one-element array may look like a valid citation, or an invalid one.
    # Neither kind of row number should affect which file gets linked.
    text = "行号 row_numbers=[2]，需复核（outside_range_rows=[9]） [6] [999]"
    answer, refs = finalize(text, page.citations)
    assert "row_numbers=`[2]`" in answer and "outside_range_rows=`[9]`" in answer
    assert "[999]" not in answer and [ref["n"] for ref in refs] == [6]
    crowded = '工况row_numbers：[2]，{"outside_range_rows": [9]} [6]'
    assert finalize(crowded, page.citations)[0] == '工况row_numbers：`[2]`，{"outside_range_rows": `[9]`} [6]'
    literal = "`row_numbers=[2]` [6]"
    assert finalize(literal, page.citations)[0] == literal


async def test_chat_retains_simulated_origin_only_for_cited_pcd_files(published):
    session, source, doc = published
    ctx = ToolContext(engine_manager=None, sources=[source], original_query="查历史 PCD")
    tool = SearchPcdConditionsTool()
    regular = await tool.invoke({}, ctx)
    assert "模拟数据" not in json.loads(regular.content)["hits"][0]["notes"]
    table = TABLE.replace("生产控制文件", "模拟数据 生产控制文件")
    await replace_pcd_index(session, source, doc, _ocr_sheet(table, FILE, "simulated"))
    await session.commit()
    ctx.citation_offset = len(regular.citations)
    simulated = await tool.invoke({}, ctx)
    item = json.loads(simulated.content)["hits"][0]
    assert "模拟数据" in item["notes"] and "第 4 行超出表头范围" in item["notes"]
    assert "档案状态未知" in item["notes"] and "OCR" in item["notes"]
    assert "outside_range_rows" not in item and "simulated" not in item
    assert simulated.citations[0]["pcd"]["simulated"] is True
    assert "模拟数据" in simulated.citations[0]["heading"]
    citations = regular.citations + simulated.citations

    def finalize(text):
        return _finalize_answer_citations(text, citations, pcd_examples=simulated.citations)

    answer, refs = finalize("文件 [1] 和 [2]。")
    assert answer.split("\n\n")[-1] == "引用 [2] 来自标有“模拟数据”的文件。"
    assert [ref["n"] for ref in refs] == [1, 2]
    assert finalize("只看第一份 [1]。")[0] == "只看第一份 [1]。"
    assert finalize("这是模拟数据 [2]。")[0] == "这是模拟数据 [2]。"
    assert finalize("共 6 行。")[0].count("模拟数据") == 1


async def test_cited_row_preview_rechecks_visibility_row_and_original(published):
    session, source, doc = published
    path = Path(doc.storage_path)
    Image.new("RGB", (120, 180), "white").save(path)
    sheet = _ocr_sheet(TABLE, FILE, hashlib.sha256(path.read_bytes()).hexdigest())
    await replace_pcd_index(session, source, doc, sheet)
    await session.commit()
    index = (await search_pcd(session, PcdSearchRequest(source_ids=[source.id]))).hits[0].index_id
    row = await session.get(PcdCondition, (index, 1))
    row.bbox = [0.1, 0.2, 0.9, 0.3]
    await session.commit()

    async def preview(number):
        return await pcd_page(session, source.id, index, row_no=number, include_hidden=False)

    with Image.open(BytesIO(await preview(1))) as image:
        assert image.getpixel((image.width // 2, image.height // 4)) != (255, 255, 255)
    assert await preview(2) == await pcd_page(session, source.id, index)
    with pytest.raises(NotFoundError):
        await preview(7)
    source.hidden = True
    await session.commit()
    with pytest.raises(NotFoundError):
        await preview(1)
    assert await pcd_page(session, source.id, index, row_no=1, include_hidden=True)
    source.hidden = False
    await session.commit()
    path.write_bytes(path.read_bytes() + b"changed")
    with pytest.raises(ConflictError):
        await preview(1)


async def test_chat_sidebar_resolves_both_views_against_the_cited_row_and_publication(published):
    session, source, doc = published
    path = Path(doc.storage_path)
    Image.new("RGB", (120, 180), "white").save(path)
    original = path.read_bytes()
    sheet = _ocr_sheet(TABLE, FILE, hashlib.sha256(original).hexdigest())
    await replace_pcd_index(session, source, doc, sheet)
    await session.commit()
    index = (await search_pcd(session, PcdSearchRequest(source_ids=[source.id]))).hits[0].index_id
    engine = SimpleNamespace(get_document_markdown=AsyncMock(return_value=TABLE))

    async def read(view, row=1):
        return await pcd_document(session, source.id, index, row, view, engine)

    assert await read("pdf") == original
    assert await read("markdown", 2) == TABLE
    engine.get_document_markdown.assert_awaited_once_with(source.sag_source_config_id, doc.sag_source_id, source=source)
    with pytest.raises(NotFoundError):
        await read("markdown", 7)
    engine.get_document_markdown.return_value = None
    assert await read("markdown") == ""
    path.write_bytes(original + b"changed")
    with pytest.raises(ConflictError):
        await read("pdf")
    path.write_bytes(original)

    async def republish(*args, **kwargs):
        await replace_pcd_index(session, source, doc, sheet)
        await session.commit()
        return "replacement"

    engine.get_document_markdown.side_effect = republish
    with pytest.raises(ConflictError) as changed:
        await read("markdown")
    assert changed.value.code == ErrorCode.PCD_PUBLICATION_CHANGED
    assert changed.value.retryable
    for view in ("pdf", "markdown"):
        with pytest.raises(NotFoundError):
            await read(view)


async def test_agent_keeps_user_identifiers_and_cannot_override_scope(published):
    _, source, _ = published
    query = "PCD 双层，紧固件 FX5-5 设备 R-020-L01，入刀侧 2060-T8E30 1.80 mm，出刀侧 2099-T83 1.6 mm。"
    assert is_pcd_lookup(query) and is_pcd_lookup(CODE)
    ctx = ToolContext(engine_manager=None, sources=[source], original_query=query)
    tool = SearchPcdConditionsTool()
    assert "source_ids" not in tool.meta.parameters["properties"]
    fields = dict(entry="2060-T8E30", entry_mm="1.8", exit="2099-T83", exit_mm="1.6", layer_count=2)
    assert "不一致" in (await tool.invoke(fields, ctx)).content
    fields.update(fastener="FX5-5", device="R-020-L01")
    assert "不一致" in (await tool.invoke({**fields, "device": "R-020-L1"}, ctx)).content
    assert "不一致" in (await tool.invoke({**fields, "exit_mm": None}, ctx)).content
    assert "不一致" in (await tool.invoke({**fields, "entry": fields["exit"], "exit": fields["entry"]}, ctx)).content
    assert "不一致" in (await tool.invoke({**fields, "entry_mm": "1.6", "exit_mm": "1.8"}, ctx)).content
    assert "无效" in (await tool.invoke({**fields, "source_ids": ["other"]}, ctx)).content
    result = await tool.invoke(fields, ctx)
    assert json.loads(result.content)["hits"][0]["row_numbers"] == [1, 6]
    assert "pcd_notice" not in result.data
    ctx.original_query = query + "只给统计数字。"
    totals = await tool.invoke({**fields, "page_size": 1}, ctx)
    assert totals.data["pcd_notice"] == "1 份文件，2 行工况。"
    for ask in ("总共有多少份文件和多少工况行？", "共几份文件、几行工况？不查询标准内容。"):
        ctx.original_query = query + ask
        assert (await tool.invoke(fields, ctx)).data["pcd_notice"] == "1 份文件，2 行工况。"
    ctx.original_query = query + "共几份文件、几行工况？列出每一条。"
    assert "pcd_notice" not in (await tool.invoke(fields, ctx)).data
    ctx.original_query = query + "只给文号和数量。"
    assert "pcd_notice" not in (await tool.invoke(fields, ctx)).data
    ctx.original_query = query
    recovered = await tool.invoke({**fields, "layer_count": None}, ctx)
    assert json.loads(recovered.content)["filters"]["layer_count"] == 2
    assert "pcd_row_count" not in (await tool.invoke({**fields, "layer_count": 3}, ctx)).data
    # A real local model omitted even a labelled total while preserving both layers.
    ctx.original_query = query + "总厚度 3.4 mm。"
    recovered = json.loads((await tool.invoke(fields, ctx)).content)
    assert recovered["filters"]["total_mm"] == "3.4" and recovered["row_count"] == 2
    assert "pcd_row_count" not in (await tool.invoke({**fields, "total_mm": "3.5"}, ctx)).data
    ctx.original_query += "另一个总厚 3.5 mm。"
    assert "pcd_row_count" not in (await tool.invoke(fields, ctx)).data
    ctx.original_query = f"查 {CODE} 第 6 行"
    assert "不一致" in (await tool.invoke({"identifier": CODE}, ctx)).content
    ctx.original_query = "查历史 PCD，设备 R-020-L01"
    assert (
        "revision_mode=all" in (await tool.invoke({"device": "R-020-L01", "revision_mode": "historical"}, ctx)).content
    )
    ctx.original_query += "，只看已替代的旧版"
    old = await tool.invoke({"device": "R-020-L01", "revision_mode": "historical"}, ctx)
    assert json.loads(old.content)["row_count"] == 0
    assert old.data["pcd_row_count"] == 0
    assert "0 份文件，0 行工况" in old.data["pcd_notice"]
    ctx.original_query = query

    async def revoked():
        return []

    ctx.resolve_visible_sources = revoked
    assert "范围已变化" in (await tool.invoke(fields, ctx)).content


async def test_agent_cannot_narrow_an_exact_document_lookup_without_user_evidence(published):
    _, source, _ = published
    ctx = ToolContext(engine_manager=None, sources=[source], original_query=f"查 {CODE} 的所有工况")
    tool = SearchPcdConditionsTool()
    for extra in (
        {"row_no": 1}, {"layer_count": 2}, {"entry_mm": "1.8"}, {"total_mm": "3.4"},
        {"revision": "A"}, {"revision_mode": "current"}, {"revision_mode": "historical"},
        {"item": "窝径"}, {"device": CODE}, {"revision": CODE},
    ):
        rejected = await tool.invoke({"identifier": CODE, **extra}, ctx)
        assert "pcd_row_count" not in rejected.data, extra

    ctx.original_query = f"查 {CODE} 入刀侧厚 1.8 mm"
    extra_side = await tool.invoke({"identifier": CODE, "entry_mm": "1.8", "exit_mm": "1.8"}, ctx)
    assert "pcd_row_count" not in extra_side.data

    for question, fields, count in (
        ("所有工况", {}, 6),
        ("截至 2025-10-28 的历史工况", {}, 6),
        ("双层工况", {"layer_count": 2}, 5),
        ("两层工况", {}, 5),
        ("三层工况", {"layer_count": 3}, 1),
        ("第六行工况", {"row_no": 6}, 1),
        ("行号 2", {"row_no": 2}, 1),
        ("第十二行", {"row_no": 12}, 0),
        ("入刀侧 2060-T8E30 (1.8)", {"entry": "2060-T8E30", "entry_mm": "1.80"}, 4),
        ("总厚 3.4 mm", {"total_mm": "3.4"}, 2),
        ("总厚三点四毫米", {"total_mm": "3.4"}, 2),
        ("B 版的窝径", {"item": "窝径", "revision": "B"}, 6),
    ):
        ctx.original_query = f"查 {CODE} 的{question}"
        result = await tool.invoke({"identifier": CODE, **fields}, ctx)
        assert result.data.get("pcd_row_count") == count, question
        assert result.content.startswith('{"filters":')


async def test_agent_enforces_explicit_revision_state_and_equipment_roles(published):
    _, source, _ = published
    ctx = ToolContext(engine_manager=None, sources=[source], original_query="查历史 PCD，紧固件 FX5-5、设备 R-020-L01")
    tool = SearchPcdConditionsTool()
    fields = {"fastener": "FX5-5", "device": "R-020-L01"}
    assert (await tool.invoke(fields, ctx)).data["pcd_row_count"] == 6
    swapped = {"fastener": "R-020-L01", "device": "FX5-5"}
    assert "不一致" in (await tool.invoke(swapped, ctx)).content
    ctx.original_query = "只查当前知识库的历史 PCD"
    assert (await tool.invoke({}, ctx)).data["pcd_row_count"] == 6
    for suffix, mode, count in (
        ("仅看已替代的旧版", "historical", 0),
        ("只查旧版", "historical", 0),
        ("只看当前", "current", 0),
        ("仅看档案标记为当前的版次", "current", 0),
        ("仅查未知状态", "unknown", 6),
    ):
        ctx.original_query = f"查 PCD，设备编号为 R-020-L01，紧固件牌号 FX5-5，{suffix}"
        result = await tool.invoke(fields, ctx)
        assert result.data["pcd_row_count"] == count
        assert json.loads(result.content)["filters"]["revision_mode"] == mode
        assert "不一致" in (await tool.invoke({**fields, "revision_mode": "all"}, ctx)).content


async def test_agent_limits_a_shared_hardware_number_to_the_requested_roles(published):
    session, source, doc = published
    # Three six-row documents match the fastener only, both roles, or the device only.
    for fastener in ("FX5-5", "R-020-L01"):
        other = Document(
            id=uuid4().hex, source_id=source.id, filename=FILE, storage_path=doc.storage_path,
            status=DocumentStatus.READY, sag_source_id=uuid4().hex, published_operation_id=uuid4().hex,
        )
        session.add(other)
        await session.flush()
        table = TABLE.replace("R-020-L01", "FX5-5").replace("FX5-5", fastener, 1)
        await replace_pcd_index(session, source, other, _ocr_sheet(table, FILE, "abc"))
    await session.commit()
    ctx = ToolContext(engine_manager=None, sources=[source], original_query="查历史 PCD，紧固件 FX5-5、设备 FX5-5")
    tool = SearchPcdConditionsTool()
    both = {"fastener": "FX5-5", "device": "FX5-5"}
    assert (await tool.invoke(both, ctx)).data["pcd_row_count"] == 6
    for field in ("fastener", "device", "identifier"):
        assert "不一致" in (await tool.invoke({field: "FX5-5"}, ctx)).content
    ctx.original_query = "查历史 PCD，紧固件和设备均为 FX5-5"
    assert (await tool.invoke(both, ctx)).data["pcd_row_count"] == 6
    ctx.original_query = "查历史 PCD，FX5-5"
    assert (await tool.invoke({"identifier": "FX5-5"}, ctx)).data["pcd_row_count"] == 18
    assert "不一致" in (await tool.invoke(both, ctx)).content
    for label, field in (("紧固件", "fastener"), ("设备", "device")):
        ctx.original_query = f"查历史 PCD，{label} FX5-5"
        assert (await tool.invoke({field: "FX5-5"}, ctx)).data["pcd_row_count"] == 12
        assert "不一致" in (await tool.invoke(both, ctx)).content


async def test_agent_binds_short_hardware_numbers_to_their_labels(published):
    _, source, _ = published
    ctx = ToolContext(engine_manager=None, sources=[source], original_query="查 PCD，设备编号 FX55")
    tool = SearchPcdConditionsTool()
    assert (await tool.invoke({"device": "FX55"}, ctx)).data["pcd_row_count"] == 0
    for fields in ({}, {"fastener": "FX55"}, {"device": "FX55", "fastener": "FX55"}):
        assert "不一致" in (await tool.invoke(fields, ctx)).content
    ctx.original_query = "查 PCD，列出各设备 3mm 总厚度的工况"
    assert (await tool.invoke({"total_mm": "3"}, ctx)).data["pcd_row_count"] == 1


async def test_agent_limits_a_shared_material_to_the_requested_layers(published):
    session, source, doc = published
    table = TABLE.replace("2099-T83", "2060-T8E30", 1)
    await replace_pcd_index(session, source, doc, _ocr_sheet(table, FILE, "abc"))
    await session.commit()
    ctx = ToolContext(engine_manager=None, sources=[source], original_query="查 PCD，入刀侧 2060-T8E30")
    tool = SearchPcdConditionsTool()
    entry = {"entry": "2060-T8E30"}
    both = {**entry, "exit": "2060-T8E30"}
    assert (await tool.invoke(entry, ctx)).data["pcd_row_count"] == 5
    assert "不一致" in (await tool.invoke(both, ctx)).content
    for query in ("入刀侧 2060-T8E30，出刀侧 2060-T8E30", "入刀侧和出刀侧均为 2060-T8E30"):
        ctx.original_query = "查 PCD，" + query
        assert (await tool.invoke(both, ctx)).data["pcd_row_count"] == 1
        assert "不一致" in (await tool.invoke(entry, ctx)).content
    ctx.original_query = "查 PCD，入刀侧和出刀侧均为 2060-T8E30（1.8 mm）"
    assert "不一致" in (await tool.invoke({**both, "entry_mm": "1.8"}, ctx)).content
    complete = await tool.invoke({**both, "entry_mm": "1.8", "exit_mm": "1.8"}, ctx)
    assert complete.data["pcd_row_count"] == 0


async def test_agent_accepts_redundant_matching_revision_and_requires_complete_control_name(published):
    session, source, doc = published
    await replace_pcd_index(session, source, doc, _ocr_sheet(TABLE.replace("同轴度", "M12"), FILE, "abc"))
    await session.commit()
    ctx = ToolContext(engine_manager=None, sources=[source], original_query=f"查 {CODE}")
    tool = SearchPcdConditionsTool()
    for fields in ({}, {"revision": "B"}):
        assert (await tool.invoke({"identifier": CODE, **fields}, ctx)).data["pcd_row_count"] == 6
    assert "不一致" in (await tool.invoke({"identifier": CODE, "revision": "A"}, ctx)).content
    for label, item, partial in (("控制项", "窝径", "径"), ("控制项 ", "M12", "M1"), ("的", "窝径", "窝")):
        ctx.original_query = f"查 {CODE}{label}{item}的引用号"
        assert (await tool.invoke({"identifier": CODE, "item": item}, ctx)).data["pcd_row_count"] == 6
        rejected = await tool.invoke({"identifier": CODE, "item": partial}, ctx)
        assert "不一致" in rejected.content and "pcd_row_count" not in rejected.data


async def test_agent_preserves_material_suffixes_inline_thickness_and_chinese_totals(published):
    session, source, doc = published
    entries = ("7075(1.5)", "7075(1.6)", "2524-T3(包铝)(1.5)", "2524-T3(ML2)(1.5)", "A286(1.5)")
    rows = "".join(
        f"<tr><td>({i})</td><td>{grade}</td><td>/</td><td>M2-T3({exit_mm})</td><td>{total}</td></tr>"
        for i, (grade, exit_mm, total) in enumerate(
            zip(entries, ("1.6", "1.6", "1.6", "1.6", "9"), ("3.1", "3.2", "3.1", "3.1", "10.5"), strict=True), 1
        )
    )
    table = TABLE.split("<tr><td>（1）")[0] + rows + "<tr><td>标准试件" + TABLE.split("<tr><td>标准试件")[1]
    await replace_pcd_index(session, source, doc, _ocr_sheet(table, FILE, "abc"))
    await session.commit()
    ctx = ToolContext(engine_manager=None, sources=[source], original_query="")
    tool = SearchPcdConditionsTool()

    async def ask(question, **fields):
        ctx.original_query = f"查 {CODE} 的{question}"
        return await tool.invoke({"identifier": CODE, **fields}, ctx)

    for i, grade in ((3, "2524-T3(包铝)"), (4, "2524-T3(ML2)")):
        question = "入刀侧 " + grade
        assert json.loads((await ask(question, entry=grade)).content)["hits"][0]["row_numbers"] == [i]
        assert "不一致" in (await ask(question, entry="2524-T3")).content
    for i, grade in ((1, "7075"), (5, "A286")):
        question = f"入刀侧 {grade}(1.5)"
        result = await ask(question, entry=grade, entry_mm="1.5")
        assert json.loads(result.content)["hits"][0]["row_numbers"] == [i]
        assert "不一致" in (await ask(question, entry=grade)).content
        assert "不一致" in (await ask(question, entry=grade, entry_mm="1.6")).content
    for question in ("总厚十点五毫米", "总厚10.5毫米"):
        for fields in ({}, {"total_mm": "10.5"}):
            data = json.loads((await ask(question, **fields)).content)
            assert data["filters"]["total_mm"] == "10.5" and data["hits"][0]["row_numbers"] == [5]
        assert "不一致" in (await ask(question, total_mm="10.4")).content
    assert "无效" in (await ask("总厚十点点五毫米")).content


async def _published_scan(session, source, doc):
    raw = Path(doc.storage_path)
    Image.new("RGB", (120, 180), "white").save(raw)
    parsed = raw.with_name("parsed.ocr.md")
    parsed.write_bytes(TABLE.encode())
    job = Job(
        document_id=doc.id,
        source_id=source.id,
        type=JobType.PROCESS_DOCUMENT,
        status=JobStatus.SUCCEEDED,
        payload={
            "processing_identity": {"original_sha256": hashlib.sha256(raw.read_bytes()).hexdigest()},
            "parsed_artifact": {"path": str(parsed)},
            "process_request": {
                "context": {
                    "operation_id": doc.published_operation_id,
                    "request_digest": hashlib.sha256(parsed.read_bytes()).hexdigest(),
                }
            },
        },
    )
    session.add(job)
    await session.commit()
    await session.refresh(doc)
    return job, raw, parsed


@pytest.mark.parametrize("filename", [FILE, "renamed.pdf"])
async def test_reindex_only_uses_published_artifacts_and_checks_both_digests(published, filename):
    session, source, doc = published
    doc.filename = filename
    job, raw, parsed = await _published_scan(session, source, doc)
    saved = (doc.updated_at, doc.sag_source_id, doc.published_operation_id)
    assert len((await prepare_pcd_index(doc, job)).rows) == 6
    request = PcdIndexRequest(source_id=source.id)
    result = await index_pcd_batch(session, request)
    assert result.model_dump() == {"scanned": 1, "indexed": 1, "incomplete": 0, "next_id": None}
    await session.refresh(doc)
    assert (doc.updated_at, doc.sag_source_id, doc.published_operation_id) == saved
    hits = await search_pcd(session, PcdSearchRequest(source_ids=[source.id]))
    assert hits.row_count == 6
    assert (await pcd_page(session, source.id, hits.hits[0].index_id)).startswith(b"\x89PNG")

    parsed.write_bytes(TABLE.replace("FX5-5", "FX5-9").encode())
    assert (await index_pcd_batch(session, request)).incomplete == 1
    changed = await search_pcd(session, PcdSearchRequest(source_ids=[source.id]))
    assert not changed.hits and changed.issues[0].filename == filename
    with pytest.raises(NotFoundError):
        await pcd_page(session, source.id, hits.hits[0].index_id)
    parsed.write_bytes(TABLE.encode())
    raw.write_bytes(raw.read_bytes() + b"changed")
    assert (await prepare_pcd_index(doc, job)).method == "unreadable"


@pytest.mark.parametrize(("failure", "attempts"), [(OSError, 2), (ArtifactValidationError, 1)])
async def test_unverified_markdown_hides_all_old_results_and_retries_without_losing_rows(
    published, monkeypatch, caplog, failure, attempts,
):
    session, source, doc = published
    await _published_scan(session, source, doc)
    request = PcdSearchRequest(source_ids=[source.id])
    index = (await search_pcd(session, request)).hits[0].index_id
    batch = PcdIndexRequest(source_id=source.id, build_id="retry")
    read = Mock(side_effect=failure("unavailable"))
    monkeypatch.setattr("sag_api.services.pcd_service.read_publication_markdown", read)
    result = await index_pcd_batch(session, batch)
    assert (result.indexed, result.incomplete, read.call_count) == (0, 1, attempts)
    detail = f"document_id={doc.id} stage=read_markdown reason={failure.__name__} retryable={failure is OSError}"
    assert detail in caplog.text
    for group in ("document", "row", "item", "entry_mm"):
        found = await search_pcd(session, request.model_copy(update={"group_by": group}))
        assert (found.indexed_documents, found.incomplete_documents, found.row_count) == (0, 1, 0)
        assert not found.hits
    with pytest.raises(NotFoundError):
        await pcd_page(session, source.id, index, row_no=1)
    engine = SimpleNamespace(get_document_markdown=AsyncMock())
    for view in ("pdf", "markdown"):
        with pytest.raises(NotFoundError):
            await pcd_document(session, source.id, index, 1, view, engine)
    engine.get_document_markdown.assert_not_awaited()
    retained = select(func.count()).select_from(PcdCondition).where(PcdCondition.index_id == index)
    assert await session.scalar(retained) == 6
    read.side_effect = [OSError("once"), TABLE]
    assert (await index_pcd_batch(session, batch)).indexed == 1
    assert (await search_pcd(session, request)).row_count == 6
    assert not await session.scalar(retained)


async def test_replayed_build_checks_committed_publications_before_reading_again(published, monkeypatch):
    session, source, doc = published
    await session.execute(delete(PcdIndex).where(PcdIndex.document_id == doc.id))
    for i in range(19):
        session.add(Document(
            source_id=source.id, filename=FILE, storage_path=f"dummy-{i}.pdf", status=DocumentStatus.READY,
            sag_source_id=uuid4().hex, published_operation_id=uuid4().hex,
        ))
    await session.commit()
    sheet = _ocr_sheet(TABLE, FILE, "abc")
    sheet.rows = sheet.rows[:2]
    started, release = Event(), Event()
    reads = []

    def read_one(document, *_):
        reads.append(document.id)
        if len(reads) == 20:
            started.set()
            assert release.wait(15)
        return sheet

    monkeypatch.setattr("sag_api.services.pcd_service._read_sheet", read_one)

    async def build(cursor=None, build_id="first"):
        async with SessionLocal() as worker:
            request = PcdIndexRequest(source_id=source.id, after_id=cursor, build_id=build_id)
            return await index_pcd_batch(worker, request)

    first = await build()
    assert first.indexed == 10 and first.next_id
    second = asyncio.create_task(build(first.next_id))
    try:
        assert await asyncio.to_thread(started.wait, 10)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(second), timeout=0.01)
        query = PcdSearchRequest(source_ids=[source.id])
        async with SessionLocal() as observer:
            assert (await search_pcd(observer, query)).row_count == 20
        pending_retry = asyncio.create_task(build(first.next_id))
        await asyncio.sleep(0)
        assert not pending_retry.done()
    finally:
        release.set()
    completed = await second
    assert completed.next_id is None and completed.indexed == 10
    assert await pending_retry == completed
    assert await build() == first
    assert await build(first.next_id) == completed
    assert len(reads) == len(set(reads)) == 20
    async with SessionLocal() as observer:
        found = await search_pcd(observer, query)
        assert (found.document_count, found.row_count) == (20, 40)
    doc.published_operation_id = uuid4().hex
    await session.commit()
    await build()
    await build(first.next_id)
    assert reads[20:] == [doc.id]
    await session.execute(delete(PcdIndex).where(PcdIndex.document_id == doc.id))
    await session.commit()
    assert await session.get(PcdIndexProgress, doc.id) is None
    await build()
    await build(first.next_id)
    assert reads[21:] == [doc.id]
    await build(build_id="fresh")
    await build(first.next_id, build_id="fresh")
    assert len(reads) == 42


async def test_index_progress_upgrades_an_existing_edition_b_database_and_follows_backup_reset(tmp_path, monkeypatch):
    database = tmp_path / "b.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{database}")

    @event.listens_for(engine.sync_engine, "connect")
    def enable_foreign_keys(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    monkeypatch.setattr("sag_api.core.db.engine", engine)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        legacy = [table for name, table in Base.metadata.tables.items() if name != "pcd_index_progress"]
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all, tables=legacy)
        async with sessions.begin() as session:
            source = Source(name="PCD storage", sag_source_config_id=uuid4().hex)
            session.add(source)
            await session.flush()
            doc = Document(
                source_id=source.id, filename=FILE, storage_path="original.pdf", status=DocumentStatus.READY,
                sag_source_id=uuid4().hex, published_operation_id=uuid4().hex,
            )
            session.add(doc)
            await session.flush()
            await replace_pcd_index(session, source, doc, _ocr_sheet(TABLE, FILE, "abc"))
        await init_db()
        await init_db()
        async with sessions() as session:
            assert (await search_pcd(session, PcdSearchRequest(source_ids=[source.id]))).row_count == 6
            monkeypatch.setattr("sag_api.services.pcd_service._read_sheet", lambda *_: _ocr_sheet(TABLE, FILE, "abc"))
            await index_pcd_batch(session, PcdIndexRequest(source_id=source.id, build_id="upgrade"))
        snapshot = tmp_path / "backup.db"
        create_sqlite_backup(database, snapshot)
        await clear_knowledge_domain(sessions, snapshot=snapshot)
        for path, expected in ((snapshot, 1), (database, 0)):
            with closing(sqlite3.connect(path)) as copy:
                assert copy.execute("PRAGMA foreign_key_check").fetchall() == []
                assert copy.execute("SELECT count(*) FROM pcd_index_progress").fetchone() == (expected,)
                assert copy.execute("SELECT count(*) FROM pcd_conditions").fetchone() == (expected * 6,)
    finally:
        await engine.dispose()


async def test_only_committed_progress_can_skip_a_pdf_and_ordinary_files_can_be_reused(published, monkeypatch):
    session, source, doc = published
    ordinary = Document(
        source_id=source.id, filename="notes.pdf", storage_path="notes.pdf", status=DocumentStatus.READY,
        sag_source_id=uuid4().hex, published_operation_id=uuid4().hex,
    )
    session.add(ordinary)
    await session.commit()
    query = PcdIndexRequest(source_id=source.id, build_id="interrupted")
    prior = await session.scalar(select(PcdIndex.id).where(PcdIndex.document_id == doc.id))
    reads = Mock(side_effect=lambda document, *_: _ocr_sheet(TABLE, FILE, "abc") if document.id == doc.id else None)
    monkeypatch.setattr("sag_api.services.pcd_service._read_sheet", reads)
    async with SessionLocal() as interrupted:
        commit = interrupted.commit

        async def fail_before_write_commit():
            if interrupted.in_transaction() and await interrupted.get(PcdIndexProgress, ordinary.id):
                raise RuntimeError("interrupted before commit")
            await commit()

        monkeypatch.setattr(interrupted, "commit", fail_before_write_commit)
        with pytest.raises(RuntimeError, match="before commit"):
            await index_pcd_batch(interrupted, query)
    assert not await session.get(PcdIndexProgress, doc.id)
    assert not await session.get(PcdIndexProgress, ordinary.id)
    assert await session.get(PcdIndex, prior)
    assert (await index_pcd_batch(session, query)).indexed == 1
    assert reads.call_count == 4
    assert (await index_pcd_batch(session, query)).indexed == 1
    assert reads.call_count == 4
    await session.delete(ordinary)
    await session.commit()
    assert not await session.get(PcdIndexProgress, ordinary.id)


async def test_package_markdown_only_snapshot_is_not_a_published_pdf(published):
    session, source, doc = published
    doc.octx_document_id = str(uuid4())
    query = PcdSearchRequest(source_ids=[source.id])
    assert (await search_pcd(session, query)).row_count == 6
    for name in ("snapshot.md", f"{doc.id}_snapshot.md"):
        doc.storage_path = str(Path(doc.storage_path).with_name(name))
        await session.commit()
        assert (await index_pcd_batch(session, PcdIndexRequest(source_id=source.id))).scanned == 0
        assert (await search_pcd(session, query)).row_count == 0


async def test_missing_markdown_only_invalidates_a_known_publication(published):
    session, source, doc = published
    doc.filename = "renamed.pdf"
    await session.commit()
    request = PcdIndexRequest(source_id=source.id)
    assert (await index_pcd_batch(session, request)).incomplete == 1
    # A later ordinary PDF must not inherit the earlier publication's PCD status.
    doc.published_operation_id = uuid4().hex
    await session.commit()
    result = await index_pcd_batch(session, request)
    assert (result.scanned, result.indexed, result.incomplete) == (1, 0, 0)
    assert not (await search_pcd(session, PcdSearchRequest(source_ids=[source.id]))).issues


@pytest.mark.parametrize(
    "fields",
    [
        {"source_ids": []},
        {"layer_count": 2, "middle": "A"},
        {"entry_mm": "1.0001"},
        {"exit_mm": "0"},
        {"total_mm": "1in"},
        {"unknown_filter": "value"},
        {"group_by": "unknown_field"},
        {"layer_count": 2, "entry_mm": "1.8", "exit_mm": "1.6", "total_mm": "3.6"},
    ],
)
def test_invalid_filters_fail_closed(fields):
    with pytest.raises(ValidationError):
        PcdSearchRequest(**fields)


async def test_publication_scope_replacement_deletion_and_preview(published):
    session, source, doc = published
    request = PcdSearchRequest(source_ids=[source.id], page_size=2)
    result = await search_pcd(session, request)
    assert (result.document_count, result.row_count, result.next_offset) == (1, 6, None)
    old = result.hits[0].index_id
    doc.status = DocumentStatus.FAILED  # failed reprocessing retains the previous publication
    source.hidden = True
    await session.commit()
    with pytest.raises(NotFoundError):
        await search_pcd(session, request)
    assert (await search_pcd(session, request, include_hidden=True)).row_count == 6
    assert old not in {r.index_id for r in (await search_pcd(session, PcdSearchRequest())).hits}
    assert old not in {r.index_id for r in (await search_pcd(session, PcdSearchRequest(), include_hidden=True)).hits}
    source.hidden = False
    await session.commit()
    with pytest.raises(NotFoundError):
        await search_pcd(session, PcdSearchRequest(source_ids=[source.id, "missing"]))
    with pytest.raises(NotFoundError):
        await pcd_page(session, "wrong", old)

    doc.published_operation_id = uuid4().hex
    await session.commit()
    assert not (await search_pcd(session, request)).hits
    with pytest.raises(NotFoundError):
        await pcd_page(session, source.id, old)
    await replace_pcd_index(session, source, doc, _ocr_sheet(TABLE.replace("FX5-5", "FX5-6"), FILE, "abc"))
    await session.commit()
    new = (await search_pcd(session, request)).hits[0]
    assert new.fastener == "FX5-6" and new.index_id != old
    assert not await session.scalar(select(func.count()).select_from(PcdCondition).where(PcdCondition.index_id == old))
    Path(doc.storage_path).write_bytes(b"changed")
    with pytest.raises(ConflictError):
        await pcd_page(session, source.id, new.index_id)
    doc.status = DocumentStatus.DELETING
    await session.commit()
    assert (await search_pcd(session, request)).indexed_documents == 0
    source.status = SourceStatus.DELETING
    await session.commit()
    with pytest.raises(NotFoundError):
        await search_pcd(session, request)
