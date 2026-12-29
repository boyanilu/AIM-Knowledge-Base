"""Prepare a reviewable, offline fixture in a private capture directory.

Run from apps/api with python -m scripts.prepare_responses_fixture CAPTURE_ID.
Only the fixed text and lookup_sample exchanges are eligible. No files are staged or published.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from sag_api.core.responses_stream import SSEFrames, safe_event_type
from scripts.capture_responses import CAPTURES
from scripts.responses_fixture import PROMPTS, SAMPLE_RESULT, TOOL, CaptureRequest, StreamFixture

# Unknown free-form strings must never be copied to a fixture. Keep the shape
# of reasoning items for replay without keeping their contents or signatures.
_INDEXES = {"sequence_number", "output_index", "content_index", "summary_index"}
_LABELS = {
    "role": {"assistant"},
    "status": {"queued", "in_progress", "completed"},
    "phase": {"commentary", "final_answer"},
    "name": {TOOL["function"]["name"]},
}
_COUNTS = {
    "prompt_tokens",
    "completion_tokens",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "reasoning_tokens",
    "cached_tokens",
    "cache_write_tokens",
    "safety_tokens",
    "audio_tokens",
    "text_tokens",
}
_DETAILS = {"prompt_tokens_details", "completion_tokens_details", "input_tokens_details", "output_tokens_details"}


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Unexpected capture shape or content")


def _usage(raw: dict) -> dict:
    result = {}
    for key, value in raw.items():
        if key == "x_details" and isinstance(value, list):
            # DashScope includes additional billing rows. Preserve their counts,
            # not arbitrary provider strings or identifiers.
            result[key] = [_usage(row) for row in value]
        elif key == "x_billing_type" and value == "response_api":
            result[key] = value
        elif key in _DETAILS and isinstance(value, dict):
            _require(value.keys() <= _COUNTS)
            result[key] = _usage(value)
        else:
            _require(key in _COUNTS and (value is None or type(value) is int))
            result[key] = value
    return result


def _events(path: Path) -> list[dict]:
    frames = SSEFrames()
    events = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            line = line.rstrip("\r\n")
            if events and events[-1].get("type") == "response.completed":
                # A transport sentinel or comments may trail completion, never another JSON event.
                _require(not line or line.startswith(":") or line.replace(" ", "") == "data:[DONE]")
                continue
            event = frames.line(line)
            if event is not None:
                events.append(event)
    _require(bool(events) and events[-1]["type"] == "response.completed")
    return events


class FixtureRedactor:
    """Use one mapping across all turns so replayed items keep their identity."""

    def __init__(self):
        self.ids: dict[str, str] = {}
        self.has_reasoning = False

    def project(self, events: list[dict]) -> list[dict]:
        _require(events[-1].get("type") == "response.completed")
        output = events[-1]["response"]["output"]
        calls = [item["arguments"] for item in output if item.get("type") == "function_call"]
        _require(len(calls) <= 1)
        self._arguments = calls[0] if calls else ""
        if calls:
            _require(
                len(self._arguments) <= 128
                and re.fullmatch(r'\s*\{\s*"code"\s*:\s*"AIM-001"\s*\}\s*', self._arguments) is not None
            )
        return [self._clean(event) for event in events]

    def _clean(self, node: dict) -> dict:
        kind = node.get("type", "")
        _require(not kind or (isinstance(kind, str) and safe_event_type(kind) == kind))
        result = {}
        for key, value in node.items():
            if key == "type":
                _require(isinstance(kind, str) and bool(kind))
                result[key] = kind
            elif key in _INDEXES:
                _require(type(value) is int)
                result[key] = value
            elif key in {"id", "item_id", "call_id"}:
                _require(isinstance(value, str) and bool(value))
                result[key] = self.ids.setdefault(value, f"id_{len(self.ids) + 1}")
            elif key in _LABELS:
                _require(value is None or value in _LABELS[key])
                result[key] = value
            elif key in {"content", "summary", "output"}:
                _require(value is None or isinstance(value, list))
                result[key] = [self._clean(child) for child in value] if value is not None else None
            elif key in {"item", "part", "response"}:
                result[key] = self._clean(value)
            elif key == "usage":
                result[key] = _usage(value) if value is not None else None
            elif key == "encrypted_content" or (
                key in {"delta", "text"} and ("reasoning" in kind or kind == "summary_text")
            ):
                self.has_reasoning = True
                _require(value is None or isinstance(value, str))
                result[key] = "[redacted]" if value else value
            elif key in {"delta", "text", "arguments"} and kind:
                # The response envelope's text.format is configuration, not output text.
                _require(isinstance(value, str))
                if key == "arguments" or "function_call_arguments" in kind:
                    _require(value in self._arguments)
                else:
                    _require(value in "AIM_OK" or value in "blue")
                result[key] = value
        return result


def prepare(directory: Path) -> StreamFixture:
    """Project ordered wire events onto a reviewed field list. Keep IDs linked across both turns."""
    manifest = json.loads((directory / "manifest.json").read_bytes())
    _require(manifest["version"] == 1 and manifest["protocol"] == "responses" and manifest["source"] == "captured")
    scenario = manifest["scenario"]
    _require(scenario in PROMPTS and len(manifest["rounds"]) == (2 if scenario == "tool" else 1))
    redactor = FixtureRedactor()
    turns = []
    probe = CaptureRequest.from_first_request(scenario, json.loads((directory / "round1.request.json").read_bytes()))
    expected_input = [{"role": "user", "content": [{"type": "input_text", "text": PROMPTS[scenario]}]}]
    for number, record in enumerate(manifest["rounds"], 1):
        # Never take paths from the manifest.
        request = json.loads((directory / f"round{number}.request.json").read_bytes())
        _require(request == probe.expected_body(manifest["model"], expected_input, first=number == 1))
        raw = _events(directory / f"round{number}.stream.sse")
        events = redactor.project(raw)
        terminal = events[-1]["response"]
        _require(terminal["status"] == "completed")
        calls = []
        text = ""
        for item in terminal["output"]:
            if item["type"] == "function_call":
                _require(item["name"] == TOOL["function"]["name"])
                calls.append({k: item[k] for k in ("call_id", "name", "arguments")} | {"output": SAMPLE_RESULT})
            elif item["type"] == "message":
                text += "".join(part["text"] for part in item["content"] if part["type"] == "output_text")
            else:
                _require(item["type"] == "reasoning")
        if number < len(manifest["rounds"]):
            _require(len(calls) == 1 and not text)
            original = raw[-1]["response"]["output"]
            call = next(item for item in original if item["type"] == "function_call")
            expected_input.extend(original)
            expected_input.append({"type": "function_call_output", "call_id": call["call_id"], "output": SAMPLE_RESULT})
        else:
            _require(not calls and text == ("blue" if scenario == "tool" else "AIM_OK"))
        _require(record["finish_reason"] == ("tool_calls" if calls else "stop"))
        expected = {
            "text": text,
            "calls": calls,
            "finish_reason": record["finish_reason"],
            "usage": _usage(record["usage"]),
        }
        turns.append({"events": events, "expected": expected})

    changes = [
        {"operation": "trim", "path": "SSE framing, request bodies and unneeded response metadata"},
        {"operation": "redact", "path": "id, item_id and call_id (consistent aliases)"},
    ]
    if redactor.has_reasoning:
        changes.append({"operation": "redact", "path": "reasoning text, summary, deltas and encrypted_content"})
    return StreamFixture.model_validate(
        {
            "version": 1,
            "scenario": scenario,
            **{key: manifest[key] for key in ("provider", "model", "endpoint_profile")},
            "provenance": {
                "source": "captured",
                "reference": directory.name,
                "request": probe,
                "captured_at": manifest["captured_at"],
                "sdk_versions": manifest["sdk_versions"],
                "transformations": changes,
            },
            "turns": turns,
        }
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_id", help="Directory name under output/api-captures")
    capture_id = parser.parse_args(argv).capture_id
    try:
        directory = (CAPTURES / capture_id).resolve()
        _require(directory.name == capture_id and directory.parent == CAPTURES.resolve())
        fixture = prepare(directory)
        path = directory / "fixture.json"
        with path.open("x", encoding="utf-8", newline="\n") as output:
            output.write(fixture.model_dump_json(indent=2, exclude_unset=True) + "\n")
    except Exception:
        print("Cannot prepare fixture. Check capture, supported fields and existing fixture.json.", file=sys.stderr)
        return 1
    print(f"Review {path} before copying only fixture.json into tests/fixtures/responses/.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
