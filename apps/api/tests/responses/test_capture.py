import json
import os
from datetime import datetime

import httpx
import pytest

from sag_api.generation.responses.codec import replay
from scripts import capture_responses as cli
from scripts import prepare_responses_fixture as exporter
from scripts.responses_fixture import StreamFixture
from tests.responses.test_protocol import Fragmented, response, sse

KEY = "mock-connection-secret"
ENDPOINT = "https://private.example.test/openai/v1/responses"


@pytest.fixture
def invoke(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "CAPTURES", tmp_path)
    monkeypatch.setattr(exporter, "CAPTURES", tmp_path)
    monkeypatch.setenv("AIM_CAPTURE_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("AIM_CAPTURE_MODEL", "vendor/sample")
    monkeypatch.setenv("AIM_CAPTURE_API_KEY", KEY)
    monkeypatch.setenv("SAG_LLM_API_KEY", "ambient")
    monkeypatch.setenv("OPENAI_API_KEY", "ambient")

    def run(handler, *options, scenario="text"):
        args = ["--scenario", scenario, "--endpoint-profile", "gateway-a", *options]
        return cli.main(args, transport=httpx.MockTransport(handler))

    return run


def stream(payload):
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream; charset=utf-8", "x-secret": "private-header"},
        stream=payload,
    )


def completed(raw):
    return sse([{"type": "response.completed", "response": raw}]) + b"data: [DONE]\r\n\r\n"


