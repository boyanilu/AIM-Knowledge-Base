"""Bounded diagnostic history. Never serialize log messages, arguments or request bodies."""

from __future__ import annotations

import json
import logging
import traceback
from collections import deque
from contextvars import ContextVar
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import RLock

from starlette.datastructures import State

from sag_api import __version__
from sag_api.core.config import settings
from sag_api.core.errors import ApiError

request_state: ContextVar[State | None] = ContextVar("error_request_state", default=None)
MAX_BYTES = 512 * 1024
MAX_ENTRIES = 200
_file_lock = RLock()


def log_path() -> Path:
    # Keep diagnostics outside the engine directory, including during a rebuild.
    return Path(settings.data_dir).expanduser().resolve().parent / "logs" / "errors.jsonl"


class ErrorLog(RotatingFileHandler):
    def __init__(self) -> None:
        path = log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        super().__init__(path, maxBytes=MAX_BYTES, backupCount=1, encoding="utf-8", delay=True)
        self.setLevel(logging.ERROR)

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name.startswith(("sag.", "sag_api.", "sag_agent."))

    def emit(self, record: logging.LogRecord) -> None:
        with _file_lock:
            super().emit(record)
        # Let the browser fall back to local storage if the file is unavailable.
        if hasattr(record, "browser_error") and not getattr(record, "write_failed", False):
            record.http_request.state.error_saved = True

    def format(self, record: logging.LogRecord) -> str:
        request = getattr(record, "http_request", None)
        state = request.state if request is not None else request_state.get()
        # Background jobs are shared. Anonymous requests stay on disk only.
        owner = None if state is None else getattr(state, "error_owner", "")
        operation = record.name
        if request is not None:
            route = getattr(request.scope.get("route"), "path", "<unmatched>")
            operation = f"{request.method} {route}"
        event = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "version": __version__,
            "source": "api",
            "level": record.levelname,
            "operation": operation,
            "code": getattr(record, "error_code", "internal_error"),
            "request_id": getattr(state, "request_id", None),
            "status": getattr(record, "http_status", None),
            "layer": getattr(state, "error_layer", None),
            "stage": getattr(state, "error_stage", None),
            "run_id": getattr(record, "run_id", None) or getattr(state, "run_id", None),
            "job_id": getattr(record, "job_id", None),
        }
        browser = getattr(record, "browser_error", None)
        failure = getattr(record, "failure", None) or (record.exc_info and record.exc_info[1])
        if browser is not None:
            event.update(
                source="web", operation=browser.operation, code=browser.code,
                exception=browser.exception, status=browser.status,
            )
            if browser.location:
                event["trace"] = [browser.location]
        elif failure:
            event["exception"] = type(failure).__name__
            if isinstance(failure, ApiError):
                event.update(cause=failure.code, layer=failure.layer, stage=failure.stage)
            frames = deque(traceback.walk_tb(failure.__traceback__), maxlen=6)
            event["trace"] = [
                f"{Path(frame.f_code.co_filename).name}:{line} {frame.f_code.co_name}"
                for frame, line in frames
            ]
        elif request is None:
            event["trace"] = [f"{record.filename}:{record.lineno} {record.funcName}"]
        return json.dumps({"owner": owner, **{k: v for k, v in event.items() if v}}, ensure_ascii=False)

    def handleError(self, record: logging.LogRecord) -> None:
        # The default handler prints the original (possibly sensitive) arguments.
        record.write_failed = True
        logging.getLogger("sag.diagnostics").warning("Could not append to the error log")


def recent_errors(user_id: str, *, run_id: str | None = None) -> list[dict]:
    """Snapshot both files before parsing so readers cannot block rotation on Windows."""
    path = log_path()
    snapshots = []
    with _file_lock:
        for file in (path, path.with_suffix(".jsonl.1")):
            try:
                snapshots.append(file.read_bytes())
            except OSError:
                continue
    # A run ID is plain hex. Skip unrelated lines before decoding, then verify the exact fields.
    needle = run_id.encode() if run_id is not None else None
    entries = []
    for snapshot in snapshots:
        for line in reversed(snapshot.splitlines()):
            if needle is not None and needle not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            owner = entry.pop("owner", "")
            if run_id is not None:
                if owner != user_id or entry.get("run_id") != run_id:
                    continue
            elif owner not in (None, user_id):
                continue
            entries.append(entry)
            if len(entries) == MAX_ENTRIES:
                return entries
    return entries
