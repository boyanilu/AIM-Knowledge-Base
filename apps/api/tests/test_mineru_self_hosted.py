"""自部署 MinerU 4.2+ V1 Tasks API 适配：创建任务 → 按需 PUT 上传 → 轮询 → 下载 zip。

模拟响应参照 MinerU 4.4.6 `mineru-kit api-server` 的 V1 Tasks 协议。
"""

from __future__ import annotations

import io
import json
import zipfile
from collections import OrderedDict
from typing import Any

import httpx
import pytest

from sag_api.core.config import Settings
from sag_api.core.errors import ConfigurationError, ServiceUnavailableError, UpstreamError
from sag_api.jobs.tasks import _parser_state_values
from sag_api.parsing import mineru_auto, service
from sag_api.parsing.mineru import MinerUClient, ParsePaused, _markdown_from_zip
from sag_api.parsing.mineru_v1 import SelfHostedMinerUClient
from sag_api.services import settings_service

BASE = "http://127.0.0.1:18000"
UPLOAD_PATH = "/v1/tasks/task_1/uploads/file-src"
API_KEY = "self-hosted-key"


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "mineru_provider": "self_hosted",
        "mineru_base_url": BASE,
        "mineru_api_key": API_KEY,
        "mineru_tier": "flash",
        "mineru_allow_private_base_url": True,
        "mineru_poll_interval": 0.001,
        "mineru_poll_timeout": 1,
    }
    values.update(overrides)
    return Settings(
        _env_file=None,
        data_dir="/tmp/sag-test-engine",
        upload_dir="/tmp/sag-test-uploads",
        **values,
    )


def _v1_zip(markdown: str) -> bytes:
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("markdown.md", markdown)
        archive.writestr("middle_json.json", "{}")
        archive.writestr("structured_content.json", "{}")
    return target.getvalue()


def _task(
    task_id: str,
    status: str,
    file_status: str,
    *,
    file_id: str = "file-src",
    **file_fields: Any,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "status": status,
        "created_at": "2026-10-02T08:03:31Z",
        "output_formats": ["default"],
        "progress": {
            "completed": int(file_status == "completed"),
            "failed": int(file_status == "failed"),
            "total": 1,
        },
        "files": [
            {
                "file_id": file_id,
                "file_name": "paper.pdf",
                "status": file_status,
                "bytes": 20,
                **file_fields,
            }
        ],
    }


def _completed_task(
    task_id: str = "task_1",
    *,
    base: str = BASE,
    file_id: str = "file-src",
    result_url: str | None = None,
) -> dict[str, Any]:
    return _task(
        task_id,
        "completed",
        "completed",
        file_id=file_id,
        parse={"tier": "flash", "duration_ms": 120, "parser_version": "4.4.6"},
        result_url=result_url or f"{base}/v1/files/{file_id}/content",
    )


