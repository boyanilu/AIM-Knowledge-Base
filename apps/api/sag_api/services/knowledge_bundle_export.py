from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import unicodedata
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import settings
from sag_api.core.errors import ConflictError, NotFoundError, ValidationError
from sag_api.db.models import Document, Job, OctxTransfer, Source
from sag_api.db.models.octx import transition_transfer
from sag_api.enums import (
    DocumentStatus,
    JobType,
    OctxTransferDirection,
    OctxTransferStatus,
)
from sag_api.octx.runner import BuildPackageRequest
from sag_api.octx.storage import FileSignature, StoredUpload
from sag_api.parsing.mineru_artifacts import assets_dir_for
from sag_api.sag.octx_importer import extraction_model_metadata
from sag_api.sag.octx_snapshot import export_snapshot
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.services.octx_checkpoint import merge_checkpoint
from sag_api.services.octx_transfer_common import _create_job

if TYPE_CHECKING:
    from sag_api.jobs import JobQueue
    from sag_api.octx.runner import OctxRunner

logger = logging.getLogger(__name__)

BUNDLE_FORMAT = "knowledge-bundle"
BUNDLE_VERSION = "1.0"
TRANSFER_KIND = "knowledge_bundle"
ARTIFACT_PREFIX = "knowledge-bundles/artifacts/"
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]*$")
_SENSITIVE_KEY_TOKENS = (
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


def is_knowledge_bundle_transfer(transfer: OctxTransfer) -> bool:
    return (transfer.checkpoint or {}).get("transfer_kind") == TRANSFER_KIND


def sanitize_config(value: Any) -> Any:
    if isinstance(value, dict):
        sanitized = {}
        for key, item in value.items():
            if not isinstance(key, str):
                continue
            lowered = key.casefold()
            if lowered == "authority" or any(token in lowered for token in _SENSITIVE_KEY_TOKENS):
                continue
            sanitized[key] = sanitize_config(item)
        return sanitized
    if isinstance(value, list):
        return [sanitize_config(item) for item in value]
    return value


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_json_default)


def _json_default(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"cannot serialize {type(value).__name__} to knowledge bundle JSON")


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json(value) + "\n", encoding="utf-8")


def long_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with long_path(path).open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def bundle_files(root: Path) -> list[tuple[Path, str]]:
    """List staged bundle files with their archive-relative POSIX names.

    Walking through :func:`long_path` keeps staging paths readable when the data directory plus the
    bundle layout exceeds the Windows ``MAX_PATH`` limit.
    """
    walk_root = long_path(root)
    return [
        (path, path.relative_to(walk_root).as_posix())
        for path in sorted(walk_root.rglob("*"))
        if path.is_file()
    ]


def _slug(value: str, source_id: str, used: set[str]) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    stem = re.sub(r"[^a-zA-Z0-9]+", "-", normalized).strip("-").casefold()[:32]
    candidate = stem or "source"
    if candidate in used:
        candidate = f"{candidate}-{source_id[:8]}"
    suffix = 2
    base = candidate
    while candidate in used:
        candidate = f"{base}-{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


