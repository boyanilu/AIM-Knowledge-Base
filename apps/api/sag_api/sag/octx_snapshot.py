from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any

from aimlab.sag.partitions import PublishedPartition
from aimlab.sag.pipeline import chunk_embedding_inputs, event_embedding_inputs
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sag_api.sag.octx_ids import ProducerIdMap
from sag_api.sag.octx_importer import extraction_model_metadata
from sag_api.sag.octx_vector_manifest import VectorExportManifest
from sag_api.sag.octx_vector_protocol import embedding_identity, exchange_input_hash

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SnapshotStats:
    counts: dict[str, int]
    vector_roles: frozenset[str] = frozenset()
    # Events left out because they have no Entity relation (see export_snapshot).
    skipped_events: int = 0


def _json_default(value: object) -> object:
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    raise TypeError(f"cannot serialize {type(value).__name__} to OCTX JSON")


def _write_jsonl(handle, record: dict[str, Any]) -> None:  # noqa: ANN001
    handle.write(
        json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=_json_default,
        )
        + "\n"
    )


def _slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", normalized).strip("-").casefold()
    return slug[:80] or "document"


_SENSITIVE_EXTRA_KEY_TOKENS = (
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "passwd",
    "credential",
    "authorization",
    "auth_header",
    "private_key",
    "access_key",
)


def is_sensitive_metadata_key(key: object) -> bool:
    """Identify credentials in OCTX and knowledge bundle metadata."""
    if not isinstance(key, str):
        return False
    lowered = key.casefold()
    return any(token in lowered for token in _SENSITIVE_EXTRA_KEY_TOKENS)


def _sanitize_extra(value: object) -> Any:
    if isinstance(value, dict):
        return {key: _sanitize_extra(item) for key, item in value.items() if not is_sensitive_metadata_key(key)}
    if isinstance(value, list):
        return [_sanitize_extra(item) for item in value]
    return value


