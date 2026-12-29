"""Error history across ordinary requests, HTTP 200 streams and browser reports."""

import asyncio
import logging
from uuid import uuid4

import httpx
import pytest
from fastapi import Depends
from starlette.datastructures import State

from sag_agent import AgentRuntime, ModelChunk
from sag_api.core import error_log
from sag_api.core.db import SessionLocal, init_db
from sag_api.core.deps import get_current_user
from sag_api.core.errors import ConfigurationError
from sag_api.core.security import create_access_token
from sag_api.db.models import User
from sag_api.main import create_app

PATH = "/api/v1/system/errors"
RUNS = "/api/v1/system/diagnostics/runs"


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setattr(error_log, "log_path", lambda: tmp_path / "errors.jsonl")
    handler = error_log.ErrorLog()
    monkeypatch.setattr(logging.getLogger(), "handlers", [handler])
    yield handler
    handler.close()


async def account():
    async with SessionLocal() as session:
        user = User(email=f"{uuid4().hex}@test.local", password_hash="unused")
        session.add(user)
        await session.commit()
        return {"Authorization": f"Bearer {create_access_token(user.id)}"}


async def test_authenticated_history_is_scoped_and_does_not_copy_inputs(journal):
    await init_db()
    app = create_app()

    @app.get("/probe/{value}")
    async def probe(value: str, user=Depends(get_current_user)):
        if value == "fail":
            raise RuntimeError("private-exception")
        raise ConfigurationError(value)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first, second = await account(), await account()
        assert (await client.get(PATH)).status_code == 401
        assert (await client.post(PATH, json={})).status_code == 401
        assert (await client.get(PATH, headers=first)).json() == []
        response = await client.get("/probe/private-input?q=private-query", headers=first)
        assert response.status_code == 400
        failure = await client.get("/probe/fail", headers=first)
        assert failure.status_code == 500
        assert failure.headers["X-Request-Id"] == failure.json()["error"]["request_id"]
        report = {"operation": "window", "code": "javascript_error", "location": "app.js:2:4"}
        invalid = await client.post(PATH, headers=first, json={**report, "message": "private-text"})
        assert invalid.status_code == 422
        assert (await client.post(PATH, headers=first, json=report)).status_code == 204
        assert (await client.get(PATH, headers=second)).json() == []
        result = await client.get(PATH, headers=first)
        assert result.headers["cache-control"] == "no-store"
        browser, validation, crash, domain = result.json()
        assert (browser["source"], browser["trace"]) == ("web", ["app.js:2:4"])
        assert validation["status"] == 422
        assert crash["request_id"] == failure.json()["error"]["request_id"]
        assert crash["exception"] == "RuntimeError" and "probe" in crash["trace"][-1]
        assert domain["request_id"] == response.headers["X-Request-Id"]
        assert domain["operation"] == "GET /probe/{value}"
        assert (domain["code"], domain["stage"]) == ("configuration_error", "config")
        assert "owner" not in result.text
        raw = error_log.log_path().read_text(encoding="utf-8")
        assert "private-" not in raw and first["Authorization"] not in raw


async def test_unwritable_log_preserves_http_errors_and_signals_browser_fallback(journal, monkeypatch):
    def unwritable():
        raise OSError("disk full")

    monkeypatch.setattr(journal, "_open", unwritable)
    await init_db()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test", headers=await account(),
    ) as client:
        assert (await client.get("/unknown")).status_code == 404
        report = {"operation": "react", "code": "render_error"}
        assert (await client.post(PATH, json=report)).status_code == 503
        assert (await client.get(PATH)).json() == []


async def test_failed_connection_probe_is_recorded_once_despite_http_success(journal, monkeypatch):
    from sag_api.core.config import settings

    monkeypatch.setattr(settings, "llm_api_key", "")
    await init_db()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app()), base_url="http://test", headers=await account(),
    ) as client:
        response = await client.post("/api/v1/system/model-config/test")
        assert response.status_code == 200 and response.json()["ok"] is False
        [event] = (await client.get(PATH)).json()
        assert event["operation"] == "sag.probe.llm"
        assert event["request_id"] == response.headers["X-Request-Id"]


@pytest.fixture
async def chat(journal):
    class Model:
        configured = True
        fail = False

        async def stream_turn(self, request, cancellation):
            yield ModelChunk(text_delta="private-answer")
            if self.fail:
                raise ValueError("private-provider-message")

    await init_db()
    app = create_app()
    app.state.engine_manager = object()
    app.state.llm = Model()
    headers = await account()
    async with AgentRuntime() as runtime, httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers,
    ) as client:
        app.state.agent_runtime = runtime
        agent = (await client.post("/api/v1/agents", json={"name": "probe"})).json()
        base = f"/api/v1/agents/{agent['id']}/threads"
        thread = (await client.post(base, json={})).json()
        yield client, f"{base}/{thread['id']}", app.state.llm