class KnowledgeBundleStorage:
    def __init__(self, root: Path, *, max_upload_bytes: int) -> None:
        self.root = root.resolve()
        self.max_upload_bytes = max_upload_bytes
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    @staticmethod
    def _component(value: str) -> str:
        if value in {"", ".", ".."} or not _SAFE_COMPONENT.fullmatch(value):
            raise ValueError("invalid knowledge bundle path component")
        return value

    def staging_dir(self, transfer_id: str) -> Path:
        return self.root / "staging" / self._component(transfer_id)

    def resolve_key(self, key: str) -> Path:
        logical = PurePosixPath(key)
        if logical.is_absolute() or not logical.parts or any(part in {"", ".", ".."} for part in logical.parts):
            raise ValueError("invalid knowledge bundle artifact key")
        target = (self.root / Path(*logical.parts)).resolve()
        if target != self.root and self.root not in target.parents:
            raise ValueError("invalid knowledge bundle artifact key")
        return target

    async def stream_upload(self, upload: UploadFile, transfer_id: str) -> StoredUpload:
        directory = self.staging_dir(transfer_id)
        directory.mkdir(parents=True, exist_ok=False, mode=0o700)
        partial = directory / "input.partial"
        final = directory / "input.zip"
        digest = hashlib.sha256()
        size = 0
        try:
            descriptor = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                while chunk := await upload.read(1024 * 1024):
                    size += len(chunk)
                    if size > self.max_upload_bytes:
                        raise ValueError("knowledge bundle upload limit exceeded")
                    digest.update(chunk)
                    stream.write(chunk)
                stream.flush()
                os.fsync(stream.fileno())
            if size == 0:
                raise ValueError("knowledge bundle upload is empty")
            os.replace(partial, final)
            final.chmod(0o400)
            signature = FileSignature.from_path(final)
            return StoredUpload(
                path=final,
                key=f"staging/{self._component(transfer_id)}/input.zip",
                sha256=digest.hexdigest(),
                size_bytes=size,
                signature=signature,
            )
        except BaseException:
            partial.unlink(missing_ok=True)
            final.unlink(missing_ok=True)
            try:
                directory.rmdir()
            except OSError:
                pass
            raise

    def publish_artifact(self, temporary: Path, transfer_id: str) -> str:
        filename = f"knowledge-bundle-{self._component(transfer_id)}.zip"
        key = f"{ARTIFACT_PREFIX}{self._component(transfer_id)}/{filename}"
        target = self.resolve_key(key)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(temporary, target)
        target.chmod(0o400)
        return key


def default_knowledge_bundle_storage() -> KnowledgeBundleStorage:
    return KnowledgeBundleStorage(
        Path(settings.effective_data_dir).expanduser().resolve() / "octx",
        max_upload_bytes=settings.octx_max_upload_mb * 1024 * 1024,
    )


def stored_upload(transfer: OctxTransfer, storage: KnowledgeBundleStorage) -> StoredUpload:
    if not transfer.staging_key or not transfer.upload_sha256 or not transfer.input_signature:
        raise ValidationError("knowledge bundle transfer has no immutable staged upload")
    signature = dict(transfer.input_signature)
    return StoredUpload(
        path=storage.resolve_key(transfer.staging_key),
        key=transfer.staging_key,
        sha256=transfer.upload_sha256,
        size_bytes=int(signature["size"]),
        signature=FileSignature(
            device=int(signature["device"]),
            inode=int(signature["inode"]),
            size=int(signature["size"]),
            modified_ns=int(signature["modified_ns"]),
        ),
    )


async def _selected_sources(
    session: AsyncSession,
    *,
    source_ids: list[str] | None,
    all_sources: bool,
) -> list[Source]:
    if all_sources:
        return list(
            (
                await session.scalars(
                    select(Source).where(Source.is_deleting.is_(False)).order_by(Source.created_at, Source.id)
                )
            ).all()
        )
    ordered = list(dict.fromkeys(source_ids or []))
    if not ordered:
        raise ValidationError("select source_ids or all_sources")
    sources = list((await session.scalars(select(Source).where(Source.id.in_(ordered)))).all())
    by_id = {source.id: source for source in sources}
    missing = [source_id for source_id in ordered if source_id not in by_id or by_id[source_id].is_deleting]
    if missing:
        raise NotFoundError("source not found: " + ", ".join(missing))
    return [by_id[source_id] for source_id in ordered]


async def _ready_documents(session: AsyncSession, source_id: str) -> list[Document]:
    return list(
        (
            await session.scalars(
                select(Document)
                .where(
                    Document.source_id == source_id,
                    Document.is_active.is_(True),
                    Document.status == DocumentStatus.READY,
                    Document.sag_source_id.is_not(None),
                )
                .order_by(Document.created_at, Document.id)
            )
        ).all()
    )