class FakeV1Server:
    """模拟有状态的 MinerU V1 Tasks 服务，可按需替换某一步的响应。"""

    def __init__(self, base: str = BASE, *, markdown: str = "# Self hosted result") -> None:
        self.base = base
        self.markdown = markdown
        self.requests: list[httpx.Request] = []
        self.probes: list[httpx.Request] = []
        self.upload_url: str | None = None
        self.polls: list[dict[str, Any]] | None = None
        self.overrides: dict[tuple[str, str], Any] = {}

    def _default_polls(self) -> list[dict[str, Any]]:
        return [
            _task("task_1", "pending", "pending"),
            _task("task_1", "running", "running"),
            _completed_task(base=self.base),
        ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/health":
            self.probes.append(request)
            return httpx.Response(200, json={"status": "ok", "version": "4.4.6"})
        self.requests.append(request)
        key = (request.method, request.url.path)
        if key in self.overrides:
            override = self.overrides[key]
            return override(request) if callable(override) else override
        if key == ("POST", "/v1/tasks"):
            return httpx.Response(
                202,
                json={
                    "task_id": "task_1",
                    "status": "waiting-file",
                    "files": [
                        {
                            "file_id": "file-src",
                            "file_name": "paper.pdf",
                            "status": "waiting-file",
                            "upload": {
                                "url": self.upload_url or f"{self.base}{UPLOAD_PATH}",
                                "headers": {"Content-Type": "application/octet-stream"},
                                "expires_at": 1791000000,
                            },
                        }
                    ],
                },
            )
        if request.method == "PUT":
            return httpx.Response(
                200,
                json={"task_id": "task_1", "file_id": "file-src", "status": "pending"},
            )
        if key == ("GET", "/v1/tasks/task_1"):
            if self.polls is None:
                self.polls = self._default_polls()
            payload = self.polls.pop(0) if len(self.polls) > 1 else self.polls[0]
            return httpx.Response(200, json=payload)
        if key == ("GET", "/v1/files/file-src/content"):
            return httpx.Response(
                200,
                content=_v1_zip(self.markdown),
                headers={"content-type": "application/zip"},
            )
        return httpx.Response(
            404,
            json={"error": {"code": "not_found", "message": "missing", "param": None}},
        )

    def calls(self) -> list[tuple[str, str]]:
        return [(request.method, str(request.url)) for request in self.requests]


@pytest.fixture
def v1_server(monkeypatch):
    monkeypatch.setattr(mineru_auto, "_protocols", OrderedDict())
    server = FakeV1Server()
    real_client = httpx.AsyncClient

    def client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(server)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client_factory)
    return server


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "paper.pdf"
    path.write_bytes(b"%PDF-1.4 self hosted")
    return path


async def _collect(target: list[dict[str, Any]], state: dict[str, Any]) -> None:
    target.append(dict(state))


@pytest.mark.asyncio
async def test_self_hosted_v1_full_flow(v1_server, pdf):
    settings = _settings(mineru_base_url=f"{BASE}/v1/")
    client = MinerUClient(settings)
    states: list[dict[str, Any]] = []

    assert isinstance(client, SelfHostedMinerUClient)
    assert client.signature == service._signature("mineru", settings) == "mineru-v1-flash-auto"

    markdown = await client.parse(str(pdf), on_state=lambda state: _collect(states, state))

    assert markdown == "# Self hosted result\n"
    assert [str(r.url) for r in v1_server.probes] == [f"{BASE}/v1/health"]
    assert v1_server.calls() == [
        ("POST", f"{BASE}/v1/tasks"),
        ("PUT", f"{BASE}{UPLOAD_PATH}"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("GET", f"{BASE}/v1/files/file-src/content"),
    ]
    assert all(r.headers["authorization"] == f"Bearer {API_KEY}" for r in v1_server.requests)
    create_task = json.loads(v1_server.requests[0].content)
    assert create_task["ocr_mode"] == "auto"
    assert create_task["output_formats"] == ["default"]
    assert create_task["tier"] == "flash"
    assert len(create_task["files"]) == 1
    assert create_task["files"][0]["file_name"] == "paper.pdf"
    assert create_task["files"][0]["bytes"] == pdf.stat().st_size
    assert len(create_task["files"][0]["sha256sum"]) == 64

    put = v1_server.requests[1]
    assert put.headers["content-type"] == "application/octet-stream"
    assert put.headers["content-length"] == str(pdf.stat().st_size)
    assert put.read() == pdf.read_bytes()

    assert states[-1]["status"] == "done"
    assert states[-1]["mineru_service"] == "self_hosted"
    assert states[-1]["task_id"] == "task_1"
    assert states[-1]["file_id"] == "file-src"
    assert any(state.get("status") == "pending" for state in states)
    assert any(state.get("status") == "running" for state in states)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("logical_name", "expected"),
    [
        ("doc_2026:Q4.pdf", "doc_2026_Q4.pdf"),
        ("doc_2026\nQ4.pdf", "doc_2026_Q4.pdf"),
        ("folder\\report:final.pdf", "folder_report_final.pdf"),
        ("report..pdf", "report..pdf"),
        (".report.pdf", ".report.pdf"),
        (".", "document"),
        ("..", "document"),
        ("a" * 1021 + ".pdf", "a" * 1020 + ".pdf"),
    ],
)
async def test_create_task_uses_valid_mineru_logical_file_name(
    v1_server, pdf, monkeypatch, logical_name, expected
):
    monkeypatch.setattr(
        "sag_api.parsing.mineru_v1.os.path.basename", lambda _path: logical_name
    )

    await SelfHostedMinerUClient(_settings())._create_task(str(pdf))

    create_task = json.loads(v1_server.requests[0].content)
    assert create_task["files"][0]["file_name"] == expected