async def test_only_failed_stream_is_recorded_with_request_and_run_ids(chat):
    client, url, model = chat
    # Proxies can reuse an HTTP request ID. Only the server-generated run ID identifies a turn.
    reused = {"X-Request-Id": "repeated"}
    success = await client.post(f"{url}/ask", headers=reused, json={"query": "private-first"})
    assert "run.completed" in success.text
    assert not error_log.log_path().exists()
    model.fail = True
    result = await client.post(
        f"{url}/ask", headers=reused, json={"query": "private-question", "web_enabled": True},
    )
    assert result.status_code == 200 and "run.failed" in result.text
    [failure] = (await client.get(PATH)).json()
    assert failure["code"] == "run_failed" and failure["exception"] == "ValueError"
    assert failure["request_id"] == result.headers["X-Request-Id"]
    assert failure["run_id"] in result.text
    assert "private-" not in error_log.log_path().read_text(encoding="utf-8")

    messages = (await client.get(f"{url}/messages")).json()["items"]
    first = next(m for m in messages if m["content"] == "private-first")
    question = next(m for m in messages if m["content"] == "private-question")
    answer = next(m for m in messages if m["status"] == "failed")
    assert first["run_id"] != question["run_id"] == answer["run_id"] == failure["run_id"]
    assert first["request_id"] == question["request_id"] == answer["request_id"] == "repeated"
    assert answer["reply_to_id"] == question["id"]

    completed = (await client.get(f"{RUNS}/{first['run_id']}")).json()
    assert completed["answer"]["status"] == "ok"
    assert completed["error_history"] == [] and not completed["run_config"]["web_enabled"]
    assert completed["stream_diagnostics"] == []
    assert "private-question" not in str(completed)
    target = f"{RUNS}/{failure['run_id']}"
    exported = await client.get(target)
    assert exported.status_code == 200 and exported.headers["cache-control"] == "no-store"
    data = exported.json()
    assert data["run_id"] == failure["run_id"] and data["request_id"] == failure["request_id"]
    assert data["question"]["content"] == "private-question"
    assert data["answer"]["reply_to_id"] == data["question"]["id"] == question["id"]
    assert data["answer"]["id"] == answer["id"]
    for field in ("content", "status", "error", "steps", "citations", "prompt_preview"):
        assert data["answer"][field] == answer[field]
    assert data["run_config"]["web_enabled"] is True
    assert data["error_history"] == [failure]
    assert "asked_by_id" not in exported.text and "api_key" not in data["run_config"]


