"""Processing labels follow public kernel events, including actual capacity waits."""

import asyncio
from types import SimpleNamespace

from aimlab.sag.pipeline.events import StageEvent, StageEventType, StageName
from document_requests import document_receipt, document_request

from sag_api.sag import incremental_processor
from sag_api.sag.incremental_processor import IncrementalDocumentProcessor


async def never_pause():
    return False


def processor(process_source):
    return IncrementalDocumentProcessor(SimpleNamespace(process_source=process_source), "source", max_concurrency=1)


async def test_public_stage_events_reach_the_document_in_kernel_order():
    stages = []
    request = document_request("source")

    async def on_stage(stage):
        stages.append(stage)

    async def process_source(bound, *, observer, cancellation):
        for stage in (StageName.PARSE, StageName.CHUNK, StageName.INDEX, StageName.EXTRACT):
            await observer(StageEvent(stage=stage, type=StageEventType.STARTED, run_id=bound.context.operation_id))
        assert stages == ["parsing", "chunking", "indexing", "extracting"]
        await observer(
            StageEvent(stage=StageName.EXTRACT, type=StageEventType.SUCCEEDED, run_id=bound.context.operation_id)
        )
        return document_receipt(bound)

    result = await processor(process_source).process(request, should_pause=never_pause, on_stage=on_stage)
    assert result.status == "succeeded"
    assert stages[-1] == "finalizing"


async def test_capacity_wait_does_not_claim_extraction_started_before_a_public_event():
    entered, release = asyncio.Event(), asyncio.Event()
    stages = []
    request = document_request("source")

    async def on_stage(stage):
        stages.append(stage)

    async def process_source(bound, *, observer, cancellation):
        entered.set()
        await release.wait()
        await observer(
            StageEvent(stage=StageName.EXTRACT, type=StageEventType.STARTED, run_id=bound.context.operation_id)
        )
        assert stages == ["extracting"]
        await observer(
            StageEvent(stage=StageName.EXTRACT, type=StageEventType.SUCCEEDED, run_id=bound.context.operation_id)
        )
        return document_receipt(bound)

    task = asyncio.create_task(processor(process_source).process(request, should_pause=never_pause, on_stage=on_stage))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert stages == []
        release.set()
        result = await asyncio.wait_for(task, 1)
        assert result.status == "succeeded"
        assert stages == ["extracting", "finalizing"]
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_stage_display_failure_does_not_change_the_public_receipt():
    request = document_request("source")
    receipt = document_receipt(request, event_count=1)

    async def on_stage(_stage):
        raise RuntimeError("display unavailable")

    async def process_source(bound, *, observer, cancellation):
        await observer(
            StageEvent(stage=StageName.EXTRACT, type=StageEventType.STARTED, run_id=bound.context.operation_id)
        )
        await observer(
            StageEvent(stage=StageName.EXTRACT, type=StageEventType.SUCCEEDED, run_id=bound.context.operation_id)
        )
        return receipt

    assert await processor(process_source).process(request, should_pause=never_pause, on_stage=on_stage) == receipt


async def until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.002)

    await asyncio.wait_for(wait(), 1)


def extract_event(bound, event_type, **counts):
    return StageEvent(stage=StageName.EXTRACT, type=event_type, run_id=bound.context.operation_id, **counts)


async def test_extraction_reports_zero_of_total_then_each_checkpointed_chunk(monkeypatch):
    monkeypatch.setattr(incremental_processor, "EXTRACTION_PROGRESS_POLL_SECONDS", 0.005)
    request = document_request("source")
    stages, progress = [], []
    checkpoint = {"chunk_total": 3, "chunk_succeeded": 0}
    calls = 0

    async def on_stage(stage):
        stages.append(stage)

    async def on_progress(completed, total):
        progress.append((completed, total))

    async def get_operation_status(_operation_id):
        nonlocal calls
        calls += 1
        return SimpleNamespace(extraction_progress=dict(checkpoint))

    async def process_source(bound, *, observer, cancellation):
        # The engine knows the total at start but reports progress only every
        # 10th chunk, so a 3-chunk document gets nothing until the very end.
        await observer(extract_event(bound, StageEventType.STARTED, completed=0, total=3))
        assert progress == [(0, 3)]
        for done in (1, 2):
            checkpoint["chunk_succeeded"] = done
            await until(lambda done=done: progress[-1] == (done, 3))
        await observer(extract_event(bound, StageEventType.PROGRESS, completed=3, total=3))
        await observer(extract_event(bound, StageEventType.SUCCEEDED, completed=3, total=3))
        stopped_at = calls
        await asyncio.sleep(0.03)
        assert calls == stopped_at
        return document_receipt(bound)

    engine = SimpleNamespace(process_source=process_source, get_operation_status=get_operation_status)
    result = await IncrementalDocumentProcessor(engine, "source", max_concurrency=1).process(
        request, should_pause=never_pause, on_stage=on_stage, on_progress=on_progress
    )
    assert result.status == "succeeded"
    assert progress == [(0, 3), (1, 3), (2, 3), (3, 3)]
    assert stages == ["extracting", "finalizing"]


async def test_extraction_poll_skips_foreign_stale_and_unreadable_checkpoints(monkeypatch):
    monkeypatch.setattr(incremental_processor, "EXTRACTION_PROGRESS_POLL_SECONDS", 0.005)
    request = document_request("source")
    progress = []
    checkpoint = {"summary": None, "error": None}
    calls = 0

    async def on_progress(completed, total):
        progress.append((completed, total))

    async def get_operation_status(_operation_id):
        nonlocal calls
        calls += 1
        if checkpoint["error"] is not None:
            raise checkpoint["error"]
        return SimpleNamespace(extraction_progress=checkpoint["summary"])

    async def process_source(bound, *, observer, cancellation):
        await observer(extract_event(bound, StageEventType.STARTED, completed=0, total=20))
        await observer(extract_event(bound, StageEventType.PROGRESS, completed=10, total=20))
        for summary, error in (
            ({"chunk_total": 7, "chunk_succeeded": 7}, None),  # another chunk set
            ({"chunk_total": 20, "chunk_succeeded": 8}, None),  # behind the engine's own report
            (None, RuntimeError("store busy")),
        ):
            checkpoint.update(summary=summary, error=error)
            seen = calls
            await until(lambda seen=seen: calls >= seen + 2)
        assert progress == [(0, 20), (10, 20)]
        checkpoint.update(summary={"chunk_total": 20, "chunk_succeeded": 13}, error=None)
        await until(lambda: progress[-1] == (13, 20))
        await observer(extract_event(bound, StageEventType.FAILED, completed=13, total=20))
        stopped_at = calls
        await asyncio.sleep(0.03)
        assert calls == stopped_at
        return document_receipt(bound)

    engine = SimpleNamespace(process_source=process_source, get_operation_status=get_operation_status)
    await IncrementalDocumentProcessor(engine, "source", max_concurrency=1).process(
        request, should_pause=never_pause, on_progress=on_progress
    )
    assert progress == [(0, 20), (10, 20), (13, 20)]
