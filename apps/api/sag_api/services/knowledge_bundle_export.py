from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import unicodedata
import uuid
import zipfile
from collections.abc import Coroutine, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, BinaryIO, TypeVar
from urllib.parse import parse_qsl, urlsplit

from fastapi import UploadFile
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.async_io import finish_io
from sag_api.core.config import settings
from sag_api.core.errors import (
    ConflictError,
    ForbiddenError,
    IncompleteImageIndexError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from sag_api.core.paths import long_path, resolved_path, source_location, storage_id
from sag_api.db.models import Document, Job, OctxTransfer, Source
from sag_api.enums import (
    DocumentStatus,
    JobType,
    OctxTransferDirection,
    OctxTransferStatus,
)
from sag_api.octx.runner import BuildPackageRequest
from sag_api.octx.storage import FileSignature, StoredUpload
from sag_api.parsing.document_paths import is_parsed_only, is_publication_directory
from sag_api.parsing.mineru_artifacts import assets_dir_for
from sag_api.sag.bundle_image_vectors import export_images
from sag_api.sag.octx_importer import extraction_model_metadata
from sag_api.sag.octx_snapshot import export_snapshot, is_sensitive_metadata_key
from sag_api.sag.octx_vector_protocol import (
    INPUT_FIELDS,
    configured_embedding_identity,
    export_vector_identity,
    shared_vector_identity,
)
from sag_api.services.deletion_cleanup import remove_path_strict
from sag_api.services.octx_checkpoint import merge_checkpoint
from sag_api.services.octx_gc_service import remove_transfer_staging
from sag_api.services.octx_transfer_common import _create_job, _ensure_transfer_active, _export_progress
from sag_api.services.source_version_files import markdown_image_files

if TYPE_CHECKING:
    from sag_api.jobs import JobQueue
    from sag_api.octx.runner import OctxRunner

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

BUNDLE_FORMAT = "knowledge-bundle"
BUNDLE_VERSION = "1.0"
TRANSFER_KIND = "knowledge_bundle"
ARTIFACT_PREFIX = "knowledge-bundles/artifacts/"
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]*$")


def is_knowledge_bundle_transfer(transfer: OctxTransfer) -> bool:
    return (transfer.checkpoint or {}).get("transfer_kind") == TRANSFER_KIND


def artifact_key_for(transfer_id: str) -> str:
    return f"{ARTIFACT_PREFIX}{transfer_id}/knowledge-bundle-{transfer_id}.zip"


def _private_key(key: str) -> bool:
    name = key.casefold().replace("-", "_")
    return is_sensitive_metadata_key(name) or name in {
        "authority", "auth", "cookie", "set_cookie", "accesskey", "privatekey", "authheader",
        "data_dir", "upload_dir", "storage_path", "database_url",
    }


def _portable_web_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value.strip())
    except ValueError:
        return False
    if url.scheme not in ("http", "https") or not url.netloc or url.username is not None:
        return False
    return not any(
        _private_key(key) or key.casefold() in {"key", "signature", "sig", "x-amz-signature", "x-goog-signature"}
        for field in (url.query, url.fragment) for key, _ in parse_qsl(field)
    )


def sanitize_config(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: sanitize_config(item) for key, item in value.items()
            if isinstance(key, str) and not _private_key(key)
        }
    if isinstance(value, list):
        return [sanitize_config(item) for item in value]
    return value


def portable_source_config(value: Any) -> dict[str, Any]:
    """Keep source metadata portable across stores, including pre-upgrade ZIPs."""
    config = sanitize_config(value) if isinstance(value, dict) else {}
    # Only the language override travels. The destination controls all storage.
    engine = config.pop("engine", None)
    if isinstance(engine, dict) and engine.get("language") in ("en", "zh"):
        config["engine"] = {"language": engine["language"]}
    # The web connector accepts lists and comma/newline-separated URL strings.
    for key in ("url", "urls"):
        raw = config.pop(key, None)
        urls = re.split(r"[,\n]", raw) if isinstance(raw, str) else raw
        if not isinstance(urls, list):
            continue
        safe = [url for url in urls if _portable_web_url(url)]
        if safe == urls:
            config[key] = raw
        elif safe:
            config[key] = "\n".join(safe) if isinstance(raw, str) else safe
    return config


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=_json_default)


