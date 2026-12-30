"""工具抽象 —— Agent 可挂载的能力单元。

设计对齐 `connectors/`：一个「工具」自描述（name + JSON-Schema 参数），
经注册表登记；Agent 循环把工具 schema 交给 LLM（native function-calling），
再把 LLM 的 tool_call 派发到对应工具执行。检索只是内置的其中一个工具，
外部 MCP 工具适配成同一接口后与内置工具对 Agent 完全一致。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sag_api.db.models import Agent, Source
    from sag_api.sag import EngineManager
    from sag_api.services.chat_image_retrieval import ImageTurn


@dataclass
class ToolMeta:
    """工具自描述。`parameters` 为 JSON-Schema（object），供模型 function-calling。"""

    name: str
    description: str
    parameters: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


@dataclass
class ToolContext:
    """工具执行所需的运行时上下文（由 Agent 循环注入，类比 job handler 的单例注入）。"""

    engine_manager: EngineManager
    sources: list[Source] = field(default_factory=list)
    persona: dict[str, Any] = field(default_factory=dict)
    agent: Agent | None = None
    # 全局证据编号偏移：循环在每次派发前设置，保证 [n] 跨轮递增不重号
    citation_offset: int = 0
    # 本轮用户消息附带的图片附件（含 id / media_type / path），供多模态以图搜图/图搜文使用
    attachments: list[dict[str, Any]] = field(default_factory=list)
    # None keeps tool-only callers' query semantics. An empty string means image only.
    original_query: str | None = None
    image_turn: ImageTurn | None = field(default=None, repr=False)
    image_generation: str | None = None
    image_sources: list[dict] = field(default_factory=list, repr=False)
    image_section_numbers: dict[tuple[str, str, str], list[int]] = field(default_factory=dict, repr=False)
    image_links: dict[str, str] = field(default_factory=dict, repr=False)
    # Only search results from this run can authorize a formula read. Image
    # data is private to model requests and never part of a tool result.
    # (citation, visible ordinal) -> (source, partition, publication, chunk, original ordinal)
    formula_sources: dict[tuple[int, int], tuple[str, str, str, str, int]] = field(default_factory=dict, repr=False)
    formula_images: dict[tuple[int, int], str] = field(default_factory=dict, repr=False)
    # Shared by the adapters of this run only. Include passages beyond the six
    # trace previews, even when no candidate image survives the display filter.
    image_publications: set[tuple[str, str, str, str, str | None]] = field(default_factory=set, repr=False)
    resolve_visible_sources: Callable[[], Awaitable[list[Source]]] | None = field(default=None, repr=False)
    # A per-turn @ selection can include hidden sources. Persistent bindings cannot.
    explicit_source_scope: bool = False

    @property
    def image_inputs(self) -> dict[int, str | None]:
        """Keep the user's numbering even when an attachment cannot be read."""
        return {
            item.get("input_index") or i: str(item["path"]) if item.get("path") else None
            for i, item in enumerate(self.attachments, 1)
            if str(item.get("media_type") or "").startswith("image/")
        }

    @property
    def image_path(self) -> str | None:
        """First readable image for callers that accept just one attachment."""
        return next((path for path in self.image_inputs.values() if path), None)


@dataclass
class ToolResult:
    """工具执行结果。`content` 回填给模型；`citations` 供 UI 溯源；`data` 结构化附带。"""

    content: str
    citations: list[dict] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)


class Tool(ABC):
    """所有工具的基类。新增工具 = 继承 + 实现 invoke + 在 registry 注册。"""

    meta: ToolMeta

    @abstractmethod
    async def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """执行工具。参数已由模型给出（或自动播种），返回可回填的结果。"""
        raise NotImplementedError
