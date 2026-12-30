"""Resolve a pre-restore citation without exposing a saved or parked publication."""

import asyncio

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.errors import ValidationError
from sag_api.db.models import Document, Job, Source, SourceSnapshot
from sag_api.enums import JobStatus, JobType
from sag_api.sag import ChunkInfo, EngineManager, source_version
from sag_api.services import source_version_files as files
from sag_api.services.retrieval_service import get_published_chunk
from sag_api.services.source_snapshots import ACTIVE


def _restored_documents(source: Source):
    return (
        select(Document).select_from(Document).join(Source, Source.id == Document.source_id)
        .join(SourceSnapshot, SourceSnapshot.id == Source.active_snapshot_id)
        .where(
            Source.id == source.id, Source.is_deleting.is_(False), Source.hidden.is_(False),
            Source.sag_source_config_id == source.sag_source_config_id,
            Source.snapshot_revision == source.snapshot_revision,
            SourceSnapshot.source_id == source.id, SourceSnapshot.id == source.active_snapshot_id,
            # A create job takes a copy. Until its publication commits, the current snapshot
            # and revision still authorize reads. A restore can be replacing live files.
            ~select(Job.id).where(
                Job.id == Source.snapshot_job_id, Job.status.in_(ACTIVE),
                or_(
                    Job.type != JobType.SOURCE_SNAPSHOT,
                    Job.source_id.is_distinct_from(Source.id),
                    Job.payload["kind"].as_string().is_distinct_from("create"),
                ),
            ).exists(),
            Document.has_publication,
        )
        .execution_options(populate_existing=True)
    )


async def restored_citation(
    session: AsyncSession, source: Source, chunk_id: str, engine: EngineManager,
) -> ChunkInfo | None:
    """Only the active snapshot can prove which current publication owns a former ID."""
    if not source.active_snapshot_id:
        return None
    scope = _restored_documents(source)
    expected = (await session.execute(scope.with_only_columns(
        SourceSnapshot.size_bytes, SourceSnapshot.digest,
    ).where(Document.snapshot_origin_id.is_not(None)).limit(1))).first()
    if not expected:
        return None

    try:
        with files.snapshot_graph(source.id, source.active_snapshot_id) as graph:
            archived = await source_version.archived_chunk(graph.parent, source.id, chunk_id)
            # Random misses cost an indexed lookup, never a full archive checksum or a live graph scan.
            if not archived or await asyncio.to_thread(files.seal, graph.parent.parent) != expected:
                return None
        inputs, saved = archived
        scope = scope.where(SourceSnapshot.digest == expected.digest, SourceSnapshot.size_bytes == expected.size_bytes)
        manifest = await session.scalar(scope.with_only_columns(SourceSnapshot.manifest).limit(1))
        items = manifest["documents"]
        if len(items) != len(inputs) or inputs != {
            item["input"]: [item["chunk_count"], item["event_count"]] for item in items
        }:
            return None
        item, = (item for item in items if item["input"] == saved["source_id"])
        if not item["origin"] or not item["publication"] or source.sag_source_config_id == saved["data_source_id"]:
            return None
        identity = and_(
            Document.snapshot_origin_id == item["origin"], Document.published_operation_id == item["publication"],
        )
        document, = (await session.scalars(scope.where(identity).limit(2))).all()
        doc_id, input_id, storage = document.id, document.sag_source_id, document.storage_path
        if doc_id == item["id"] or input_id == item["input"]:
            return None
        inventory, legacy = files.read_file_manifest(manifest)
        if len(inventory) != len(items) or inventory.keys() != {entry["id"] for entry in items}:
            return None
        record = inventory[item["id"]]
        if not isinstance(record, dict):
            return None
        jobs = list(await session.scalars(select(Job).where(
            Job.document_id == doc_id, Job.type == JobType.PROCESS_DOCUMENT, Job.status == JobStatus.SUCCEEDED,
        )))
        await asyncio.to_thread(
            files.verify_cached_files, source.id, {item["id"]: record},
            {item["id"]: doc_id}, [document], jobs, legacy=legacy,
        )
        mapped = await source_version.restored_chunk_id(engine, source, input_id, saved)
    except (KeyError, TypeError, ValueError, ValidationError, OSError):
        return None
    if not mapped or mapped == chunk_id:
        return None
    chunk = await get_published_chunk(engine, source, mapped, include_hidden=False)
    if not chunk or chunk.publication_id != input_id or chunk.chunk_id != mapped:
        return None
    # A row can change between the ID match and the public read. Mirror ContentReader.get_chunk,
    # comparing split tables against the full stored body, including any repeated header.
    raw = chunk.original_raw_content if chunk.original_raw_content is not None else chunk.raw_content
    saved_raw = saved["raw_content"] or ""
    if (
        raw != saved_raw or chunk.content != (saved["content"] or saved_raw).strip()
        or chunk.heading != (saved["heading"] or "").strip() or chunk.rank != int(saved["rank"] or 0)
    ):
        return None
    # Recheck both directions. One logical publication and one current engine input must name the same document.
    current = await session.execute(scope.with_only_columns(
        Document.id, Document.sag_source_id, Document.storage_path,
        Document.snapshot_origin_id, Document.published_operation_id,
    ).where(or_(identity, Document.sag_source_id == input_id)).limit(2))
    if current.all() != [(doc_id, input_id, storage, item["origin"], item["publication"])]:
        return None
    # Preserve the requested ID so a follow-up preview performs the same publication checks.
    # The verified sidecar digest covers all image paths and bytes. An archive
    # without that proof can restore text only, never an old image reference.
    return chunk.model_copy(update={
        "chunk_id": chunk_id,
        "archived_publication_id": item["input"] if record.get("assets_sha256") else None,
    })
