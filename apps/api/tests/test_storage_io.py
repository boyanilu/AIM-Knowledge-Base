"""A cancelled job must keep its storage lease until the worker actually stops."""

import asyncio
from threading import Event

import pytest

from sag_api.core.async_io import run_storage_io
from sag_api.core.config import Settings
from sag_api.octx import runner


@pytest.mark.parametrize("operation", ["snapshot", "octx"])
async def test_recurring_cancellation_drains_staging_writer(monkeypatch, operation):
    loop = asyncio.get_running_loop()
    entered, stopping = asyncio.Event(), asyncio.Event()
    release, finished = Event(), Event()

    def writer(*_args, stop=None, **_kwargs):
        loop.call_soon_threadsafe(entered.set)
        if stop is not None:
            assert stop.wait(timeout=5)
            loop.call_soon_threadsafe(stopping.set)
        assert release.wait(timeout=5)
        finished.set()

    if operation == "octx":
        monkeypatch.setattr(runner, "_run_process", writer)
        work = runner.OctxRunner(Settings(_env_file=None))._execute("validate", {})
    else:
        work = run_storage_io(writer)
    job = asyncio.create_task(work)
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        job.cancel()
        if operation == "octx":
            await asyncio.wait_for(stopping.wait(), timeout=5)
        await asyncio.sleep(0)
        job.cancel()
        early, _ = await asyncio.wait({job}, timeout=0.1)
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert not early and finished.is_set()
