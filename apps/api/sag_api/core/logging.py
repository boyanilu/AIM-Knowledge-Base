"""轻量日志配置 + 请求追踪中间件。"""

from __future__ import annotations

import logging
import re
import sys
import uuid

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.types import ASGIApp

from sag_api.core.error_log import ErrorLog, request_state

_CONFIGURED = False


def configure_logging(level: str = "INFO") -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(_RequestIdFilter())
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s  %(levelname)-7s  [%(request_id)s]  %(name)s  %(message)s",
            datefmt="%H:%M:%S",
        )
    )
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers = [handler]
    try:
        root.addHandler(ErrorLog())
    except OSError:
        root.warning("Error log unavailable, continuing with console logging")
    # 降低第三方噪音，并禁止模型客户端在 DEBUG 模式输出完整提示词/正文。
    for noisy in (
        "httpx",
        "httpcore",
        "openai",
        "sse_starlette.sse",
        "lancedb",
        "aiosqlite",
        "LiteLLM",
        "LiteLLM Router",
        "LiteLLM Proxy",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("aimlab.sag.ai.openai").setLevel(logging.INFO)
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f"sag.{name}")


class _RequestIdFilter(logging.Filter):
    """把当前请求 id 注入每条日志记录，未在请求上下文时为 '-'。"""

    def filter(self, record: logging.LogRecord) -> bool:
        state = getattr(getattr(record, "http_request", None), "state", None) or request_state.get()
        record.request_id = getattr(state, "request_id", "-")
        return True


class RequestContextMiddleware(BaseHTTPMiddleware):
    """为每个请求分配追踪 id：入站取 X-Request-Id 或新生成，出站回写响应头。"""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next):
        rid = request.headers.get("x-request-id", "")
        if not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,64}", rid):
            rid = uuid.uuid4().hex[:16]
        request.state.request_id = rid
        token = request_state.set(request.state)
        try:
            response = await call_next(request)
            if response.status_code >= 400:
                status = response.status_code
                code = getattr(request.state, "error_code", f"http_{status}")
                get_logger("http").error(
                    "HTTP %d %s", status, code,
                    extra={"http_request": request, "http_status": status, "error_code": code},
                )
        finally:
            request_state.reset(token)
        response.headers["X-Request-Id"] = rid
        return response
