from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sag_api.core.async_io import finish_io
from sag_api.core.error_taxonomy import ErrorLayer, ErrorStage
from sag_api.core.errors import ConflictError
from sag_api.db.base import new_id
from sag_api.db.models import OctxOperationLease, OctxSourceBinding, Source


def _now() -> datetime:
    return datetime.now(UTC)


async def _acquire_one(
    session_factory: async_sessionmaker,
    resource_key: str,
    owner: str,
    expires_at: datetime,
) -> bool:
    async with session_factory() as session:
        claimed = await session.execute(
            update(OctxOperationLease)
            .where(
                OctxOperationLease.resource_key == resource_key,
                OctxOperationLease.expires_at <= _now(),
            )
            .values(owner_token=owner, expires_at=expires_at, heartbeat_at=_now())
        )
        if claimed.rowcount == 1:
            await session.commit()
            return True
        session.add(
            OctxOperationLease(
                resource_key=resource_key,
                owner_token=owner,
                expires_at=expires_at,
                heartbeat_at=_now(),
            )
        )
        try:
            await session.commit()
            return True
        except IntegrityError:
            await session.rollback()
            return False


async def _release_owned(session_factory: async_sessionmaker, resource_keys: Sequence[str], owner: str) -> int:
    if not resource_keys:
        return 0
    async with session_factory() as session:
        released = await session.execute(
            delete(OctxOperationLease).where(
                OctxOperationLease.resource_key.in_(resource_keys),
                OctxOperationLease.owner_token == owner,
            )
        )
        await session.commit()
        return int(released.rowcount or 0)


async def _heartbeat(
    session_factory: async_sessionmaker,
    resource_keys: Sequence[str],
    owner: str,
    ttl_seconds: int,
    heartbeat_seconds: int,
    stop: asyncio.Event,
) -> None:
    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=heartbeat_seconds)
            return
        except TimeoutError:
            pass
        now = _now()
        async with session_factory() as session:
            renewed = await session.execute(
                update(OctxOperationLease)
                .where(
                    OctxOperationLease.resource_key.in_(resource_keys),
                    OctxOperationLease.owner_token == owner,
                )
                .values(
                    expires_at=now + timedelta(seconds=ttl_seconds),
                    heartbeat_at=now,
                )
            )
            await session.commit()
            if renewed.rowcount != len(resource_keys):
                raise ConflictError(
                    "operation lease ownership lost",
                    layer=ErrorLayer.STORE,
                    stage=ErrorStage.OCTX_RESOLVE,
                    retryable=False,
                )


@asynccontextmanager
async def acquire_operation_lease(
    session_factory: async_sessionmaker,
    resource_keys: Sequence[str],
    owner: str,
    *,
    ttl_seconds: int = 60,
    heartbeat_seconds: int = 10,
) -> AsyncIterator[asyncio.Event]:
    keys = tuple(sorted(set(resource_keys)))
    if not keys or not owner:
        raise ValueError("OCTX operation lease requires resources and owner")
    if ttl_seconds <= 0 or heartbeat_seconds <= 0 or heartbeat_seconds >= ttl_seconds:
        raise ValueError("OCTX lease heartbeat must be positive and shorter than ttl")

    owner_token = f"{owner}:{new_id()}"
    lost = asyncio.Event()
    body_failed = False
    acquired: list[str] = []

    async def claim(key: str) -> None:
        if not await _acquire_one(session_factory, key, owner_token, _now() + timedelta(seconds=ttl_seconds)):
            raise ConflictError(
                f"OCTX operation resource is busy: {key}",
                layer=ErrorLayer.STORE,
                stage=ErrorStage.OCTX_RESOLVE,
                retryable=True,
            )
        acquired.append(key)

    try:
        for key in keys:
            # Record a committed claim before cancellation can start cleanup.
            await finish_io(claim(key))

        stop = asyncio.Event()
        heartbeat = asyncio.create_task(
            _heartbeat(
                session_factory,
                keys,
                owner_token,
                ttl_seconds,
                heartbeat_seconds,
                stop,
            ),
            name=f"octx-lease-{owner}",
        )

        def heartbeat_finished(task: asyncio.Task) -> None:
            if not task.cancelled() and task.exception() is not None:
                lost.set()

        heartbeat.add_done_callback(heartbeat_finished)
        try:
            yield lost
        finally:
            stop.set()
            if sys.exc_info()[0] is not None:
                await asyncio.gather(heartbeat, return_exceptions=True)
            else:
                await heartbeat
    except BaseException:
        body_failed = True
        raise
    finally:
        released = await finish_io(_release_owned(session_factory, acquired, owner_token))
        if not body_failed and released != len(acquired):
            raise ConflictError(
                "operation lease ownership lost",
                layer=ErrorLayer.STORE,
                stage=ErrorStage.OCTX_RESOLVE,
                retryable=False,
            )


