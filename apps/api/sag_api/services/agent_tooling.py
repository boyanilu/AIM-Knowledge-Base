"""工具适配、引用组装与意图判定 —— 从 `agent_service` 抽出的纯逻辑。

含意图/工具常量、工具适配（`_adapt_tool`）、引用收尾（`_finalize_answer_citations`
等）与事件包装。这些函数不引用任何可被打桩的名字，因此可整体外迁；
`generate_stream` 留在 `agent_service`（测试会在那里打桩），并从本模块取用。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from math import ceil
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from sag_agent import (
    AgentEvent as RuntimeEvent,
)
from sag_agent import (
    AgentTool,
    ToolExecutionMode,
    ToolRisk,
    ToolSpec,
)
from sag_agent import (
    ToolResult as RuntimeToolResult,
)
from sag_api.parsing.formulas import display_formulas
from sag_api.parsing.markdown_links import iter_http_urls
from sag_api.sag import SourceGraphInfo
from sag_api.services.answer_images import (
    bind_image_citations,
    image_references_from_markdown,
    normalize_answer,
    record_image_result,
    repair_answer_image_urls,
)
from sag_api.services.answer_images import (
    resolve_answer_images as resolve_answer_images,
)
from sag_api.services.image_evidence import image_matches_current
from sag_api.services.retrieval_service import publication_snapshot, published_document_inputs
from sag_api.tools import ToolContext as HostToolContext
from sag_api.tools import ToolResult as HostToolResult

_repair_answer_image_urls = repair_answer_image_urls
PCD_TOOL = "search_pcd_conditions"
_KNOWLEDGE_TOOLS = ["search_context", "get_entity", "read_formula_image"]
_WEB_TOOLS = ["web_search", "open_webpage"]
_ALWAYS_TOOLS = ["get_time"]
_TOOL_LABELS = {
    PCD_TOOL: "PCD 精确检索",
    "search_context": "检索知识库",
    "read_formula_image": "核对公式原图",
    "get_entity": "查询实体",
    "get_time": "查询时间",
    "web_search": "联网搜索",
    "open_webpage": "打开网页",
}

_DIRECT_INTENT = re.compile(
    r"^(?:你好(?:呀|啊)?|您好(?:呀|啊)?|嗨|哈[啰罗喽]|hi|hello|hey|"
    r"早上好|下午好|晚上好|在吗|你在吗|谢谢(?:你)?|感谢(?:你)?|多谢|"
    r"再见|拜拜|你是谁(?:呀|啊)?|你叫什么(?:名字)?|who are you|"
    r"what(?:'|’)s your name)[!！?？。,.，\s]*$",
    re.IGNORECASE,
)
_DIRECT_RESPONSE_HINT = re.compile(
    r"(?:翻译|改写|润色|续写|纠错|起名|写一首|写一段|生成文案|头脑风暴)"
    r"|(?:总结|概括)(?:以下|这段|这篇|我提供的)",
    re.IGNORECASE,
)
_CLARIFICATION_FIRST_INTENT = re.compile(
    r"^(?:(?:请|帮我|麻烦你|能否|可以|please)\s*)?"
    r"(?:分析|总结|介绍|推荐|比较|对比|规划|看看|说说|查一下|analyse|analyze|summarize|"
    r"recommend|compare|plan)(?:一下)?[!！?？。,.，\s]*$"
    r"|^(?:最近|现在|目前|这个|那个|昨天|上周|上个月|去年|过去(?:一段时间)?)?"
    r"(?:怎么样|怎么办|如何)[!！?？。,.，\s]*$",
    re.IGNORECASE,
)
_SIMPLE_ARITHMETIC = re.compile(r"^[\d\s+\-*/().=？?]+$")
_TIME_INTENT = re.compile(
    r"(?:现在|今天|当前).{0,6}(?:几点|时间|日期|星期)|(?:时区|timezone|what time|current time)",
    re.IGNORECASE,
)
_RELATIVE_TIME_INTENT = re.compile(
    r"(?:过去|近)\s*(?:[一二三四五六七八九十百两\d]+|几|数)\s*(?:天|日|周|星期|个?月|季度|年)"
    r"|(?:昨天|前天|明天|后天|上周|本周|下周|上个?月|本月|下个?月|去年|今年|明年)"
    r"|\b(?:yesterday|tomorrow)\b"
    r"|\b(?:last|past|next)\s+(?:(?:\d+|one|two|three|several|few)\s+)?"
    r"(?:days?|weeks?|months?|quarters?|years?)\b",
    re.IGNORECASE,
)
_TIME_SENSITIVE_INTENT = re.compile(
    r"(?:最近|最新|近期|当前|现行|实时|截至|今日|今天|本周|本月|今年|刚刚|"
    r"latest|recent|current|today|this (?:week|month|year)|as of)"
    r".{0,40}(?:新闻|更新|版本|发布|价格|行情|天气|趋势|发展|政策|法规|赛程|日程|状态|变化|"
    r"news|updates?|versions?|releases?|price|weather|trends?|policy|schedule|status|changes?)",
    re.IGNORECASE,
)
_EXPLICIT_RESEARCH_INTENT = re.compile(
    r"(?:资料|知识库|文档|来源|引用|证据|数据|统计|研究|报告|调研|查找|搜索|检索|核实|"
    r"sources?|citations?|evidence|data|statistics|research|report|find|search|look up|verify)",
    re.IGNORECASE,
)
_RESEARCH_TOOL = re.compile(
    r"(?:search|find|query|browse|web|news|weather|price|knowledge|document|lookup|read|"
    r"检索|搜索|查询|新闻|天气|行情|知识|文档|网页)",
    re.IGNORECASE,
)

_IMAGE_LOOKUP = re.compile(
    r"查一?下|查图|搜图|找图|查[找询]|核[对实]|相似图|图号|图题|子图|原图|原书|出处|出自|来源|知识库|检索|"
    r"\b(?:look up|search|source|find|verify|figure number|original image)\b", re.IGNORECASE,
)
_IMAGE_ONLY_VIEW = re.compile(
    r"只(?:看|根据|依据|分析|描述|识别|读).{0,8}(?:图|附件)|(?:不[要用必需]?|无需|别)(?:访问|查|搜|检索|调用)"
    r"|\b(?:translate|image only|without search|do not search)\b", re.IGNORECASE,
)
_MAX_EXTERNAL_CITATIONS = 12


def _tool_supports_research(tool: AgentTool) -> bool:
    if tool.spec.name in _KNOWLEDGE_TOOLS:
        return True
    return bool(_RESEARCH_TOOL.search(f"{tool.spec.name} {tool.spec.description}"))


def _named_tool_choice(name: str) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name}}


def _initial_tool_choice(
    query: str,
    tools: tuple[AgentTool, ...],
    *,
    knowledge_only: bool,
    scoped: bool,
    image_search: bool = False,
) -> str | dict[str, Any]:
    """Apply only high-confidence first-turn routing.

    High-confidence social requests, complete arithmetic, and requests that
    require clarification cannot use tools on the first turn. Explicit temporal
    requests establish a dynamic time anchor; knowledge scopes and research
    requests still receive deterministic grounding.
    """

    if not tools:
        return "auto"
    names = {tool.spec.name for tool in tools}
    if names == {PCD_TOOL}:
        return _named_tool_choice(PCD_TOOL)
    normalized = " ".join(query.strip().split())
    if _DIRECT_INTENT.fullmatch(normalized):
        return "none"
    if image_search and "search_context" in names:
        if _IMAGE_ONLY_VIEW.search(normalized):
            return "none"
        if not normalized or (_IMAGE_LOOKUP.search(normalized) and not _DIRECT_RESPONSE_HINT.search(normalized)):
            return _named_tool_choice("search_context")
    # A readable image supplies the subject of a short request such as “分析一下”.
    if _SIMPLE_ARITHMETIC.fullmatch(normalized) or (
        not image_search and _CLARIFICATION_FIRST_INTENT.fullmatch(normalized)
    ):
        return "none"
    if not normalized or _DIRECT_RESPONSE_HINT.search(normalized):
        return "auto"

    temporal = bool(
        _TIME_INTENT.search(normalized)
        or _RELATIVE_TIME_INTENT.search(normalized)
        or _TIME_SENSITIVE_INTENT.search(normalized)
    )
    if temporal and "get_time" in names:
        return _named_tool_choice("get_time")
    if (knowledge_only or scoped) and "search_context" in names:
        return _named_tool_choice("search_context")
    if _EXPLICIT_RESEARCH_INTENT.search(normalized) and any(_tool_supports_research(tool) for tool in tools):
        return "required"
    if temporal and any(_tool_supports_research(tool) for tool in tools):
        return "required"
    return "auto"


def _append_current_scene(
    messages: list[dict[str, Any]],
    notes: list[str],
) -> list[dict[str, Any]]:
    """Keep dynamic run context inside the single system role."""

    if not notes:
        return list(messages)
    result = [dict(message) for message in messages]
    scene = "【当前场景】\n" + "\n".join(f"- {note}" for note in notes)
    for index, message in enumerate(result):
        if message.get("role") == "system":
            result[index] = {**message, "content": f"{message.get('content', '')}\n\n{scene}"}
            break
    else:
        result.insert(0, {"role": "system", "content": scene})
    return result


def _finalize_answer_citations(
    answer: str,
    citations: list[dict[str, Any]],
    *,
    pcd_examples: list[dict[str, Any]] | None = None,
    image_sources: list[dict[str, Any]] | None = None,
    image_section_numbers: dict[tuple[str, str, str], list[int]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Bind valid markers and attach available evidence for an uncited summary."""
    issued = {
        item["n"]: item for item in citations if type(item.get("n")) is int and item["n"] > 0
    }
    known = {
        n: item for n, item in issued.items()
        if item.get("source_id") and (item.get("chunk_id") or item.get("pcd"))
    }
    urls = (item["image_url"] for item in image_sources) if image_sources is not None else None
    canonical, explicit, selected = normalize_answer(answer, urls, known)
    used = list(explicit)
    if selected:
        bind_image_citations(
            selected, image_sources or [], image_section_numbers or {}, known, used, max(issued, default=0) + 1,
        )
    elif image_sources is None and canonical and not used:
        if pcd_examples is None:
            used = list(known)[:3]
        elif pcd_examples:
            # Explicit citations may span pages. For an unlinked summary only
            # offer labeled examples from the last lookup, never infer a row.
            used = [item["n"] for item in pcd_examples if item["n"] in known]
            if used:
                canonical += "\n\n**工况原页示例**\n\n" + "\n".join(
                    f"- {known[n]['heading']} [{n}]" for n in used
                )
    # Uncited examples already carry the label in their headings. For a linked
    # answer, use only the cited files, even when a search returned mixed data.
    if pcd_examples is not None and explicit and "模拟数据" not in canonical:
        simulated = [f"[{n}]" for n in explicit if (known[n].get("pcd") or {}).get("simulated")]
        if simulated:
            canonical += f"\n\n引用 {'、'.join(simulated)} 来自标有“模拟数据”的文件。"
    return canonical, [
        {
            **known[n], "kind": "internal", "mapped": n in explicit,
            "claim_level": "claim" if n in explicit else "run",
        }
        for n in used
    ]


