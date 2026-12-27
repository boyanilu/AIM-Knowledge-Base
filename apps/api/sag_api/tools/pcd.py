"""Scoped, read-only agent access to the same exact search as the PCD form."""

from __future__ import annotations

import json
import re
from collections import Counter

from pydantic import ValidationError

from sag_api.core.db import SessionLocal
from sag_api.parsing.pcd import identifier, microns
from sag_api.schemas.pcd import PcdFilters, PcdSearchRequest
from sag_api.services.pcd_service import search_pcd
from sag_api.tools.base import Tool, ToolContext, ToolMeta, ToolResult

PCD_TOOL = "search_pcd_conditions"
# Keep the entire hyphenated key, including material suffixes such as (ML).
_KEY = re.compile(
    r"(?<![A-Z0-9-])(?:[A-Z0-9]+(?:\([A-Z\u4e00-\u9fff]+\))?(?:-[A-Z0-9]+)+|CPS ?\d{4,}"
    r"|(?=[A-Z0-9]*[A-Z])[A-Z0-9]{5,})(?:\([A-Z]+\))?"
)
_MM = re.compile(r"(?<![A-Z0-9.])(\d+(?:\.\d+)?)\s*(?:MM|毫米)(?![A-Z])")
_SIDE = re.compile(r"(入刀|中间|出刀)(?:侧|层)?(?:材料)?(?:牌号|编号)?[为是:\s]*")
_SIDE_FIELDS = {"入刀": "entry", "中间": "middle", "出刀": "exit"}
_THICKNESS = re.compile(r"[\s,(]*(?:厚度?)?[为:\s]*(\d+(?:\.\d+)?)\s*(?:MM|毫米|\))")
_FIELDS = ("identifier", "fastener", "device", "drawing", "ref", "entry", "middle", "exit")


def is_pcd_lookup(query: str) -> bool:
    text = identifier(query)
    if re.search(r"(?<![A-Z0-9])PCD-[A-Z0-9]+-[A-Z0-9]+", text):
        return True
    manufacturing = (
        "PCD" in text
        or "生产控制文件" in text
        or "钻铆" in text
        or ("工况" in text and any(word in text for word in ("入刀", "出刀", "紧固件")))
        or ("紧固件" in text and "设备" in text)
    )
    return manufacturing and any(c.isdigit() for key in _KEY.findall(text) for c in key)


def _matches_input(query: str, filters: PcdFilters) -> bool:
    """A model must not silently drop, extend or repair a supplied code."""
    text = identifier(query)
    supplied = {identifier(k) for k in _KEY.findall(text) if any(c.isdigit() for c in k)}
    requested = {key for field in _FIELDS if (key := getattr(filters, field))}
    values = (filters.entry_mm, filters.middle_mm, filters.exit_mm, filters.total_mm)
    try:
        if Counter(map(microns, _MM.findall(text))) - Counter(microns(v) for v in values if v):
            return False
        # A set of identifiers alone cannot detect swapped sides or thicknesses.
        for label in _SIDE.finditer(text):
            key = _KEY.match(text, label.end())
            if not key or not any(c.isdigit() for c in key[0]):
                continue
            field = _SIDE_FIELDS[label[1]]
            if getattr(filters, field) != identifier(key[0]):
                return False
            thickness = _THICKNESS.match(text, key.end())
            if thickness and microns(thickness[1]) != microns(getattr(filters, f"{field}_mm") or ""):
                return False
    except ValueError:
        return False
    if any(int(n) != filters.row_no for n in re.findall(r"第\s*(\d{1,3})\s*行", text)):
        return False
    text = re.sub(r"CPS +(?=\d)", "CPS", text)
    return (
        bool(requested)
        and supplied <= requested
        and all(re.search(r"(?<![A-Z0-9-])" + re.escape(key) + r"(?![A-Z0-9-])", text) for key in requested)
    )


class SearchPcdConditionsTool(Tool):
    meta = ToolMeta(
        name=PCD_TOOL,
        description=(
            "按完整编号查 PCD 产品工况。逐字保留所有编号及前导零，未提供的条件省略。"
            "PCD 文号或不限层位的材料编号用 identifier，不可分别查三个层位再合计。"
            "fastener 是紧固件，device 是设备，entry/middle/exit 是入刀侧/中间层/出刀侧。"
            "厚度用十进制毫米字符串。所有条件须同时匹配同一工况行。默认查全部版次。"
        ),
        parameters=PcdFilters.model_json_schema(),
    )

    async def invoke(self, args: dict, ctx: ToolContext) -> ToolResult:
        if not ctx.sources or len(ctx.sources) > 256:
            return ToolResult(content="当前范围没有可用的 PCD 索引或范围过大，请指定一个已建库的信源。")
        # Bind an explicit layer count before validating the model's proposed fields.
        text = re.sub(r"第\s*[二三23]\s*层", "", identifier(ctx.original_query or ""))
        counts = {
            2 if label in ("双", "两", "二", "2") else 3
            for label in re.findall(r"(?<![A-Z0-9.])([双两二三23])\s*层", text)
        }
        if len(counts) == 1 and args.get("layer_count") is None:
            args = {**args, "layer_count": next(iter(counts))}
        try:
            filters = PcdFilters.model_validate(args)
        except ValidationError:
            return ToolResult(content="未执行查询。工况参数无效，请核对层数、编号和各层厚度，不要省略已给条件。")
        if (
            filters.revision_mode == "historical"
            and ctx.original_query
            and re.search(r"历史\s*(?:PCD|工况|生产控制文件)", ctx.original_query, re.I)
            and not re.search(r"旧版|历史版|已(?:被)?替代|HISTORICAL", ctx.original_query, re.I)
        ):
            return ToolResult(
                content="用户查历史记录，未限定为已替代的旧版。请用 revision_mode=all 保留未标状态的原件。"
            )
        if ctx.original_query and (counts - {filters.layer_count} or not _matches_input(ctx.original_query, filters)):
            return ToolResult(
                content="未执行查询。编号或工况与用户输入不一致。请保留所有编号、行号、层数、方向和厚度再试。"
            )
        if ctx.resolve_visible_sources:
            visible = {(s.id, s.sag_source_config_id) for s in await ctx.resolve_visible_sources()}
            if any((s.id, s.sag_source_config_id) not in visible for s in ctx.sources):
                return ToolResult(content="知识库范围已变化，请重新查询。")
        filters.page_size = min(filters.page_size, 10)
        request = PcdSearchRequest(source_ids=[s.id for s in ctx.sources], **filters.model_dump())
        async with SessionLocal() as session:
            result = await search_pcd(session, request)

        rows = []
        for hit in result.hits:
            row = hit.model_dump(
                exclude={"raw", "bbox", "document_id", "source_id", "index_id", "drawings", "references"}
            )
            if filters.drawing or filters.identifier in hit.drawings:
                row["drawings"] = hit.drawings
            if filters.item or filters.ref or filters.identifier in hit.references.values():
                row["references"] = hit.references
            rows.append(row)
        data = result.model_dump(exclude={"hits", "issues"})
        data["hits"] = rows
        data["filters"] = filters.model_dump(exclude_none=True)
        return ToolResult(
            content=json.dumps(data, ensure_ascii=False),
            data={"section_count": len(rows), "pcd_row_count": result.row_count},
        )