def _json_default(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"cannot serialize {type(value).__name__} to knowledge bundle JSON")


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json(value) + "\n", encoding="utf-8")


def _file_blocks(stream: BinaryIO, stop: threading.Event | None) -> Iterator[bytes]:
    while stop is None or not stop.is_set():
        block = stream.read(1024 * 1024)
        if not block:
            return
        # Cancellation may have arrived during a slow read. Avoid starting
        # another write or hash update in that case.
        if stop is not None and stop.is_set():
            break
        yield block
    raise ConflictError("export cancelled during file I/O")


def file_sha256(path: Path, *, stop: threading.Event | None = None) -> str:
    digest = hashlib.sha256()
    with long_path(path).open("rb") as stream:
        for block in _file_blocks(stream, stop):
            digest.update(block)
    return digest.hexdigest()


def _copy_bundle_file(
    source: Path, target: Path, *, stop: threading.Event | None, checksum: bool = False,
) -> str | None:
    digest = hashlib.sha256() if checksum else None
    with long_path(source).open("rb") as stream, long_path(target).open("xb") as output:
        for block in _file_blocks(stream, stop):
            output.write(block)
            if digest is not None:
                digest.update(block)
    return digest.hexdigest() if digest is not None else None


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


def _manifest_files(
    root: Path, stop: threading.Event, attachment_names: dict[Path, str],
) -> tuple[list[tuple[Path, str]], list[dict[str, Any]]]:
    # A case-insensitive staging directory can merge Figures/ and figures/.
    # Preserve each reference in both the manifest and the ZIP for Linux readers.
    paths = [(path, attachment_names.get(path, name)) for path, name in bundle_files(root)]
    files = [
        {"path": relative, "sha256": file_sha256(path, stop=stop), "size_bytes": path.stat().st_size}
        for path, relative in paths if path.name != "bundle-manifest.json"
    ]
    return paths, files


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

    def artifact_path(self, transfer_id: str) -> Path:
        key = artifact_key_for(self._component(transfer_id))
        target = self.resolve_key(key)
        if target != self.root / key or target.is_dir():
            raise ValueError("unexpected knowledge bundle artifact path")
        return target

    def publish_artifact(self, temporary: Path, transfer_id: str) -> str:
        target = self.artifact_path(transfer_id)
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary.chmod(0o400)
        # The caller owns the publication transaction. Windows cannot replace
        # an uncommitted read-only ZIP left by a previous attempt.
        if os.name == "nt" and target.is_file():
            remove_path_strict(long_path(target))
        os.replace(temporary, target)
        return artifact_key_for(transfer_id)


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
    query = select(Source).execution_options(populate_existing=True)
    if all_sources:
        query = query.where(Source.is_deleting.is_(False)).order_by(Source.created_at, Source.id)
        return list((await session.scalars(query)).all())
    ordered = list(dict.fromkeys(source_ids or []))
    if not ordered:
        raise ValidationError("select source_ids or all_sources")
    sources = list((await session.scalars(query.where(Source.id.in_(ordered)))).all())
    by_id = {source.id: source for source in sources}
    missing = [source_id for source_id in ordered if source_id not in by_id or by_id[source_id].is_deleting]
    if missing:
        raise NotFoundError("source not found: " + ", ".join(missing))
    return [by_id[source_id] for source_id in ordered]


async def _export_documents(session: AsyncSession, source: Source) -> tuple[list[Document], list[str]]:
    # Take one inventory so a document can't move between a readiness query and
    # a separate image check. Other unfinished uploads remain out of scope.
    documents = await session.scalars(
        select(Document)
        .where(
            Document.source_id == source.id,
            Document.is_active.is_(True),
            Document.sag_source_id.is_not(None),
            or_(Document.status == DocumentStatus.READY, Document.has_incomplete_image_index),
        )
        .order_by(Document.created_at, Document.id)
        .execution_options(populate_existing=True)
    )
    ready, pending_images = [], []
    for document in documents:
        if document.status == DocumentStatus.READY:
            ready.append(document)
        else:
            # The inventory includes only READY rows and incomplete image publications.
            pending_images.append(f"{source.name} / {document.filename}")
    return ready, pending_images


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
    pending_images: list[str] = []
    for source in candidates:
        documents, pending = await _export_documents(session, source)
        pending_images.extend(pending)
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
    if pending_images:
        raise IncompleteImageIndexError("、".join(pending_images))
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