def test_capture_tool_exchange_preserves_wire_bytes_usage_and_replayed_items(invoke, tmp_path, capsys):
    items = [
        {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"},
        {
            "type": "function_call",
            "id": "fc_1",
            "call_id": "call_1",
            "name": "lookup_sample",
            "arguments": '{"code":"AIM-001"}',
        },
    ]
    streams = [
        Fragmented(b": keepalive\r\n\r\n" + completed(response("", items))),
        Fragmented(sse([{"type": "response.output_text.delta", "delta": "蓝色"}]) + completed(response("蓝色"))),
    ]
    requests = []

    def handler(request):
        requests.append(request)
        return stream(streams[len(requests) - 1])

    options = ("--provider", "azure", "--reasoning-effort", "low", "--reasoning-summary", "auto")
    assert invoke(handler, *options, scenario="tool") == 0
    assert replay.get() is None
    assert len(requests) == 2
    [directory] = tmp_path.iterdir()
    manifest = json.loads((directory / "manifest.json").read_bytes())
    assert manifest["source"] == "captured" and manifest["endpoint_profile"] == "gateway-a"
    assert manifest["model"] == "vendor/sample" and manifest["scenario"] == "tool"
    assert datetime.fromisoformat(manifest["captured_at"]).tzinfo is not None
    assert set(manifest["sdk_versions"]) == {"httpx", "openai", "litellm"}
    assert [record["finish_reason"] for record in manifest["rounds"]] == ["tool_calls", "stop"]
    first, second = (json.loads(req.content) for req in requests)
    assert first["tool_choice"] == {"type": "function", "name": "lookup_sample"}
    assert "tool_choice" not in second
    assert second["input"] == [
        *first["input"],
        *items,
        {"type": "function_call_output", "call_id": "call_1", "output": '{"value":"blue"}'},
    ]
    for req, wire, record in zip(requests, streams, manifest["rounds"], strict=True):
        assert req.extensions["timeout"]["read"] == cli.ROUND_TIMEOUT
        assert req.url.params["api-version"] == "v1"
        assert req.headers["api-key"] == KEY and "authorization" not in req.headers
        assert json.loads(req.content)["reasoning"] == {"effort": "low", "summary": "auto"}
        assert (directory / record["request"]).read_bytes() == req.content
        assert (directory / record["stream"]).read_bytes() == wire.data
        assert record["usage"]["completion_tokens_details"] == {"reasoning_tokens": 1}
        assert wire.closed
    stdout, stderr = capsys.readouterr()
    data = stdout + stderr + "".join(p.read_text(encoding="utf-8") for p in directory.iterdir())
    assert all(sensitive not in data for sensitive in (KEY, ENDPOINT, "private-header", "ambient"))
    if os.name == "posix":
        assert not directory.stat().st_mode & 0o077
        assert all(not p.stat().st_mode & 0o077 for p in directory.iterdir())
    # Arbitrary response content may be retained in the private raw capture only.
    assert exporter.main([directory.name]) == 1
    assert not (directory / "fixture.json").exists()


@pytest.fixture
def tool_capture(invoke, tmp_path):
    call = {
        "type": "function_call",
        "call_id": "original_call",
        "name": "lookup_sample",
        "arguments": '{"code": "AIM-001"}',
    }
    reasoning = {"type": "reasoning", "id": "original_item", "summary": [], "encrypted_content": "opaque"}
    first = sse([{"type": "response.reasoning_text.delta", "delta": "private reasoning", "metadata": "unknown"}])
    first += completed(response("", [reasoning, call]))
    last = response("blue")
    last["usage"]["x_details"] = [{"x_billing_type": "response_api", "input_tokens": 7}]
    frames = iter([first, completed(last)])
    assert invoke(lambda req: stream(Fragmented(next(frames))), "--reasoning-effort", "low", scenario="tool") == 0
    return next(tmp_path.iterdir())


def test_export_keeps_order_and_call_identity_without_raw_output(tool_capture):
    assert exporter.main([tool_capture.name]) == 0
    path = tool_capture / "fixture.json"
    raw = path.read_text(encoding="utf-8")
    assert all(part not in raw for part in ("original_", "opaque", "private reasoning", "unknown", ENDPOINT, KEY))
    fixture = StreamFixture.model_validate_json(raw)
    assert fixture.provenance.reference == tool_capture.name and fixture.provenance.request.tool_choice == "forced"
    first, second = fixture.turns
    assert first.events[0] == {"type": "response.reasoning_text.delta", "delta": "[redacted]"}
    reasoning, call = first.events[-1]["response"]["output"]
    assert reasoning["encrypted_content"] == "[redacted]"
    assert call["call_id"] == first.expected.calls[0].call_id
    assert second.events[-1]["response"]["usage"]["x_details"][0]["input_tokens"] == 7
    assert exporter.main([tool_capture.name]) == 1 and path.read_text(encoding="utf-8") == raw
    assert exporter.main([".."]) == 1


@pytest.mark.parametrize("change", ["choice", "tools", "replay", "reasoning", "after-completion", "arguments"])
def test_export_rejects_inconsistent_requests_and_streams(tool_capture, change):
    if change == "after-completion":
        with (tool_capture / "round2.stream.sse").open("ab") as stream_file:
            stream_file.write(sse([{"type": "response.unreachable"}]))
    elif change == "arguments":
        path = tool_capture / "round1.stream.sse"
        path.write_bytes(
            sse([{"type": "response.function_call_arguments.delta", "delta": "private"}]) + path.read_bytes()
        )
    else:
        path = tool_capture / ("round1.request.json" if change == "choice" else "round2.request.json")
        body = json.loads(path.read_bytes())
        if change == "choice":
            body["tool_choice"] = "none"
        elif change == "tools":
            del body["tools"]
        elif change == "replay":
            body["input"][-1]["call_id"] = "different"
        else:
            body["reasoning"]["effort"] = "high"
        path.write_text(json.dumps(body), encoding="utf-8")
    assert exporter.main([tool_capture.name]) == 1
    assert not (tool_capture / "fixture.json").exists()


def test_private_identifiers_and_query_parameters_are_rejected_before_network(invoke, monkeypatch, capsys, tmp_path):
    requests = []
    assert invoke(requests.append, "--reasoning-effort", "sk-fake-marker") == 1
    assert invoke(requests.append, "--endpoint-profile", "fake-secret-marker") == 1
    monkeypatch.setenv("AIM_CAPTURE_MODEL", "sk-fake-marker")
    assert invoke(requests.append) == 1
    monkeypatch.setenv("AIM_CAPTURE_MODEL", "test-model")
    monkeypatch.setenv("AIM_CAPTURE_ENDPOINT", ENDPOINT + "?another_key=fake-marker")
    assert invoke(requests.append) == 1
    assert not requests and not list(tmp_path.iterdir())
    assert "marker" not in capsys.readouterr().err


def test_text_captures_are_independent_and_never_reuse_ambient_credentials(invoke, tmp_path, monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        return stream(Fragmented(completed(response("AIM_OK"))))

    monkeypatch.delenv("AIM_CAPTURE_API_KEY")
    assert invoke(handler) == 1
    assert invoke(handler, "--keyless") == 1
    assert not requests
    monkeypatch.setenv("AIM_CAPTURE_ENDPOINT", "http://127.0.0.1:8000/v1/responses")
    for _ in range(2):
        assert invoke(handler, "--keyless") == 0
    assert len(requests) == len(list(tmp_path.iterdir())) == 2
    assert all("authorization" not in req.headers and "api-key" not in req.headers for req in requests)
    body = json.loads(requests[0].content)
    assert "tools" not in body and "reasoning" not in body
    assert body["store"] is False and body["stream"] is True


def test_misplaced_cli_credentials_are_not_echoed(invoke, capsys):
    with pytest.raises(SystemExit, match="2"):
        invoke(None, "--api-key", KEY)
    assert KEY not in capsys.readouterr().err


def test_rejected_second_turn_leaves_no_partial_capture_or_retry(invoke, tmp_path, capsys):
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if len(requests) == 2:
            return httpx.Response(429, text=KEY)
        call = {"type": "function_call", "call_id": "c", "name": "lookup_sample", "arguments": '{"code":"AIM-001"}'}
        return stream(Fragmented(completed(response("", [call]))))

    assert invoke(handler, "--tool-choice", "auto", scenario="tool") == 1
    assert len(requests) == 2 and all("tool_choice" not in body for body in requests)
    assert not list(tmp_path.iterdir())
    _, stderr = capsys.readouterr()
    assert "429" in stderr and KEY not in stderr


@pytest.mark.parametrize("failure", ["redirect", "network", "reflection", "bad-call", "oversize", "stall"])
def test_capture_failures_do_not_save_or_print_sensitive_data(failure, invoke, tmp_path, monkeypatch, capsys):
    requests = []
    if failure == "oversize":
        monkeypatch.setattr(cli, "MAX_STREAM_BYTES", 10)
    if failure == "stall":
        monkeypatch.setattr(cli, "ROUND_TIMEOUT", 0.05)

    def handler(request):
        requests.append(request)
        if failure == "redirect":
            return httpx.Response(307, headers={"location": "https://other.invalid"}, text=KEY)
        if failure == "network":
            raise httpx.ReadError(f"{ENDPOINT} {KEY}")
        if failure == "bad-call":
            call = {"type": "function_call", "call_id": "c", "name": "lookup_sample", "arguments": "{}"}
            return stream(Fragmented(completed(response("", [call]))))
        answer = KEY if failure == "reflection" else "AIM_OK"
        return stream(Fragmented(completed(response(answer)), block=failure == "stall"))

    assert invoke(handler, scenario="tool" if failure == "bad-call" else "text") == 1
    assert len(requests) == 1 and requests[0].headers["authorization"] == f"Bearer {KEY}"
    assert not list(tmp_path.iterdir())
    stdout, stderr = capsys.readouterr()
    assert stderr and KEY not in stdout + stderr and ENDPOINT not in stdout + stderr
