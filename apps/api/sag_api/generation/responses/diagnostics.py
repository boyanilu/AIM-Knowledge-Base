"""Bounded, process-local diagnostics for unfamiliar Responses stream events."""

from __future__ import annotations

import re
from collections import Counter, OrderedDict
from threading import Lock
from time import monotonic
from typing import NamedTuple, get_args

from sag_api.core.error_log import request_state
from sag_api.core.logging import get_logger
from sag_api.core.responses import ResponsesProviderId
from sag_api.core.responses_stream import safe_event_type, safe_identifier

log = get_logger("responses")

_MAX_TYPES = 32
_MAX_RUNS = 200
_RUN_TTL = 24 * 60 * 60
_MAX_WARNINGS = 60
_WARNING_WINDOW = 60
_PROVIDERS = get_args(ResponsesProviderId)


class _Event(NamedTuple):
    provider: str
    model: str
    event_type: str


_OTHER = _Event("other", "other", "other")


def _add(counts: Counter[_Event], event: _Event, count: int = 1) -> None:
    if len(counts) >= _MAX_TYPES and event not in counts:
        event = _OTHER
    counts[event] += count


class _History:
    """Share warning limits across users, but scope each export to the owner and run."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._runs: OrderedDict[tuple[str, str], tuple[float, Counter[_Event]]] = OrderedDict()
        self._warnings: OrderedDict[_Event, float] = OrderedDict()

    def _expire_runs(self, now: float) -> None:
        while self._runs and next(iter(self._runs.values()))[0] <= now:
            self._runs.popitem(last=False)

    def record(self, owner: str, run_id: str, counts: Counter[_Event]) -> list[_Event]:
        with self._lock:
            now = monotonic()
            self._expire_runs(now)
            if owner and run_id:
                key = (owner, run_id)
                _, total = self._runs.pop(key, (now, Counter()))
                for event, count in counts.items():
                    _add(total, event, count)
                self._runs[key] = (now + _RUN_TTL, total)
                if len(self._runs) > _MAX_RUNS:
                    self._runs.popitem(last=False)

            # One warning per key per rolling window, plus a hard limit even if every type is new.
            while self._warnings and next(iter(self._warnings.values())) <= now:
                self._warnings.popitem(last=False)
            admitted = []
            for event in counts:
                if len(self._warnings) >= _MAX_WARNINGS:
                    break
                if event not in self._warnings:
                    self._warnings[event] = now + _WARNING_WINDOW
                    admitted.append(event)
            return admitted

    def snapshot(self, owner: str, run_id: str) -> Counter[_Event]:
        with self._lock:
            self._expire_runs(monotonic())
            entry = self._runs.get((owner, run_id))
            return entry[1].copy() if entry else Counter()


_history = _History()


def _entry(event: _Event, count: int) -> dict:
    return {"code": "unknown_model_stream_event", "protocol": "responses", **event._asdict(), "count": count}


def stream_diagnostics_for_run(user_id: str, run_id: str) -> list[dict]:
    """Call only after validating access to the saved question and answer."""
    return [_entry(event, count) for event, count in _history.snapshot(user_id, run_id).items()]


class ResponsesDiagnostics:
    """Collect identifiers only. Close in the stream's finally block on every exit path."""

    def __init__(self, model: str, provider: str) -> None:
        self._provider = provider if provider in _PROVIDERS else "other"
        self._model = safe_identifier(model)
        state = request_state.get()
        self._owner = getattr(state, "error_owner", "")
        self._run_id = getattr(state, "run_id", "")
        self._counts: Counter[_Event] | None = Counter()
        self._lock = Lock()

    def observe(self, event_type: str) -> None:
        event = _Event(self._provider, self._model, safe_event_type(event_type))
        with self._lock:
            if self._counts is not None:
                _add(self._counts, event)

    def close(self) -> None:
        with self._lock:
            counts, self._counts = self._counts, None
        if not counts:
            return
        try:
            # Never hold a lock while calling an external log handler. Record the entire run
            # contribution first so a disabled or failing handler cannot discard the counts.
            for event in _history.record(self._owner, self._run_id, counts):
                entry = _entry(event, counts[event])
                # The application allocates these IDs. Do not include an arbitrary request header.
                entry["run_id"] = self._run_id if re.fullmatch("[a-f0-9]{32}", self._run_id or "") else "-"
                log.warning(
                    "%(code)s protocol=%(protocol)s provider=%(provider)s model=%(model)s "
                    "event_type=%(event_type)s count=%(count)d run_id=%(run_id)s",
                    entry,
                    extra=entry,
                )
        except Exception:  # noqa: BLE001 - diagnostics must never alter the provider result or error.
            pass