@pytest.mark.asyncio
async def test_self_hosted_deduplicated_upload_skips_byte_upload(v1_server, pdf):
    v1_server.overrides[("POST", "/v1/tasks")] = httpx.Response(
        202,
        json={
            "task_id": "task_1",
            "status": "pending",
            "files": [
                {
                    "file_id": "file-src",
                    "file_name": "paper.pdf",
                    "status": "pending",
                }
            ],
        },
    )

    markdown = await MinerUClient(_settings(mineru_tier=None, mineru_api_key=None)).parse(str(pdf))

    assert markdown == "# Self hosted result\n"
    assert all(r.method != "PUT" for r in v1_server.requests)
    assert [r.method for r in v1_server.requests[:2]] == ["POST", "GET"]
    assert all("authorization" not in r.headers for r in v1_server.requests)
    assert "tier" not in json.loads(v1_server.requests[0].content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "base_url",
    ["http://127.0.0.1:18000", "http://localhost:8000", "http://192.168.1.20:8000", "http://mineru.local"],
)
async def test_private_base_url_rejected_unless_explicitly_allowed(v1_server, pdf, base_url):
    v1_server.base = base_url
    with pytest.raises(ConfigurationError, match="SAG_MINERU_ALLOW_PRIVATE_BASE_URL"):
        await MinerUClient(
            _settings(mineru_base_url=base_url, mineru_allow_private_base_url=False)
        ).parse(str(pdf))
    assert v1_server.requests == []


@pytest.mark.asyncio
async def test_private_base_url_allowed_when_enabled(v1_server, pdf):
    v1_server.base = "http://192.168.1.20:8000"
    markdown = await MinerUClient(
        _settings(mineru_base_url="http://192.168.1.20:8000", mineru_allow_private_base_url=True)
    ).parse(str(pdf))
    assert markdown == "# Self hosted result\n"
    assert v1_server.requests[0].url.host == "192.168.1.20"


@pytest.mark.asyncio
async def test_public_base_url_works_without_private_switch(v1_server, pdf):
    v1_server.base = "http://8.8.8.8:8000"
    markdown = await MinerUClient(
        _settings(mineru_base_url="http://8.8.8.8:8000", mineru_allow_private_base_url=False)
    ).parse(str(pdf))
    assert markdown == "# Self hosted result\n"


@pytest.mark.asyncio
async def test_result_redirect_must_stay_same_origin(v1_server, pdf):
    v1_server.overrides[("GET", "/v1/files/file-src/content")] = httpx.Response(
        302, headers={"location": "http://127.0.0.1:9999/leak.zip"}
    )

    with pytest.raises(UpstreamError, match="不同源"):
        await MinerUClient(_settings()).parse(str(pdf))

    assert all(r.url.port != 9999 for r in v1_server.requests)


@pytest.mark.asyncio
async def test_same_origin_result_redirect_is_followed(v1_server, pdf):
    zip_response = httpx.Response(200, content=_v1_zip("# Redirected"))
    v1_server.overrides[("GET", "/v1/files/file-src/content")] = httpx.Response(
        302, headers={"location": "/v1/blobs/zip"}
    )
    v1_server.overrides[("GET", "/v1/blobs/zip")] = zip_response

    assert await MinerUClient(_settings()).parse(str(pdf)) == "# Redirected\n"
    assert v1_server.requests[-1].headers["authorization"] == f"Bearer {API_KEY}"


