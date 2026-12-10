"""ASGI 请求体上限守卫。

FastAPI 会在路由执行前把 ``UploadFile`` 解析成临时文件，因此路由里的尺寸校验
只能等到整个请求体落盘之后才生效。该中间件在 ASGI 层（解析之前）用
``Content-Length`` 预判并逐块计数拦截超大请求，直接返回 413 错误信封。
"""

from __future__ import annotations

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sag_api.core.config import settings
from sag_api.core.error_taxonomy import ErrorStage
from sag_api.core.errors import PayloadTooLargeError

_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})


class _BodyTooLarge(Exception):
    """请求体超过上限的内部信号。"""


def _declared_length(scope: Scope) -> int | None:
    value = Headers(scope=scope).get("content-length")
    if value is None:
        return None
    try:
        length = int(value)
    except ValueError:
        return None
    return length if length >= 0 else None


def _format_limit(limit: int) -> str:
    if limit >= 1024 * 1024:
        return f"{limit // (1024 * 1024)} MB"
    return f"{limit} bytes"


class RequestBodyLimitMiddleware:
    """拒绝超过上限的写请求体，避免解析阶段先把内容写入磁盘。

    ``max_bytes`` 为空时每次请求读取 ``settings.octx_max_upload_mb``，便于运行时
    配置调整与测试注入。
    """

    def __init__(self, app: ASGIApp, *, path: str, max_bytes: int | None = None) -> None:
        self.app = app
        self.path = path
        self.max_bytes = max_bytes

    def _limit(self) -> int:
        if self.max_bytes is not None:
            return self.max_bytes
        return int(settings.octx_max_upload_mb) * 1024 * 1024

    def _guards(self, scope: Scope) -> bool:
        return (
            scope["type"] == "http"
            and scope.get("method") in _WRITE_METHODS
            and scope.get("path") == self.path
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._guards(scope):
            await self.app(scope, receive, send)
            return
        limit = self._limit()
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            await self._reject(scope, receive, send, limit)
            return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    raise _BodyTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except* _BodyTooLarge:
            # 响应已经开始写出时无法再改写状态码，只能让异常继续上抛。
            if response_started:
                raise
            await self._reject(scope, receive, send, limit)

    async def _reject(self, scope: Scope, receive: Receive, send: Send, limit: int) -> None:
        error = PayloadTooLargeError(
            f"request body exceeds the {_format_limit(limit)} limit",
            stage=ErrorStage.OCTX_UPLOAD,
        )
        response = JSONResponse(
            status_code=error.status_code,
            content=error.to_envelope(request_id=(scope.get("state") or {}).get("request_id")),
        )
        await response(scope, receive, send)
