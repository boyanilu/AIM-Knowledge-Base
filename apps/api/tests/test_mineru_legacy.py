"""MinerU 3.4.5 本机服务协议，全部请求由 MockTransport 接收。"""

from __future__ import annotations

import asyncio
import io
import zipfile
from collections import OrderedDict
from email import policy
from email.parser import BytesParser
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from sag_api.core.config import Settings
from sag_api.core.errors import ConfigurationError, ServiceUnavailableError, UpstreamError
from sag_api.jobs.tasks import _parser_state_values
from sag_api.parsing import mineru_auto, service
from sag_api.parsing.mineru import MinerUClient, ParsePaused
from sag_api.parsing.mineru_auto import AutoMinerUClient
from sag_api.parsing.mineru_legacy import LegacyMinerUClient
from sag_api.parsing.mineru_v1 import _ProtocolMismatch

BASE = "http://127.0.0.1:8010/proxy"


def _settings(**overrides: Any) -> Settings:
    settings = {
        "mineru_provider": "self_hosted",
        "mineru_base_url": BASE,
        "mineru_api_key": None,
        "mineru_allow_private_base_url": True,
        "mineru_poll_interval": 0.05,
        "mineru_poll_timeout": 2,
    }
    return Settings(_env_file=None, **{**settings, **overrides})


def _client(**overrides: Any) -> LegacyMinerUClient:
    return LegacyMinerUClient(_settings(**overrides))


def _task(status: str, task_id: str = "task-1", **extra: Any) -> httpx.Response:
    return httpx.Response(
        202 if status == "pending" else 200,
        json={
            "task_id": task_id,
            "status": status,
            "backend": "pipeline",
            "status_url": "https://other.invalid/tasks/untrusted",
            "result_url": "https://other.invalid/tasks/untrusted/result",
            **extra,
        },
    )


def _result() -> httpx.Response:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as bundle:
        bundle.writestr("示例/ocr/示例.md", "# Demo\n\n![](images/a.jpg)")
        bundle.writestr("示例/ocr/示例_middle.json", '{"pdf_info":[]}')
        bundle.writestr("示例/ocr/示例_content_list.json", "[]")
        bundle.writestr("示例/ocr/images/a.jpg", b"illustration")
    return httpx.Response(200, content=output.getvalue(), headers={"Content-Type": "application/zip"})


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "示例.pdf"
    path.write_bytes(b"%PDF-1.7\n" + b"data" * 32768)
    return path


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(mineru_auto, "_protocols", OrderedDict())
    requests: list[httpx.Request] = []
    replies: list[httpx.Response | httpx.RequestError] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        reply = replies.pop(0)
        if isinstance(reply, httpx.RequestError):
            raise reply
        return reply

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handle), **kw))
    return requests, replies


async def test_legacy_multipart_and_zip_sidecars(server, pdf):
    requests, replies = server
    replies.extend([_task("pending"), _task("processing"), _task("completed"), _result()])
    client = _client(mineru_api_key="local-token", mineru_parse_method="ocr", mineru_tier="advanced")
    assert client.signature == "mineru-legacy-ocr"
    track = AsyncMock()
    result = await client.parse_result(str(pdf), on_state=track)
    assert [(r.method, str(r.url)) for r in requests] == [
        ("POST", f"{BASE}/tasks"),
        ("GET", f"{BASE}/tasks/task-1"),
        ("GET", f"{BASE}/tasks/task-1"),
        ("GET", f"{BASE}/tasks/task-1/result"),
    ]
    assert all(r.headers.get("authorization") == "Bearer local-token" for r in requests)
    upload = requests[0]
    assert upload.headers["content-type"].startswith("multipart/form-data; boundary=")
    multipart = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {upload.headers['content-type']}\r\n\r\n".encode() + upload.content
    )
    parts = {item.get_param("name", header="content-disposition"): item for item in multipart.iter_parts()}
    part = parts.pop("files")
    assert part.get_filename() == pdf.name
    assert part.get_content_type() == "application/pdf"
    assert part.get_payload(decode=True) == pdf.read_bytes()
    assert {key: item.get_content() for key, item in parts.items()} == {
        "backend": "pipeline",
        "lang_list": "ch",
        "parse_method": "ocr",
        "return_md": "true",
        "return_images": "true",
        "return_middle_json": "true",
        "return_content_list": "true",
        "response_format_zip": "true",
    }
    states = [call.args[0] for call in track.await_args_list]
    assert [s["status"] for s in states] == ["uploading", "pending", "running", "done"]
    assert all(s["task_id"] == "task-1" and s["mineru_service"] == "self_hosted" for s in states[1:])
    assert result.markdown == "# Demo\n\n![](images/a.jpg)\n"
    assert result.files == {
        "images/a.jpg": b"illustration",
        "middle.json": b'{"pdf_info":[]}',
        "content_list.json": b"[]",
    }


