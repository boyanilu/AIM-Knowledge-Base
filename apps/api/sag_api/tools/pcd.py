"""Scoped, read-only agent access to the same exact search as the PCD form."""

from __future__ import annotations

import json
import re
from collections import Counter

from pydantic import ValidationError

from sag_api.core.db import SessionLocal
from sag_api.parsing.pcd import MATERIAL, MATERIAL_SUFFIX, PCD_CODE, identifier, microns
from sag_api.schemas.pcd import PcdDocumentHit, PcdFile, PcdFilters, PcdOrigin, PcdSearchRequest
from sag_api.services.pcd_service import search_pcd
from sag_api.tools.base import Tool, ToolContext, ToolMeta, ToolResult

PCD_TOOL = "search_pcd_conditions"
_PCD_KEYWORDS = ("PCD", "生产控制文件", "钻铆", "工况", "紧固件", "设备", "入刀", "出刀")
_CPS = re.compile(r"(?<![A-Z0-9-])CPS(?:\s*\d+)?(?![A-Z0-9])")
_FILE_FIELDS = {"device", "fastener", "revision", "drawing", "item", "ref"}
# Numeric parentheses describe thickness. Lettered suffixes belong to the
# grade, including forms such as 2524-T3(ML2) and 2024(包铝)-O-T42.
_KEY = re.compile(
    r"(?<![A-Z0-9-])(?:[A-Z0-9]+(?:-[A-Z0-9]+)+|CPS ?\d{4,}"
    r"|(?=[A-Z0-9]*[A-Z])[A-Z0-9]{5,}|[A-Z0-9]+(?=\([A-Z\u4e00-\u9fff]))" + MATERIAL_SUFFIX
)
# A shared value can bind up to three layers, e.g. 入刀侧和出刀侧均为 7075.
_LABELS = (
    r"{0}(?:\s*[和与及、]\s*{0}(?:\s*[和与及、]\s*{0})?"
    r"\s*(?:均|都|同)?(?:使用|用|(?=[为是:=])))?[为是:=\s]*"
)
_HARDWARE = re.compile(
    _LABELS.format(r"(紧固件|设备)(?:牌号|编号|型号)?")
    + r"([A-Z0-9]+(?:-[A-Z0-9]+)+|(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]+)(?![A-Z0-9-])"
)
_CONTROL = re.compile(r"控制项(?:名称)?[为是:=\s「“\"']*")
_DATE = re.compile(r"\d{4}-(?:0?[1-9]|1[0-2])(?:-(?:0?[1-9]|[12]\d|3[01]))?")
_MM = re.compile(r"(?<![A-Z0-9.])(\d+(?:\.\d+)?)\s*(?:MM|毫米)(?![A-Z])")
_SIDE = re.compile(_LABELS.format(r"(入刀|中间|出刀|总厚)(?:侧|层|度)?(?:材料)?(?:牌号|编号)?"))
_SIDE_FIELDS = {"入刀": "entry", "中间": "middle", "出刀": "exit", "总厚": "total"}
_LAYER_COUNT = re.compile(r"([双两二三]|(?<![A-Z0-9.-])[23])\s*层")
_THICKNESS = re.compile(r"[\s,(]*(?:厚度?)?[为:=\s]*(\d+(?:\.\d+)?)\s*(?:MM|毫米|\)|(?=[,。]|$))")
_FIELDS = ("fastener", "device", "drawing", "ref", "entry", "middle", "exit")
_DIGITS = str.maketrans("〇零一二两三四五六七八九点", "001223456789.")
_CHINESE_MM = re.compile(r"[〇零一二两三四五六七八九十百点]+(?=\s*(?:MM|毫米))")
_ORDINAL = r"([0-9〇零一二两三四五六七八九十百]{1,5})"
_ROW = re.compile(rf"第\s*{_ORDINAL}\s*(?:行|[个条]工况)|行号[为是:=\s]*{_ORDINAL}")
_COUNTS_ONLY = re.compile(
    r"(?:[只仅](?:给|需|要|告诉|返回|输出|显示)[^，,。！？!?\n]*(?:数量|数字|总数|行数)"
    r"|(?:几|多少)份文件[和及、,，\s]*(?:几|多少)(?:行(?:适用)?工况|工况行))"
    r"[。！？.!?\s]*(?:(?:不查|无需)[^，,。！？!?\n]+[。.!！\s]*)?$"
)
_REVISION_HINT = {
    "historical": r"旧版|历史版|已(?:被)?替代|HISTORICAL",
    "current": r"当前版|现行|标记为当前|[仅只][看查]当前|CURRENT",
    "unknown": r"未知|未标|UNKNOWN",
}
_REVISION_LIMIT = re.compile(
    r"(?:[仅只]\s*(?:限|看|查(?:询|看)?|要|显示|返回|检索)?|档案状态[为是:=])\s*(?:档案状态|(?:档案)?标记)?[为是:=\s]*"
    r"(?:(?P<historical>旧版|历史版|已(?:被)?替代|HISTORICAL)"
    r"|(?P<current>当前(?=版|记录|的?版次|[^\u4e00-\u9fff]|$)|现行|CURRENT)|(?P<unknown>未知|未标|UNKNOWN))"
)


