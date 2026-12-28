from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from typing import TYPE_CHECKING, Any

from aimlab.sag.partitions import inspect_imported_partition

from sag_api.core.error_taxonomy import ErrorCode, ErrorLayer, ErrorStage
from sag_api.core.errors import ValidationError

if TYPE_CHECKING:
    from sag_api.db.models import Source


async def smoke_test_installation(
    source_config_id: str,
    *,
    expected_counts: dict[str, int],
    engine_manager: Any,
    source: Source | None = None,
    sag_session_factory: Any = None,
    sample_query: str = "hello",
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Prove one shadow SAG partition is queryable end-to-end before activation.

    Checks three surfaces against the shadow ``source_config_id``:

    1. Relational counts match what the plan imported.
    2. One arbitrary chunk survives ``engine_manager.get_chunk`` read-back.
    3. A bounded vector search returns without raising.

    Any failure raises ``ValidationError(OCTX_SHADOW_VALIDATION_FAILED)`` so the
    caller can keep the installation in SHADOW and transition the transfer to
    FAILED — the atomic swap onto ``Source.sag_source_config_id`` is never taken.
    """
    def _fail(message: str) -> ValidationError:
        return ValidationError(
            message,
            code=ErrorCode.OCTX_SHADOW_VALIDATION_FAILED,
            layer=ErrorLayer.ENGINE,
            stage=ErrorStage.OCTX_INDEX,
            retryable=False,
        )

    # get_chunk() and search() acquire their own leases. Release this one
    # before either call so a queued lifecycle writer can make progress.
    async with AsyncExitStack() as stack:
        if sag_session_factory is None:
            engine = await stack.enter_async_context(engine_manager.read(source_config_id, source=source))
            sag_session_factory = engine.resources.relational.session_factory()
        session = await stack.enter_async_context(sag_session_factory())
        inspected = await inspect_imported_partition(session, source_config_id)
    if inspected is None:
        raise _fail(f"shadow SAG partition missing: {source_config_id}")
    actual, sample_chunk_id = inspected
    for kind, expected in expected_counts.items():
        got = int(actual.get(kind) or 0)
        if got != int(expected):
            raise _fail(f"shadow SAG row count mismatch for {kind}: expected={expected} actual={got}")

    if sample_chunk_id is not None:
        try:
            chunk = await asyncio.wait_for(
                engine_manager.get_chunk(source_config_id, sample_chunk_id, source=source),
                timeout=timeout_seconds,
            )
        except TimeoutError as error:
            raise _fail("shadow chunk read-back timed out") from error
        except Exception as error:  # noqa: BLE001 - map any engine error into validation
            raise _fail(f"shadow chunk read-back failed: {error}") from error
        if chunk is None:
            raise _fail(
                f"shadow chunk read-back returned no data: {sample_chunk_id}"
            )

    try:
        outcome = await asyncio.wait_for(
            engine_manager.search(
                source_config_id,
                sample_query,
                source=source,
                strategy="vector",
                top_k=1,
            ),
            timeout=timeout_seconds,
        )
    except TimeoutError as error:
        raise _fail("shadow vector search timed out") from error
    except Exception as error:  # noqa: BLE001 - map any engine error into validation
        raise _fail(f"shadow vector search failed: {error}") from error

    return {
        "counts": {kind: int(value or 0) for kind, value in actual.items()},
        "sample_chunk_id": sample_chunk_id,
        "search_stats": dict(getattr(outcome, "stats", {}) or {}),
    }
