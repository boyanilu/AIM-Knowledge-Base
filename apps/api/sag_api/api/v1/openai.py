"""OpenAI 兼容对话端点——把任意 Agent 当作一个「带引用的模型」调用。

    POST /api/v1/openai/{agent_id}/chat/completions
    Authorization: Bearer <sag JWT>

支持 stream / 非流两种；请求体沿用 OpenAI Chat Completions 结构。
检索、系统提示、防幻觉短路与站内对话完全一致，便于外部系统无缝接入。
"""

from __future__ import annotations

import json
import time

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from sag_agent import AgentRuntime, EventType
from sag_api.core.db import SessionLocal, get_session
from sag_api.core.deps import (
    get_agent_runtime,
    get_current_user,
    get_engine_manager,
    get_llm,
    get_tool_registry,
)
from sag_api.core.errors import ApiError, ConfigurationError, UpstreamError, ValidationError
from sag_api.db.base import new_id
from sag_api.db.models import User
from sag_api.generation import LLMClient
from sag_api.sag import EngineManager
from sag_api.schemas.agent import WebSearchOptions
from sag_api.services import agent_domain as svc
from sag_api.services import agent_service
from sag_api.tools import ToolRegistry

router = APIRouter(prefix="/openai", tags=["openai"])


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatCompletionRequest(WebSearchOptions):
    messages: list[ChatMessage] = Field(min_length=1)
    model: str | None = None
    stream: bool = False
    # 兼容字段，接收但不强制透传（检索参数以助手人格为准）
    temperature: float | None = None
    max_tokens: int | None = None


class _CompletionError(UpstreamError):
    """Keep interrupted text separate from the error and from a successful answer."""

    def __init__(self, error: dict, partial: str):
        super().__init__(error.get("message") or "生成失败", retryable=bool(error.get("retryable")))
        self.partial = partial
        self.reason = (error.get("details") or {}).get("finish_reason")
        self.run_error = error.get("code") or "run_failed"

    def to_envelope(self, *, request_id: str | None = None) -> dict:
        envelope = super().to_envelope(request_id=request_id)
        envelope["error"].update(type=self.run_error, finish_reason=self.reason, partial_output=self.partial)
        return envelope


def _split_query(messages: list[ChatMessage]) -> tuple[str, list[dict[str, str]]]:
    """取最后一条 user 消息为本轮问题，其余 user/assistant 作为历史。"""
    last_user = next((i for i in range(len(messages) - 1, -1, -1) if messages[i].role == "user"), None)
    if last_user is None:
        raise ValidationError("messages 中缺少 user 消息")
    query = messages[last_user].content
    history = [
        {"role": m.role, "content": m.content}
        for idx, m in enumerate(messages)
        if idx != last_user and m.role in ("user", "assistant")
    ]
    return query, history


@router.post("/{agent_id}/chat/completions")
async def chat_completions(
    agent_id: str,
    body: ChatCompletionRequest,
    _user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    engine_manager: EngineManager = Depends(get_engine_manager),
    llm: LLMClient = Depends(get_llm),
    tool_registry: ToolRegistry = Depends(get_tool_registry),
    agent_runtime: AgentRuntime = Depends(get_agent_runtime),
):
    agent = await svc.get_agent(session, agent_id)
    query, history = _split_query(body.messages)

    plan = svc.build_ask_context(agent=agent, query=query, history=history)
    if not llm.configured:
        raise ConfigurationError("尚未配置 LLM，无法生成回答")

    created = int(time.time())
    model = body.model or f"sag:{agent.name}"
    cid = f"chatcmpl-{new_id()}"

    async def completion() -> tuple[str, str, dict]:
        # A provider may emit a preamble before deciding to call a tool. Only
        # the terminal payload identifies the final, citation-checked answer.
        terminal = None
        async for event in agent_service.generate_stream(
            SessionLocal,
            plan=plan,
            agent=agent,
            thread_id=None,
            engine_manager=engine_manager,
            llm=llm,
            tool_registry=tool_registry,
            runtime=agent_runtime,
            knowledge_only=not body.effective_web_enabled,
        ):
            if event.type in (EventType.RUN_COMPLETED.value, EventType.RUN_FAILED.value, EventType.RUN_CANCELLED.value):
                terminal = event
        if terminal is None:
            raise UpstreamError("模型响应缺少结束事件，请重试。", retryable=True)
        payload = terminal.data["payload"]
        if terminal.type == EventType.RUN_COMPLETED.value:
            return str(payload.get("output") or ""), "stop", payload
        error = payload.get("error") or {}
        partial = str(payload.get("partial_output") or "")
        reason = (error.get("details") or {}).get("finish_reason")
        if error.get("code") == "incomplete_response" and reason in ("length", "content_filter"):
            return partial, reason, payload
        raise _CompletionError(error, partial)

    if body.stream:

        async def gen():
            def chunk(delta: dict, finish: str | None = None) -> str:
                payload = {
                    "id": cid,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

            yield chunk({"role": "assistant"})
            try:
                output, finish, _ = await completion()
            except ApiError as exc:
                if isinstance(exc, _CompletionError) and exc.partial:
                    yield chunk({"content": exc.partial})
                failure = {"id": cid, **exc.to_envelope()}
                yield f"data: {json.dumps(failure, ensure_ascii=False)}\n\n"
            else:
                if output:
                    yield chunk({"content": output})
                yield chunk({}, finish=finish)
            yield "data: [DONE]\n\n"

        return StreamingResponse(
            gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        )

    output, finish, payload = await completion()
    citations = payload.get("citations", plan.citations)
    usage = payload.get("usage") or {}
    return {
        "id": cid,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": output},
                "finish_reason": finish,
            }
        ],
        "usage": {
            "prompt_tokens": usage.get("input_tokens", 0),
            "completion_tokens": usage.get("output_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
        },
        # sag 扩展：引用溯源（标准客户端忽略未知字段）
        "sag": {"citations": citations, "sources": len(citations)},
    }