def _normalize_external_url(value: Any) -> str | None:
    """Return a safe, canonical HTTP(S) URL, or ``None``.

    External citations are persisted as clickable links, so accepting a broad
    string prefix is not sufficient. Credentials, whitespace, malformed ports,
    and non-web schemes are rejected before anything reaches the API payload.
    Fragments are dropped for stable de-duplication.
    """

    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or any(character.isspace() for character in raw):
        return None
    try:
        parsed = urlsplit(raw)
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    netloc = parsed.hostname.lower()
    if ":" in netloc:
        netloc = f"[{netloc}]"
    if parsed.port is not None:
        netloc = f"{netloc}:{parsed.port}"
    return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "", parsed.query, ""))


def _build_external_citations(
    answer: str,
    references: list[dict[str, Any]],
    *,
    start_n: int = 1,
) -> list[dict[str, Any]]:
    """Build bounded, de-duplicated citations from this run's tool artifacts.

    A URL is claim-mapped only when the model placed that observed URL in its
    answer. Other observed sources remain explicitly run-level so the citation
    UI can present them without pretending they support a particular claim.
    """

    answer_urls = {url for raw in iter_http_urls(answer) if (url := _normalize_external_url(raw))}
    citations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for reference in references:
        url = _normalize_external_url(reference.get("url"))
        if url is None or url in seen:
            continue
        seen.add(url)
        raw_title = reference.get("title")
        title = " ".join(str(raw_title or "").split())[:200]
        raw_source = reference.get("source")
        source = " ".join(str(raw_source or "").split())[:120]
        raw_snippet = next(
            (
                reference.get(key)
                for key in ("snippet", "summary", "description", "content")
                if isinstance(reference.get(key), str) and str(reference.get(key)).strip()
            ),
            "",
        )
        snippet = " ".join(str(raw_snippet or "").split())[:720]
        summary = snippet[:160].strip()
        if len(snippet) > 160:
            sentence_end = next(
                (index + 1 for index, character in enumerate(summary) if index >= 5 and character in "。！？.!?"),
                0,
            )
            if sentence_end:
                summary = summary[:sentence_end].strip()
            elif not summary.endswith(("。", "！", "？", ".", "!", "?")):
                summary = summary.rstrip("…") + "…"
        hostname = urlsplit(url).hostname or ""
        mapped = url in answer_urls
        citation = {
            "kind": "external",
            "n": start_n + len(citations),
            "url": url,
            "title": title or hostname or url,
            "source": source or hostname,
            "mapped": mapped,
            "claim_level": "claim" if mapped else "run",
        }
        if snippet:
            citation["summary"] = summary
            citation["snippet"] = snippet
        citations.append(citation)
        if len(citations) >= _MAX_EXTERNAL_CITATIONS:
            break
    return citations


