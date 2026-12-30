"""Offline chat contracts through the real provider adapter, runtime and SQLite history."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from sag_agent import AgentRuntime, EventType, ModelChunk, ToolCall
from sag_api.api.v1 import agents, openai
from sag_api.core.config import settings
from sag_api.core.db import get_session
from sag_api.core.deps import get_current_user
from sag_api.core.errors import UpstreamError
from sag_api.db.base import Base
from sag_api.db.models import Agent, AgentBinding, Message, Thread
from sag_api.enums import MessageRole, MessageStatus
from sag_api.generation.chatbot import SafeLLM
from sag_api.generation.llm import LLMClient
from sag_api.services import agent_domain as domain
from sag_api.services import agent_service
from sag_api.tools.base import Tool, ToolMeta, ToolResult
from sag_api.tools.builtin import GetTimeTool
from sag_api.tools.registry import ToolRegistry

pytestmark = pytest.mark.asyncio


class Wire(LLMClient):
    configured = True

    def __init__(self, text, reason="stop"):
        self.text = text
        self.reason = reason

    async def _create_completion(self, *args, **kwargs):
        async def frames():
            yield {"choices": [{"delta": {"content": self.text}}]}
            if self.reason:
                yield {"choices": [{"delta": {}, "finish_reason": self.reason}]}

        return frames()


class FixtureTool(Tool):
    def __init__(self, name):
        self.meta = ToolMeta(name=name, description="Local stub")

    async def invoke(self, args, ctx):
        return ToolResult(content="evidence")


@pytest.fixture
async def chat(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            tables = [m.__table__ for m in (Agent, AgentBinding, Thread, Message)]
            await connection.run_sync(Base.metadata.create_all, tables=tables)
        monkeypatch.setattr(openai, "SessionLocal", factory)
        async with factory() as db, AgentRuntime() as runtime:
            agent = await domain.create_agent(db, name="Test", persona={"tools": ["fixture_search"]})
            registry = ToolRegistry()
            registry.register(GetTimeTool())
            for name in ("fixture_search", "unconfigured", "web_search"):
                registry.register(FixtureTool(name))
            yield SimpleNamespace(db=db, factory=factory, agent=agent, tools=registry, runtime=runtime)
    finally:
        await engine.dispose()


async def compatible(chat, model, *, stream=False, query="test", **options):
    body = openai.ChatCompletionRequest(messages=[{"role": "user", "content": query}], stream=stream, **options)
    response = await openai.chat_completions(
        chat.agent.id, body, None, chat.db, object(), model, chat.tools, chat.runtime,
    )
    if not stream:
        return response
    frames = [line async for line in response.body_iterator]
    assert frames[-1] == "data: [DONE]\n\n"
    parsed = [json.loads(line.removeprefix("data: ")) for line in frames[:-1]]
    assert len({frame["id"] for frame in parsed}) == 1
    return parsed


def streamed_text(frames):
    return "".join(choice["delta"].get("content", "") for frame in frames for choice in frame.get("choices", []))


async def ask(chat, model):
    thread = await domain.create_thread(chat.db, chat.agent)
    plan = await domain.prepare_ask(chat.db, agent=chat.agent, thread=thread, query="test")
    events = [event async for event in agent_service.generate_stream(
        chat.factory, plan=plan, agent=chat.agent, thread_id=thread.id, engine_manager=object(),
        llm=model, tool_registry=chat.tools, runtime=chat.runtime, knowledge_only=True,
    )]
    terminals = [e for e in events if e.type in {"run.completed", "run.failed", "run.cancelled"}]
    assert terminals == [events[-1]]
    history = (await domain.list_messages_page(chat.db, thread.id)).items
    saved = history[-1]
    assert saved.reply_to_id == history[0].id
    assert saved.id == events[-1].data["payload"]["message_id"]
    return events, saved


@pytest.mark.parametrize("answer", [
    r"\(\sqrt[3]{8}=2\)", "A : B\n`s = 'A : B'`\n```python\ns = 'A : B'\n```\n",
    "    s = 'A : B'\nbody { color : red ; }\n",
])
async def test_canonical_text_matches_deltas_history_and_compatibility(chat, answer):
    events, saved = await ask(chat, Wire(answer))
    delta = "".join(e.data["payload"]["delta"] for e in events if e.type == EventType.MESSAGE_DELTA.value)
    assert events[-1].type == "run.completed" and saved.status == MessageStatus.OK
    assert delta == saved.content == events[-1].data["payload"]["output"] == answer
    regular = await compatible(chat, Wire(answer))
    stream = await compatible(chat, Wire(answer), stream=True)
    assert regular["choices"][0]["message"]["content"] == streamed_text(stream) == answer
    assert regular["choices"][0]["finish_reason"] == stream[-1]["choices"][0]["finish_reason"] == "stop"


@pytest.mark.parametrize("reason", ["length", "content_filter", None, "invalid"])
async def test_unfinished_provider_frame_retains_partial_and_never_reports_stop(chat, reason):
    events, saved = await ask(chat, Wire("Part", reason))
    terminal = events[-1]
    assert terminal.type == "run.failed" and saved.status == MessageStatus.FAILED
    assert terminal.data["payload"]["partial_output"] == saved.content == "Part"
    assert terminal.data["payload"]["error"] == saved.error
    assert saved.error["code"] == "incomplete_response"
    assert saved.error["details"]["finish_reason"] == (reason or "missing_finish")
    stream = await compatible(chat, Wire("Part", reason), stream=True)
    assert streamed_text(stream) == "Part"
    if reason in ("length", "content_filter"):
        regular = await compatible(chat, Wire("Part", reason))
        assert regular["choices"][0]["message"]["content"] == "Part"
        assert regular["choices"][0]["finish_reason"] == stream[-1]["choices"][0]["finish_reason"] == reason
    else:
        assert stream[-1]["error"]["finish_reason"] == (reason or "missing_finish")
        with pytest.raises(UpstreamError) as exc:
            await compatible(chat, Wire("Part", reason))
        assert exc.value.to_envelope()["error"]["partial_output"] == "Part"


@pytest.mark.parametrize(("reason", "tool", "done"), [
    (None, False, False), (None, False, True), (None, True, True),
    ("invalid", False, True), ("network_error", False, True), ("length", False, True),
    ("end_turn", False, True), ("stop", False, True), ("stop", True, True), ("tool_calls", True, True),
])
async def test_openai_stream_requires_provider_finish_frame(chat, monkeypatch, reason, tool, done):
    # Mock only HTTP. LiteLLM can synthesize a final stop or tool_calls at EOF.
    requests = []

    async def send(self, request, **kwargs):
        body = json.loads(request.content)
        requests.append(body)
        assert body["stream"] and request.url.host == "chat.invalid"
        follow_up = len(requests) > 1

        def frame(delta, finish=None):
            choice = {"index": 0, "delta": delta, "finish_reason": finish}
            data = {"id": "chat", "object": "chat.completion.chunk", "created": 1,
                    "model": "test", "choices": [choice]}
            return f"data: {json.dumps(data)}\n\n"

        wire = frame({"content": "Answer" if follow_up else "Part"})
        if tool and not follow_up:
            wire += frame({"tool_calls": [{
                "index": 0, "id": "t", "type": "function", "function": {"name": "get_time", "arguments": "{}"},
            }]})
        if reason or follow_up:
            wire += frame({}, "stop" if follow_up else reason)
        if done:
            wire += "data: [DONE]\n\n"
        return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"}, text=wire)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    client = SafeLLM if tool else LLMClient
    model = client(settings.model_copy(update={
        "llm_provider": "openai", "llm_model": "test", "llm_api_key": "test",
        "llm_base_url": "https://chat.invalid/v1", "llm_max_retries": 0,
    }))
    events, saved = await ask(chat, model)
    started = [e for e in events if e.type == "tool.started"]
    completed = reason in ("stop", "tool_calls", "end_turn")
    assert len(started) == int(tool and completed)
    assert len(requests) == 1 + len(started)
    if completed:
        assert saved.status == MessageStatus.OK and saved.content == ("Answer" if tool else "Part")
    else:
        assert saved.status == MessageStatus.FAILED and saved.content == "Part"
        assert saved.error["code"] == "incomplete_response"
        assert saved.error["details"]["finish_reason"] == (reason or "missing_finish")


@pytest.mark.parametrize("tool_turns", [0, 1, 2])
async def test_compatibility_returns_only_final_text_with_one_id_per_request(chat, monkeypatch, tool_turns):
    class Model:
        configured = True

        async def stream_turn(self, request, cancellation):
            if request.turn <= tool_turns:
                yield ModelChunk(text_delta="Checking. ")
                call = ToolCall(id=f"t{request.turn}", name="get_time")
                yield ModelChunk(tool_calls=(call,), finish_reason="tool_calls")
            else:
                yield ModelChunk(text_delta="Answer")
                yield ModelChunk(text_delta=" [9].", finish_reason="stop")

    monkeypatch.setattr(openai, "time", SimpleNamespace(time=lambda: 1735000000))
    regular = await compatible(chat, Model(), query="one")
    stream = await compatible(chat, Model(), stream=True, query="two")
    assert regular["created"] == stream[0]["created"]
    assert regular["id"] != stream[0]["id"]
    assert regular["choices"][0]["message"]["content"] == streamed_text(stream) == "Answer."
    assert await chat.db.scalar(select(func.count()).select_from(Message)) == 0


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_provider_failure_and_cancellation_are_not_answer_text(chat, error):
    class Interrupted:
        configured = True

        async def stream_turn(self, request, cancellation):
            yield ModelChunk(text_delta="Part")
            raise error("interrupted")

    events, saved = await ask(chat, Interrupted())
    status = MessageStatus.CANCELLED if error is asyncio.CancelledError else MessageStatus.FAILED
    assert saved.content == "Part" and saved.status == status
    assert events[-1].type == f"run.{status.value}"
    stream = await compatible(chat, Interrupted(), stream=True)
    assert streamed_text(stream) == "Part" and stream[-1]["error"]["message"]
    assert not any(c["finish_reason"] == "stop" for frame in stream for c in frame.get("choices", []))
    with pytest.raises(UpstreamError):
        await compatible(chat, Interrupted())


async def test_compatibility_web_access_requires_opt_in_and_configuration(chat, monkeypatch):
    requests = []

    class Capture:
        configured = True

        async def stream_turn(self, request, cancellation):
            requests.append(request)
            yield ModelChunk(text_delta="ok", finish_reason="stop")

    for enabled, configured, options in (
        (False, True, {}),
        (False, True, {"stream": True}),
        (False, True, {"web_enabled": False, "knowledge_only": False}),
        (True, False, {"web_enabled": True}),
        (True, True, {"knowledge_only": False}),
    ):
        monkeypatch.setattr(agent_service.WebSearchTool, "configured", staticmethod(lambda flag=configured: flag))
        await compatible(chat, Capture(), **options)
        request = requests[-1]
        names = {tool["function"]["name"] for tool in request.tools}
        assert request.metadata["web_enabled"] is enabled
        assert ("fixture_search" in names) is enabled
        assert ("web_search" in names) is (enabled and configured)
        assert "unconfigured" not in names
        assert ("本轮联网已关闭" in request.messages[0].content) is not enabled


async def test_history_budget_with_a_small_context_window(chat, monkeypatch):
    monkeypatch.setattr(settings, "llm_context_window", 4096)
    thread = await domain.create_thread(chat.db, chat.agent)
    for _ in range(2):
        plan = await domain.prepare_ask(chat.db, agent=chat.agent, thread=thread, query="问" * 1200)
        await domain.persist_answer(chat.factory, thread.id, "答" * 1200, [], plan=plan)
    plan = await domain.prepare_ask(chat.db, agent=chat.agent, thread=thread, query="继续")
    assert plan.run_config["context_window"] == 4096
    assert 0 < domain._history_tokens(plan.messages[1:-1]) <= 1638
    assert domain._history_tokens(plan.messages) < 4096


@pytest.mark.parametrize("name", ["Zleap", "AIMworker"])
async def test_explicit_legacy_name_survives_reopening_and_persona_update(chat, monkeypatch, name):
    monkeypatch.setattr(settings, "_edition", None)
    default = await domain.get_default_agent(chat.db)
    original = dict(default.persona)
    await domain.update_agent(chat.db, default.id, name=name, avatar="AI", persona=original)
    async with chat.factory() as db:
        assert (await domain.get_default_agent(db)).name == name
        await domain.update_agent(db, default.id, persona=original)
    async with chat.factory() as db:
        assert (await domain.get_default_agent(db)).name == name
        assert (await domain.get_agent(db, default.id)).name == name


@pytest.fixture
async def http(chat):
    app = FastAPI()
    app.include_router(agents.router, prefix="/api/v1")

    async def session():
        async with chat.factory() as db:
            yield db

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="user")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, f"/api/v1/agents/{chat.agent.id}/threads"


async def test_follow_up_moves_97th_thread_to_top_but_rename_does_not(chat, http):
    client, url = http
    now = datetime.now(UTC) - timedelta(days=1)
    threads = []

    async def pages(size):
        result = []
        while True:
            page = await client.get(url, params={"offset": len(result), "limit": size})
            assert page.status_code == 200
            result.extend(page.json())
            if len(page.json()) < size:
                return result

    for count in (96, 97, 101):
        for index in range(len(threads), count):
            when = now - timedelta(minutes=index)
            thread = Thread(agent_id=chat.agent.id, title=str(index), created_at=when, updated_at=when)
            chat.db.add(thread)
            threads.append(thread)
        await chat.db.commit()
        result = await pages(96)
        assert [row["id"] for row in result] == [t.id for t in threads]
    target = threads[96]
    plan = await domain.prepare_ask(chat.db, agent=chat.agent, thread=target, query="follow up")
    await domain.persist_answer(chat.factory, target.id, "answer", [], plan=plan)
    latest = (await domain.list_messages_page(chat.db, target.id)).items[-1]
    order = [target.id, *(t.id for t in threads if t != target)]
    result = await pages(100)
    assert [row["id"] for row in result] == order
    assert datetime.fromisoformat(result[0]["updated_at"]) == latest.created_at
    renamed = await client.patch(f"{url}/{threads[1].id}", json={"title": "new name"})
    assert renamed.json()["updated_at"] == result[2]["updated_at"]
    assert [row["id"] for row in await pages(100)] == order
    assert (await client.get(url, params={"limit": 101})).status_code == 422


async def test_legacy_thread_times_come_from_last_message_or_creation(chat):
    start = datetime.now(UTC) - timedelta(days=1)
    empty = Thread(agent_id=chat.agent.id, created_at=start, updated_at=start + timedelta(hours=10))
    active = Thread(agent_id=chat.agent.id, created_at=start, updated_at=start)
    chat.db.add_all([empty, active])
    await chat.db.flush()
    latest = start + timedelta(hours=1)
    chat.db.add(Message(thread_id=active.id, role=MessageRole.USER, content="follow up", created_at=latest))
    await chat.db.commit()
    rows = await domain.list_threads(chat.db, chat.agent.id)
    assert [(row.id, row.updated_at) for row in rows] == [(active.id, latest), (empty.id, start)]


async def test_delete_saved_answers_individually_preserves_questions_and_other_turns(chat, http):
    client, url = http
    thread = await domain.create_thread(chat.db, chat.agent)
    answers = []
    for status in (MessageStatus.OK, MessageStatus.FAILED, MessageStatus.CANCELLED):
        plan = await domain.prepare_ask(chat.db, agent=chat.agent, thread=thread, query=f"question {status.value}")
        answers.append(await domain.persist_answer(chat.factory, thread.id, "part", [], plan=plan, status=status))
    endpoint = f"{url}/{thread.id}/messages"
    before = (await client.get(endpoint)).json()["items"]
    assert len(before) == 6
    for message_id in answers:
        assert (await client.delete(f"{endpoint}/{message_id}")).status_code == 200
        before = [message for message in before if message["id"] != message_id]
        assert (await client.get(endpoint)).json()["items"] == before
    assert all(message["role"] == MessageRole.USER.value for message in before)
