"""Wait for storage operations to settle before a cancelled owner releases its lease."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import ParamSpec, TypeVar

_P = ParamSpec("_P")
_T = TypeVar("_T")


async def finish_io(work: Awaitable[_T], *, on_cancel: Callable[[], None] | None = None) -> _T:
    """Propagate the first cancellation after the worker finishes, even on repeated shutdown."""
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if on_cancel is not None:
            on_cancel()
        # A thread or child process can still write after its asyncio waiter is cancelled.
        draining = asyncio.gather(task, return_exceptions=True)
        while not draining.done():
            with suppress(asyncio.CancelledError):
                await asyncio.shield(draining)
        raise


async def run_storage_io(function: Callable[_P, _T], /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
    """Keep the caller's lease until threaded file or vector I/O has really finished."""
    return await finish_io(asyncio.to_thread(function, *args, **kwargs))
