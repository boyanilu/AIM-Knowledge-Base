"""Responses SSE framing and event policy, shared by both HTTP transports and offline replay."""

from __future__ import annotations

from sag_api.core.responses_stream import FAILURE_EVENTS, REFUSAL_EVENTS, FrameError, SSEFrames, safe_event_type

from .codec import decode_response, invalid
from .diagnostics import ResponsesDiagnostics

# Only these events can be ignored without inspecting their contents. Do not
# match prefixes: new spellings can carry content the existing codec never sees.
_IGNORED = {
    # Progress only. This client does not resume background generations.
    "response.created",
    "response.queued",
    "response.in_progress",
    # The aggregate answer is checked against the streamed text at completion.
    "response.output_text.done",
    # Never assemble or execute a tool from unconfirmed argument fragments.
    "response.function_call_arguments.delta",
    "response.function_call_arguments.done",
    # Reasoning is not assistant text. The final output items, including opaque
    # reasoning, are retained by the run-local tool replay in codec.py.
    "response.reasoning_text.delta",
    "response.reasoning_text.done",
    "response.reasoning_summary_text.delta",
    "response.reasoning_summary_text.done",
}
_ITEM_EVENTS = {"response.output_item.added", "response.output_item.done"}
_PART_EVENTS = {"response.content_part.added", "response.content_part.done"}
_SUMMARY_EVENTS = {"response.reasoning_summary_part.added", "response.reasoning_summary_part.done"}
_ITEMS = {"message", "function_call", "reasoning"}
_PARTS = {"output_text", "reasoning_text"}
_SUMMARIES = {"summary_text"}


class UnknownEventError(RuntimeError):
    """Strict replay encountered an unmapped event. Never attach the wire event."""

    def __init__(self, event_type: str):
        self.event_type = safe_event_type(event_type)
        super().__init__(f"Unknown Responses stream event: {self.event_type}")


def _chunk(text="", *, call=None, finished=False, usage=None):
    return {
        "text": text,
        "tool_use": call,
        "is_finished": finished,
        "finish_reason": "tool_calls" if call else "stop",
        "usage": usage,
        "index": 0,
    }


def _type(value: object) -> str:
    kind = value.get("type") if isinstance(value, dict) else None
    return kind if isinstance(kind, str) and kind else "unknown"


class StreamDecoder:
    """A single attempt. The caller closes it even on cancellation and HTTP failure."""

    def __init__(self, *, model: str = "", provider: str = "openai", strict_events: bool = False):
        self._frames = SSEFrames()
        self._strict = strict_events
        self._diagnostics = ResponsesDiagnostics(model=model, provider=provider)
        self._text: list[str] = []
        self.completed = False

    def close(self) -> None:
        self._diagnostics.close()

    def _unknown(self, kind: str) -> None:
        if self._strict:
            raise UnknownEventError(kind)
        self._diagnostics.observe(kind)

    def _part(self, kind: str, part: object, allowed: set[str]) -> None:
        subtype = _type(part)
        if subtype == "refusal":
            raise invalid("Responses model refused the request")
        if subtype not in allowed:
            self._unknown(f"{kind}/{subtype}")

    def _item(self, kind: str, item: dict) -> None:
        subtype = _type(item)
        if subtype not in _ITEMS:
            self._unknown(f"{kind}/{subtype}")
            return
        for key, allowed in (("content", _PARTS), ("summary", _SUMMARIES)):
            parts = item.get(key)
            if isinstance(parts, list):
                for part in parts:
                    self._part(kind, part, allowed)

    def line(self, line: str) -> list[dict]:
        try:
            event = self._frames.line(line)
        except FrameError as exc:
            raise invalid(str(exc)) from None
        if event is None:
            return []
        kind = _type(event)
        if kind == "response.output_text.delta":
            delta = event.get("delta")
            if not isinstance(delta, str):
                raise invalid("Malformed Responses text delta")
            if delta:
                self._text.append(delta)
            return [_chunk(delta)]
        if kind == "response.completed":
            return self._finish(event["response"])
        if kind in FAILURE_EVENTS:
            raise invalid("Responses stream reported failure or incomplete generation")
        if kind in REFUSAL_EVENTS:
            raise invalid("Responses model refused the request")
        # These describe output shape. Only response.completed authorizes a call.
        if kind in _ITEM_EVENTS:
            self._item(kind, event.get("item"))
        elif kind in _PART_EVENTS:
            self._part(kind, event.get("part"), _PARTS)
        elif kind in _SUMMARY_EVENTS:
            self._part(kind, event.get("part"), _SUMMARIES)
        elif kind not in _IGNORED:
            self._unknown(kind)
        return []

    def _finish(self, response: dict) -> list[dict]:
        if not isinstance(response, dict) or not isinstance(response.get("output"), list):
            raise invalid("Malformed Responses completed output")
        for item in response["output"]:
            self._item("response.completed", item)
        # Unknown extensions can be skipped mid-stream. An unsupported final
        # output must still be rejected before yielding or retaining any call.
        text, calls, usage = decode_response(response, streamed_text="".join(self._text))
        result = [_chunk(text)] if text and not self._text else []
        for index, call in enumerate(calls):
            result.append(_chunk(call={"index": index, **call}))
        final = _chunk(finished=True, usage=usage)
        final["finish_reason"] = "tool_calls" if calls else "stop"
        result.append(final)
        self.completed = True
        return result