async def test_legacy_pause_and_resume_without_reposting(server, pdf):
    requests, replies = server
    replies.extend([_task("pending"), _task("completed"), _result()])
    track = AsyncMock()
    with pytest.raises(ParsePaused):
        await _client().parse(str(pdf), on_state=track, should_pause=AsyncMock(side_effect=[False, True]))
    state = track.await_args.args[0]
    assert state["task_id"] == "task-1"
    assert len(requests) == 1
    assert "Demo" in await _client().parse(str(pdf), state=state)
    assert [r.method for r in requests] == ["POST", "GET", "GET"]
    assert all("authorization" not in r.headers for r in requests)


async def test_legacy_poll_timeout_keeps_task(server, pdf, monkeypatch):
    requests, replies = server
    replies.extend([_task("pending"), _task("processing")])
    clock = Mock()
    clock.monotonic.side_effect = [0.0, 2.1]
    monkeypatch.setattr("sag_api.parsing.mineru_legacy.time", clock)
    track = AsyncMock()
    with pytest.raises(ServiceUnavailableError, match="等待超时"):
        await _client().parse(str(pdf), on_state=track)
    assert track.await_args.args[0]["task_id"] == "task-1"
    assert sum(r.method == "POST" for r in requests) == 1


async def test_legacy_task_loss_only_recreates_once(server, pdf):
    requests, replies = server
    missing = httpx.Response(404, json={"detail": "Task not found"})
    replies.extend([missing, _task("pending"), missing])
    with pytest.raises(UpstreamError, match="找不到任务资源"):
        await _client().parse(str(pdf), state={"task_id": "old"})
    assert [r.url.path for r in requests] == ["/proxy/tasks/old", "/proxy/tasks", "/proxy/tasks/task-1"]


@pytest.mark.parametrize("code", [404, 405])
async def test_legacy_missing_protocol_does_not_resubmit(server, pdf, code):
    requests, replies = server
    replies.append(httpx.Response(code))
    with pytest.raises(_ProtocolMismatch):
        await _client().parse(str(pdf))
    assert len(requests) == 1


async def test_legacy_submit_timeout_does_not_retry_ambiguous_upload(server, pdf):
    requests, replies = server
    replies.append(httpx.ReadTimeout("response lost"))
    with pytest.raises(ServiceUnavailableError, match="请求超时"):
        await _client().parse(str(pdf))
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (_task("failed", error="bad file"), "bad file"),
        (_task("processing", task_id="other"), "任务 ID"),
        (_task("unexpected"), "未知任务状态"),
    ],
)
async def test_legacy_poll_errors(server, pdf, reply, message):
    requests, replies = server
    replies.append(reply)
    with pytest.raises(UpstreamError, match=message):
        await _client().parse(str(pdf), state={"task_id": "task-1"})
    assert [r.method for r in requests] == ["GET"]


async def test_legacy_private_address_and_task_id_validation(server, pdf):
    requests, _ = server
    with pytest.raises(ConfigurationError, match="ALLOW_PRIVATE"):
        await _client(mineru_allow_private_base_url=False).parse(str(pdf))
    with pytest.raises(UpstreamError, match="任务 ID"):
        await _client().parse(str(pdf), state={"task_id": ".."})
    assert requests == []


def _legacy_probe():
    return [
        httpx.Response(404),
        httpx.Response(200, json={"status": "healthy", "version": "3.4.5", "protocol_version": 2}),
    ]


