"""The production observer has a different contract from strict fixture replay."""

import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from starlette.datastructures import State

from sag_api.core import error_log
from sag_api.generation.responses import diagnostics
from sag_api.generation.responses.diagnostics import ResponsesDiagnostics, stream_diagnostics_for_run

RUN = "a" * 32
EVENT = "response.output_item.added/new_item"


@pytest.fixture(autouse=True)
def isolated_history(monkeypatch):
    monkeypatch.setattr(diagnostics, "_history", diagnostics._History())


def stream(owner="alice", run_id=RUN, model="vendor/model", provider="openai"):
    # The iterator may be closed in a different task. Capture ownership when it opens.
    token = error_log.request_state.set(State({"error_owner": owner, "run_id": run_id}))
    try:
        return ResponsesDiagnostics(model=model, provider=provider)
    finally:
        error_log.request_state.reset(token)


def warnings(caplog):
    return [record for record in caplog.records if record.name == diagnostics.log.name]


def test_summary_is_scoped_and_does_not_enter_error_history(caplog, monkeypatch, tmp_path):
    path = tmp_path / "errors.jsonl"
    monkeypatch.setattr(error_log, "log_path", lambda: path)
    with closing(error_log.ErrorLog()) as errors:
        diagnostics.log.addHandler(errors)
        try:
            first = stream()
            for _ in range(100):
                first.observe(EVENT)
            first.close()
            first.close()
            first.observe(EVENT)
            for owner, run in (("alice", RUN), ("bob", RUN), ("alice", "b" * 32)):
                with closing(stream(owner, run)) as another:
                    another.observe(EVENT)
        finally:
            diagnostics.log.removeHandler(errors)

    [warning] = warnings(caplog)
    assert warning.levelno == logging.WARNING and "count=100" in warning.getMessage()
    assert warning.run_id == RUN
    assert not path.exists()
    [entry] = stream_diagnostics_for_run("alice", RUN)
    assert entry == {
        "code": "unknown_model_stream_event",
        "protocol": "responses",
        "provider": "openai",
        "model": "vendor/model",
        "event_type": EVENT,
        "count": 101,
    }
    entry["count"] = 0
    assert stream_diagnostics_for_run("alice", RUN)[0]["count"] == 101
    assert stream_diagnostics_for_run("bob", RUN)[0]["count"] == 1
    assert stream_diagnostics_for_run("alice", "b" * 32)[0]["count"] == 1
    assert stream_diagnostics_for_run("bob", "b" * 32) == []


@pytest.mark.parametrize("model", ["https://host/secret?key=abc", "sk-abc-123", "a" * 32])
def test_unsafe_identifiers_never_reach_warning_arguments_or_exports(model, caplog):
    with closing(stream(model=model, provider="sk-not-a-provider")) as observed:
        for label in ("response.api_key", "response.delta\nsecret", "sk-my-secret", "x" * 97, "消息", "private.prompt"):
            observed.observe(label)
    [warning] = warnings(caplog)
    [entry] = stream_diagnostics_for_run("alice", RUN)
    assert entry["provider"] == "other"
    assert entry["model"] == entry["event_type"] == "redacted"
    assert entry["count"] == 6
    assert warning.args == {**entry, "run_id": RUN}


def test_warning_window_distinguishes_models_and_providers_without_request_state(monkeypatch, caplog):
    now = 0
    monkeypatch.setattr(diagnostics, "monotonic", lambda: now)
    for second, model, provider in (
        (0, "m", "openai"),
        (1, "n", "openai"),
        (2, "m", "azure"),
        (59, "m", "openai"),
        (60, "m", "openai"),
    ):
        now = second
        with closing(ResponsesDiagnostics(model=model, provider=provider)) as observed:
            observed.observe(EVENT)
    assert [(record.model, record.provider) for record in warnings(caplog)] == [
        ("m", "openai"),
        ("n", "openai"),
        ("m", "azure"),
        ("m", "openai"),
    ]
    assert stream_diagnostics_for_run("", "") == []


def test_unbounded_type_churn_preserves_counts_and_limits_all_streams(monkeypatch, caplog):
    monkeypatch.setattr(diagnostics, "_MAX_TYPES", 2)
    monkeypatch.setattr(diagnostics, "_MAX_WARNINGS", 4)
    for i in range(10):
        with closing(stream()) as observed:
            for j in range(10):
                observed.observe(f"response.new_{i}_{j}")
    assert len(warnings(caplog)) == 4
    assert {item["event_type"]: item["count"] for item in stream_diagnostics_for_run("alice", RUN)} == {
        "response.new_0_0": 1,
        "response.new_0_1": 1,
        "other": 98,
    }


def test_run_retention_is_bounded_and_expires_since_last_contribution(monkeypatch):
    monkeypatch.setattr(diagnostics, "_MAX_RUNS", 2)
    now = 0
    monkeypatch.setattr(diagnostics, "monotonic", lambda: now)
    for second, run_id in enumerate(["one", "two", "one", "three"]):
        now = second
        with closing(stream(run_id=run_id)) as observed:
            observed.observe(EVENT)
    assert not stream_diagnostics_for_run("alice", "two")
    assert stream_diagnostics_for_run("alice", "one")[0]["count"] == 2
    now = 2 + diagnostics._RUN_TTL
    assert not stream_diagnostics_for_run("alice", "one")
    assert stream_diagnostics_for_run("alice", "three")


def test_concurrent_closes_do_not_lose_counts_or_duplicate_warnings(caplog):
    streams = [stream() for _ in range(24)]
    for observed in streams:
        observed.observe(EVENT)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(ResponsesDiagnostics.close, streams + streams))
    assert len(warnings(caplog)) == 1
    assert stream_diagnostics_for_run("alice", RUN)[0]["count"] == len(streams)


def test_a_broken_logger_cannot_mask_a_stream_failure(monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("log unavailable")

    monkeypatch.setattr(diagnostics.log, "warning", fail)
    with pytest.raises(RuntimeError, match="stream failed"), closing(stream()) as observed:
        observed.observe(EVENT)
        raise RuntimeError("stream failed")
    assert stream_diagnostics_for_run("alice", RUN)[0]["count"] == 1