async def cancel_export_transfer(
    session: AsyncSession, transfer: OctxTransfer, *, user_id: str
) -> OctxTransfer:
    if not is_knowledge_bundle_transfer(transfer) or transfer.direction is not OctxTransferDirection.EXPORT:
        raise NotFoundError("knowledge bundle export not found")
    owner = transfer.checkpoint.get("requested_by_user_id")
    if owner and owner != user_id:
        raise ForbiddenError("only the requester can cancel this export")
    await session.execute(
        update(OctxTransfer)
        .where(
            OctxTransfer.id == transfer.id,
            OctxTransfer.status.in_([
                OctxTransferStatus.QUEUED, OctxTransferStatus.EXPORTING, OctxTransferStatus.PACKAGING,
            ]),
        )
        .values(status=OctxTransferStatus.CANCELLED, cancellation_requested=True)
    )
    await session.commit()
    await session.refresh(transfer)
    if transfer.status is not OctxTransferStatus.CANCELLED:
        raise ConflictError("knowledge bundle export already finished")
    return transfer


async def _advance_export(
    session: AsyncSession, transfer: OctxTransfer, expected: OctxTransferStatus, target: OctxTransferStatus
) -> None:
    """Serialize each phase change with cancellation, including the final ZIP publication."""
    changed = await session.execute(
        update(OctxTransfer)
        .where(
            OctxTransfer.id == transfer.id,
            OctxTransfer.status == expected,
            OctxTransfer.cancellation_requested.is_(False),
        )
        .values(status=target)
    )
    if changed.rowcount != 1:
        await session.rollback()
        await session.refresh(transfer)
        await _ensure_transfer_active(session, transfer, stage=target.value)
        raise ConflictError("knowledge bundle export state changed")


_PORTABLE_IDENTITY_KEYS = (
    "provider", "model", "dimensions", "model_fingerprint", "revision", "dtype", "normalized", *INPUT_FIELDS,
)


def _embedding_profile(
    source: Source,
    documents: list[Document],
    *,
    allow_config_fallback: bool = False,
) -> dict[str, Any] | None:
    # The partition-wide aggregate can include documents outside this export.
    identities = [document.vector_identity for document in documents]
    if allow_config_fallback:
        # This display-only model must never promote mixed rows to a compatible profile.
        identity = shared_vector_identity(identities) if any(identities) else configured_embedding_identity(settings)
    else:
        identity = export_vector_identity(identities)
    if not isinstance(identity, dict):
        return None
    return {
        key: identity[key]
        for key in _PORTABLE_IDENTITY_KEYS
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
        for key in _PORTABLE_IDENTITY_KEYS
        if identity.get(key) is not None
    } or None


def _safe_source_file(path: str, upload_root: Path, source_id: str) -> tuple[Path, Path] | None:
    try:
        root, candidate = source_location(upload_root, source_id, path)
        if resolved_path(candidate) != candidate or not long_path(candidate).is_file():
            return None
        return root, candidate
    except (OSError, ValueError):
        return None