async def test_auto_legacy_isolates_v1_cache_state_and_tier(server, pdf):
    requests, replies = server
    settings = _settings(mineru_base_url=f"{BASE}/v1/", mineru_api_key="test", mineru_tier="flash")
    original = service.document_parser_identity(str(pdf), settings)
    old = service._compatible_state(None, "mineru", original["signature"], settings)
    old.update(task_id="old", file_id="file-src")
    v1 = pdf.with_name(f"{pdf.name}.parsed.mineru-v1-flash-auto.md")
    v1.write_text("old V1 Markdown")
    replies.extend([*_legacy_probe(), _task("pending"), _task("completed"), _result()])
    track = AsyncMock()
    first = await service.prepare_document(str(pdf), settings, state=old, on_state=track)
    assert first.provider == "mineru" and first.path.endswith(".parsed.mineru-legacy-auto.md")
    assert not first.cached and not first.fallback_from
    done = track.await_args.args[0]
    assert done["task_id"] == "task-1" and "file_id" not in done and "mineru_tier" not in done
    assert _parser_state_values(done)["mineru_model"] == "pipeline"
    assert service.document_parser_identity(str(pdf), settings) == original
    assert v1.read_text() == "old V1 Markdown"
    second = await service.prepare_document(str(pdf), settings)
    assert second.cached and second.path == first.path
    assert [(r.method, str(r.url)) for r in requests] == [
        ("GET", f"{BASE}/v1/health"),
        ("GET", f"{BASE}/health"),
        ("POST", f"{BASE}/tasks"),
        ("GET", f"{BASE}/tasks/task-1"),
        ("GET", f"{BASE}/tasks/task-1/result"),
    ]
    assert all(r.headers["authorization"] == "Bearer test" for r in requests)
    assert all(not r.content for r in requests[:2])


async def test_auto_cache_coalesces_probes_and_expires(server, monkeypatch):
    requests, replies = server
    clock = Mock()
    clock.monotonic.return_value = 100
    monkeypatch.setattr(mineru_auto, "time", clock)
    replies.extend([*_legacy_probe(), httpx.Response(200, json={"status": "ok", "version": "4.4.6"})])
    clients = [AutoMinerUClient(_settings()) for _ in range(6)]
    await asyncio.gather(*(c.identify() for c in clients))
    assert all(c.signature == "mineru-legacy-auto" for c in clients)
    assert len(requests) == 2
    clock.monotonic.return_value += 301
    await clients[0].identify()
    assert clients[0].signature == "mineru-v1-default-auto"
    assert len(requests) == 3


@pytest.mark.parametrize("code", [401, 403, 429, 500, 503, 307, 408])
async def test_probe_errors_do_not_trigger_another_protocol(server, pdf, code):
    requests, replies = server
    replies.append(httpx.Response(code, headers={"location": "https://example.invalid"}))
    error = (
        ConfigurationError
        if code in {401, 403}
        else (ServiceUnavailableError if code in {429, 500, 503} else UpstreamError)
    )
    with pytest.raises(error):
        await MinerUClient(_settings()).parse(str(pdf))
    assert [(r.method, r.url.path) for r in requests] == [("GET", "/proxy/v1/health")]
    assert not mineru_auto._protocols


async def test_probe_cache_respects_key_host_and_private_permission(server):
    requests, replies = server
    replies.extend([*_legacy_probe(), httpx.Response(403), *_legacy_probe()])
    await AutoMinerUClient(_settings()).identify()
    with pytest.raises(ConfigurationError, match="API Key"):
        await AutoMinerUClient(_settings(mineru_api_key="changed")).identify()
    with pytest.raises(ConfigurationError, match="ALLOW_PRIVATE"):
        await AutoMinerUClient(_settings(mineru_allow_private_base_url=False)).identify()
    await AutoMinerUClient(_settings(mineru_base_url="http://127.0.0.1:8001")).identify()
    assert [r.url.port for r in requests] == [8010, 8010, 8010, 8001, 8001]


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        ({"/v1/tasks": {"post": {}}}, "mineru-v1-default-auto"),
        (
            {
                "/tasks": {"post": {}},
                "/tasks/{task_id}": {"get": {}},
                "/tasks/{task_id}/result": {"get": {}},
            },
            "mineru-legacy-auto",
        ),
        ({"/tasks": {"post": {}}}, None),
        ({"/file_parse": {"post": {}}}, None),
    ],
)
async def test_auto_openapi_fallback_requires_supported_routes(server, paths, expected):
    requests, replies = server
    replies.extend([httpx.Response(405), httpx.Response(200, text="login"), httpx.Response(200, json={"paths": paths})])
    client = AutoMinerUClient(_settings())
    if expected:
        await client.identify()
        assert client.signature == expected
    else:
        with pytest.raises(UpstreamError, match="无法识别"):
            await client.identify()
    assert len(requests) == 3 and all(r.method == "GET" for r in requests)