@pytest.mark.asyncio
async def test_cross_origin_upload_omits_key_and_keeps_ssrf_check(v1_server, pdf):
    v1_server.upload_url = "https://8.8.4.4/bucket/object?signature=x"

    assert await MinerUClient(_settings()).parse(str(pdf)) == "# Self hosted result\n"
    put = next(r for r in v1_server.requests if r.method == "PUT")
    assert put.url.host == "8.8.4.4"
    assert "authorization" not in put.headers

    v1_server.requests.clear()
    v1_server.polls = None
    v1_server.upload_url = "http://10.0.0.5:9000/bucket/object"
    with pytest.raises(UpstreamError, match="内网"):
        await MinerUClient(_settings()).parse(str(pdf))
    assert all(r.method != "PUT" for r in v1_server.requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task", "message"),
    [
        (
            _task(
                "task_1",
                "failed",
                "failed",
                error={"code": "parse_failed", "message": "bad pdf", "param": None},
            ),
            "MinerU 解析失败：bad pdf",
        ),
        (_task("task_1", "canceled", "canceled"), "已取消"),
        (
            _task(
                "task_1",
                "partial",
                "failed",
                error={"code": "parse_failed", "message": "page 2", "param": None},
            ),
            "page 2",
        ),
        (_task("task_1", "completed", "completed"), "没有结果下载地址"),
        ({**_task("task_1", "running", "running"), "status": "weird"}, "未知任务状态"),
    ],
)
async def test_terminal_failures_raise_upstream_error(v1_server, pdf, task, message):
    v1_server.polls = [task]
    with pytest.raises(UpstreamError, match=message):
        await MinerUClient(_settings()).parse(str(pdf))


@pytest.mark.asyncio
async def test_poll_timeout_keeps_task_for_resume(v1_server, pdf):
    v1_server.polls = [_task("task_1", "running", "running")]
    states: list[dict[str, Any]] = []

    with pytest.raises(ServiceUnavailableError, match="task_1"):
        await MinerUClient(_settings(mineru_poll_timeout=0.001)).parse(
            str(pdf), on_state=lambda state: _collect(states, state)
        )

    assert states[-1]["task_id"] == "task_1"


@pytest.mark.asyncio
async def test_request_timeout_and_auth_errors_are_mapped(v1_server, pdf):
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    v1_server.overrides[("POST", "/v1/tasks")] = timeout
    with pytest.raises(ServiceUnavailableError, match="超时"):
        await MinerUClient(_settings()).parse(str(pdf))

    v1_server.overrides[("POST", "/v1/tasks")] = httpx.Response(
        401, json={"error": {"code": "unauthorized", "message": "bad key"}}
    )
    with pytest.raises(ConfigurationError, match="API Key"):
        await MinerUClient(_settings()).parse(str(pdf))


@pytest.mark.asyncio
async def test_resume_polls_saved_task_and_resubmits_after_service_restart(v1_server, pdf):
    v1_server.polls = [_completed_task()]
    markdown = await MinerUClient(_settings()).parse(
        str(pdf), state={"file_id": "file-src", "task_id": "task_1"}
    )
    assert markdown == "# Self hosted result\n"
    assert [r.url.path for r in v1_server.requests] == [
        "/v1/tasks/task_1",
        "/v1/files/file-src/content",
    ]

    v1_server.requests.clear()
    v1_server.polls = [_completed_task()]
    markdown = await MinerUClient(_settings()).parse(
        str(pdf), state={"file_id": "file-old", "task_id": "task_lost"}
    )
    assert markdown == "# Self hosted result\n"
    paths = [r.url.path for r in v1_server.requests]
    assert paths[:3] == [
        "/v1/tasks/task_lost",
        "/v1/tasks",
        UPLOAD_PATH,
    ]


@pytest.mark.asyncio
async def test_pause_interrupts_polling(v1_server, pdf):
    async def pause() -> bool:
        return True

    states: list[dict[str, Any]] = []
    with pytest.raises(ParsePaused):
        await MinerUClient(_settings()).parse(
            str(pdf), on_state=lambda state: _collect(states, state), should_pause=pause
        )
    assert states[-1]["task_id"] == "task_1"
    assert all(r.url.path != "/v1/tasks/task_1" for r in v1_server.requests)


