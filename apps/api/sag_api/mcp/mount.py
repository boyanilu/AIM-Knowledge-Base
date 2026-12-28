"""把 SAG 知识库 MCP 作为 Streamable-HTTP 端点挂进 FastAPI。

外部宿主（Claude Desktop / Cursor）可挂载：

    http://<host>/mcp/                         # 整个知识库
    http://<host>/mcp/?source_id=<信源 id>     # 单个信源

请求先校验 SAG JWT 或本地 DSH connector token，再根据可选的 `source_id` 载入一个或全部 Source 并注入 contextvar。
作用域随请求隔离，外部宿主与进程内 agent 可共用同一 server。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from mcp.server.transport_security import TransportSecuritySettings

from sag_api.core.async_io import finish_io
from sag_api.core.db import SessionLocal
from sag_api.core.deps import authenticate_user_token
from sag_api.core.logging import get_logger
from sag_api.mcp.server import build_source_mcp, use_scope
from sag_api.services.source_service import list_mcp_scope_sources

if TYPE_CHECKING:
    from fastapi import FastAPI
    from mcp.server.fastmcp import FastMCP
    from starlette.types import ASGIApp

log = get_logger("mcp.http")


async def _send_json(send, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _bearer(scope) -> str | None:
    for name, value in scope.get("headers") or []:
        if name == b"authorization":
            raw = value.decode("latin-1")
            return raw[7:].strip() if raw.lower().startswith("bearer ") else raw.strip()
    return None


class ScopedKnowledgeMCP:
    """ASGI 包装：鉴权并注入全库或单信源作用域，再委托给 MCP 应用。"""

    def __init__(self, parent_app: FastAPI) -> None:
        self._parent = parent_app
        self._mcp: ASGIApp | None = None

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        """Keep one single-use MCP manager in its own task for this runtime."""
        ready = asyncio.get_running_loop().create_future()
        shutdown = asyncio.Event()

        async def serve() -> None:
            server = _http_server()
            transport = server.streamable_http_app()
            # Upgrade completion and ASGI shutdown may run on different tasks.
            # AnyIO requires the same task to enter and exit its cancel scope.
            async with server.session_manager.run():
                self._mcp = transport
                try:
                    ready.set_result(None)
                    await shutdown.wait()
                finally:
                    self._mcp = None

        owner = asyncio.create_task(serve(), name="mcp-http-sessions")
        try:
            # A failed startup must reach the caller without waiting for ready.
            await asyncio.wait((ready, owner), return_when=asyncio.FIRST_COMPLETED)
            if not owner.done():
                yield
        finally:
            shutdown.set()
            await finish_io(owner)

    async def __call__(self, scope, receive, send) -> None:
        transport = self._mcp
        if scope["type"] != "http":
            if transport is not None:
                await transport(scope, receive, send)
            elif scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1013})
            return

        params = parse_qs((scope.get("query_string") or b"").decode())
        source_id = (params.get("source_id") or [""])[0].strip()

        token = _bearer(scope)
        if not token:
            await _send_json(send, 401, {"error": "缺少认证令牌"})
            return
        async with SessionLocal() as session:
            if await authenticate_user_token(session, token) is None:
                await _send_json(send, 401, {"error": "令牌无效或已过期"})
                return
            sources = tuple(await list_mcp_scope_sources(session, source_id or None))
        if source_id and not sources:
            await _send_json(send, 404, {"error": "信源不存在"})
            return

        engine_manager = getattr(self._parent.state, "engine_manager", None)
        if transport is None or transport is not self._mcp or engine_manager is None:
            await _send_json(send, 503, {"error": "MCP 服务尚未就绪"})
            return
        with use_scope(engine_manager, sources, include_hidden=bool(source_id)):
            await transport(scope, receive, send)


def attach_source_mcp(app: FastAPI) -> ScopedKnowledgeMCP:
    """将知识库 MCP 挂载一次，后续可以独立重启内部 HTTP 会话。

    内层 FastMCP 的路由改到根 `/`，外层用 `Mount("/mcp")` 承接——避免 `/mcp` 内再套 `/mcp`
    的双重路径。外部宿主使用带斜杠的 `/mcp/`；`source_id` 仅用于可选的单源兼容模式。
    """
    endpoint = ScopedKnowledgeMCP(app)
    app.mount("/mcp", endpoint)
    return endpoint


def _http_server() -> FastMCP:
    # FastMCP 默认把 host=127.0.0.1 解释为“只接受 localhost Host”。
    # 该 ASGI 应用实际挂在可通过局域网/反向代理访问的 FastAPI 下，并在外层强制
    # Bearer 鉴权，因此关闭 SDK 的 localhost 专用 Host 白名单。
    mcp = build_source_mcp(
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    mcp.settings.streamable_http_path = "/"
    return mcp
