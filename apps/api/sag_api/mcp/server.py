"""把 SAG 知识库的检索、实体与原文能力暴露为标准 MCP server。

一个 SAG 实例只构造一个 FastMCP server。每次调用可作用于全部信源，也可以通过
``source_id`` 收窄到单个信源：HTTP 包装层、进程内 Agent 和 stdio 入口都通过
``MCPScope`` 注入当前可见信源，工具本身不依赖传输方式。
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Annotated, TypedDict, TypeVar

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from sag_api.services.insight_service import entity_match_type, find_entity_context
from sag_api.services.outline_service import build_outline, render_outline_text
from sag_api.services.retrieval_service import (
    filter_images_by_publication,
    get_published_chunk,
    grep_published_chunks,
    publication_snapshot,
    retrieve_relevant_sections,
)

if TYPE_CHECKING:
    from sag_api.core.config import Settings
    from sag_api.db.models import Document, Source
    from sag_api.sag import EngineManager


class MCPToolDetail(TypedDict):
    name: str
    label: str
    description: str


MCP_TOOL_DETAILS: tuple[MCPToolDetail, ...] = (
    {
        "name": "list_sources",
        "label": "查看信源",
        "description": "查看当前可访问的知识来源、文档数和分块数，并获取 source_id。",
    },
    {
        "name": "search",
        "label": "语义检索",
        "description": "按含义查找相关资料，适合自然语言问题、概念和模糊表述；返回证据片段及 chunk_id。",
    },
    {
        "name": "get_entity",
        "label": "查询实体",
        "description": "查找人物、组织或概念，并汇总它在资料中的相关上下文。",
    },
    {
        "name": "list_documents",
        "label": "查看文档",
        "description": "列出文档、处理状态和分块数量，并获取 document_id。",
    },
    {
        "name": "outline",
        "label": "文档大纲",
        "description": "按标题层级查看指定文档的章节树及各章节下的分块，并获取 chunk_id，便于快速定位内容。",
    },
    {
        "name": "grep",
        "label": "精确查找",
        "description": "按原文字面内容查找，适合专名、编号、固定短语和代码；返回命中上下文及 chunk_id。",
    },
    {
        "name": "read",
        "label": "按行读原文",
        "description": "按行分页读取指定文档的文本（PDF、Office 等读取解析后的 Markdown），适合查看连续上下文。",
    },
    {
        "name": "get_chunk",
        "label": "读取分块",
        "description": "通过 chunk_id 读取一个分块的完整原文，用于核对和引用证据。",
    },
)
MCP_TOOL_NAMES = tuple(tool["name"] for tool in MCP_TOOL_DETAILS)
MCP_TOOL_LABELS = {tool["name"]: tool["label"] for tool in MCP_TOOL_DETAILS}
MCP_TOOL_DESCRIPTIONS = {tool["name"]: tool["description"] for tool in MCP_TOOL_DETAILS}
READ_ONLY_TOOL_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)

SourceId = Annotated[
    str,
    Field(description="可选。来自 list_sources；留空时查询全部可见信源。"),
]
DocumentId = Annotated[str, Field(description="来自 list_documents 的文档 ID。")]
ChunkId = Annotated[
    str,
    Field(description="来自 search、outline 或 grep 结果的分块 ID。"),
]
VectorRead = Callable[[], contextlib.AbstractAsyncContextManager[None]]


@dataclass(frozen=True)
class MCPScope:
    """一次 MCP 调用可见的信源及其暖引擎。"""

    engine_manager: EngineManager
    sources: tuple[Source, ...]
    vector_read: VectorRead = contextlib.nullcontext
    include_hidden: bool = False
    load_sources: Callable[[], Awaitable[tuple[Source, ...]]] | None = None


_scope: contextvars.ContextVar[MCPScope | None] = contextvars.ContextVar("sag_mcp_scope", default=None)


def _require_scope() -> MCPScope:
    scope = _scope.get()
    if scope is None:
        raise RuntimeError("MCP 调用缺少知识库作用域")
    return scope


async def _tool_scope() -> MCPScope:
    """A stdio connection can outlive source visibility and partition switches."""
    scope = _require_scope()
    sources = await scope.load_sources() if scope.load_sources else scope.sources
    return replace(scope, sources=tuple(
        s for s in sources
        if not getattr(s, "is_deleting", False) and (scope.include_hidden or not getattr(s, "hidden", False))
    ))


@contextlib.contextmanager
def use_scope(
    engine_manager: EngineManager, sources: Source | Iterable[Source], *,
    vector_read: VectorRead = contextlib.nullcontext,
    include_hidden: bool | None = None,
    load_sources: Callable[[], Awaitable[tuple[Source, ...]]] | None = None,
):
    """在上下文内绑定一个信源或一组信源。"""
    if hasattr(sources, "sag_source_config_id"):
        selected = (sources,)
    else:
        selected = tuple(sources)
    if include_hidden is None:
        # In-process callers may already have resolved a single explicitly named hidden source.
        include_hidden = len(selected) == 1 and bool(getattr(selected[0], "hidden", False))
    token = _scope.set(MCPScope(engine_manager, selected, vector_read, include_hidden, load_sources))
    try:
        yield
    finally:
        _scope.reset(token)


def _selected_sources(scope: MCPScope, source_id: str = "") -> tuple[Source, ...]:
    target = (source_id or "").strip()
    if not target:
        return scope.sources
    return tuple(source for source in scope.sources if source.id == target)


def _source_title(source: Source) -> str:
    return f"{source.name}（source_id={source.id}）"


_Result = TypeVar("_Result")


async def _query_sources(
    sources: tuple[Source, ...], read: Callable[[Source], Awaitable[_Result]],
) -> tuple[list[tuple[Source, _Result]], str]:
    """Distinguish a successful miss from unavailable sources, without exposing backend exceptions."""
    outcomes = await asyncio.gather(*(read(source) for source in sources), return_exceptions=True)
    successes = []
    failures = []
    for source, result in zip(sources, outcomes, strict=True):
        if isinstance(result, Exception):
            reason = "查询超时" if isinstance(result, TimeoutError) else "查询失败"
            failures.append(f"{_source_title(source)}{reason}")
        elif isinstance(result, BaseException):
            raise result
        else:
            successes.append((source, result))
    if not failures:
        return successes, ""
    problem = "、".join(failures)
    if not any(result for _, result in successes):
        raise RuntimeError(f"{problem}，请重试。")
    return successes, f"（结果不完整：{problem}，请重试。）\n\n"


def _sections_to_text(sections: list, sources: tuple[Source, ...]) -> str:
    if not sections:
        return "（无相关资料）"
    by_config = {source.sag_source_config_id: source for source in sources}
    by_id = {source.id: source for source in sources}
    blocks = []
    for index, section in enumerate(sections, start=1):
        heading = getattr(section, "heading", None) or "片段"
        chunk_id = getattr(section, "chunk_id", None) or ""
        tag = f"（chunk_id={chunk_id}）" if chunk_id else ""
        source = by_config.get(getattr(section, "source_config_id", None))
        source = source or by_id.get(getattr(section, "source_id", None))
        source_line = f"来源：{_source_title(source)}\n" if source and len(sources) > 1 else ""
        blocks.append(f"[{index}] {heading}{tag}\n{source_line}{getattr(section, 'content', '')}")
    return "\n\n".join(blocks)


async def _document_in_scope(scope: MCPScope, document_id: str) -> tuple[Document, Source] | None:
    from sag_api.core.db import SessionLocal
    from sag_api.db.models import Document

    async with SessionLocal() as session:
        document = await session.get(Document, (document_id or "").strip())
    if document is None or not document.is_active:
        return None
    source = next((item for item in scope.sources if item.id == document.source_id), None)
    return (document, source) if source is not None else None


async def _document_current(scope: MCPScope, document: Document, source: Source) -> bool:
    current = await publication_snapshot([source], include_hidden=scope.include_hidden, document_id=document.id)
    return (
        source.id, document.sag_source_id, source.sag_source_config_id, document.id, document.published_operation_id,
    ) in current.revisions


def build_source_mcp(
    *,
    stateless_http: bool = False,
    transport_security: TransportSecuritySettings | None = None,
) -> FastMCP:
    """构造知识库 MCP server，具体作用域由 contextvar 在请求前注入。"""
    mcp = FastMCP(
        "sag-knowledge",
        instructions=(
            "SAG 知识库 MCP：默认检索全部未隐藏信源，也可向工具传 source_id 限定范围。"
            "先用 list_sources/list_documents 了解资料范围，再用 search、grep、outline、"
            "read 和 get_chunk 获取可引用证据。回答请依据 search 返回的编号证据。"
        ),
        stateless_http=stateless_http,
        transport_security=transport_security,
    )

    @mcp.tool(
        title=MCP_TOOL_LABELS["list_sources"],
        description=MCP_TOOL_DESCRIPTIONS["list_sources"],
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def list_sources() -> str:
        scope = await _tool_scope()
        if not scope.sources:
            return "（知识库还没有信源）"
        return "\n".join(
            f"- {_source_title(source)} · {source.document_count} 文档 · {source.chunk_count} 分块"
            for source in scope.sources
        )

    @mcp.tool(
        title=MCP_TOOL_LABELS["search"],
        description=MCP_TOOL_DESCRIPTIONS["search"],
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def search(
        query: Annotated[str, Field(description="要查找的问题、主题或关键词。")],
        top_k: Annotated[
            int,
            Field(description="最多返回多少条证据；默认 8，服务端会限制在 1–50。"),
        ] = 8,
        source_id: SourceId = "",
    ) -> str:
        scope = await _tool_scope()
        selected = _selected_sources(scope, source_id)
        if not selected:
            return "（没有可检索的信源）" if not source_id else "（信源不存在或不在当前作用域）"
        normalized = (query or "").strip()
        if not normalized:
            return "（空查询）"
        async with scope.vector_read():
            snapshot = await publication_snapshot(selected)
            published = snapshot.inputs
            outcome = await retrieve_relevant_sections(
                scope.engine_manager,
                selected,
                normalized,
                top_k=max(1, min(top_k, 50)),
            )
            sections = outcome.sections
            image_hits = []
            try:
                from sag_api.core.config import settings as runtime_defaults
                from sag_api.sag.image_vectors import is_image_embedding_enabled
                from sag_api.services.image_retrieval import ImageQuery, recall_images

                runtime_settings = getattr(scope.engine_manager, "settings", runtime_defaults)
                if is_image_embedding_enabled(runtime_settings):
                    request = ImageQuery(
                        text=normalized,
                        image_path=None,
                        publications_by_source={s.id: published.get(s.sag_source_config_id, ()) for s in selected},
                        generation=getattr(runtime_settings, "active_vector_generation", None),
                    )
                    image_hits = (await recall_images(runtime_settings, request)).hits
            except Exception:  # noqa: BLE001 - MCP 旁路图片检索失败不阻断文本检索
                image_hits = []
            if sections or image_hits:
                current = await publication_snapshot(selected, include_hidden=scope.include_hidden)
                visible = snapshot.unchanged_inputs(current)
                sections = [s for s in sections if s.source_id in visible.get(s.source_config_id or "", ())]
                image_hits = filter_images_by_publication(image_hits, selected, visible)
        text = _sections_to_text(sections, selected)
        if image_hits:
            source_names = {source.id: source.name for source in selected}
            image_lines = ["【相关知识库图片（多模态检索）】"]
            for hit in image_hits:
                label = hit.caption or hit.heading or "知识库图片"
                src_name = source_names.get(hit.source_id, "")
                meta = f"（来源：{src_name}）" if src_name else ""
                image_lines.append(f"- ![{label}]({hit.image_url}){meta}")
            text = f"{text}\n\n" + "\n".join(image_lines)
        if outcome.stats.get("requested_strategy") == "multi_jev" and outcome.stats.get("fallback_used"):
            text = "（JEV 精排未完成，本次返回粗排结果）\n" + text
        return text

    @mcp.tool(
        title=MCP_TOOL_LABELS["get_entity"],
        description=MCP_TOOL_DESCRIPTIONS["get_entity"],
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_entity(
        name: Annotated[
            str,
            Field(description="人物、组织、概念等实体名称；支持完整名称或部分名称。"),
        ],
        source_id: SourceId = "",
    ) -> str:
        scope = await _tool_scope()
        selected = _selected_sources(scope, source_id)
        if not selected:
            return "（没有可查询的信源）" if not source_id else "（信源不存在或不在当前作用域）"
        target = (name or "").strip()
        if not target:
            return "（未找到该实体）"

        async def _one(source: Source) -> str | None:
            found = await find_entity_context(
                scope.engine_manager, source, target, include_hidden=scope.include_hidden,
            )
            if found is None:
                return None
            match, snippets = found
            body = "\n\n".join(snippets) if snippets else (match.description or "")
            prefix = f"来源：{_source_title(source)}\n" if len(selected) > 1 else ""
            label = "（部分名称匹配）" if entity_match_type(match, target) == "substring" else ""
            return f"{prefix}实体「{match.name}」（{match.type}）{label}：\n{body}".strip()

        results, warning = await _query_sources(selected, _one)
        matches = [result for _, result in results if result]
        return warning + "\n\n".join(matches) if matches else "（未找到该实体）"

    @mcp.tool(
        title=MCP_TOOL_LABELS["list_documents"],
        description=MCP_TOOL_DESCRIPTIONS["list_documents"],
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def list_documents(source_id: SourceId = "") -> str:
        scope = await _tool_scope()
        selected = _selected_sources(scope, source_id)
        if not selected:
            return "（知识库还没有信源）" if not source_id else "（信源不存在或不在当前作用域）"
        from sqlalchemy import select

        from sag_api.core.db import SessionLocal
        from sag_api.db.models import Document

        source_ids = [source.id for source in selected]
        async with SessionLocal() as session:
            documents = list(
                (
                    await session.execute(
                        select(Document)
                        .where(Document.source_id.in_(source_ids), Document.is_active.is_(True))
                        .order_by(Document.created_at, Document.id)
                    )
                )
                .scalars()
                .all()
            )
        if not documents:
            return "（知识库还没有文档）"
        by_source: dict[str, list[Document]] = {item.id: [] for item in selected}
        for document in documents:
            by_source.setdefault(document.source_id, []).append(document)
        blocks = []
        for source in selected:
            rows = by_source.get(source.id) or []
            if not rows:
                continue
            lines = []
            for document in rows:
                status = getattr(document.status, "value", document.status)
                lines.append(f"- {document.filename} · id={document.id} · {status} · {document.chunk_count} 分块")
            header = f"## {_source_title(source)}\n" if len(selected) > 1 else ""
            blocks.append(header + "\n".join(lines))
        return "\n\n".join(blocks)

    @mcp.tool(
        title=MCP_TOOL_LABELS["outline"],
        description=MCP_TOOL_DESCRIPTIONS["outline"],
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def outline(document_id: DocumentId) -> str:
        scope = await _tool_scope()
        match = await _document_in_scope(scope, document_id)
        if match is None:
            return "（未找到该文档）"
        document, source = match
        if not document.has_publication:
            return "（尚无大纲：文档可能仍在处理中）"
        rows = await scope.engine_manager.list_chunk_headings(
            source.sag_source_config_id,
            source=source,
            doc_sag_id=document.sag_source_id,
        )
        if not rows:
            return "（尚无大纲：文档可能仍在处理中）"
        markdown = await scope.engine_manager.get_document_markdown(
            source.sag_source_config_id,
            document.sag_source_id,
            source=source,
        )
        if not await _document_current(scope, document, source):
            return "（未找到该文档）"
        return render_outline_text(build_outline(markdown, rows))

    @mcp.tool(
        title=MCP_TOOL_LABELS["grep"],
        description=MCP_TOOL_DESCRIPTIONS["grep"],
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def grep(
        pattern: Annotated[
            str,
            Field(description="要在原文中精确查找的文字；适合专名、编号、固定短语和代码。"),
        ],
        limit: Annotated[
            int,
            Field(description="最多返回多少处匹配；默认 20，服务端会限制在 1–100。"),
        ] = 20,
        source_id: SourceId = "",
    ) -> str:
        scope = await _tool_scope()
        selected = _selected_sources(scope, source_id)
        if not selected:
            return "（没有可查询的信源）" if not source_id else "（信源不存在或不在当前作用域）"
        needle = (pattern or "").strip()
        if not needle:
            return "（空匹配串）"
        bounded_limit = max(1, min(limit, 100))

        async def _one(source: Source) -> list[dict]:
            return await grep_published_chunks(
                scope.engine_manager, source, needle, limit=bounded_limit, include_hidden=scope.include_hidden,
            )

        results, warning = await _query_sources(selected, _one)
        blocks = []
        for source, rows in results:
            for row in rows:
                source_line = f"来源：{_source_title(source)}\n" if len(selected) > 1 else ""
                blocks.append(
                    f"{row['heading'] or '片段'}（chunk_id={row['chunk_id']}）\n{source_line}{row['snippet']}"
                )
                if len(blocks) >= bounded_limit:
                    break
            if len(blocks) >= bounded_limit:
                break
        if not blocks:
            return "（未匹配到内容）"
        return warning + "\n\n".join(f"[{index}] {block}" for index, block in enumerate(blocks, 1))

    @mcp.tool(
        title=MCP_TOOL_LABELS["read"],
        description=MCP_TOOL_DESCRIPTIONS["read"],
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def read(
        document_id: DocumentId,
        offset: Annotated[
            int,
            Field(description="从第几行开始读取；首行为 1，默认 1。"),
        ] = 1,
        limit: Annotated[
            int,
            Field(description="本次读取多少行；默认 120，服务端最多返回 500 行。"),
        ] = 120,
    ) -> str:
        scope = await _tool_scope()
        match = await _document_in_scope(scope, document_id)
        if match is None:
            return "（未找到该文档）"
        document, source = match
        from sag_api.services.document_service import read_document_lines

        try:
            lines = await read_document_lines(document, source, scope.engine_manager)
        except OSError:
            return "（文件读取失败）"
        if lines is None:
            return "（尚无可读文本：文档可能仍在处理中，或原始文件已清理）"
        if not await _document_current(scope, document, source):
            return "（未找到该文档）"
        start = max(0, offset - 1)
        page = lines[start : start + max(1, min(limit, 500))]
        if not page:
            return f"（超出范围：全文共 {len(lines)} 行）"
        body = "".join(f"{start + index + 1:>5}\t{line}" for index, line in enumerate(page))
        source_line = f"来源：{_source_title(source)}\n" if len(scope.sources) > 1 else ""
        return f"{document.filename} · 第 {start + 1}-{start + len(page)} 行 / 共 {len(lines)} 行\n{source_line}{body}"

    @mcp.tool(
        title=MCP_TOOL_LABELS["get_chunk"],
        description=MCP_TOOL_DESCRIPTIONS["get_chunk"],
        annotations=READ_ONLY_TOOL_ANNOTATIONS,
    )
    async def get_chunk(chunk_id: ChunkId, source_id: SourceId = "") -> str:
        scope = await _tool_scope()
        selected = _selected_sources(scope, source_id)
        if not selected:
            return "（没有可查询的信源）" if not source_id else "（信源不存在或不在当前作用域）"
        cid = (chunk_id or "").strip()
        if not cid:
            return "（缺少 chunk_id）"

        async def _one(source: Source):
            return await get_published_chunk(
                scope.engine_manager, source, cid, include_hidden=scope.include_hidden,
            )

        results, warning = await _query_sources(selected, _one)
        found = next(((source, chunk) for source, chunk in results if chunk is not None), None)
        if found is None:
            return "（未找到该分块）"
        source, chunk = found
        heading = (chunk.heading or "").strip()
        body = f"{heading}\n\n{chunk.content}".strip() if heading else chunk.content
        return warning + (f"来源：{_source_title(source)}\n\n{body}" if len(selected) > 1 else body)

    return mcp


_singleton: FastMCP | None = None


def get_source_mcp() -> FastMCP:
    """返回 stdio/进程内调用复用的 MCP server。"""
    global _singleton
    if _singleton is None:
        _singleton = build_source_mcp()
    return _singleton


def _stdio_vector_reader(engine_manager: EngineManager, deployment: Settings) -> VectorRead:
    from sag_api.core.config import settings
    from sag_api.core.db import SessionLocal
    from sag_api.db.base import new_id
    from sag_api.sag.engine_manager import _EngineLifecycleGate
    from sag_api.services.settings_service import apply_overrides, load_overrides
    from sag_api.services.source_operation_service import acquire_operation_lease

    gate = _EngineLifecycleGate()

    @contextlib.asynccontextmanager
    async def read():
        while True:
            async with gate.read():
                generation = engine_manager.settings.active_vector_generation
                key = f"index-reader:{generation or 'default'}:{new_id()}"
                async with acquire_operation_lease(SessionLocal, [key], owner="mcp-stdio"):
                    # Register first so a concurrent publication cannot retire the index we are about to query.
                    async with SessionLocal() as session:
                        overrides = await load_overrides(session)
                    if overrides.get("active_vector_generation", deployment.active_vector_generation) == generation:
                        yield
                        return
            async with gate.write():
                if engine_manager.settings.active_vector_generation == generation:
                    refreshed = deployment.model_copy(update={"data_dir": engine_manager.settings.data_dir}, deep=True)
                    apply_overrides(refreshed, overrides)
                    await engine_manager.apply_settings(refreshed, reset_engines=True)
                    # Scoped chatbot query adapters take their stock model from the process settings singleton.
                    apply_overrides(settings, overrides)
            # Re-register the new generation and recheck after waiting for in-flight readers.

    return read


async def serve_stdio(source_id: str | None = None) -> None:
    """运行 stdio server；未提供 source_id 时开放全部未隐藏信源。"""
    from sag_api.core.chatbot_runtime import SettingsView
    from sag_api.core.config import settings
    from sag_api.core.db import SessionLocal
    from sag_api.core.litellm_policy import install_litellm_policy, uninstall_litellm_policy
    from sag_api.sag import EngineManager
    from sag_api.services.settings_service import apply_startup_overrides
    from sag_api.services.source_service import list_mcp_scope_sources
    from sag_api.upgrades.active_engine import ActiveEngineStore
    from sag_api.upgrades.types import StorageLayout

    deployment = settings.model_copy(deep=True)
    layout = StorageLayout.from_settings(deployment)
    active = ActiveEngineStore(layout.upgrades / "active-engine.json").resolve(layout.engine)
    await apply_startup_overrides(SessionLocal)
    engine_manager = EngineManager(settings.model_copy(update={"data_dir": str(active)}))

    async def load_sources() -> tuple[Source, ...]:
        async with SessionLocal() as session:
            return tuple(await list_mcp_scope_sources(session, source_id))

    sources = await load_sources()
    if source_id and not sources:
        raise SystemExit(f"信源不存在：{source_id}")

    mcp = get_source_mcp()
    policy = install_litellm_policy(SettingsView(settings))
    try:
        with use_scope(
            engine_manager, sources, vector_read=_stdio_vector_reader(engine_manager, deployment),
            include_hidden=bool(source_id), load_sources=load_sources,
        ):
            await mcp.run_stdio_async()
    finally:
        try:
            await engine_manager.aclose_all()
        finally:
            uninstall_litellm_policy(policy)


def _main() -> None:
    import os

    source_id = os.environ.get("SAG_MCP_SOURCE_ID", "").strip() or None
    asyncio.run(serve_stdio(source_id))


if __name__ == "__main__":
    _main()