@pytest.mark.asyncio
async def test_prepare_document_uses_self_hosted_and_falls_back_to_markitdown(
    v1_server, tmp_path, monkeypatch
):
    monkeypatch.setattr(service, "_markitdown_sync", lambda _path: "# Local fallback\n")
    ok_pdf = tmp_path / "ok.pdf"
    ok_pdf.write_bytes(b"%PDF-1.4 ok")
    prepared = await service.prepare_document(str(ok_pdf), _settings())
    assert prepared.provider == "mineru"
    assert prepared.path.endswith(".parsed.mineru-v1-flash-auto.md")

    failed_pdf = tmp_path / "failed.pdf"
    failed_pdf.write_bytes(b"%PDF-1.4 failed")
    prepared = await service.prepare_document(
        str(failed_pdf), _settings(mineru_allow_private_base_url=False)
    )
    assert prepared.provider == "markitdown"
    assert prepared.fallback_from == "mineru"
    assert "SAG_MINERU_ALLOW_PRIVATE_BASE_URL" in (prepared.fallback_error or "")


def test_self_hosted_settings_and_env_provider(monkeypatch):
    assert _settings(mineru_api_key=None).mineru_configured
    assert _settings(mineru_api_key=None).effective_document_parser == "mineru"
    assert not _settings(mineru_provider="302", mineru_api_key=None).mineru_configured
    assert Settings(_env_file=None).mineru_allow_private_base_url is False

    settings = _settings()
    settings_service.apply_overrides(settings, {"llm_model": "x"})
    assert settings.mineru_provider == "self_hosted"
    settings_service.apply_overrides(settings, {"mineru_base_url": "https://mineru.net"})
    assert settings.mineru_provider == "official"


def test_v1_zip_prefers_markdown_md():
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("README.md", "# not the result\n" * 100)
        archive.writestr("markdown.md", "# V1 result")
    assert _markdown_from_zip(target.getvalue(), 1024 * 1024) == "# V1 result\n"


def test_invalid_self_hosted_base_url_is_configuration_error():
    with pytest.raises(ConfigurationError):
        MinerUClient(_settings(mineru_base_url="http://user:pw@127.0.0.1:8000"))
    with pytest.raises(ConfigurationError):
        MinerUClient(_settings(mineru_base_url="ftp://127.0.0.1"))


def test_blank_tier_env_means_server_default(monkeypatch):
    monkeypatch.setenv("SAG_MINERU_TIER", "")
    monkeypatch.setenv("SAG_MINERU_ALLOW_PRIVATE_BASE_URL", "false")
    settings = Settings(_env_file=None)
    assert settings.mineru_tier is None
    assert settings.mineru_allow_private_base_url is False


@pytest.mark.asyncio
async def test_self_hosted_v1_parse_result_keeps_zip_sidecars(v1_server, pdf):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as target:
        target.writestr("markdown.md", "# Paper\n\n![](images/page_0_image_1.jpg)\n")
        target.writestr("middle_json.json", json.dumps({
            "pages": [{"page_idx": 2, "blocks": [{
                "type": "paragraph_title",
                "content": [{"type": "text", "content": "Method"}],
                "level": 2,
            }]}],
        }))
        target.writestr("structured_content.json", "{}")
        target.writestr("images/page_0_image_1.jpg", b"jpeg-bytes")
    v1_server.overrides[("GET", "/v1/files/file-src/content")] = httpx.Response(
        200, content=archive.getvalue(), headers={"content-type": "application/zip"}
    )

    result = await MinerUClient(_settings()).parse_result(str(pdf))

    assert result.markdown == "# Paper\n\n![](images/page_0_image_1.jpg)\n"
    assert result.files["images/page_0_image_1.jpg"] == b"jpeg-bytes"
    assert json.loads(result.files["headings.json"]) == [
        {"title": "Method", "level": 2, "page_idx": 2}
    ]