def _copy_originals(
    documents: list[Document],
    jobs: list[Job],
    *,
    upload_root: Path,
    source_id: str,
    destination: Path,
    attachment_names: dict[Path, str] | None = None,
    stop: threading.Event | None = None,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    def copy_asset(src, dst):
        _copy_bundle_file(Path(src), Path(dst), stop=stop)
        shutil.copystat(src, dst)
        return dst

    originals: dict[str, dict[str, Any]] = {}
    warnings: list[dict[str, Any]] = []
    jobs_by_document: dict[str, list[Job]] = {}
    for job in jobs:
        if job.document_id:
            jobs_by_document.setdefault(job.document_id, []).append(job)
    for document in documents:
        if stop and stop.is_set():
            raise ConflictError("export cancelled during original copy")
        original = None if is_parsed_only(document) else _safe_source_file(
            document.storage_path, upload_root, source_id,
        )
        if original is None:
            warnings.append({"document_id": document.id, "code": "original_missing"})
            continue
        root, raw = original
        relative_original = PurePosixPath("raw") / f"{document.id}{raw.suffix[:10]}"
        target = long_path(destination / Path(*relative_original.parts))
        target.parent.mkdir(parents=True, exist_ok=True)
        checksum = _copy_bundle_file(raw, target, stop=stop, checksum=True)
        record: dict[str, Any] = {
            "path": relative_original.as_posix(),
            "sha256": checksum,
            "size_bytes": target.stat().st_size,
        }
        # Keep private Markdown attachments outside the publishable parser sidecar.
        if raw.suffix.lower() in {".md", ".markdown"} and (
            raw.parent == root / storage_id(document.id) or is_publication_directory(raw.parent, root, document.id)
        ):
            for relative, image in markdown_image_files(raw, target, copied_assets=raw.with_suffix(".assets")):
                attachment = destination / "attachments" / document.id / relative
                long_path(attachment.parent).mkdir(parents=True, exist_ok=True)
                _copy_bundle_file(image, attachment, stop=stop)
                if attachment_names is not None:
                    member = attachment.relative_to(destination.parent.parent).as_posix()
                    attachment_names[long_path(attachment)] = member
        candidates = sorted(jobs_by_document.get(document.id, []), key=lambda job: job.created_at, reverse=True)
        for job in candidates:
            payload = job.payload or {}
            request = payload.get("process_request") or {}
            operation_id = (request.get("context") or {}).get("operation_id")
            parsed_value = (payload.get("parsed_artifact") or {}).get("path")
            if operation_id != document.published_operation_id or not isinstance(parsed_value, str):
                continue
            artifact = _safe_source_file(parsed_value, upload_root, source_id)
            if artifact is None or artifact[0] != root:
                continue
            _, parsed = artifact
            # ZIP restores put parser files in <source>/<document_id>. Compare the
            # resolved parent with the literal child to reject links to siblings.
            if parsed.parent != raw.parent and not (
                operation_id
                and raw.parent == root
                and raw.name.startswith(f"{document.id}_")
                and parsed.parent == raw.parent / document.id
            ):
                continue
            parsed_relative = PurePosixPath("parsed") / f"{document.id}{parsed.suffix[:10]}"
            parsed_target = long_path(destination / Path(*parsed_relative.parts))
            parsed_target.parent.mkdir(parents=True, exist_ok=True)
            _copy_bundle_file(parsed, parsed_target, stop=stop)
            record["parser_artifact"] = {"path": parsed_relative.as_posix(), "filename": parsed.name}
            assets = Path(assets_dir_for(str(parsed)))
            if long_path(assets).is_dir():
                assets_relative = PurePosixPath("assets") / document.id
                assets_target = long_path(destination / Path(*assets_relative.parts))
                shutil.copytree(long_path(assets), assets_target, copy_function=copy_asset)
                record["parser_artifact"]["assets_path"] = assets_relative.as_posix()
                record["parser_artifact"]["assets_filename"] = assets.name
            break
        originals[document.id] = record
    return originals, warnings


def _source_progress_callback(
    *,
    transfer: OctxTransfer,
    session: AsyncSession,
    source_id: str,
    index: int,
    source_count: int,
):
    async def save_progress(detail: dict[str, Any]) -> None:
        phase = detail["phase"]
        await _ensure_transfer_active(session, transfer, stage=phase)
        # Divide 2–50% between sources. Within each source OCTX reports progress
        # by record kind and vector role, followed by the outer ZIP's assets.
        fraction = {"originals": 0.70, "image_vectors": 0.90, "originals_complete": 1.0}.get(phase)
        if fraction is None:
            fraction = _export_progress(detail)
        value = 0.02 + 0.48 * (index + fraction) / source_count
        transfer.progress = max(transfer.progress, round(value, 3))
        merge_checkpoint(transfer, progress_detail={
            **detail, "source_id": source_id, "source_index": index + 1, "total_sources": source_count,
        })
        await session.commit()

    return save_progress


async def run_bundle_step(
    session: AsyncSession,
    transfer: OctxTransfer,
    stage: str,
    work: Coroutine[Any, Any, _T],
    *,
    stop: threading.Event | None = None,
) -> _T:
    """Check durable cancellation while a worker or file copy owns the staging tree."""
    task = asyncio.create_task(work)
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=0.5)
            if not done:
                await _ensure_transfer_active(session, transfer, stage=stage)
        result = await task
        await _ensure_transfer_active(session, transfer, stage=stage)
        return result
    except BaseException:
        if stop is not None:
            stop.set()
        else:
            task.cancel()
        await finish_io(asyncio.gather(task, return_exceptions=True))
        raise