def _row_number(value: str) -> int:
    value = value.translate(_DIGITS)
    for unit, scale in (("百", 100), ("十", 10)):
        head, found, tail = value.partition(unit)
        if found:
            return int(head or 1) * scale + _row_number(tail or "0")
    return int(value)


def _query_keys(text: str) -> set[str]:
    return {
        identifier(k) for k in _KEY.findall(_MM.sub(" ", text))
        if any(c.isdigit() for c in k) and not _DATE.fullmatch(k)
    }


def is_cps_lookup(query: str) -> bool:
    """Distinguish the standard's own clauses from PCDs referencing it."""
    text = identifier(query)
    standard = _CPS.search(text)
    if not standard:
        return False
    if "PCD" not in text and "生产控制文件" not in text:
        return True
    return text[standard.end():].lstrip().startswith(("中", "里", "原文", "条款"))


def is_pcd_lookup(query: str) -> bool:
    text = identifier(query)
    return any(keyword in text for keyword in _PCD_KEYWORDS) and not is_cps_lookup(text)


def _measurements_text(query: str) -> str:
    def decimal(match: re.Match) -> str:
        whole, dot, fraction = match[0].translate(_DIGITS).partition(".")
        if not re.fullmatch(r"\d{1,5}|[1-9]?十\d?|[1-9]?百(?:0?[1-9]|[1-9]十\d?)?", whole):
            raise ValueError("Invalid whole millimetres")
        if dot and not fraction.isdigit():
            raise ValueError("Invalid fractional millimetres")
        return f"{_row_number(whole)}{dot}{fraction}"

    return _CHINESE_MM.sub(decimal, identifier(query))


def _matches_control(text: str, item: str) -> bool:
    # An ASCII word boundary cannot distinguish 径 from 窝径. Bind the
    # complete name to its label or a standalone mention such as 的窝径.
    name = re.compile(re.escape(item) + r"(?=$|[^A-Z0-9\u4e00-\u9fff-]|的|所|对应|引用|要求|是|为|有)")
    labels = list(_CONTROL.finditer(text))
    if labels:
        return any(name.match(text, label.end()) for label in labels)
    return bool(re.search(r"(?:^|[^A-Z0-9\u4e00-\u9fff-]|的|查|询|看|问)" + name.pattern, text))


def _matches_input(text: str, filters: PcdFilters) -> bool:
    """Match the model's restrictions in both directions, including duplicate thicknesses."""
    supplied = _query_keys(text)
    assigned = {(field, key) for field in _FIELDS if (key := getattr(filters, field))}
    requested = {key for _, key in assigned}
    if any(key.startswith("PCD-") for key in requested):
        return False  # A document number cannot double as a fastener, material, etc.
    if filters.identifier:
        requested.add(filters.identifier)
    if filters.item:
        if not _matches_control(text, filters.item):
            return False
        supplied.discard(filters.item)
    if not supplied <= requested or requested.intersection((filters.item, filters.revision)):
        return False
    if filters.revision:
        if filters.identifier and PCD_CODE.fullmatch(filters.identifier):
            if filters.revision != filters.identifier.rpartition("-")[2]:
                return False
        else:
            requested.add(filters.revision)
    labelled = {
        ("fastener" if label == "紧固件" else "device", key)
        for *labels, key in _HARDWARE.findall(text) if not _MM.fullmatch(key)
        for label in labels if label
    }
    values = (filters.entry_mm, filters.middle_mm, filters.exit_mm, filters.total_mm)
    try:
        rows = {_row_number(ordinal or label) for ordinal, label in _ROW.findall(text)}
        if rows != ({filters.row_no} if filters.row_no else set()):
            return False
        # An inline value like M1-T8 (1.8) may lack a unit. Deduplicate values
        # found by both patterns by text position, never by numeric equality.
        measurements = {m.start(1): (microns(m[1]),) for m in _MM.finditer(text)}
        for label in _SIDE.finditer(text):
            fields = {_SIDE_FIELDS[side] for side in label.groups() if side}
            if "total" in fields and len(fields) > 1:
                return False
            pos = label.end()
            key = MATERIAL.match(text, pos) if "total" not in fields and not _MM.match(text, pos) else None
            if key and any(c.isdigit() for c in key[0]) and not re.fullmatch(r"\d+\.\d+|\d{1,3}", key[0]):
                labelled.update((field, identifier(key[0])) for field in fields)
                pos = key.end()
            if thickness := _THICKNESS.match(text, pos):
                amount = microns(thickness[1])
                if any(amount != microns(getattr(filters, f"{field}_mm") or "") for field in fields):
                    return False
                measurements[thickness.start(1)] = (amount,) * len(fields)
        if Counter(v for group in measurements.values() for v in group) != Counter(microns(v) for v in values if v):
            return False
    except ValueError:
        return False
    # Reusing a labelled number in another field silently adds an AND condition.
    # Compare roles only for those numbers, leaving unrelated identifiers alone.
    labelled_keys = {key for _, key in labelled}
    if labelled != {(field, key) for field, key in assigned if key in labelled_keys}:
        return False
    text = re.sub(r"CPS +(?=\d)", "CPS", text)
    # Without labels, each extra restriction needs its own mention.
    unlabelled = Counter(key for _, key in assigned if key not in labelled_keys)
    for key in requested:
        mentions = re.findall(r"(?<![A-Z0-9-])" + re.escape(key) + r"(?![A-Z0-9-])", text)
        if len(mentions) < max(1, unlabelled[key]):
            return False
    return True