_CLEANUP_OWNER_PREFIXES = ("document-delete:", "version-cleanup:")
_DOCUMENT_MUTATION_BUSY_MESSAGE = "知识库正在执行其他数据操作，请稍后重试"


@asynccontextmanager
async def source_document_mutation(
    session_factory: async_sessionmaker,
    source_id: str,
    operation: str,
    *,
    admission_timeout_seconds: float = 1,
) -> AsyncIterator[None]:
    """Admit one document-level mutation, queueing behind deletion cleanups.

    Document deletion only touches the deleted document and source counts.
    Version cleanup only touches unpublished or retired resources. An upload,
    delete or reprocess request can be accepted during either cleanup. Its
    engine work still waits for the maintenance window to end.

    Other exclusive owners (OCTX import/export, source deletion) retain the
    normal fail-fast behavior so transfer snapshots cannot be mutated
    underneath them.
    """
    if not source_id or not operation:
        raise ValueError("source mutation requires source_id and operation")
    owner = f"{operation}:{new_id()}"
    resource_key = f"source:{source_id}"
    deadline = time.monotonic() + admission_timeout_seconds
    async with AsyncExitStack() as admission:
        while True:
            try:
                await admission.enter_async_context(acquire_operation_lease(session_factory, [resource_key], owner))
                break
            except ConflictError as error:
                active_owner = await _active_lease_owner(session_factory, resource_key)
                if active_owner is not None and active_owner.startswith(_CLEANUP_OWNER_PREFIXES):
                    # A bypass can outlive cleanup. Register before rechecking
                    # its owner so the next exclusive operation must drain us.
                    marker = _processing_resource(source_id, f"mutation-{new_id()}")
                    await admission.enter_async_context(acquire_operation_lease(session_factory, [marker], owner))
                    if await _active_lease_owner(session_factory, resource_key) == active_owner:
                        break
                    await admission.aclose()
                if time.monotonic() >= deadline:
                    raise ConflictError(
                        _DOCUMENT_MUTATION_BUSY_MESSAGE,
                        layer=ErrorLayer.STORE,
                        stage=ErrorStage.OCTX_RESOLVE,
                        retryable=True,
                    ) from error
                await asyncio.sleep(0.02)
        yield


@asynccontextmanager
async def export_request_admission(
    session_factory: async_sessionmaker,
    source_id: str,
) -> AsyncIterator[None]:
    """Serialize export creation without blocking source-content mutations."""
    if not source_id:
        raise ValueError("export request admission requires source_id")
    async with acquire_operation_lease(
        session_factory,
        [f"octx-export-request:{source_id}"],
        owner=f"octx-export-request:{new_id()}",
    ):
        yield


async def _active_lease_owner(
    session_factory: async_sessionmaker,
    resource_key: str,
) -> str | None:
    async with session_factory() as session:
        return await session.scalar(
            select(OctxOperationLease.owner_token).where(
                OctxOperationLease.resource_key == resource_key,
                OctxOperationLease.expires_at > _now(),
            )
        )


async def wait_for_vector_readers(session_factory: async_sessionmaker, generation: str) -> None:
    """A standalone stdio server can still be completing a search on the retired index."""
    while True:
        async with session_factory() as session:
            reader = await session.scalar(select(OctxOperationLease.resource_key).where(
                OctxOperationLease.resource_key.startswith(f"index-reader:{generation}:"),
                OctxOperationLease.expires_at > _now(),
            ).limit(1))
        if reader is None:
            return
        await asyncio.sleep(0.25)


def _processing_resource(source_id: str, job_id: str) -> str:
    return f"source:{source_id}:processor:{job_id}"


