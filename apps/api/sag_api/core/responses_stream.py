"""Responses wire labels and framing shared by live decoding and offline fixture preparation."""

from __future__ import annotations

import json
import re

MAX_STREAM_BYTES = 16 * 1024 * 1024
FAILURE_EVENTS = frozenset({"error", "response.error", "response.failed", "response.incomplete", "response.cancelled"})
REFUSAL_EVENTS = frozenset({"response.refusal.delta", "response.refusal.done"})
TERMINAL_EVENTS = FAILURE_EVENTS | REFUSAL_EVENTS | {"response.completed"}

# Logs and public fixtures can include short wire labels, never arbitrary
# payload strings or fragments of a rejected identifier.
_EVENT = re.compile(r"[a-z][a-z0-9_]{0,31}(?:[./][a-z][a-z0-9_]{0,31}){0,5}")
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:+-]{0,47}(?:/[a-zA-Z0-9][a-zA-Z0-9_.:+-]{0,47})?")
_SENSITIVE = re.compile(
    r"authorization|bearer|api[_.-]?key|secret|password|private|token(?!s\b)|(?:^|[./_-])sk[-_]|[a-z0-9]{20,}",
    re.I,
)


def _label(value: object, pattern: re.Pattern[str]) -> str:
    if isinstance(value, str) and len(value) <= 96 and pattern.fullmatch(value) and not _SENSITIVE.search(value):
        return value
    return "redacted"


def safe_event_type(value: object) -> str:
    return _label(value, _EVENT)


def safe_identifier(value: object) -> str:
    return _label(value, _IDENTIFIER)


class FrameError(ValueError):
    """An invalid frame. Messages exclude the wire payload."""


class SSEFrames:
    """Consume HTTPX-decoded SSE lines. JSON type, not the optional SSE label, drives dispatch."""

    def __init__(self):
        self._data: list[str] = []
        self._size = 0

    def line(self, line: str) -> dict | None:
        if line.startswith("data:"):
            self._size += len(line.encode("utf-8"))
            if self._size > MAX_STREAM_BYTES:
                raise FrameError("Responses SSE event exceeds 16 MiB")
            self._data.append(line[5:].lstrip(" "))
        if line or not self._data:
            return None
        data = "\n".join(self._data)
        self._data, self._size = [], 0
        if data == "[DONE]":
            raise FrameError("Responses stream terminated without response.completed")
        try:
            event = json.loads(data)
        except (ValueError, RecursionError):
            raise FrameError("Malformed Responses SSE event") from None
        if not isinstance(event, dict):
            raise FrameError("Malformed Responses SSE event")
        return event