def _review_notes(hit: PcdOrigin, outside: list[int]) -> str:
    """Give chat the review labels in prose, separate from the [n] citation."""
    notes = {
        "current": "档案标记为当前",
        "historical": "档案标记为已替代",
        "unknown": "档案状态未知",
    }
    labels = [notes[hit.revision_state]]
    if hit.simulated:
        labels.append("模拟数据")
    if hit.method == "ocr":
        labels.append("OCR 识别结果待复核")
    if outside:
        labels.append(f"第 {'、'.join(map(str, outside))} 行超出表头范围，需复核")
    return "。".join(labels) + "。"


class SearchPcdConditionsTool(Tool):
    meta = ToolMeta(
        name=PCD_TOOL,
        description=(
            "精确查找 PCD。逐字保留所有编号及前导零，未提供的条件省略。可以不传筛选条件。"
            "默认 group_by=document，要求工况明细才用 row，问某一参数的取值时用对应字段名分组。"
            "PCD 文号或不限层位的材料编号用 identifier，不可分别查三个层位再合计。"
            "fastener 是紧固件，device 是设备，entry/middle/exit 是入刀侧/中间层/出刀侧。"
            "厚度用十进制毫米字符串，用户指定总厚度时用 total_mm。所有条件须同时匹配同一工况行。"
            "“查历史 PCD”指查全部版次，省略 revision_mode。仅在明确限定旧版时用 historical。"
        ),
        parameters=PcdFilters.model_json_schema(),
    )

    async def invoke(self, args: dict, ctx: ToolContext) -> ToolResult:
        if not ctx.sources or len(ctx.sources) > 256:
            return ToolResult(content="当前范围没有可用的 PCD 索引或范围过大，请指定一个已建库的信源。")
        # Bind only unambiguous user-supplied values. Never infer a total from
        # the layers, or replace a conflicting proposal from the model.
        try:
            text = _measurements_text(ctx.original_query or "")
        except ValueError:
            return ToolResult(content="未执行查询。厚度数值无效，请核对毫米数。")
        modes = {match.lastgroup for match in _REVISION_LIMIT.finditer(text)}
        if len(modes) > 1:
            return ToolResult(content="未执行查询。一次只能限定一种档案状态。")
        if modes:
            mode = next(iter(modes))
            if args.get("revision_mode") not in (None, mode):
                return ToolResult(content=f"未执行查询。档案状态与用户输入不一致，请用 revision_mode={mode}。")
            args = {**args, "revision_mode": mode}
        labels = re.sub(r"第\s*[二三23]\s*层", "", text)
        counts = {2 if label in ("双", "两", "二", "2") else 3 for label in _LAYER_COUNT.findall(labels)}
        if len(counts) == 1 and args.get("layer_count") is None:
            args = {**args, "layer_count": next(iter(counts))}
        totals = [m[1] for label in _SIDE.finditer(text) if label[1] == "总厚" and (m := _MM.match(text, label.end()))]
        if len(totals) == 1 and args.get("total_mm") is None:
            args = {**args, "total_mm": totals[0]}
        try:
            filters = PcdFilters.model_validate(args)
        except ValidationError:
            return ToolResult(content="未执行查询。工况参数无效，请核对层数、编号和各层厚度，不要省略已给条件。")
        hint = _REVISION_HINT.get(filters.revision_mode)
        if text and not modes and hint and not re.search(hint, text):
            return ToolResult(content="用户未指定此档案状态，请用 revision_mode=all 查询全部版次。")
        if ctx.original_query and (
            (filters.layer_count is not None and counts != {filters.layer_count})
            or not _matches_input(text, filters)
        ):
            supplied = {filters.identifier, *(getattr(filters, name) for name in _FIELDS)}
            missing = _query_keys(text) - supplied
            hint = "请补全编号 " + "、".join(sorted(missing)) if missing else "请核对编号、行号、层数、方向和厚度"
            return ToolResult(content=f"未执行查询。编号或工况与用户输入不一致。{hint}，不要修改其他筛选条件。")
        if ctx.resolve_visible_sources:
            visible = {(s.id, s.sag_source_config_id) for s in await ctx.resolve_visible_sources()}
            if any((s.id, s.sag_source_config_id) not in visible for s in ctx.sources):
                return ToolResult(content="知识库范围已变化，请重新查询。")
        filters.page_size = min(filters.page_size, 10)
        request = PcdSearchRequest(source_ids=[s.id for s in ctx.sources], **filters.model_dump())
        async with SessionLocal() as session:
            result = await search_pcd(session, request, include_hidden=ctx.explicit_source_scope)

        hits = []
        citations = []
        for n, hit in enumerate(result.hits, ctx.citation_offset + 1):
            item = hit.model_dump(
                exclude={
                    "raw", "bbox", "document_id", "source_id", "index_id", "drawings", "references", "rows",
                    "revision_state", "simulated", "method", "outside_range",
                }
            )
            # One original-page link per displayed unit. Keep every matched row
            # number without expanding a file into a page of repeated citations.
            if isinstance(hit, PcdDocumentHit):
                location = hit.rows[0]
                item["row_numbers"] = [row.row_no for row in hit.rows]
                outside = [row.row_no for row in hit.rows if row.outside_range]
                item["row_no"] = location.row_no
            else:
                location = hit
                outside = [hit.row_no] if hit.outside_range else []
                if filters.group_by in _FILE_FIELDS:
                    # The physical row is only a preview anchor. It does not
                    # own the document's equipment or control references.
                    item.pop("row_no")
                    outside = []
            item["notes"] = _review_notes(hit, outside)
            item["citation"] = f"[{n}]"
            origin = hit.model_dump(include={"index_id", "filename", "code", "page"})
            heading = f"{hit.code} · 第 {hit.page} 页 · 工况 {location.row_no}"
            if hit.simulated:
                origin["simulated"] = True
                heading += "（模拟数据）"
            citations.append({
                "n": n, "chunk_id": None, "source_id": hit.source_id, "source_name": hit.source_name,
                "heading": heading,
                "snippet": location.raw, "score": 0,
                "pcd": {**origin, "row_no": location.row_no},
            })
            if isinstance(hit, PcdFile):
                if filters.drawing or filters.identifier in hit.drawings:
                    item["drawings"] = hit.drawings
                if filters.item or filters.ref or filters.identifier in hit.references.values():
                    item["references"] = hit.references
            hits.append(item)
        # The activity preview is bounded. Keep the effective filters ahead of potentially long hits.
        data = {"filters": filters.model_dump(exclude_none=True), **result.model_dump(exclude={"hits", "issues"})}
        if result.group_by in ("document", "row"):
            data["page_document_count"] = len({hit.document_id for hit in result.hits})
        elif result.group_by in _FILE_FIELDS:
            data["value_scope"] = "文件级参数。请引用文件原页，不要标注工况行号。"
        if result.next_offset is not None:
            data["pagination"] = "本页已足够回答一般查询。除非用户明确要求翻页、列全或指定更多条数，否则现在就回答。"
        data["hits"] = hits
        details: dict[str, int | str] = {"section_count": len(hits), "pcd_row_count": result.row_count}
        # Totals are computed over the full result, not the current page. Preserve
        # ordinary model answers when the user also requested identifiers or details.
        notice = None
        if not result.indexed_documents:
            notice = "所选信源没有已建索引的 PCD 文件，无法判断是否命中。"
        elif _COUNTS_ONLY.search(text) and not re.search("文号|行号|明细|详情|列出|分别|逐条|哪些", text):
            if result.group_by in ("document", "row"):
                notice = f"{result.document_count} 份文件，{result.row_count} 行工况。"
            else:
                notice = f"共 {result.result_count} 个不同取值。"
        elif not result.row_count:
            notice = "在所选信源已建索引的 PCD 工况中，未找到同时满足全部条件的记录（0 份文件，0 行工况）。"
        elif not result.result_count:
            notice = f"匹配 {result.document_count} 份文件、{result.row_count} 行工况，未记录所查参数的取值。"
        if notice:
            if result.incomplete_documents:
                notice += f"仍有 {result.incomplete_documents} 份文件需要复核，未通过校验的行未计入结果。"
            details["pcd_notice"] = notice
        return ToolResult(content=json.dumps(data, ensure_ascii=False), citations=citations, data=details)