async def _zip_digest(session: AsyncSession, transfer: OctxTransfer, path: Path) -> str:
    stop = threading.Event()
    digest = await run_bundle_step(
        session, transfer, "hashing", asyncio.to_thread(file_sha256, path, stop=stop), stop=stop,
    )
    return "sha256:" + digest


async def execute_export(
    session: AsyncSession,
    transfer: OctxTransfer,
    *,
    storage: KnowledgeBundleStorage,
    runner: OctxRunner,
    engine_manager: Any,
    source_lease: AbstractAsyncContextManager[None] | None = None,
    upload_dir: str | Path | None = None,
    attempt: int = 1,
) -> OctxTransfer:
    if not is_knowledge_bundle_transfer(transfer) or transfer.direction is not OctxTransferDirection.EXPORT:
        raise ValidationError("not a knowledge bundle export transfer")
    if transfer.status is not OctxTransferStatus.QUEUED:
        raise ValidationError("knowledge bundle export transfer is not queued")
    await _advance_export(session, transfer, OctxTransferStatus.QUEUED, OctxTransferStatus.EXPORTING)
    staging = storage.staging_dir(transfer.id)
    transfer.staging_key = f"staging/{transfer.id}"
    async with AsyncExitStack() as worker:
        # Only the worker can remove staging after all file handles are closed.
        worker.push_async_callback(remove_transfer_staging, storage.root, staging)
        # Release SQLite's writer lock before the separate lease session writes.
        await session.commit()
        pending = transfer.checkpoint.get("pending_publication")
        if pending:
            # Finishing an immutable ZIP needs no source access. A crashed
            # worker's source lease may still be alive during startup recovery.
            artifact = storage.artifact_path(transfer.id)
            if artifact.is_file() and await _zip_digest(session, transfer, artifact) == pending["digest"]:
                await _advance_export(session, transfer, OctxTransferStatus.EXPORTING, OctxTransferStatus.PACKAGING)
                return await _complete_export(session, transfer, storage=storage, temporary=None)
            transfer.checkpoint = {k: v for k, v in transfer.checkpoint.items() if k != "pending_publication"}
        if source_lease is not None:
            await worker.enter_async_context(source_lease)
        try:
            return await _build_export(
                session, transfer, storage=storage, runner=runner, engine_manager=engine_manager,
                upload_dir=upload_dir, attempt_dir=staging / f"export-{max(1, attempt)}",
            )
        except BaseException:
            # The lease must be released outside the publication transaction.
            await session.rollback()
            raise