async def _wait_for_source_processors(
    session_factory: async_sessionmaker,
    source_ids: Sequence[str],
    *,
    timeout_seconds: float,
    check_active: Callable[[], Awaitable[None]] | None = None,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    next_check = 0.0
    while True:
        now = _now()
        async with session_factory() as session:
            active = await session.scalar(
                select(OctxOperationLease.resource_key)
                .where(
                    OctxOperationLease.expires_at > now,
                    or_(
                        *[
                            OctxOperationLease.resource_key.like(f"source:{source_id}:processor:%")
                            for source_id in source_ids
                        ]
                    ),
                )
                .limit(1)
            )
        if active is None:
            return
        if check_active and time.monotonic() >= next_check:
            await check_active()
            next_check = time.monotonic() + 0.5
        if time.monotonic() >= deadline:
            raise ConflictError(
                f"source processors did not drain before timeout: {active}",
                layer=ErrorLayer.STORE,
                stage=ErrorStage.OCTX_RESOLVE,
                retryable=True,
            )
        await asyncio.sleep(0.05)


@asynccontextmanager
async def acquire_source_processing_lease(
    session_factory: async_sessionmaker,
    source_id: str,
    job_id: str,
    *,
    admission_timeout_seconds: float = 1,
    delete_wait_timeout_seconds: float = 120,
) -> AsyncIterator[asyncio.Event]:
    """Admit one processor per business source, briefly crossing its mutation gate.

    A document uploaded during cleanup is queued as pending until the
    cleanup drains. Admission therefore waits for the maintenance
    owner instead of consuming a retry attempt. Other exclusive owners keep the
    normal fail-fast admission so transfers are never blocked for long.
    """
    owner = f"document:{job_id}"
    started_at = time.monotonic()
    deadline = started_at + admission_timeout_seconds
    delete_deadline = started_at + delete_wait_timeout_seconds
    while True:
        try:
            # Keep the processor registered for cleanup even if leaving the
            # admission gate fails or is cancelled before the caller enters.
            async with AsyncExitStack() as pending:
                async with acquire_operation_lease(
                    session_factory,
                    [f"source:{source_id}"],
                    owner=f"processor-admission:{job_id}",
                ):
                    lost = await pending.enter_async_context(acquire_operation_lease(
                        session_factory,
                        [_processing_resource(source_id, job_id), _processing_resource(source_id, "serial")],
                        owner=owner,
                    ))
                processing = pending.pop_all()
            break
        except ConflictError:
            active_owner = await _active_lease_owner(session_factory, f"source:{source_id}")
            if active_owner and active_owner.startswith(_CLEANUP_OWNER_PREFIXES) and time.monotonic() < delete_deadline:
                await asyncio.sleep(0.05)
                continue
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(0.02)
    async with processing:
        yield lost


@asynccontextmanager
async def acquire_transfer_operation_lease(
    session_factory: async_sessionmaker,
    resource_keys: Sequence[str],
    owner: str,
    *,
    drain_source_ids: Sequence[str] = (),
    drain_timeout_seconds: float = 1800,
    check_active: Callable[[], Awaitable[None]] | None = None,
) -> AsyncIterator[asyncio.Event]:
    """Close source admission, drain registered processors, then run exclusively."""
    async with acquire_operation_lease(session_factory, resource_keys, owner=owner) as lost:
        if drain_source_ids:
            await _wait_for_source_processors(
                session_factory,
                tuple(sorted(set(drain_source_ids))),
                timeout_seconds=drain_timeout_seconds,
                check_active=check_active,
            )
        yield lost


@asynccontextmanager
async def acquire_source_exclusive_lease(
    session_factory: async_sessionmaker,
    source_id: str,
    owner: str,
    *,
    drain_timeout_seconds: float = 1800,
) -> AsyncIterator[asyncio.Event]:
    async with acquire_transfer_operation_lease(
        session_factory,
        [f"source:{source_id}"],
        owner,
        drain_source_ids=[source_id],
        drain_timeout_seconds=drain_timeout_seconds,
    ) as lost:
        yield lost


async def invalidate_snapshot(session: AsyncSession, source_id: str) -> None:
    await session.execute(
        update(Source).where(Source.id == source_id)
        .values(snapshot_revision=Source.snapshot_revision + 1, active_snapshot_id=None)
    )


async def touch_source_revision(session: AsyncSession, source_id: str) -> int:
    await invalidate_snapshot(session, source_id)
    binding = await session.scalar(select(OctxSourceBinding).where(OctxSourceBinding.source_id == source_id))
    if binding is None:
        return 0
    binding.content_revision += 1
    await session.flush()
    return binding.content_revision