async def test_missing_task_endpoint_invalidates_cache_without_second_upload(server, pdf):
    requests, replies = server
    replies.extend([*_legacy_probe(), httpx.Response(404), httpx.Response(200, json={"status": "ok"})])
    client = AutoMinerUClient(_settings())
    with pytest.raises(_ProtocolMismatch):
        await client.parse(str(pdf))
    assert len(requests) == 3
    await client.identify()
    assert client.signature == "mineru-v1-default-auto"
    assert [r.method for r in requests] == ["GET", "GET", "POST", "GET"]


async def test_probe_timeout_does_not_overwrite_paused_task(server, pdf):
    requests, replies = server
    replies.extend([httpx.ReadTimeout("timeout"), *_legacy_probe(), _task("completed"), _result()])
    settings = _settings()
    state = service._compatible_state(None, "mineru", "mineru-legacy-auto", settings)
    state.update(task_id="task-1", status="running")
    track = AsyncMock()
    with pytest.raises(ServiceUnavailableError, match="识别超时"):
        await service.prepare_document(str(pdf), settings, state=state, on_state=track)
    track.assert_not_called()
    result = await service.prepare_document(str(pdf), settings, state=state, on_state=track)
    assert result.provider == "mineru" and all(r.method == "GET" for r in requests)
    assert track.await_args.args[0]["task_id"] == "task-1"


async def test_probe_failure_fallback_does_not_mask_recovery(server, pdf, monkeypatch):
    requests, replies = server
    monkeypatch.setattr(service, "_markitdown_sync", lambda _: "local text")
    replies.extend([httpx.ReadTimeout("timeout"), *_legacy_probe(), _task("pending"), _task("completed"), _result()])
    settings = _settings()
    first = await service.prepare_document(str(pdf), settings)
    assert first.fallback_from == "mineru" and "识别超时" in first.fallback_error
    second = await service.prepare_document(str(pdf), settings)
    assert second.provider == "mineru" and second.fallback_from is None
    assert [r.method for r in requests].count("POST") == 1


async def test_auto_direct_client_does_not_resume_id_from_another_protocol(server, pdf):
    requests, replies = server
    replies.extend([*_legacy_probe(), _task("pending"), _task("completed"), _result()])
    track = AsyncMock()
    await MinerUClient(_settings()).parse(
        str(pdf),
        state={"signature": "mineru-v1-default-auto", "task_id": "old", "file_id": "file-src"},
        on_state=track,
    )
    assert requests[2].method == "POST"
    assert not any("old" in r.url.path for r in requests)
    assert track.await_args.args[0]["signature"] == "mineru-legacy-auto"
    assert "file_id" not in track.await_args.args[0]


async def test_oversized_probe_does_not_submit_pdf(server, pdf, monkeypatch):
    requests, replies = server
    monkeypatch.setattr(mineru_auto, "_METADATA_LIMIT", 8)
    replies.append(httpx.Response(200, content=b"0123456789"))
    with pytest.raises(UpstreamError, match="超过允许大小"):
        await MinerUClient(_settings()).parse(str(pdf))
    assert [r.method for r in requests] == ["GET"]


async def test_only_self_hosted_pdf_uses_probes(server, tmp_path):
    requests, _ = server
    md = tmp_path / "test.md"
    md.write_text("# local")
    await service.prepare_document(str(md), _settings())
    for provider, url in (("302", "https://api.302ai.cn"), ("official", "https://mineru.net")):
        settings = _settings(mineru_provider=provider, mineru_api_key="test", mineru_base_url=url)
        assert not isinstance(MinerUClient(settings), AutoMinerUClient)
    assert not requests
