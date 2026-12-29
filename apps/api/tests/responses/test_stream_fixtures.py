"""Strict replay of the checked-in corpus through AIM's HTTP adapter, without credentials or a network."""

import json
from pathlib import Path

import httpx
import pytest
from openai import APIError
from pydantic import ValidationError

from sag_api.core.responses import Config
from sag_api.generation.responses.codec import replay
from sag_api.generation.responses.events import UnknownEventError
from sag_api.generation.responses.provider import ResponsesProvider
from scripts.prepare_responses_fixture import FixtureRedactor
from scripts.responses_fixture import (
    PROMPTS,
    SAMPLE_RESULT,
    CaptureRequest,
    ExpectedError,
    ExpectedResult,
    Provenance,
    StreamFixture,
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "responses"
CASES = sorted(FIXTURES.glob("*.json"))


async def _replay(fixture: StreamFixture, *, sync: bool) -> None:
    probe = fixture.provenance.request
    prompt = PROMPTS[fixture.scenario] if probe else "fixture"
    messages = [{"role": "user", "content": prompt}]
    expected_input = [{"role": "user", "content": [{"type": "input_text", "text": prompt}]}]
    turns = enumerate(fixture.turns)

    def respond(request):
        index, turn = next(turns)
        body = json.loads(request.content)
        if probe:
            assert body == probe.expected_body(fixture.model, expected_input, first=index == 0)
        else:
            assert body["input"] == expected_input and body["model"] == fixture.model
            assert body["stream"] is True and body["store"] is False
        frames = "".join(f"data: {json.dumps(event, ensure_ascii=False)}\r\n\r\n" for event in turn.events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=frames.encode())

    transport = httpx.MockTransport(respond)
    provider = ResponsesProvider(
        Config(fixture.provider, "https://offline.invalid/v1/responses"),
        sync_transport=transport,
        async_transport=transport,
        strict_events=True,
    )
    token = replay.set({})
    try:
        for index, turn in enumerate(fixture.turns):
            kwargs = {"model": fixture.model, "api_key": "offline", "messages": messages}
            if probe:
                kwargs["optional_params"] = probe.params(first=index == 0)
            expected = turn.expected
            chunks = []
            try:
                if sync:
                    chunks.extend(provider.streaming(**kwargs))
                else:
                    async for chunk in provider.astreaming(**kwargs):
                        chunks.append(chunk)
            except APIError as exc:
                assert isinstance(expected, ExpectedError) and exc.status_code == expected.error_status
                assert not any(chunk["tool_use"] or chunk["is_finished"] for chunk in chunks)
                break

            assert isinstance(expected, ExpectedResult)
            assert "".join(chunk["text"] for chunk in chunks) == expected.text
            deltas = [e["delta"] for e in turn.events if e["type"] == "response.output_text.delta" and e["delta"]]
            if deltas:
                assert [c["text"] for c in chunks if c["text"]] == deltas
            assert chunks[-1]["is_finished"] and not any(chunk["is_finished"] for chunk in chunks[:-1])
            assert chunks[-1]["finish_reason"] == expected.finish_reason
            assert chunks[-1]["usage"] == expected.usage and all(chunk["usage"] is None for chunk in chunks[:-1])
            calls = [
                {"id": call.call_id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}}
                for call in expected.calls
            ]
            assert [chunk["tool_use"] for chunk in chunks if chunk["tool_use"]] == [
                {"index": i, **call} for i, call in enumerate(calls)
            ]
            if calls:
                # Rebuild the Agent side and independently check the next wire request,
                # including the full ordered reasoning and output items from the terminal frame.
                messages.append({"role": "assistant", "content": expected.text, "tool_calls": calls})
                expected_input.extend(turn.events[-1]["response"]["output"])
                for call in expected.calls:
                    messages.append({"role": "tool", "tool_call_id": call.call_id, "content": call.output})
                    expected_input.append(
                        {"type": "function_call_output", "call_id": call.call_id, "output": call.output}
                    )
        assert next(turns, None) is None
    finally:
        replay.reset(token)


@pytest.mark.parametrize("path", CASES, ids=lambda path: path.stem)
@pytest.mark.parametrize("sync", [True, False], ids=["sync", "async"])
async def test_stream_fixture(path, sync):
    await _replay(StreamFixture.model_validate_json(path.read_bytes()), sync=sync)


def test_corpus_has_a_captured_tool_round_trip():
    captures = []
    for path in CASES:
        fixture = StreamFixture.model_validate_json(path.read_bytes())
        captured = fixture.provenance.source == "captured"
        assert captured == path.stem.startswith("captured-"), path.name
        if captured:
            captures.append(fixture)
    assert any(
        case.scenario == "tool" and len(case.turns) == 2 and isinstance(case.turns[-1].expected, ExpectedResult)
        for case in captures
    )


@pytest.mark.parametrize("path", [path for path in CASES if path.stem.startswith("captured-")], ids=lambda p: p.stem)
def test_public_capture_has_no_raw_ids_reasoning_or_unreviewed_fields(path):
    fixture = StreamFixture.model_validate_json(path.read_bytes())
    assert fixture.provenance.source == "captured"
    redactor = FixtureRedactor()
    for turn in fixture.turns:
        assert redactor.project(turn.events) == turn.events
        assert isinstance(turn.expected, ExpectedResult)
        assert all(call.output == SAMPLE_RESULT for call in turn.expected.calls)


def test_replay_rejects_unreachable_events_after_refusal():
    data = json.loads((FIXTURES / "documented-refusal.json").read_bytes())
    data["turns"][0]["events"].append({"type": "response.new"})
    with pytest.raises(ValidationError, match="never be replayed"):
        StreamFixture.model_validate(data)


async def test_new_nested_item_breaks_strict_replay():
    fixture = StreamFixture.model_validate_json((FIXTURES / "synthetic-parallel-tools.json").read_bytes())
    fixture.turns[0].events.insert(1, {"type": "response.output_item.added", "item": {"type": "new_tool"}})
    with pytest.raises(UnknownEventError):
        await _replay(fixture, sync=False)


@pytest.mark.parametrize("operation", ["synthesize", "replace"])
def test_capture_provenance_cannot_hide_a_synthesized_terminal_event(operation):
    data = {
        "source": "captured",
        "reference": "local-capture",
        "transformations": [{"operation": operation, "path": "turns[0].events[-1]"}],
    }
    with pytest.raises(ValidationError, match="timestamp"):
        Provenance.model_validate(data)
    data.update(captured_at="2026-12-29T00:00:00Z", sdk_versions={"httpx": "0.28.1", "litellm": "1.103.0"})
    with pytest.raises(ValidationError, match="mixed"):
        Provenance.model_validate(data)
    assert Provenance.model_validate({**data, "source": "mixed"}).source == "mixed"


def test_fixture_keeps_capture_options_without_private_request_data():
    options = {"tool_choice": "forced", "reasoning_effort": "low", "max_output_tokens": 2048}
    assert CaptureRequest.model_validate(options).model_dump(exclude_none=True) == options
    with pytest.raises(ValidationError):
        CaptureRequest.model_validate({**options, "headers": {"Authorization": "not-public"}})
    with pytest.raises(ValidationError):
        CaptureRequest.model_validate({**options, "reasoning_effort": "https://private.example/v1/responses"})