async def create_export_transfer(
    session: AsyncSession,
    *,
    source_ids: list[str] | None,
    all_sources: bool,
    include_originals: bool,
    include_vectors: bool,
    job_queue: JobQueue,
    requested_by_user_id: str | None = None,
) -> OctxTransfer:
    candidates = await _selected_sources(session, source_ids=source_ids, all_sources=all_sources)
    used_slugs: set[str] = set()
    selected: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for source in candidates:
        documents = await _ready_documents(session, source.id)
        if not documents:
            skipped.append({"source_id": source.id, "name": source.name, "reason": "no_ready_documents"})
            continue
        selected.append(
            {
                "source_id": source.id,
                "slug": _slug(source.name, source.id, used_slugs),
                "document_ids": [document.id for document in documents],
                "article_ids": [str(document.sag_source_id) for document in documents],
            }
        )
    if not selected:
        raise ConflictError("no sources with READY documents are available for export")
    transfer = OctxTransfer(
        direction=OctxTransferDirection.EXPORT,
        status=OctxTransferStatus.QUEUED,
        progress=0.0,
        target_source_id=selected[0]["source_id"] if len(selected) == 1 else None,
        checkpoint={
            "transfer_kind": TRANSFER_KIND,
            "sources": selected,
            "skipped_sources": skipped,
            "include_originals": include_originals,
            "include_vectors": include_vectors,
            **({"requested_by_user_id": requested_by_user_id} if requested_by_user_id else {}),
        },
        expires_at=datetime.now(UTC) + timedelta(hours=settings.octx_transfer_ttl_hours),
    )
    session.add(transfer)
    await session.flush()
    job = await _create_job(
        session,
        transfer,
        JobType.OCTX_EXPORT,
        source_id=transfer.target_source_id,
    )
    await session.commit()
    await session.refresh(transfer)
    await job_queue.enqueue(job.id)
    return transfer


def _embedding_profile(
    source: Source,
    documents: list[Document],
    *,
    allow_config_fallback: bool = False,
) -> dict[str, Any] | None:
    config = source.config if isinstance(source.config, dict) else {}
    candidates = [config.get("octx_vector_identity"), *(document.vector_identity for document in documents)]
    identity = next(
        (
            item
            for item in candidates
            if isinstance(item, dict)
            and item.get("provider")
            and item.get("model")
            and item.get("dimensions")
            and item.get("model_fingerprint")
        ),
        None,
    )
    if identity is None and allow_config_fallback:
        identity = configured_embedding_identity(settings)
    if not isinstance(identity, dict):
        return None
    return {
        key: identity[key]
        for key in ("provider", "model", "dimensions", "model_fingerprint", "dtype", "normalized")
        if identity.get(key) is not None
    }


def _snapshot_document_id(article_id: str, mappings: dict[str, Any]) -> str:
    mapped = mappings.get(f"document:{article_id}")
    if isinstance(mapped, str) and mapped:
        return mapped
    try:
        parsed = uuid.UUID(article_id)
    except ValueError:
        return ""
    if parsed.version == 7:
        return str(parsed)
    if parsed.version == 4:
        value = str(parsed)
        return value[:14] + "7" + value[15:]
    return ""


def _document_metadata(document: Document, snapshot_document_id: str) -> dict[str, Any]:
    return {
        "id": document.id,
        "snapshot_document_id": snapshot_document_id,
        "filename": document.filename,
        "content_type": document.content_type,
        "size_bytes": document.size_bytes,
        "status": DocumentStatus.READY.value,
        "chunk_count": document.chunk_count,
        "event_count": document.event_count,
        "progress": 100,
        "token_usage": document.token_usage,
        "extraction_model": extraction_model_metadata(document.extraction_model),
        "vector_identity": _embedding_profile_from_document(document),
        "parser_provider": document.parser_provider,
        "mineru_provider": document.mineru_provider,
        "mineru_model": document.mineru_model,
        "parser_status": document.parser_status,
        "fallback_from": document.fallback_from,
        "fallback_reason": document.fallback_reason,
        "created_at": document.created_at.isoformat(),
        "updated_at": document.updated_at.isoformat(),
    }


def _embedding_profile_from_document(document: Document) -> dict[str, Any] | None:
    identity = document.vector_identity
    if not isinstance(identity, dict):
        return None
    return {
        key: identity[key]
        for key in ("provider", "model", "dimensions", "model_fingerprint", "dtype", "normalized")
        if identity.get(key) is not None
    } or None


def _safe_source_file(path: Path, source_root: Path) -> Path | None:
    try:
        resolved = path.resolve()
        root = source_root.resolve()
        if resolved == root or root not in resolved.parents or not resolved.is_file():
            return None
        return resolved
    except OSError:
        return None


