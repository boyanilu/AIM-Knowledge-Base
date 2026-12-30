"""按 Markdown 标题层级组织文档大纲（PageIndex 式的章节树）。

从整篇 Markdown 提取标题树，用分块的章节标识和起始标题层级区分同名章节与
同一章节的续块。历史数据缺少章节信息时按标题文本和阅读顺序匹配。
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from sag_api.parsing.text import normalize_newlines

# 与引擎 Markdown 分块器的标题识别保持一致：行首 1–6 个 # 加空白。
_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")
_FENCE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_UNTITLED = "（无标题分块）"


@dataclass(slots=True)
class OutlineNode:
    title: str
    level: int
    depth: int
    path: list[str]
    chunks: list[dict[str, Any]] = field(default_factory=list)


def normalize_heading(text: str) -> str:
    normalized = re.sub(r"^#{1,6}\s*", "", text.strip())
    normalized = _LINK.sub(r"\1", normalized)
    return " ".join(normalized.split())


def markdown_heading_lines(markdown: str) -> list[tuple[int, int, str]]:
    """按阅读顺序返回 (行号、层级、标题)，跳过围栏代码块。"""
    headings: list[tuple[int, int, str]] = []
    fence: str | None = None
    for number, line in enumerate(normalize_newlines(markdown).split("\n"), 1):
        marker = _FENCE.match(line)
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = token[0] * len(token)
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
            continue
        if fence is not None:
            continue
        match = _HEADING.match(line)
        if not match:
            continue
        title = normalize_heading(match.group(2))
        if title:
            headings.append((number, len(match.group(1)), title))
    return headings


def markdown_headings(markdown: str) -> list[tuple[int, str]]:
    return [(level, title) for _, level, title in markdown_heading_lines(markdown)]


def build_outline(markdown: str | None, rows: list[dict[str, Any]]) -> list[OutlineNode]:
    """把分块（按 rank 排序）挂到章节树上，返回按阅读顺序展开的节点列表。

    分块标题在 Markdown 中找不到时（例如来自非 Markdown 解析），归入一个层级为 0
    的独立节点，保证每个 chunk_id 都出现在大纲中。
    """
    headings = markdown_headings(markdown or "")
    nodes: list[OutlineNode] = []
    stack: list[OutlineNode] = []
    for level, title in headings:
        while stack and stack[-1].level >= level:
            stack.pop()
        node = OutlineNode(
            title=title,
            level=level,
            depth=len(stack),
            path=[*(parent.title for parent in stack), title],
        )
        nodes.append(node)
        stack.append(node)

    position = -1
    sections: dict[str, int] = {}
    occurrences = Counter(node.title for node in nodes)
    chunks = [
        (row, normalize_heading(str(row.get("heading") or "")))
        for row in sorted(rows, key=lambda item: int(item.get("rank") or 0))
    ]
    labels = Counter(heading for _, heading in chunks)
    orphans: dict[str, OutlineNode] = {}
    ordered = list(nodes)
    for row, heading in chunks:
        section_id = row.get("section_id")
        target = sections.get(section_id) if section_id else None
        if target is None and heading:
            level = _opening_level(row, heading)
            # A new heading occurrence may have the same title as its parent
            # or previous sibling. Continuations stay on the current node.
            # Older projections carried only rank/title/id. Assign one row per
            # occurrence when the two totals agree, keeping continuations otherwise.
            legacy = (
                "section_id" not in row and "level" not in row
                and not (row.get("raw_content") or row.get("content"))
                and occurrences[heading] == labels[heading]
            )
            start = position + 1 if level or section_id or legacy else max(position, 0)
            target = _match(nodes, heading, start, level)
            if target is None and level:
                target = _match(nodes, heading, start)
        if target is not None:
            if section_id:
                sections[section_id] = target
            position = target
            nodes[target].chunks.append(row)
            continue
        key = heading or _UNTITLED
        orphan = orphans.get(key)
        if orphan is None:
            orphan = OutlineNode(title=key, level=0, depth=0, path=[key])
            orphans[key] = orphan
            ordered.append(orphan)
        orphan.chunks.append(row)
    return ordered


def _opening_level(row: dict[str, Any], heading: str) -> int | None:
    if row.get("level") in range(1, 7):
        return int(row["level"])
    raw = row.get("raw_content") or row.get("content")
    if isinstance(raw, str):
        match = _HEADING.match(raw.lstrip("\r\n").partition("\n")[0])
        if match and normalize_heading(match.group(2)) == heading:
            return len(match.group(1))
    return None


def _match(nodes: list[OutlineNode], heading: str, position: int, level: int | None = None) -> int | None:
    """优先从当前位置向后找（同名章节按出现顺序对应），找不到再回头找。"""
    for index in range(position, len(nodes)):
        if nodes[index].title == heading and (level is None or nodes[index].level == level):
            return index
    for index in range(0, min(position, len(nodes))):
        if nodes[index].title == heading and (level is None or nodes[index].level == level):
            return index
    return None


def render_outline_text(nodes: list[OutlineNode]) -> str:
    """MCP 文本：按层级缩进，每个章节后列出其分块序号与 chunk_id。"""
    lines: list[str] = []
    for node in nodes:
        indent = "  " * node.depth
        prefix = f"{'#' * node.level} " if node.level else ""
        line = f"{indent}{prefix}{node.title}"
        if node.chunks:
            refs = "、".join(
                f"{int(chunk.get('rank') or 0)}（chunk_id={chunk['chunk_id']}）"
                for chunk in node.chunks
            )
            line += f" — 分块 {refs}"
        lines.append(line)
    return "\n".join(lines)


def outline_rows(nodes: list[OutlineNode]) -> list[dict[str, Any]]:
    """REST 用的扁平行：保持按 rank 排序，并附带标题层级与章节路径。"""
    rows: list[dict[str, Any]] = []
    for node in nodes:
        for chunk in node.chunks:
            rows.append(
                {
                    "rank": int(chunk.get("rank") or 0),
                    "heading": chunk.get("heading") or "",
                    "chunk_id": chunk["chunk_id"],
                    "level": node.level or None,
                    "path": node.path if node.level else [],
                }
            )
    rows.sort(key=lambda row: row["rank"])
    return rows