async def _build_export(
    session: AsyncSession,
    transfer: OctxTransfer,
    *,
    storage: KnowledgeBundleStorage,
    runner: OctxRunner,
    engine_manager: Any,
    upload_dir: str | Path | None,
    attempt_dir: Path,
) -> OctxTransfer:
    checkpoint = dict(transfer.checkpoint or {})
    selections = list(checkpoint.get("sources") or [])
    include_vectors = bool(checkpoint.get("include_vectors", True))
    include_originals = bool(checkpoint.get("include_originals", True))
    transfer.progress = 0.02
    merge_checkpoint(
        transfer, progress_detail={"phase": "snapshot", "completed_sources": 0, "total_sources": len(selections)}
    )
    await session.commit()

    attempt_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    snapshots = attempt_dir / "snapshots"
    snapshots.mkdir(mode=0o700)
    bundle_root = attempt_dir / "bundle"
    bundle_root.mkdir(mode=0o700)
    metadata_sources: list[dict[str, Any]] = []
    attachment_names: dict[Path, str] = {}
    profile_sources: list[dict[str, Any]] = []
    manifest_sources: list[dict[str, Any]] = []
    warnings = list(transfer.warnings or [])
    total_counts: dict[str, int] = {}
    upload_root = Path(upload_dir or settings.upload_dir)

    for index, selection in enumerate(selections):
        await _ensure_transfer_active(session, transfer, stage="before_snapshot")
        # The source may have moved to another store while the export waited for its lease.
        source = await session.get(Source, selection["source_id"], populate_existing=True)
        if source is None or source.is_deleting:
            raise ConflictError("an export source is no longer available")
        documents, pending_images = await _export_documents(session, source)
        if pending_images:
            raise IncompleteImageIndexError("、".join(pending_images))
        by_id = {document.id: document for document in documents}
        expected_ids = list(selection["document_ids"])
        if list(by_id) != expected_ids or [str(by_id[item].sag_source_id) for item in expected_ids] != list(
            selection["article_ids"]
        ):
            raise ConflictError("READY document selection changed after export was queued")
        selected_documents = [by_id[item] for item in expected_ids]
        producer_state = snapshots / f"{source.id}.json"
        snapshot_workspace = snapshots / source.id
        save_progress = _source_progress_callback(
            transfer=transfer,
            session=session,
            source_id=source.id,
            index=index,
            source_count=len(selections),
        )

        async with engine_manager.maintenance(source.sag_source_config_id, source=source) as engine:
            vector_store = None
            if include_vectors:
                try:
                    vector_store = engine.resources.vector
                except Exception:
                    logger.warning("knowledge bundle vector storage unavailable source=%s", source.id, exc_info=True)
                    warnings.append({"source_id": source.id, "code": "vectors_unavailable"})
            stats = await export_snapshot(
                source,
                selected_documents,
                snapshot_workspace,
                selected_article_ids=list(selection["article_ids"]),
                producer_state_path=producer_state,
                session_factory=engine.resources.relational.session_factory(),
                vector_store=vector_store,
                embedding_client=None,
                vector_identity=_embedding_profile(source, selected_documents) if include_vectors else None,
                on_progress=save_progress,
            )
        await _ensure_transfer_active(session, transfer, stage="after_snapshot")
        knowledge_path = bundle_root / "sources" / selection["slug"] / "knowledge.octx"
        request = BuildPackageRequest(
            workspace=snapshot_workspace,
            output=knowledge_path,
            name=source.name,
            version="1.0.0",
            capabilities={
                "sag-structured": "0.1",
                **({"vectors": "0.1"} if stats.vector_roles else {}),
            },
        )
        await run_bundle_step(session, transfer, "building", runner.build_package(request))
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
            await save_progress({"phase": "originals"})
            jobs = list((await session.scalars(select(Job).where(Job.document_id.in_(expected_ids)))).all())
            stop = threading.Event()
            copy = asyncio.to_thread(
                _copy_originals,
                selected_documents,
                jobs,
                upload_root=upload_root,
                source_id=source.id,
                destination=bundle_root / "sources" / selection["slug"],
                attachment_names=attachment_names,
                stop=stop,
            )
            originals, original_warnings = await run_bundle_step(
                session, transfer, "originals", copy, stop=stop,
            )
            warnings.extend(original_warnings)
        for item in document_models:
            if original := originals.get(item["id"]):
                item["original"] = original
        image_vectors = None
        if include_vectors and originals:
            await save_progress({"phase": "image_vectors"})
            stop = threading.Event()
            image_vectors, missing = await run_bundle_step(
                session, transfer, "image_vectors",
                asyncio.to_thread(
                    export_images, long_path(knowledge_path.parent), source.id, document_models,
                    {doc.id: str(doc.sag_source_id) for doc in selected_documents}, settings, stop,
                ),
                stop=stop,
            )
            if missing:
                warnings.append({"source_id": source.id, "code": "image_vectors_missing", "count": missing})
        elif include_vectors and not include_originals:
            warnings.append({"source_id": source.id, "code": "images_excluded"})
        await save_progress({"phase": "originals_complete", "completed_sources": index + 1})
        metadata_sources.append(
            {
                "id": source.id,
                "slug": selection["slug"],
                "name": source.name,
                "description": source.description,
                "source_type": source.source_type.value,
                "connector_kind": source.connector_kind.value,
                "config": portable_source_config(source.config),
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
                **({"image_vectors": image_vectors} if image_vectors else {}),
                "counts": counts,
                "originals_included": include_originals,
            }
        )

    _write_json(bundle_root / "metadata.json", {"version": BUNDLE_VERSION, "sources": metadata_sources})
    _write_json(bundle_root / "model-profiles.json", {"version": BUNDLE_VERSION, "sources": profile_sources})
    stop = threading.Event()
    all_files, files = await run_bundle_step(
        session, transfer, "manifest",
        asyncio.to_thread(_manifest_files, bundle_root, stop, attachment_names), stop=stop,
    )
    checksums = {file["path"]: file["sha256"] for file in files}
    for item in manifest_sources:
        item["knowledge_sha256"] = "sha256:" + checksums[item["knowledge_path"]]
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
    await _advance_export(session, transfer, OctxTransferStatus.EXPORTING, OctxTransferStatus.PACKAGING)
    transfer.progress = 0.50
    merge_checkpoint(transfer, progress_detail={"phase": "packaging"}, record_counts=total_counts)
    await session.commit()

    temporary = attempt_dir / f"knowledge-bundle-{transfer.id}.zip"
    all_files.append((bundle_root / "bundle-manifest.json", "bundle-manifest.json"))
    total_bytes = max(1, sum(path.stat().st_size for path, _relative in all_files))
    written_bytes = 0
    last_reported = 0.50

    last_check = time.monotonic()
    with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path, relative in all_files:
            info = zipfile.ZipInfo.from_file(path, relative)
            info.compress_type = zipfile.ZIP_DEFLATED
            with path.open("rb") as source_file, archive.open(info, "w") as output:
                while chunk := source_file.read(1024 * 1024):
                    output.write(chunk)
                    written_bytes += len(chunk)
                    if time.monotonic() - last_check > 0.1:
                        await _ensure_transfer_active(session, transfer, stage="packaging")
                        last_check = time.monotonic()
            current_progress = 0.50 + 0.40 * (written_bytes / total_bytes)
            if current_progress - last_reported >= 0.02 or written_bytes == total_bytes:
                await _ensure_transfer_active(session, transfer, stage="packaging")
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

    digest = await _zip_digest(session, transfer, temporary)
    # Save the digest and final response data before the filesystem move. Only
    # the READY transaction below exposes an artifact key to the download API.
    merge_checkpoint(transfer, pending_publication={
        "digest": digest, "version": BUNDLE_VERSION, "sources": metadata_sources,
        "file_count": len(files), "warnings": warnings,
    })
    await session.commit()
    return await _complete_export(session, transfer, storage=storage, temporary=temporary)