def _octx_extra(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    sanitized = _sanitize_extra(value)
    return sanitized if isinstance(sanitized, dict) else None


def _event_export_title(title: str, extra_data: Any) -> str:
    """Restore a complete OCTX title when SAG stores only its display prefix."""
    extra = _octx_extra(extra_data) or {}
    octx = extra.get("octx")
    original = octx.get("original_title") if isinstance(octx, dict) else None
    return original if isinstance(original, str) and original.strip() else str(title)


async def export_snapshot(
    source: Any,
    documents: Sequence[Any],
    workspace: str | Path,
    *,
    selected_article_ids: Sequence[str] | None = None,
    producer_state_path: str | Path,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    vector_store: Any = None,
    embedding_client: Any = None,
    vector_identity: dict[str, Any] | None = None,
    on_progress: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
) -> SnapshotStats:
    """Stream one explicit source_config partition into an OCTX workspace.

    ``vector_identity`` is the historical embedding identity shared by the
    selected publications. It controls whether exported vector profiles are declared
    ``compatible`` or ``rebuild_required``. It is never derived from the current
    runtime configuration, and export never calls the embedding provider.

    Events without any Entity relation are not exported (OCTX cannot represent
    them); their number is reported as ``SnapshotStats.skipped_events``.
    """
    root = Path(workspace)
    if root.exists():
        raise FileExistsError(f"OCTX snapshot workspace already exists: {root}")
    knowledge = root / "knowledge"
    concepts = knowledge / "documents"
    data = root / "data"
    relations = root / "relations"
    concepts.mkdir(parents=True)
    data.mkdir()
    relations.mkdir()

    counts = {
        "documents": 0,
        "chunks": 0,
        "events": 0,
        "entities": 0,
        "chunk_events": 0,
        "event_entities": 0,
    }
    vector_manifest_path = root / ".octx-vector-export.sqlite3"
    if vector_identity is None and embedding_client is not None:
        vector_identity = embedding_identity(embedding_client)
    filenames = {
        str(document.sag_source_id): str(document.filename)
        for document in documents
        if getattr(document, "is_active", True) and getattr(document, "sag_source_id", None)
    }
    document_metadata = {
        str(document.sag_source_id): {
            "id": str(getattr(document, "id", "") or document.sag_source_id),
            "filename": str(document.filename),
            "content_type": str(getattr(document, "content_type", "") or "application/octet-stream"),
            "extraction_model": extraction_model_metadata(getattr(document, "extraction_model", None)),
        }
        for document in documents
        if getattr(document, "is_active", True) and getattr(document, "sag_source_id", None)
    }
    if session_factory is None:
        raise RuntimeError("0.8.2 无全局会话工厂:export_snapshot 必须注入 session_factory")
    sessions = session_factory
    source_config_id = str(source.sag_source_config_id)
    selected_ids = tuple(
        dict.fromkeys(
            str(value)
            for value in (selected_article_ids if selected_article_ids is not None else filenames.keys())
            if value
        )
    )
    if not selected_ids:
        raise ValueError("OCTX snapshot requires at least one selected Article")

    async def report(kind: str, completed: int, total: int, *, phase: str = "snapshot") -> None:
        if on_progress is not None:
            await on_progress(
                {
                    "phase": phase,
                    "kind": kind,
                    "completed": completed,
                    "total": total,
                }
            )

    with ProducerIdMap(producer_state_path) as ids, VectorExportManifest(vector_manifest_path) as vector_manifest:
        async with sessions() as session:
            view = PublishedPartition(session, source_config_id, selected_ids, linked_events_only=True)
            await view.validate()
            with (knowledge / "index.md").open("x", encoding="utf-8") as index:
                index.write('---\nokf_version: "1.0"\n---\n# ' + str(source.name) + "\n\n")
                async for article in view.rows("articles"):
                    document_id = ids.exchange_id(
                        "document", article["id"], extra_data=_octx_extra(article["extra_data"])
                    )
                    title = str(article["title"] or filenames.get(article["id"]) or "Document")
                    logical_name = f"{_slug(title)}-{document_id[-8:]}.md"
                    index.write(f"- [{title}](documents/{logical_name})\n")
                    body = str(article["content"] or "")
                    with (concepts / logical_name).open("x", encoding="utf-8") as output:
                        sag_metadata = document_metadata.get(article["id"], {})
                        filename = PurePosixPath(
                            str(sag_metadata.get("filename") or logical_name).replace("\\", "/")
                        ).name[:512]
                        content_type = str(sag_metadata.get("content_type") or "application/octet-stream")[:128]
                        output.write(
                            "---\n"
                            "octx:\n"
                            f"  document_id: {json.dumps(document_id, ensure_ascii=False)}\n"
                            "sag:\n"
                            f"  filename: {json.dumps(filename, ensure_ascii=False)}\n"
                            f"  content_type: {json.dumps(content_type, ensure_ascii=False)}\n"
                        )
                        if (model := sag_metadata.get("extraction_model")) is not None:
                            output.write(f"  extraction_model: {json.dumps(model, ensure_ascii=False)}\n")
                        output.write("---\n")
                        if not body.lstrip().startswith("#"):
                            output.write(f"# {title}\n\n")
                        output.write(body)
                        if body and not body.endswith("\n"):
                            output.write("\n")
                    counts["documents"] += 1
                    await report("documents", counts["documents"], len(selected_ids))

            chunk_total = await view.count("chunks")
            with (data / "chunks.jsonl").open("x", encoding="utf-8") as output:
                async for chunk in view.rows("chunks"):
                    if not chunk["article_id"]:
                        raise ValueError(f"OCTX export does not support unbound chunk: {chunk['id']}")
                    chunk_exchange_id = ids.exchange_id(
                        "chunk", chunk["id"], extra_data=_octx_extra(chunk["extra_data"])
                    )
                    record = {
                        "id": chunk_exchange_id,
                        "document_id": ids.exchange_id("document", chunk["article_id"]),
                        "ordinal": int(chunk["rank"]),
                        "text": str(chunk["content"] or chunk["raw_content"] or ""),
                    }
                    if chunk["heading"]:
                        record["heading"] = str(chunk["heading"])
                    _write_jsonl(output, record)
                    native = chunk_embedding_inputs(chunk["heading"], chunk["content"])
                    for role, text in zip(("chunk.heading", "chunk.content"), native, strict=True):
                        vector_manifest.add(
                            role,
                            str(chunk["id"]),
                            chunk_exchange_id,
                            exchange_input_hash(role, record, identity=vector_identity, original_input=text),
                        )
                    counts["chunks"] += 1
                    if counts["chunks"] % 100 == 0 or counts["chunks"] == chunk_total:
                        await report("chunks", counts["chunks"], chunk_total)

            # OCTX requires an entity relation for every exported event.
            skipped_events = await view.unlinked_event_count()
            if skipped_events:
                logger.warning(
                    "OCTX export skipped events without entity relations source_config=%s events=%d",
                    source_config_id,
                    skipped_events,
                )
            event_total = await view.count("events")
            relation_total = await view.count("event_entities")
            entity_total = await view.count("entities")

            with (data / "entities.jsonl").open("x", encoding="utf-8") as output:
                async for entity in view.rows("entities"):
                    entity_exchange_id = ids.exchange_id(
                        "entity", entity["id"], extra_data=_octx_extra(entity["extra_data"])
                    )
                    record = {
                        "id": entity_exchange_id,
                        "type": str(entity["type"]),
                        "name": str(entity["name"]),
                    }
                    if entity["description"]:
                        record["description"] = str(entity["description"])
                    _write_jsonl(output, record)
                    vector_manifest.add(
                        "entity.name",
                        str(entity["id"]),
                        entity_exchange_id,
                        exchange_input_hash("entity.name", record, identity=vector_identity),
                    )
                    counts["entities"] += 1
                    if counts["entities"] % 100 == 0 or counts["entities"] == entity_total:
                        await report("entities", counts["entities"], entity_total)

            with (
                (data / "events.jsonl").open("x", encoding="utf-8") as event_output,
                (relations / "chunk-events.jsonl").open("x", encoding="utf-8") as relation_output,
            ):
                async for event in view.rows("events", peers=True):
                    event_id = ids.exchange_id("event", event["id"], extra_data=_octx_extra(event["extra_data"]))
                    record = {
                        "id": event_id,
                        "title": _event_export_title(event["title"], event["extra_data"]),
                        "content": str(event["content"] or event["summary"] or event["title"]).strip(),
                    }
                    optional = {
                        "summary": event["summary"],
                        "keywords": event["keywords"],
                        "category": event["category"],
                        "start_time": event["start_time"],
                        "end_time": event["end_time"],
                    }
                    record.update({key: value for key, value in optional.items() if value})
                    if event["parent_id"] is not None:
                        record["parent_id"] = ids.exchange_id(
                            "event",
                            event["parent_id"],
                            extra_data=_octx_extra(event["parent_extra_data"]),
                        )
                        record["level"] = int(event["level"])
                    _write_jsonl(event_output, record)
                    native = event_embedding_inputs(event["title"], event["content"])
                    for role, text in zip(("event.title", "event.content"), native, strict=True):
                        vector_manifest.add(
                            role,
                            str(event["id"]),
                            event_id,
                            exchange_input_hash(role, record, identity=vector_identity, original_input=text),
                        )
                    counts["events"] += 1
                    if counts["events"] % 100 == 0 or counts["events"] == event_total:
                        await report("events", counts["events"], event_total)

                    if not event["chunk_id"]:
                        raise ValueError(f"OCTX event has no chunk relation: {event['id']}")
                    _write_jsonl(
                        relation_output,
                        {
                            "chunk_id": ids.exchange_id("chunk", event["chunk_id"]),
                            "event_id": event_id,
                        },
                    )
                    counts["chunk_events"] += 1

            with (relations / "event-entities.jsonl").open("x", encoding="utf-8") as output:
                async for relation in view.rows("event_entities"):
                    event_exchange_id = ids.exchange_id("event", relation["event_id"])
                    entity_exchange_id = ids.exchange_id("entity", relation["entity_id"])
                    record = {
                        "event_id": event_exchange_id,
                        "entity_id": entity_exchange_id,
                        "weight": relation["weight"],
                    }
                    if relation["description"]:
                        record["description"] = str(relation["description"])
                    _write_jsonl(output, record)
                    relation_exchange_id = f"event_entity:{event_exchange_id}:{entity_exchange_id}"
                    vector_manifest.add(
                        "event_entity.relation",
                        str(relation["id"]),
                        relation_exchange_id,
                        exchange_input_hash("event_entity.relation", record, identity=vector_identity),
                    )
                    counts["event_entities"] += 1
                    if counts["event_entities"] % 100 == 0 or counts["event_entities"] == relation_total:
                        await report("event_entities", counts["event_entities"], relation_total)

    vector_roles: set[str] = set()
    try:
        if vector_store is not None:
            from sag_api.sag.octx_vector_protocol import write_existing_vector_payload

            vector_roles = await write_existing_vector_payload(
                root,
                vector_store,
                embedding_client,
                vector_identity=vector_identity,
                manifest_path=vector_manifest_path,
                routing=source_config_id,
                on_progress=on_progress,
            )
    finally:
        vector_manifest_path.unlink(missing_ok=True)
    await report("complete", sum(counts.values()), sum(counts.values()), phase="snapshot_complete")
    return SnapshotStats(counts=counts, vector_roles=frozenset(vector_roles), skipped_events=skipped_events)