async def test_responses_warnings_reach_only_the_owned_run_export(chat, monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    import litellm

    from sag_api.core.config import Settings
    from sag_api.generation.llm import LLMClient
    from sag_api.generation.responses.routing import register
    from tests.responses.test_protocol import response, sse

    client, url, model = chat
    config = Settings.model_construct(
        llm_provider="responses",
        llm_model="probe",
        llm_base_url=None,
        llm_api_key="private-key",
        llm_responses_endpoint="https://probe.invalid/v1/responses",
        llm_max_retries=0,
    )

    def transport(request):
        assert request.url == config.llm_responses_endpoint
        unknown = {"type": "response.extra.delta", "delta": "private-payload"}
        body = sse([unknown, unknown, {"type": "response.completed", "response": response("ok")}])
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    # Keep the HTTP request, Agent task, LiteLLM and Responses decoder in the path.
    register()
    router = next(e["custom_handler"] for e in litellm.custom_provider_map if e["provider"] == "sag_responses")
    monkeypatch.setattr(router, "async_transport", httpx.MockTransport(transport))
    monkeypatch.setattr(model, "stream_turn", LLMClient(config).stream_turn)
    result = await client.post(f"{url}/ask", json={"query": "test"})
    assert "run.completed" in result.text and "private-payload" not in result.text
    messages = (await client.get(f"{url}/messages")).json()["items"]
    answer = next(m for m in messages if m["role"] == "assistant")
    target = f"{RUNS}/{answer['run_id']}"
    exported = await client.get(target)
    assert "private-payload" not in exported.text and "private-key" not in exported.text
    data = exported.json()
    assert data["answer"]["content"] == "ok" and data["error_history"] == []
    [warning] = data["stream_diagnostics"]
    assert warning["event_type"] == "response.extra.delta" and warning["count"] == 2
    assert warning["model"] == "probe" and warning["protocol"] == "responses"
    assert (await client.get(PATH)).json() == []
    assert (await client.get(target, headers=await account())).status_code == 404


async def test_run_diagnostics_requires_an_owned_pair_and_filters_sensitive_fields(chat, monkeypatch):
    from sag_api.db.models import Message

    client, url, _ = chat
    await client.post(f"{url}/ask", json={"query": "test"})
    history = (await client.get(f"{url}/messages")).json()["items"]
    answer = next(m for m in history if m["role"] == "assistant")
    target = f"{RUNS}/{answer['run_id']}"
    async with SessionLocal() as session:
        row = await session.get(Message, answer["id"])
        row.steps = [{"arguments": {"query": "test", "authorization": "private-token"}}]
        question = await session.get(Message, answer["reply_to_id"])
        attachment = {"id": f"{uuid4().hex}.png", "media_type": "image/png"}
        question.attachments = [{**attachment, "owner_id": question.asked_by_id}]
        await session.commit()

    other = await account()
    report = {"operation": "sse", "code": "invalid_response", "run_id": answer["run_id"]}
    assert (await client.post(PATH, json={**report, "run_id": "private-text"})).status_code == 422
    reported = await client.post(PATH, json=report)
    assert reported.status_code == 204
    assert (await client.post(PATH, json=report, headers=other)).status_code == 204
    # Filter by owner and run before applying the recent-history limit.
    await client.post(PATH, json={**report, "run_id": uuid4().hex})
    monkeypatch.setattr(error_log, "MAX_ENTRIES", 1)
    data = (await client.get(target)).json()
    assert data["question"]["attachments"] == [attachment]
    assert data["answer"]["steps"] == [{"arguments": {"query": "test"}}]
    [event] = data["error_history"]
    assert event["source"] == "web" and event["run_id"] == answer["run_id"]
    assert event["request_id"] == reported.headers["X-Request-Id"]
    assert (await client.get(target, headers=other)).status_code == 404
    shared = (await client.get(f"{url}/messages", headers=other)).json()["items"]
    assert shared and all(m["run_id"] is None and m["request_id"] is None for m in shared)
    assert (await client.get(target, headers={"Authorization": ""})).status_code == 401
    assert (await client.delete(f"{url}/messages/{answer['reply_to_id']}")).is_success
    assert (await client.get(target)).status_code == 404


async def test_background_job_has_an_id_and_no_provider_message(journal, monkeypatch):
    from sag_api.db.models import Job
    from sag_api.enums import JobStatus, JobType
    from sag_api.jobs.inproc import InProcessAsyncQueue
    from sag_api.jobs.tasks import TASK_HANDLERS

    async def fail(*args, **kwargs):
        raise ValueError("private-provider-message")

    await init_db()
    async with SessionLocal() as session:
        job = Job(type=JobType.PROCESS_DOCUMENT, status=JobStatus.QUEUED)
        session.add(job)
        await session.commit()
        job_id = job.id
    monkeypatch.setitem(TASK_HANDLERS, JobType.PROCESS_DOCUMENT, fail)
    await InProcessAsyncQueue(SessionLocal, engine_manager=None, concurrency=0)._run_job(job_id)
    [event] = error_log.recent_errors("user")
    assert (event["job_id"], event["code"], event["exception"]) == (job_id, "job_failed", "ValueError")
    assert "private-" not in error_log.log_path().read_text(encoding="utf-8")


async def test_detached_queue_errors_do_not_inherit_the_request(journal, monkeypatch):
    from sag_api.jobs.inproc import InProcessAsyncQueue

    async def record(job_id):
        logging.getLogger("sag.jobs").error("failed", extra={"job_id": job_id})

    queue = InProcessAsyncQueue(SessionLocal, engine_manager=None, concurrency=0)
    monkeypatch.setattr(queue, "_coordinate_source_maintenance", record)
    monkeypatch.setattr(queue, "enqueue", record)
    token = error_log.request_state.set(State({"error_owner": "first", "request_id": "private"}))
    try:
        queue._schedule_source_maintenance("maintenance")
        queue._schedule_retry("retry", 0)
    finally:
        error_log.request_state.reset(token)
    await asyncio.gather(*queue._maintenance.tasks.values(), *queue._retry_tasks)
    events = error_log.recent_errors("second")
    assert {e["job_id"] for e in events} == {"maintenance", "retry"}
    assert all("request_id" not in e for e in events)


def test_rotation_readback_and_partial_line(journal):
    log = logging.getLogger("sag.jobs")
    log.warning("not a failure")
    assert not error_log.log_path().exists()
    journal.maxBytes = 1
    for n in range(3):
        log.error("private-message", extra={"job_id": str(n), "error_code": "job_failed"})
    journal.close()
    with error_log.log_path().open("ab") as file:
        file.write(b'{"partial":')
    assert [e["job_id"] for e in error_log.recent_errors("user")] == ["2", "1"]

    # An unreadable backup must not hide the current log.
    backup = error_log.log_path().with_suffix(".jsonl.1")
    backup.unlink()
    backup.mkdir()
    assert [e["job_id"] for e in error_log.recent_errors("user")] == ["2"]