async def _complete_export(
    session: AsyncSession,
    transfer: OctxTransfer,
    *,
    storage: KnowledgeBundleStorage,
    temporary: Path | None,
) -> OctxTransfer:
    # Reserve READY in this transaction before moving the ZIP. A simultaneous
    # cancel either wins first or observes READY only after publication commits.
    await _advance_export(session, transfer, OctxTransferStatus.PACKAGING, OctxTransferStatus.READY)
    checkpoint = dict(transfer.checkpoint)
    pending = checkpoint.pop("pending_publication")
    count = len(pending["sources"])
    key = artifact_key_for(transfer.id)
    transfer.artifact_key = key
    transfer.staging_key = None
    transfer.package_digest = pending["digest"]
    transfer.package_version = pending["version"]
    transfer.validation_report = {
        "valid": True,
        "format": BUNDLE_FORMAT,
        "format_version": pending["version"],
        "source_count": count,
        "file_count": pending["file_count"],
    }
    transfer.warnings = pending["warnings"]
    transfer.error = None
    transfer.progress = 1.0
    transfer.checkpoint = {
        **checkpoint,
        "bundle_metadata": {"sources": pending["sources"]},
        "progress_detail": {"phase": "complete", "completed_sources": count, "total_sources": count},
    }
    await session.flush()
    if temporary is not None:
        storage.publish_artifact(temporary, transfer.id)
    try:
        await session.commit()
    except Exception as error:
        # A broken connection can also mean the commit succeeded but its
        # acknowledgement was lost. Never undo a durable READY publication.
        await session.rollback()
        await session.refresh(transfer)
        if (
            transfer.status is not OctxTransferStatus.READY or transfer.artifact_key != key
            or transfer.package_digest != pending["digest"]
        ):
            raise ServiceUnavailableError("knowledge bundle publication commit failed") from error
    else:
        await session.refresh(transfer)
    return transfer