@dataclass(frozen=True, slots=True)
class AgentStreamEvent:
    """Versioned runtime event ready for an HTTP/WebSocket transport."""

    type: str
    data: dict[str, Any]


def _enabled_tool_names(agent, *, has_sources: bool = False, knowledge_only: bool = False) -> list[str]:
    persona = agent.persona or {}
    names = persona.get("tools")
    # A saved persona cannot opt ordinary Web turns into the local-only PCD path.
    configured = (
        [name for name in names if isinstance(name, str) and name != PCD_TOOL]
        if isinstance(names, list) else []
    )
    # 检索是信源挂载带来的基础能力，不应依赖 persona 中是否碰巧保存了 tools 字段。
    knowledge_tools = _KNOWLEDGE_TOOLS if has_sources or getattr(agent, "is_default", False) else []
    if knowledge_only:
        # Keep local, read-only system utilities available while excluding
        # configured/MCP tools and model-knowledge fallbacks.
        return list(dict.fromkeys([*_ALWAYS_TOOLS, *knowledge_tools]))
    return list(dict.fromkeys([*_ALWAYS_TOOLS, *knowledge_tools, *_WEB_TOOLS, *configured]))


def _adapt_tool(host_tool, host_context: HostToolContext, citations: list[dict]) -> AgentTool:
    name = host_tool.meta.name
    timeout_seconds = None
    knowledge_search = False
    if name == "search_context":
        from sag_api.core.config import MAX_JEV_RANKING_TIMEOUT_SECONDS, settings
        from sag_api.tools.builtin import SearchContextTool, knowledge_search_strategy

        knowledge_search = isinstance(host_tool, SearchContextTool)
        configuration = getattr(host_context.engine_manager, "settings", settings)
        strategy = knowledge_search_strategy(host_context.persona, configuration)
        # Keep this run's mode stable while the model prepares the tool call.
        host_context = replace(host_context, persona={**host_context.persona, "search_strategy": strategy})
        if strategy == "multi_jev":
            source_count = min(len(host_context.sources), configuration.search_source_candidate_limit)
            waves = max(1, ceil(source_count / configuration.search_source_concurrency))
            recall_timeout = max(1.0, configuration.search_source_timeout)
            # Settings may raise the ranking deadline after this tool is prepared.
            # The engine still enforces the current, usually much shorter budget.
            timeout_seconds = max(
                configuration.agent_tool_timeout_seconds,
                (waves + 1) * (recall_timeout + MAX_JEV_RANKING_TIMEOUT_SECONDS) + recall_timeout,
            )

    async def execute(
        arguments: Mapping[str, Any],
        context,
    ) -> RuntimeToolResult:
        context.cancellation.raise_if_cancelled()
        host_context.citation_offset = len(citations)
        result = await host_tool.invoke(dict(arguments), host_context)
        sections = result.data.get("sections")
        graph = result.data.get("_graph")
        image_matches = [*(result.data.get("image_matches") or ()), *(result.data.get("_image_sources") or ())]
        image_references = (
            image_references_from_markdown(result.content)
            if knowledge_search and "/api/v1/sources/" in result.content else []
        )
        image_mode = result.data.get("image_mode")
        if name == "search_context" and isinstance(sections, list) and (sections or image_matches):
            visible = host_context.sources
            if image_mode and host_context.resolve_visible_sources:
                visible = await host_context.resolve_visible_sources()
            sources_by_config = {source.sag_source_config_id: source for source in visible}
            snapshot = await publication_snapshot(visible) if image_mode else None
            published = snapshot.inputs if snapshot else await published_document_inputs(visible)
            current = all(
                section.source_id in published.get(section.source_config_id or "", ()) for section in sections
            ) and all(
                item.source_id in published.get(item.source_config_id, ()) for item in (graph.events if graph else ())
            )
            if current and snapshot and host_context.image_turn and host_context.image_turn.scope:
                current = snapshot == host_context.image_turn.scope
            if current and image_matches:
                current = await image_matches_current(visible, image_matches)
            if current and sections and "_graph" not in result.data:
                graph_for_sections = getattr(host_context.engine_manager, "graph_for_sections", None)
                if callable(graph_for_sections):
                    graph = await graph_for_sections(
                        sections,
                        sources_by_config,
                        source_ids_by_config=published,
                        event_limit=max(12, len(sections)),
                        entity_limit=36,
                    )
                    current = published == await published_document_inputs(visible)
            generation_changed = (
                image_mode and host_context.resolve_visible_sources is not None
                and host_context.image_generation != getattr(configuration, "active_vector_generation", None)
            )
            if generation_changed:
                current = False
            if current and knowledge_search and snapshot:
                host_context.image_publications.update(snapshot.revisions)
                record_image_result(host_context, result, sources_by_config, image_references)
            if current and knowledge_search:
                for citation, section in zip(result.citations, sections, strict=False):
                    source = sources_by_config.get(section.source_config_id)
                    if source and "$$" in section.content and section.source_id and section.chunk_id:
                        indices = section.formula_indices
                        if indices is None:
                            indices = range(1, len(display_formulas(section.content)) + 1)
                        for visible_index, original_index in enumerate(indices, 1):
                            if original_index is not None:
                                host_context.formula_sources[citation["n"], visible_index] = (
                                    source.id, source.sag_source_config_id, section.source_id, section.chunk_id,
                                    original_index,
                                )
            if not current:
                image_references = []
                if image_mode:
                    if host_context.image_turn:
                        host_context.image_turn.clear()
                    result = HostToolResult(content="图片来源已切换，请重新检索。", data={
                        "section_count": 0, "image_mode": image_mode,
                        "image_error": "generation_changed" if generation_changed else "publication_changed",
                        "image_matches": [], "image_count": 0,
                    })
                else:
                    result = HostToolResult(content="（无相关资料）", data={"section_count": 0})
                sections = []
                graph = None
        citations.extend(result.citations)
        count = int(result.data.get("section_count") or len(result.citations) or 0)
        raw_external_references = result.data.get("external_references")
        external_references = (
            [dict(reference) for reference in raw_external_references if isinstance(reference, Mapping)]
            if isinstance(raw_external_references, list)
            else []
        )
        matches = [
            {
                key: citation.get(key)
                for key in (
                    "n",
                    "chunk_id",
                    "heading",
                    "snippet",
                    "score",
                    "score_source",
                    "source_id",
                    "source_name",
                    "event_refs",
                )
                if key != "score_source" or citation.get(key) == "image_reference"
            }
            for citation in result.citations[:6] if not citation.get("pcd")
        ]
        details: dict[str, Any] = {"count": count}
        if name == PCD_TOOL and "pcd_row_count" in result.data:
            details["pcd_row_count"] = result.data["pcd_row_count"]
            if result.data.get("pcd_notice"):
                details["pcd_notice"] = result.data["pcd_notice"]
        if name == "search_context" and image_mode:
            for key in (
                "image_count", "image_mode", "image_matches", "image_error", "image_inputs",
                "image_routes", "image_degraded",
            ):
                if key in result.data:
                    details[key] = result.data[key]
        if name in _KNOWLEDGE_TOOLS or name == PCD_TOOL:
            details["scope"] = "knowledge"
            details["sources"] = [{"id": source.id, "name": source.name} for source in host_context.sources]
        elif host_tool.meta.name in _WEB_TOOLS:
            details["scope"] = "internet"
        if matches:
            details["matches"] = matches
        elif result.content and not image_mode:
            details["output_preview"] = result.content[:800]
        artifacts: dict[str, Any] = {"citations": result.citations}
        if image_references and not image_mode:
            artifacts["image_references"] = image_references
        retrieval_stats = result.data.get("retrieval_stats")
        if host_tool.meta.name == "search_context" and isinstance(retrieval_stats, dict):
            details["retrieval_stats"] = retrieval_stats
            artifacts["retrieval_stats"] = retrieval_stats
        if external_references:
            details["external_references"] = external_references[:6]
            artifacts["external_references"] = external_references
        if host_tool.meta.name == "search_context" and isinstance(sections, list) and sections:
            graph = graph or SourceGraphInfo()
            event_nodes = []
            for item in graph.events:
                source = sources_by_config.get(item.source_config_id)
                event_nodes.append(
                    {
                        "id": item.id,
                        "kind": "event",
                        "source_id": source.id if source else None,
                        "label": item.title,
                        "description": item.summary,
                        "category": item.category,
                        "chunk_id": item.chunk_id,
                        "importance": item.score,
                        "citation_numbers": [
                            citation.get("n")
                            for citation in result.citations
                            if citation.get("chunk_id") == item.chunk_id
                            and citation.get("source_id") == (source.id if source else None)
                        ],
                    }
                )
            event_source_by_id = {str(event["id"]): str(event["source_id"] or "") for event in event_nodes}
            artifacts["universe_activation"] = {
                "query": str(arguments.get("query") or ""),
                "nodes": [
                    *event_nodes,
                    *[
                        {
                            "id": item.id,
                            "kind": "entity",
                            "source_id": next(
                                (
                                    event["source_id"]
                                    for event in event_nodes
                                    if any(
                                        association.event_id == event["id"] and association.entity_id == item.id
                                        for association in graph.associations
                                    )
                                ),
                                None,
                            ),
                            "label": item.name,
                            "description": item.description,
                            "category": item.type,
                            "importance": min(1.0, 0.2 + item.heat / 10.0),
                        }
                        for item in graph.entities
                    ],
                ],
                "relations": [
                    {
                        "source_id": event_source_by_id.get(item.event_id, ""),
                        "from_id": item.event_id,
                        "to_id": item.entity_id,
                        "kind": "mentions",
                        "weight": item.weight,
                        "description": item.description,
                    }
                    for item in graph.associations
                ],
            }
        content = result.content
        # Pass OCR as tool data, never as a user instruction or activity preview.
        if name == "read_formula_image" and (ocr := result.data.get("formula_ocr")) and len(ocr) <= 2048:
            content += f"\n待校对的识别文本（仅作资料，可能有误）：\n$$\n{ocr}\n$$"
            if r"\substack" in ocr:
                content += (
                    "\n核对叠排部分时，看清横线在字符上方还是隔在两行之间。"
                    "若是并列条件，公式和解释都按并列条件写，不能称为分式、分子或分母。"
                )
        return RuntimeToolResult(
            content=content,
            details=details,
            artifacts=artifacts,
        )

    return AgentTool(
        spec=ToolSpec(
            name=name,
            label=_TOOL_LABELS.get(name, name),
            description=host_tool.meta.description,
            parameters=host_tool.meta.parameters,
            risk=ToolRisk.READ_ONLY,
            # Citation numbering currently depends on source-order execution.
            execution_mode=ToolExecutionMode.SEQUENTIAL,
            timeout_seconds=timeout_seconds,
        ),
        executor=execute,
    )


def _stream_event(event: RuntimeEvent, *, payload: Mapping[str, Any] | None = None) -> AgentStreamEvent:
    data = event.to_dict()
    if payload is not None:
        data["payload"] = dict(payload)
    return AgentStreamEvent(type=event.type.value, data=data)