def _copy_originals(
    documents: list[Document],
    jobs: list[Job],
    *,
    source_root: Path,
    destination: Path,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    originals: dict[str, dict[str, Any]] = {}
    warnings: list[dict[str, Any]] = []
    jobs_by_document: dict[str, list[Job]] = {}
    for job in jobs:
        if job.document_id:
            jobs_by_document.setdefault(job.document_id, []).append(job)
    for document in documents:
        raw = _safe_source_file(Path(document.storage_path), source_root)
        if raw is None:
            warnings.append({"document_id": document.id, "code": "original_missing"})
            continue
        relative_original = PurePosixPath("raw") / f"{document.id}{raw.suffix[:10]}"
        target = long_path(destination / Path(*relative_original.parts))
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(raw, target)
        record: dict[str, Any] = {
            "path": relative_original.as_posix(),
            "sha256": file_sha256(target),
            "size_bytes": target.stat().st_size,
        }
        candidates = sorted(jobs_by_document.get(document.id, []), key=lambda job: job.created_at, reverse=True)
        for job in candidates:
            payload = job.payload or {}
            request = payload.get("process_request") or {}
            operation_id = (request.get("context") or {}).get("operation_id")
            parsed_value = (payload.get("parsed_artifact") or {}).get("path")
            if operation_id != document.published_operation_id or not isinstance(parsed_value, str):
                continue
            parsed = _safe_source_file(Path(parsed_value), source_root)
            if parsed is None or parsed.parent != raw.parent:
                continue
            parsed_relative = PurePosixPath("parsed") / f"{document.id}{parsed.suffix[:10]}"
            parsed_target = long_path(destination / Path(*parsed_relative.parts))
            parsed_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(parsed, parsed_target)
            record["parser_artifact"] = {"path": parsed_relative.as_posix(), "filename": parsed.name}
            assets = Path(assets_dir_for(str(parsed)))
            if assets.is_dir():
                assets_relative = PurePosixPath("assets") / document.id
                assets_target = long_path(destination / Path(*assets_relative.parts))
                shutil.copytree(assets, assets_target)
                record["parser_artifact"]["assets_path"] = assets_relative.as_posix()
                record["parser_artifact"]["assets_filename"] = assets.name
            break
        originals[document.id] = record
    return originals, warnings


def _snapshot_progress_callback(
    *,
    transfer: OctxTransfer,
    session: AsyncSession,
    source_id: str,
    index: int,
    source_count: int,
):
    state = {"value": float(transfer.progress or 0)}

    async def save_progress(detail: dict[str, Any]) -> None:
        completed = int(detail.get("completed") or 0)
        total = max(1, int(detail.get("total") or 0))
        fraction = 1.0 if detail.get("phase") == "snapshot_complete" else min(1.0, completed / total)
        value = max(state["value"], 0.02 + 0.23 * (index + fraction) / source_count)
        state["value"] = value
        transfer.progress = round(value, 3)
        merge_checkpoint(transfer, progress_detail={**detail, "source_id": source_id})
        await session.commit()

    return save_progress


async def execute_export(
    session: AsyncSession,
    transfer: OctxTransfer,
    *,
    storage: KnowledgeBundleStorage,
    runner: OctxRunner,
    engine_manager: Any,
    upload_dir: str | Path | None = None,
    attempt: int = 1,
) -> OctxTransfer:
    if not is_knowledge_bundle_transfer(transfer) or transfer.direction is not OctxTransferDirection.EXPORT:
        raise ValidationError("not a knowledge bundle export transfer")
    if transfer.status is not OctxTransferStatus.QUEUED:
        raise ValidationError("knowledge bundle export transfer is not queued")
    checkpoint = dict(transfer.checkpoint or {})
    selections = list(checkpoint.get("sources") or [])
    include_vectors = bool(checkpoint.get("include_vectors", True))
    include_originals = bool(checkpoint.get("include_originals", True))
    transition_transfer(transfer, OctxTransferStatus.EXPORTING)
    transfer.progress = 0.02
    merge_checkpoint(
        transfer, progress_detail={"phase": "snapshot", "completed_sources": 0, "total_sources": len(selections)}
    )
    await session.commit()

    attempt_dir = storage.staging_dir(transfer.id) / f"export-{max(1, attempt)}"
    attempt_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    snapshots = attempt_dir / "snapshots"
    snapshots.mkdir(mode=0o700)
    bundle_root = attempt_dir / "bundle"
    bundle_root.mkdir(mode=0o700)
    metadata_sources: list[dict[str, Any]] = []
    profile_sources: list[dict[str, Any]] = []
    manifest_sources: list[dict[str, Any]] = []
    warnings = list(transfer.warnings or [])
    total_counts: dict[str, int] = {}
    upload_root = Path(upload_dir or settings.upload_dir)

    for index, selection in enumerate(selections):
        source = await session.get(Source, selection["source_id"])
        if source is None or source.is_deleting:
            raise ConflictError("an export source is no longer available")
        documents = await _ready_documents(session, source.id)
        by_id = {document.id: document for document in documents}
        expected_ids = list(selection["document_ids"])
        if list(by_id) != expected_ids or [str(by_id[item].sag_source_id) for item in expected_ids] != list(
            selection["article_ids"]
        ):
            raise ConflictError("READY document selection changed after export was queued")
        selected_documents = [by_id[item] for item in expected_ids]
        source_root = upload_root / source.id
        vector_store = None
        if include_vectors:
            try:
                vector_store = await engine_manager._vector_store(source.sag_source_config_id, source)
            except Exception:
                logger.warning("knowledge bundle vector storage unavailable source=%s", source.id, exc_info=True)
                warnings.append({"source_id": source.id, "code": "vectors_unavailable"})
        session_factory = await engine_manager.get_sag_session_factory(source.sag_source_config_id, source)
        producer_state = snapshots / f"{source.id}.json"
        snapshot_workspace = snapshots / source.id
        save_progress = _snapshot_progress_callback(
            transfer=transfer,
            session=session,
            source_id=source.id,
            index=index,
            source_count=len(selections),
        )

        async with engine_manager.maintenance(source.sag_source_config_id, source=source):
            stats = await export_snapshot(
                source,
                selected_documents,
                snapshot_workspace,
                selected_article_ids=list(selection["article_ids"]),
                producer_state_path=producer_state,
                session_factory=session_factory,
                vector_store=vector_store,
                embedding_client=None,
                vector_identity=_embedding_profile(source, selected_documents) if include_vectors else None,
                on_progress=save_progress,
            )
        knowledge_path = bundle_root / "sources" / selection["slug"] / "knowledge.octx"
        await runner.build_package(
            BuildPackageRequest(
                workspace=snapshot_workspace,
                output=knowledge_path,
                name=source.name,
                version="1.0.0",
                capabilities={
                    "sag-structured": "0.1",
                    **({"vectors": "0.1"} if stats.vector_roles else {}),
                },
            )
        )
        producer = (
            json.loads(producer_state.read_text(encoding="utf-8")) if producer_state.is_file() else {"mappings": {}}
        )
        mappings = producer.get("mappings") if isinstance(producer, dict) else {}
        document_models = [
            _document_metadata(
                document,
                _snapshot_document_id(str(document.sag_source_id), mappings or {}),
            )
            for document in selected_documents
        ]
        if any(not item["snapshot_document_id"] for item in document_models):
            raise ValidationError("snapshot document identity mapping is incomplete")
        originals: dict[str, dict[str, Any]] = {}
        if include_originals:
            jobs = list((await session.scalars(select(Job).where(Job.document_id.in_(expected_ids)))).all())
            originals, original_warnings = _copy_originals(
                selected_documents,
                jobs,
                source_root=source_root,
                destination=bundle_root / "sources" / selection["slug"],
            )
            warnings.extend(original_warnings)
        for item in document_models:
            if original := originals.get(item["id"]):
                item["original"] = original
        source_finish_progress = 0.25 + 0.25 * (index + 1) / len(selections)
        transfer.progress = round(source_finish_progress, 3)
        merge_checkpoint(
            transfer,
            progress_detail={
                "phase": "originals_complete",
                "source_id": source.id,
                "completed_sources": index + 1,
                "total_sources": len(selections),
            },
        )
        await session.commit()
        metadata_sources.append(
            {
                "id": source.id,
                "slug": selection["slug"],
                "name": source.name,
                "description": source.description,
                "source_type": source.source_type.value,
                "connector_kind": source.connector_kind.value,
                "config": sanitize_config(source.config),
                "created_at": source.created_at.isoformat(),
                "updated_at": source.updated_at.isoformat(),
                "documents": document_models,
            }
        )
        extraction_models = list(
            {
                _json(item["extraction_model"]): item["extraction_model"]
                for item in document_models
                if item["extraction_model"] is not None
            }.values()
        )
        profile_sources.append(
            {
                "source_id": source.id,
                "extraction_model": extraction_models[0] if len(extraction_models) == 1 else None,
                "extraction_models": extraction_models,
                "embedding_model": _embedding_profile(source, selected_documents, allow_config_fallback=True),
                "vectors_included": bool(stats.vector_roles),
                "vector_roles": sorted(stats.vector_roles),
            }
        )
        counts = dict(stats.counts)
        for kind, count in counts.items():
            total_counts[kind] = total_counts.get(kind, 0) + int(count)
        manifest_sources.append(
            {
                "source_id": source.id,
                "slug": selection["slug"],
                "knowledge_path": f"sources/{selection['slug']}/knowledge.octx",
                "knowledge_sha256": "sha256:" + file_sha256(knowledge_path),
                "counts": counts,
                "originals_included": include_originals,
            }
        )

    _write_json(bundle_root / "metadata.json", {"version": BUNDLE_VERSION, "sources": metadata_sources})
    _write_json(bundle_root / "model-profiles.json", {"version": BUNDLE_VERSION, "sources": profile_sources})
    files = []
    for path, relative in bundle_files(bundle_root):
        if path.name != "bundle-manifest.json":
            files.append(
                {
                    "path": relative,
                    "sha256": file_sha256(path),
                    "size_bytes": path.stat().st_size,
                }
            )
    manifest = {
        "format": BUNDLE_FORMAT,
        "format_version": BUNDLE_VERSION,
        "created_at": datetime.now(UTC),
        "include_originals": include_originals,
        "include_vectors": include_vectors,
        "sources": manifest_sources,
        "counts": total_counts,
        "files": files,
    }
    _write_json(bundle_root / "bundle-manifest.json", manifest)
    transition_transfer(transfer, OctxTransferStatus.PACKAGING)
    transfer.progress = 0.50
    merge_checkpoint(transfer, progress_detail={"phase": "packaging"}, record_counts=total_counts)
    await session.commit()

    temporary = attempt_dir / f"knowledge-bundle-{transfer.id}.zip"
    all_files = bundle_files(bundle_root)
    total_bytes = max(1, sum(path.stat().st_size for path, _relative in all_files))
    written_bytes = 0
    last_reported = 0.50

    with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path, relative in all_files:
            archive.write(path, relative)
            written_bytes += path.stat().st_size
            current_progress = 0.50 + 0.40 * (written_bytes / total_bytes)
            if current_progress - last_reported >= 0.02 or written_bytes == total_bytes:
                transfer.progress = round(current_progress, 3)
                last_reported = current_progress
                merge_checkpoint(
                    transfer,
                    progress_detail={
                        "phase": "packaging",
                        "written_bytes": written_bytes,
                        "total_bytes": total_bytes,
                        "file_count": len(all_files),
                    },
                )
                await session.commit()

    transfer.progress = 0.94
    merge_checkpoint(transfer, progress_detail={"phase": "hashing"})
    await session.commit()

    digest = "sha256:" + file_sha256(temporary)
    transfer.artifact_key = storage.publish_artifact(temporary, transfer.id)
    transfer.package_digest = digest
    transfer.package_version = BUNDLE_VERSION
    transfer.validation_report = {
        "valid": True,
        "format": BUNDLE_FORMAT,
        "format_version": BUNDLE_VERSION,
        "source_count": len(selections),
        "file_count": len(files),
    }
    transfer.warnings = warnings
    transfer.progress = 1.0
    merge_checkpoint(
        transfer,
        record_counts=total_counts,
        bundle_metadata={"sources": metadata_sources},
        progress_detail={"phase": "complete", "completed_sources": len(selections), "total_sources": len(selections)},
    )
    transition_transfer(transfer, OctxTransferStatus.READY)
    await session.commit()
    await session.refresh(transfer)
    return transfer