@pytest.mark.asyncio
async def test_put_timeout_recovers_original_task_through_prepare_document(
    v1_server, tmp_path, monkeypatch
):
    source = tmp_path / "paper.pdf"
    source.write_bytes(b"%PDF-1.4 upload response lost")
    monkeypatch.setattr(service, "_markitdown_sync", lambda _path: "# Wrong fallback\n")

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upload response lost", request=request)

    v1_server.overrides[("PUT", UPLOAD_PATH)] = timeout
    v1_server.polls = [
        _task("task_1", "pending", "pending"),
        _completed_task(),
    ]
    states: list[dict[str, Any]] = []

    prepared = await service.prepare_document(
        str(source),
        _settings(),
        on_state=lambda state: _collect(states, state),
    )

    assert prepared.provider == "mineru"
    assert prepared.fallback_from is None
    assert states[-1]["task_id"] == "task_1"
    assert v1_server.calls() == [
        ("POST", f"{BASE}/v1/tasks"),
        ("PUT", f"{BASE}{UPLOAD_PATH}"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("GET", f"{BASE}/v1/files/file-src/content"),
    ]


@pytest.mark.asyncio
async def test_put_timeout_retries_only_when_snapshot_requests_upload(v1_server, pdf):
    put_attempts = 0

    def timeout_once(request: httpx.Request) -> httpx.Response:
        nonlocal put_attempts
        put_attempts += 1
        if put_attempts == 1:
            raise httpx.ReadTimeout("upload response lost", request=request)
        return httpx.Response(
            200,
            json={"task_id": "task_1", "file_id": "file-src", "status": "pending"},
        )

    v1_server.overrides[("PUT", UPLOAD_PATH)] = timeout_once
    v1_server.polls = [
        _task(
            "task_1",
            "waiting-file",
            "waiting-file",
            upload={
                "url": f"{BASE}{UPLOAD_PATH}",
                "headers": {"Content-Type": "application/octet-stream"},
                "expires_at": 1791000000,
            },
        ),
        _completed_task(),
    ]

    markdown = await MinerUClient(_settings()).parse(str(pdf))

    assert markdown == "# Self hosted result\n"
    assert put_attempts == 2
    assert [r.method for r in v1_server.requests] == ["POST", "PUT", "GET", "PUT", "GET", "GET"]


@pytest.mark.asyncio
async def test_lost_put_responses_have_bounded_upload_retries(v1_server, pdf):
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("upload response lost", request=request)

    v1_server.overrides[("PUT", UPLOAD_PATH)] = timeout
    v1_server.polls = [
        _task(
            "task_1",
            "waiting-file",
            "waiting-file",
            upload={
                "url": f"{BASE}{UPLOAD_PATH}",
                "headers": {"Content-Type": "application/octet-stream"},
                "expires_at": 1791000000,
            },
        )
    ]

    with pytest.raises(ServiceUnavailableError, match="上传文件到 MinerU 超时"):
        await MinerUClient(_settings()).parse(str(pdf))

    assert [r.method for r in v1_server.requests] == ["POST", "PUT", "GET", "PUT", "GET"]


@pytest.mark.asyncio
async def test_put_http_503_is_not_treated_as_lost_response(v1_server, pdf):
    v1_server.overrides[("PUT", UPLOAD_PATH)] = httpx.Response(
        503,
        json={"error": {"code": "server_shutting_down", "message": "server shutting down"}},
    )

    with pytest.raises(ServiceUnavailableError, match="503"):
        await MinerUClient(_settings()).parse(str(pdf))

    assert [r.method for r in v1_server.requests] == ["POST", "PUT"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [502, 504])
async def test_put_gateway_timeout_downloads_completed_original_task(
    v1_server, tmp_path, monkeypatch, status_code
):
    source = tmp_path / "paper.pdf"
    source.write_bytes(b"%PDF-1.4 gateway timeout")
    monkeypatch.setattr(service, "_markitdown_sync", lambda _path: "# Wrong fallback\n")
    v1_server.overrides[("PUT", UPLOAD_PATH)] = httpx.Response(
        status_code, text="Gateway Timeout"
    )
    v1_server.polls = [_completed_task()]

    prepared = await service.prepare_document(str(source), _settings())

    assert prepared.provider == "mineru"
    assert prepared.fallback_from is None
    assert v1_server.calls() == [
        ("POST", f"{BASE}/v1/tasks"),
        ("PUT", f"{BASE}{UPLOAD_PATH}"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("GET", f"{BASE}/v1/files/file-src/content"),
    ]


@pytest.mark.asyncio
async def test_put_upload_interrupted_recovers_through_prepare_document(
    v1_server, tmp_path, monkeypatch
):
    source = tmp_path / "paper.pdf"
    source.write_bytes(b"%PDF-1.4 interrupted upload")
    monkeypatch.setattr(service, "_markitdown_sync", lambda _path: "# Wrong fallback\n")
    put_attempts = 0

    def interrupted_once(request: httpx.Request) -> httpx.Response:
        nonlocal put_attempts
        put_attempts += 1
        if put_attempts == 1:
            return httpx.Response(
                400,
                json={"error": {"code": "upload_interrupted", "message": "upload interrupted"}},
            )
        return httpx.Response(
            200,
            json={"task_id": "task_1", "file_id": "file-src", "status": "pending"},
        )

    v1_server.overrides[("PUT", UPLOAD_PATH)] = interrupted_once
    v1_server.polls = [
        _task(
            "task_1",
            "waiting-file",
            "waiting-file",
            upload={
                "url": f"{BASE}{UPLOAD_PATH}",
                "headers": {"Content-Type": "application/octet-stream"},
                "expires_at": 1791000000,
            },
        ),
        _completed_task(),
    ]
    states: list[dict[str, Any]] = []

    prepared = await service.prepare_document(
        str(source),
        _settings(),
        on_state=lambda state: _collect(states, state),
    )

    assert prepared.provider == "mineru"
    assert prepared.fallback_from is None
    assert put_attempts == 2
    assert states[-1]["task_id"] == "task_1"
    assert v1_server.calls() == [
        ("POST", f"{BASE}/v1/tasks"),
        ("PUT", f"{BASE}{UPLOAD_PATH}"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("PUT", f"{BASE}{UPLOAD_PATH}"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("GET", f"{BASE}/v1/files/file-src/content"),
    ]


@pytest.mark.asyncio
async def test_resume_upload_expired_snapshot_rebuilds_through_prepare_document(
    v1_server, tmp_path, monkeypatch
):
    source = tmp_path / "paper.pdf"
    source.write_bytes(b"%PDF-1.4 expired upload")
    monkeypatch.setattr(service, "_markitdown_sync", lambda _path: "# Wrong fallback\n")
    v1_server.polls = [
        _task(
            "task_1",
            "failed",
            "failed",
            error={"code": "upload_expired", "message": "upload window expired"},
        ),
        _completed_task(),
    ]
    settings = _settings()
    state = service._compatible_state(
        None, "mineru", service._signature("mineru", settings), settings
    )
    state.update(task_id="task_1", file_id="file-src", status="waiting-file")

    prepared = await service.prepare_document(str(source), settings, state=state)

    assert prepared.provider == "mineru"
    assert prepared.fallback_from is None
    assert v1_server.calls() == [
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("POST", f"{BASE}/v1/tasks"),
        ("PUT", f"{BASE}{UPLOAD_PATH}"),
        ("GET", f"{BASE}/v1/tasks/task_1"),
        ("GET", f"{BASE}/v1/files/file-src/content"),
    ]


@pytest.mark.asyncio
async def test_repeated_upload_expired_snapshots_stop_after_one_rebuild(v1_server, pdf):
    v1_server.polls = [
        _task(
            "task_1",
            "failed",
            "failed",
            error={"code": "upload_expired", "message": "upload window expired"},
        )
    ]

    with pytest.raises(UpstreamError, match="找不到任务资源"):
        await MinerUClient(_settings()).parse(
            str(pdf), state={"file_id": "file-src", "task_id": "task_1"}
        )

    assert [r.method for r in v1_server.requests] == ["GET", "POST", "PUT", "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 410])
async def test_put_404_and_410_trigger_bounded_rebuild(v1_server, pdf, status_code):
    put_attempts = 0

    def fail_once(request: httpx.Request) -> httpx.Response:
        nonlocal put_attempts
        put_attempts += 1
        if put_attempts == 1:
            return httpx.Response(
                status_code,
                json={"error": {"code": "upload_expired", "message": "upload window gone"}},
            )
        return httpx.Response(
            200,
            json={"task_id": "task_1", "file_id": "file-src", "status": "pending"},
        )

    v1_server.overrides[("PUT", UPLOAD_PATH)] = fail_once
    markdown = await MinerUClient(_settings()).parse(str(pdf))
    assert markdown == "# Self hosted result\n"
    assert sum(1 for r in v1_server.requests if r.method == "POST" and r.url.path == "/v1/tasks") == 2
    assert put_attempts == 2

    # 连续两次 404/410 须有界停止，不能无限重建。
    v1_server.requests.clear()
    v1_server.polls = None
    v1_server.overrides[("PUT", UPLOAD_PATH)] = httpx.Response(
        status_code,
        json={"error": {"code": "upload_expired", "message": "upload window gone"}},
    )
    with pytest.raises(UpstreamError, match="找不到任务资源"):
        await MinerUClient(_settings()).parse(str(pdf))
    assert sum(1 for r in v1_server.requests if r.method == "POST" and r.url.path == "/v1/tasks") == 2


@pytest.mark.asyncio
async def test_put_409_requeries_task_snapshot_before_failing(v1_server, pdf):
    v1_server.overrides[("PUT", UPLOAD_PATH)] = httpx.Response(
        409,
        json={"error": {"code": "file_already_terminal", "message": "already uploaded"}},
    )
    v1_server.polls = [_completed_task()]

    markdown = await MinerUClient(_settings()).parse(str(pdf))
    assert markdown == "# Self hosted result\n"
    assert [r.method for r in v1_server.requests] == ["POST", "PUT", "GET", "GET"]

    # 若 409 后快照显示任务已取消，则按终态报错而不是回退重传。
    v1_server.requests.clear()
    v1_server.polls = [_task("task_1", "canceled", "canceled")]
    with pytest.raises(UpstreamError, match="已取消"):
        await MinerUClient(_settings()).parse(str(pdf))
    assert [r.method for r in v1_server.requests] == ["POST", "PUT", "GET"]


def test_waiting_file_maps_to_uploading_externally_while_preserving_raw_state():
    raw_state = {
        "provider": "mineru",
        "mineru_service": "self_hosted",
        "mineru_tier": "standard",
        "task_id": "task_1",
        "file_id": "file-src",
        "status": "waiting-file",
    }
    values = _parser_state_values(raw_state)
    assert values["parser_provider"] == "mineru"
    assert values["mineru_provider"] == "self_hosted"
    assert values["mineru_model"] == "standard"
    assert values["parser_status"] == "uploading"
    assert raw_state["status"] == "waiting-file"


@pytest.mark.asyncio
async def test_desktop_consent_only_covers_one_literal_loopback_service(tmp_path, monkeypatch):
    permission = tmp_path / "mineru-loopback-port"
    monkeypatch.setenv("SAG_DESKTOP_MINERU_PERMISSION", str(permission))

    def client(url):
        return SelfHostedMinerUClient(_settings(mineru_base_url=url, mineru_allow_private_base_url=False))

    local = client(BASE)
    with pytest.raises(ConfigurationError):
        await local._check_base_host()
    permission.write_text("18000", encoding="ascii")
    with pytest.raises(ConfigurationError):
        await local._check_base_host()
    monkeypatch.setenv("SAG_DESKTOP_PROFILE", "aim")
    await local._check_base_host()
    for other in ("http://127.0.0.1:18001", "https://127.0.0.1:18000", "http://192.168.1.20:18000", BASE + "/other"):
        with pytest.raises(ConfigurationError):
            await client(other)._check_base_host()
    permission.unlink()
    with pytest.raises(ConfigurationError):
        await local._check_base_host()
