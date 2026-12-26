from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any

from octx import ArchiveLimits, open_octx
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sag_api.sag.octx_ids import relation_local_id
from sag_api.sag.octx_plan_store import OctxPlanError, OctxPlanStore


@dataclass(frozen=True, slots=True)
class StructuredPlanStats:
    counts: dict[str, int]
    document_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ImportStats:
    counts: dict[str, int]


def import_segment_ends(total: int) -> tuple[int, ...]:
    """Balance up to ten durable segments, aiming for 2,000 logical rows each."""
    segments = min(10, max(1, (total + 1999) // 2000))
    return tuple((total * i + segments - 1) // segments for i in range(1, segments + 1))


def _row_batches(rows: Iterable[Any]) -> Iterator[list[Any]]:
    """Limit SQL parameter lists independently of transaction boundaries."""
    iterator = iter(rows)
    while batch := list(islice(iterator, 500)):
        yield batch


async def import_knowledge_package(
    package_path: str | Path,
    controlled_dir: str | Path,
    *,
    source_config_id: str,
    engine_manager: Any,
    checkpoint: dict,
    on_checkpoint: Callable[[dict], Awaitable[None]] | None = None,
    limits: ArchiveLimits | None = None,
) -> ImportStats:
    """Rebuild a knowledge-only package through the existing document pipeline."""
    from aimlab.sag.operations import OperationContext, ProcessSourceRequest
    from aimlab.sag.pipeline import ChunkSetRef, EventSetRef

    from sag_api.core.error_taxonomy import ErrorStage
    from sag_api.db.base import new_id
    from sag_api.sag.document_identity import configured_extraction_model
    from sag_api.sag.errors import operation_failure
    from sag_api.sag.octx_vector_protocol import configured_embedding_identity

    root = Path(controlled_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    states = checkpoint.setdefault("documents", {})
    counts = {"documents": 0, "chunks": 0, "events": 0}

    async def persist() -> None:
        if on_checkpoint is not None:
            await on_checkpoint(checkpoint)

    with open_octx(package_path, limits=limits, validate=False) as package:
        for position, document in enumerate(package.iter_documents()):
            state = states.setdefault(document.path, {})
            if state.get("status") == "ready":
                counts["documents"] += 1
                counts["chunks"] += int(state.get("chunk_count") or 0)
                counts["events"] += int(state.get("event_count") or 0)
                continue
            target = root / f"{position:08d}.md"
            namespace = document.metadata.get("octx")
            document_id = namespace.get("document_id") if isinstance(namespace, dict) else None
            if target.exists():
                if target.read_bytes() != document.raw:
                    raise OctxPlanError(f"knowledge checkpoint content changed: {document.path}")
            else:
                target.write_bytes(document.raw)
                target.chmod(0o600)

            async def bind_request(processor, _config, settings, _state=state, _target=target) -> ProcessSourceRequest:
                saved = _state.get("process_request")
                if saved is not None:
                    return ProcessSourceRequest.model_validate(saved)
                operation_id = new_id()
                request = await processor.build_request(
                    _target,
                    context=OperationContext(
                        operation_id=operation_id,
                        idempotency_key=operation_id,
                        request_digest="0" * 64,
                        fence_scope=source_config_id,
                        fence_token=1,
                        owner_id=operation_id,
                        isolation="input",
                    ),
                    input_id=new_id(),
                )
                _state.update(
                    status="processing",
                    process_request=request.model_dump(mode="json"),
                    extraction_model=configured_extraction_model(settings),
                    vector_identity=configured_embedding_identity(settings),
                )
                await persist()
                return request

            result = await engine_manager.process_document(
                source_config_id,
                bind_request,
                document_title=Path(document.path).stem,
            )
            if result is None or result.failure_code == "cancelled":
                raise RuntimeError(f"knowledge-only OCTX import paused: {document.path}")
            if result.status != "succeeded" or result.checkpoint != "ready":
                raise operation_failure(result, stage=ErrorStage.EXTRACT)
            chunks = ChunkSetRef.model_validate(result.result["chunk_ref"])
            events = EventSetRef.model_validate(result.result["event_ref"])
            token_usage = int(((result.extraction_progress or {}).get("token_usage") or {}).get("total_tokens") or 0)
            state.update(
                {
                    "status": "ready",
                    "logical_path": document.path,
                    "octx_document_id": document_id,
                    "controlled_path": str(target),
                    "sag_source_id": result.source_id,
                    "chunk_count": chunks.chunk_count,
                    "event_count": events.event_count,
                    "token_usage": token_usage,
                }
            )
            counts["documents"] += 1
            counts["chunks"] += chunks.chunk_count
            counts["events"] += events.event_count
            await persist()
    return ImportStats(counts=counts)


def _extra(record: dict[str, Any], **octx: Any) -> dict[str, Any]:
    value = dict(record.get("extra_data") or {})
    value["octx"] = {**dict(value.get("octx") or {}), **octx}
    return value


def _datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError as error:
        raise OctxPlanError(f"invalid OCTX datetime: {value}") from error


def _weight(value: object) -> Decimal:
    try:
        weight = Decimal(str(1 if value is None else value))
    except (InvalidOperation, ValueError) as error:
        raise OctxPlanError(f"invalid event-entity weight: {value!r}") from error
    if not Decimal("0") <= weight <= Decimal("9.99"):
        raise OctxPlanError(f"event-entity weight exceeds SAG Numeric(3,2): {value!r}")
    return weight.quantize(Decimal("0.01"))


def _title(document: dict[str, Any]) -> str:
    metadata = document.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("title"), str):
        value = metadata["title"].strip()
        if value:
            return value[:500]
    body = str(document.get("body") or "")
    for line in body.splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()[:500]
    return Path(str(document.get("path") or "document.md")).stem[:500]


def _raw_title(document: dict[str, Any]) -> str:
    metadata = document.get("metadata")
    if isinstance(metadata, dict) and isinstance(metadata.get("title"), str):
        value = metadata["title"].strip()
        if value:
            return value
    body = str(document.get("body") or "")
    for line in body.splitlines():
        if line.startswith("# ") and line[2:].strip():
            return line[2:].strip()
    return Path(str(document.get("path") or "document.md")).stem


# SAG column bounds — mirrors aimlab.sag.db.models. Fields without a reversible
# adapter are rejected before opening the SAG session. Event titles are the one
# exception: SAG stores a 255-character display value and preserves the complete
# OCTX title in extra_data so a later export remains lossless.
_SAG_LIMITS = {
    "article_title": 500,
    "article_source_id": 100,
    "section_heading": 500,
    "chunk_source_id": 100,
    "chunk_heading": 500,
    "entity_type": 50,
    "entity_name": 500,
    "entity_type_name": 100,
    "event_title": 255,
    "event_category": 50,
    "event_source_id": 100,
}


def _validate_sag_compatibility(plan: OctxPlanStore) -> None:
    """Reject plans whose values would overflow SAG columns or leave events unlinked.

    Runs before the SAG session opens so ``OctxPlanError`` never surfaces mid-
    transaction. Callers must map ``OctxPlanError`` to
    ``OCTX_SAG_MAPPING_CONFLICT`` at ``OCTX_IMPORT``.
    """

    def _require(actual: int, limit: int, label: str, identifier: str) -> None:
        if actual > limit:
            raise OctxPlanError(f"{label} exceeds SAG column bound ({actual} > {limit}): {identifier}")

    for document in plan.iter_records("document"):
        document_id = str(document.get("id") or "")
        raw_title = _raw_title(document)
        _require(len(raw_title), _SAG_LIMITS["article_title"], "document title", document_id)
        _require(len(document_id), _SAG_LIMITS["article_source_id"], "document id", document_id)

    for chunk in plan.iter_records("chunk"):
        chunk_id = str(chunk.get("id") or "")
        heading = str(chunk.get("heading") or "")
        _require(len(heading), _SAG_LIMITS["section_heading"], "chunk heading", chunk_id)
        _require(len(chunk_id), _SAG_LIMITS["chunk_source_id"], "chunk id", chunk_id)

    for entity in plan.iter_records("entity"):
        entity_id = str(entity.get("id") or "")
        entity_type = str(entity.get("type") or "")
        entity_name = str(entity.get("name") or "")
        if not entity_type:
            raise OctxPlanError(f"entity has empty type: {entity_id}")
        if not entity_name:
            raise OctxPlanError(f"entity has empty name: {entity_id}")
        _require(len(entity_type), _SAG_LIMITS["entity_type"], "entity type", entity_id)
        _require(len(entity_name), _SAG_LIMITS["entity_name"], "entity name", entity_id)

    for type_key, _local_id in plan.iter_entity_types():
        _require(len(type_key), _SAG_LIMITS["entity_type"], "entity_type type", type_key)
        _require(
            len(type_key),
            _SAG_LIMITS["entity_type_name"],
            "entity_type name",
            type_key,
        )

    for event in plan.iter_records("event"):
        event_id = str(event.get("id") or "")
        title = str(event.get("title") or "")
        if not title.strip():
            raise OctxPlanError(f"event has empty title: {event_id}")
        category = str(event.get("category") or "")
        _require(len(category), _SAG_LIMITS["event_category"], "event category", event_id)
        if not plan.chunk_ids_for_event(event_id):
            raise OctxPlanError(f"event has no chunk relation: {event_id}")

    for relation in plan.iter_relations("event_entity"):
        _weight(relation.get("weight"))


def _document_id(metadata: object, path: str) -> str:
    if not isinstance(metadata, dict):
        raise OctxPlanError(f"Concept Document metadata is invalid: {path}")
    namespace = metadata.get("octx")
    document_id = namespace.get("document_id") if isinstance(namespace, dict) else None
    if not isinstance(document_id, str):
        raise OctxPlanError(f"Concept Document is missing octx.document_id: {path}")
    return document_id


def extraction_model_metadata(value: object) -> dict[str, str] | None:
    """Read only the portable, public model fields from SAG document metadata."""
    if not isinstance(value, dict):
        return None
    provider = value.get("provider")
    model = value.get("model")
    if not isinstance(provider, str) or not 0 < len(provider.strip()) <= 64:
        return None
    if not isinstance(model, str) or not 0 < len(model.strip()) <= 200:
        return None
    return {"provider": provider.strip(), "model": model.strip()}


def document_display_metadata(document: dict[str, Any]) -> tuple[str, str, dict[str, str] | None]:
    """Return bounded, path-safe SAG display metadata for one OCTX document."""
    metadata = document.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    sag = metadata.get("sag")
    sag = sag if isinstance(sag, dict) else {}

    def safe_name(value: object) -> str:
        if not isinstance(value, str):
            return ""
        name = PurePosixPath(value.replace("\\", "/")).name.strip()
        return name[:512] if name not in {"", ".", ".."} else ""

    filename = safe_name(sag.get("filename"))
    if not filename:
        title = metadata.get("title")
        title_name = safe_name(title)
        if title_name:
            filename = title_name if Path(title_name).suffix else f"{title_name}.md"
    if not filename:
        filename = safe_name(document.get("path")) or "document.md"

    raw_content_type = sag.get("content_type")
    content_type = (
        raw_content_type.strip()[:128]
        if isinstance(raw_content_type, str) and raw_content_type.strip()
        else "text/markdown"
    )
    return filename, content_type, extraction_model_metadata(sag.get("extraction_model"))


def build_structured_plan(
    package_path: str | Path,
    plan_path: str | Path,
    id_namespace: str,
    *,
    limits: ArchiveLimits | None = None,
    validate: bool = True,
    expected_records: int = 0,
    on_commit: Callable[[int, int], None] | None = None,
) -> StructuredPlanStats:
    """Stream a validated sag-structured package into a bounded SQLite plan."""
    counts = {
        "chunks": 0,
        "events": 0,
        "entities": 0,
        "chunk_events": 0,
        "event_entities": 0,
    }
    document_ids: list[str] = []
    with open_octx(package_path, limits=limits, validate=validate) as package:
        capabilities = dict(package.manifest.get("capabilities") or {})
        structured = capabilities.get("sag-structured")
        structured_version = structured.get("version") if isinstance(structured, dict) else structured
        if structured_version != "0.1":
            raise OctxPlanError("package does not declare sag-structured/0.1")
        available = set(package.available_paths)
        required = {
            "data/chunks.jsonl",
            "data/events.jsonl",
            "data/entities.jsonl",
            "relations/chunk-events.jsonl",
            "relations/event-entities.jsonl",
        }
        missing = sorted(required - available)
        if missing:
            raise OctxPlanError("sag-structured package is missing required paths: " + ", ".join(missing))

        completed = 0
        boundaries = import_segment_ends(expected_records)[:-1] if on_commit else ()
        with OctxPlanStore(plan_path, id_namespace) as store:
            # Only the ZIP workflow supplies a verified, namespace-bound prefix.
            saved = sum(store.count(kind) for kind in (
                "document", "chunk", "event", "entity", "chunk_event", "event_entity",
            )) if on_commit else 0

            def append(kind: str, payload: dict[str, Any]) -> None:
                nonlocal completed
                completed += 1
                if completed <= saved:
                    return
                if kind in ("chunk_event", "event_entity"):
                    store.add_relation(kind, payload)
                else:
                    store.add_record(kind, payload)
                    if kind == "entity":
                        store.ensure_entity_type(str(payload.get("type") or ""))
                if on_commit and completed in boundaries:
                    store.commit_segment()
                    on_commit(completed, expected_records)

            for document in package.iter_documents():
                document_id = _document_id(dict(document.metadata), document.path)
                append(
                    "document",
                    {
                        "id": document_id,
                        "path": document.path,
                        "metadata": dict(document.metadata),
                        "body": document.body,
                    },
                )
                document_ids.append(document_id)
            for record in package.iter_chunks():
                append("chunk", record)
                counts["chunks"] += 1
            for record in package.iter_events():
                append("event", record)
                counts["events"] += 1
            for record in package.iter_entities():
                append("entity", record)
                counts["entities"] += 1
            for relation in package.iter_chunk_events():
                append("chunk_event", relation)
                counts["chunk_events"] += 1
            for relation in package.iter_event_entities():
                append("event_entity", relation)
                counts["event_entities"] += 1
            if saved > completed:
                raise OctxPlanError("saved plan is longer than the validated package")

    if on_commit:
        on_commit(completed, completed)
    return StructuredPlanStats(counts=counts, document_ids=tuple(document_ids))


async def import_structured_plan(
    plan_path: str | Path,
    id_namespace: str,
    *,
    source_config_id: str,
    source_name: str,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    on_commit: Callable[[int, int], Awaitable[None]] | None = None,
    resume: bool = False,
) -> ImportStats:
    """Build a private partition, optionally checkpointing verified prefixes for ZIP imports."""
    from aimlab.sag.db.models import (
        Article,
        ArticleParseStatus,
        ArticleSection,
        DataSource,
        Entity,
        EntityType,
        EventEntity,
        SourceChunk,
        SourceEvent,
    )

    if session_factory is None:
        raise RuntimeError("0.8.2 无全局会话工厂:import_structured_plan 必须注入 session_factory")
    with OctxPlanStore(plan_path, id_namespace, create=False) as plan:
        _validate_sag_compatibility(plan)
        # A segment is a prefix of this dependency order. The isolated SAG
        # partition is authoritative if the process died before the app commit.
        models = {
            "documents": ("document", Article),
            "chunks": ("chunk", SourceChunk),
            "entities": ("entity", Entity),
            "events": ("event", SourceEvent),
            "event_entities": ("event_entity", EventEntity),
        }
        expected = {key: plan.count(kind) for key, (kind, _) in models.items()}
        total = sum(expected.values())
        boundaries = import_segment_ends(total) if on_commit else (total,)
        counts = dict.fromkeys(models, 0)
        async with session_factory() as session:
            source_config = await session.get(DataSource, source_config_id)
            if source_config is not None:
                prefix_complete = True
                for key, (kind, model) in models.items():
                    rows = select(func.count()).select_from(model)
                    if model is EventEntity:
                        rows = rows.join(SourceEvent, SourceEvent.id == model.event_id).where(
                            SourceEvent.data_source_id == source_config_id,
                        )
                    else:
                        rows = rows.where(model.data_source_id == source_config_id)
                    count = int(await session.scalar(rows) or 0)
                    if count > expected[key] or (count and not prefix_complete):
                        raise OctxPlanError(f"refusing to overwrite existing SAG partition: {source_config_id}")
                    if on_commit and count:
                        # Count alone cannot distinguish a different namespace or a hole in the prefix.
                        for ids in _row_batches(plan.prefix_ids(kind, count)):
                            if await session.scalar(rows.where(model.id.in_(ids))) != len(ids):
                                raise OctxPlanError("SAG partition does not match the saved import plan")
                    counts[key] = count
                    prefix_complete = prefix_complete and count == expected[key]
                existing = sum(counts.values())
                if existing and (existing not in boundaries or (existing != total and not resume)):
                    raise OctxPlanError(f"refusing to overwrite existing SAG partition: {source_config_id}")
                if existing and existing == total:
                    if on_commit:
                        await on_commit(existing, total)
                    return ImportStats(counts=counts)
                source_config.name = source_name[:100]
                source_config.description = "OCTX shadow installation"
            else:
                session.add(
                    DataSource(
                        id=source_config_id,
                        name=source_name[:100],
                        description="OCTX shadow installation",
                    )
                )
            await session.flush()

            completed = sum(counts.values())

            async def remaining(key: str):
                nonlocal completed
                kind, _ = models[key]
                iterator = plan.iter_relations if key == "event_entities" else plan.iter_records
                for record in iterator(kind, offset=counts[key]):
                    yield record
                    counts[key] += 1
                    completed += 1
                    if completed < total and completed in boundaries:
                        await session.commit()
                        if on_commit:
                            await on_commit(completed, total)

            async for document in remaining("documents"):
                document_id = str(document["id"])
                local_article_id = plan.local_id("document", document_id)
                metadata = document.get("metadata")
                description = (
                    metadata.get("description")
                    if isinstance(metadata, dict) and isinstance(metadata.get("description"), str)
                    else None
                )
                session.add(
                    Article(
                        id=local_article_id,
                        data_source_id=source_config_id,
                        title=_title(document),
                        document_id=document_id,
                        summary=description,
                        content=str(document.get("body") or ""),
                        status="COMPLETED",
                        parse_status=ArticleParseStatus.COMPLETED,
                        extra_data={
                            "octx": {
                                "record_id": document_id,
                                "logical_path": document.get("path"),
                            }
                        },
                    )
                )
            await session.flush()

            async for chunk in remaining("chunks"):
                chunk_id = str(chunk["id"])
                document_id = str(chunk["document_id"])
                local_chunk_id = plan.local_id("chunk", chunk_id)
                local_article_id = plan.local_id("document", document_id)
                ordinal = int(chunk.get("ordinal") or 0)
                text = str(chunk.get("text") or "")
                heading = str(chunk.get("heading") or "")
                section_id = relation_local_id(id_namespace, "article_section", document_id, chunk_id)
                session.add(
                    ArticleSection(
                        id=section_id,
                        article_id=local_article_id,
                        order_index=ordinal,
                        render_group_index=ordinal,
                        type="TEXT",
                        rank=ordinal,
                        heading=heading,
                        content=text,
                        raw_content=text,
                        length=len(text),
                        extra_data=_extra(chunk, record_id=chunk_id),
                    )
                )
                session.add(
                    SourceChunk(
                        id=local_chunk_id,
                        data_source_id=source_config_id,
                        source_type="ARTICLE",
                        source_id=local_article_id,
                        article_id=local_article_id,
                        content=text,
                        raw_content=text,
                        heading=heading or None,
                        rank=ordinal,
                        chunk_length=len(text),
                        extra_data=_extra(chunk, record_id=chunk_id),
                    )
                )
            await session.flush()

            type_ids = dict(plan.iter_entity_types())
            for type_key, local_type_id in (() if counts["entities"] else type_ids.items()):
                session.add(
                    EntityType(
                        id=local_type_id,
                        scope="source",
                        data_source_id=source_config_id,
                        article_id=None,
                        type=type_key,
                        name=type_key,
                        description="Imported from OCTX",
                        weight=Decimal("1.00"),
                        similarity_threshold=Decimal("0.800"),
                        is_active=True,
                        is_default=False,
                        extra_data={"octx": {"type": type_key}},
                    )
                )
            await session.flush()

            async for entity in remaining("entities"):
                entity_id = str(entity["id"])
                type_key = str(entity["type"]).strip().casefold()
                name = str(entity["name"])
                session.add(
                    Entity(
                        id=plan.local_id("entity", entity_id),
                        data_source_id=source_config_id,
                        entity_type_id=type_ids[type_key],
                        type=type_key,
                        name=name,
                        normalized_name=name.casefold(),
                        description=entity.get("description"),
                        extra_data=_extra(entity, record_id=entity_id),
                    )
                )
            await session.flush()

            async for event in remaining("events"):
                event_id = str(event["id"])
                title = str(event["title"])
                chunk_ids = plan.chunk_ids_for_event(event_id)
                if not chunk_ids:
                    raise OctxPlanError(f"event has no chunk relation: {event_id}")
                primary_chunk = plan.get_record("chunk", chunk_ids[0])
                document_id = str(primary_chunk["document_id"])
                local_article_id = plan.local_id("document", document_id)
                content = str(event.get("content") or "")
                summary = str(event.get("summary") or content[:2000] or event["title"])
                model = SourceEvent(
                    id=plan.local_id("event", event_id),
                    data_source_id=source_config_id,
                    source_type="ARTICLE",
                    source_id=local_article_id,
                    article_id=local_article_id,
                    title=title[:255],
                    summary=summary,
                    content=content,
                    category=str(event.get("category") or "")[:50],
                    keywords=event.get("keywords"),
                    rank=int(event.get("rank") or 0),
                    level=int(event.get("level") or 0),
                    parent_id=None,
                    start_time=_datetime(event.get("start_time")),
                    end_time=_datetime(event.get("end_time")),
                    chunk_id=plan.local_id("chunk", chunk_ids[0]),
                    extra_data=_extra(
                        event,
                        record_id=event_id,
                        chunk_ids=chunk_ids,
                        **({"original_title": title} if len(title) > 255 else {}),
                    ),
                )
                session.add(model)
            await session.flush()

            async for relation in remaining("event_entities"):
                event_id = str(relation["event_id"])
                entity_id = str(relation["entity_id"])
                session.add(
                    EventEntity(
                        id=relation_local_id(id_namespace, "event_entity", event_id, entity_id),
                        event_id=plan.local_id("event", event_id),
                        entity_id=plan.local_id("entity", entity_id),
                        weight=_weight(relation.get("weight")),
                        description=relation.get("description"),
                        extra_data=_extra(relation, event_id=event_id, entity_id=entity_id),
                    )
                )
            # Parents can occur in a later segment. Link by stable ID only once
            # every event exists, inside the final transaction.
            parents = (
                {
                    "id": plan.local_id("event", str(event["id"])),
                    "parent_id": plan.local_id("event", event["parent_id"]),
                }
                for event in plan.iter_records("event") if isinstance(event.get("parent_id"), str)
            )
            for links in _row_batches(parents):
                await session.execute(update(SourceEvent), links)
            await session.commit()
            if on_commit:
                await on_commit(completed, total)

    return ImportStats(counts=counts)
