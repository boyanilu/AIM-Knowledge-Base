from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import threading
import uuid
import zipfile
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from sag_api.core.async_io import run_storage_io
from sag_api.core.config import settings
from sag_api.core.error_taxonomy import ErrorCode
from sag_api.core.errors import (
    BundleImagesIncomplete,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
    VectorSchemaConflict,
)
from sag_api.core.paths import long_path, resolved_path, storage_id
from sag_api.db.base import new_id
from sag_api.db.models import Document, Job, OctxTransfer, SnapshotResource, Source
from sag_api.db.models.octx import transition_transfer
from sag_api.enums import (
    ConnectorKind,
    DocumentStatus,
    JobStatus,
    JobType,
    OctxImportAction,
    OctxTransferDirection,
    OctxTransferStatus,
    SourceStatus,
    SourceType,
)
from sag_api.octx.decision_token import (
    DecisionTokenClaims,
    DecisionTokenError,
    issue_decision_token,
    verify_decision_token,
)
from sag_api.octx.storage import FileSignature, StoredUpload
from sag_api.parsing.document_paths import original_name
from sag_api.parsing.mineru_artifacts import assets_dir_for
from sag_api.sag import bundle_image_vectors, image_index_store, image_vectors
from sag_api.sag.octx_importer import build_structured_plan, import_structured_plan
from sag_api.sag.octx_plan_store import OctxPlanStore
from sag_api.sag.octx_smoke_test import smoke_test_installation
from sag_api.sag.octx_vector_protocol import (
    configured_embedding_identity,
    export_vector_identity,
    replace_vector_identity_record,
    vector_identities_compatible,
)
from sag_api.sag.octx_vector_rebuilder import rebuild_vectors
from sag_api.sag.octx_vector_reuse import inspect_vector_reuse_counts
from sag_api.services.knowledge_bundle_export import (
    BUNDLE_FORMAT,
    BUNDLE_VERSION,
    KnowledgeBundleStorage,
    bundle_files,
    file_sha256,
    is_knowledge_bundle_transfer,
    portable_source_config,
    run_bundle_step,
    stored_upload,
)
from sag_api.services.knowledge_bundle_resume import (
    ImportProgress,
    claim_resume,
    copy_saved_plan,
    discard_saved_imports,
    has_saved_progress,
    requires_restart,
    restore_profile,
    resume_candidate,
    resume_offer,
)
from sag_api.services.octx_checkpoint import merge_checkpoint
from sag_api.services.octx_gc_service import collect_bundle_documents
from sag_api.services.octx_transfer_common import _claim_pending_decision, _create_job, _ensure_transfer_active
from sag_api.services.octx_transfer_service import deactivate_import_target
from sag_api.services.source_operation_service import touch_source_revision
from sag_api.services.source_version_cleanup import collect_resource, retire_partition
from sag_api.services.source_version_files import markdown_image_files

if TYPE_CHECKING:
    from sag_api.jobs import JobQueue
    from sag_api.octx.runner import OctxRunner

logger = logging.getLogger(__name__)


def _validation(message: str, code: ErrorCode = ErrorCode.KNOWLEDGE_BUNDLE_INVALID) -> ValidationError:
    return ValidationError(message, code=code)


def _checkpoint_profile(checkpoint: dict) -> str:
    # Portable image bundles add a format marker to the profile used at preflight.
    return restore_profile(settings, checkpoint.get("bundle_sources"))


def failed_restore_detail(transfer: OctxTransfer) -> dict[str, bool]:
    """Only advertise a possible resume when the worker can still use this cursor."""
    if not has_saved_progress(transfer):
        return {"can_resume": False}
    try:
        profile = _checkpoint_profile(transfer.checkpoint)
    except ValueError:
        # A bad endpoint in the current settings must not hide a historical failure.
        return {"can_resume": False, "restore_config_changed": True}
    if transfer.checkpoint.get("restore_profile") != profile:
        return {"can_resume": False, "restore_config_changed": True}
    return {"can_resume": not requires_restart(transfer)}


def _config_changed() -> ConflictError:
    return ConflictError(
        "向量配置在预检后已变化，请重新上传知识包。", code=ErrorCode.KNOWLEDGE_BUNDLE_RESTORE_CONFIG_CHANGED,
    )


def _safe_archive_name(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise _validation("knowledge bundle contains an unsafe path")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or any(":" in part for part in path.parts)
    ):
        raise _validation("knowledge bundle contains an unsafe path")
    return path


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise _validation(f"invalid knowledge bundle JSON: {path.name}") from error
    if not isinstance(value, dict):
        raise _validation(f"knowledge bundle JSON must be an object: {path.name}")
    return value


def _markdown_attachments(root: Path, document: dict, source: Path) -> list[tuple[Path, Path]]:
    """Bind each ZIP member to a safe, non-sidecar reference in this document's original."""
    doc_id = str(document["id"])
    if _safe_archive_name(doc_id).name != doc_id:
        raise _validation("knowledge bundle document identifier is invalid")
    directory = root / "attachments" / doc_id
    if not long_path(directory).exists():
        return []
    raw = directory / original_name(str(document.get("filename") or "document"))
    if raw.suffix not in {".md", ".markdown"} or not long_path(directory).is_dir():
        raise _validation("knowledge bundle Markdown attachments do not belong to this document")
    try:
        images = list(markdown_image_files(raw, source, copied_assets=raw.with_suffix(".assets")))
    except UnicodeError as error:
        raise _validation("knowledge bundle Markdown original is invalid") from error
    # Directory enumeration can return the first spelling used on Windows.
    if {Path(name) for _, name in bundle_files(directory)} != {relative for relative, _ in images}:
        raise _validation("knowledge bundle contains an unreferenced Markdown attachment")
    return images


def _validate_document_files(root: Path, document: dict) -> None:
    """Only this document's verified sidecar may supply an embedding input."""
    original = document.get("original")
    if original is None:
        return
    if not isinstance(original, dict) or not isinstance(original.get("path"), str):
        raise _validation("knowledge bundle original is invalid")
    doc_id = str(document.get("id") or "")
    raw = _safe_archive_name(original["path"])
    if (
        not doc_id or not root.joinpath(*raw.parts).is_file()
        or not (raw.parent.parts == ("originals", "files", doc_id)
                or (raw.parent.parts == ("raw",) and raw.stem == doc_id))
    ):
        raise _validation("knowledge bundle original is missing")
    _markdown_attachments(root, document, root.joinpath(*raw.parts))
    parser = original.get("parser_artifact")
    if parser is None:
        return
    if not isinstance(parser, dict) or not isinstance(parser.get("path"), str):
        raise _validation("knowledge bundle parser artifact is invalid")
    path = _safe_archive_name(parser["path"])
    # Older ZIPs used originals/assets/<id>/<filename> for both parser outputs.
    legacy = ("originals", "assets", doc_id)
    if (
        not root.joinpath(*path.parts).is_file()
        or not (path.parts[:-1] == legacy or (path.parent.parts == ("parsed",) and path.stem == doc_id))
    ):
        raise _validation("knowledge bundle parser artifact does not belong to this document")
    if "assets_path" in parser:
        assets = _safe_archive_name(parser["assets_path"])
        if assets.parts != ("assets", doc_id) and assets.parts[:-1] != legacy:
            raise _validation("knowledge bundle images do not belong to this document")
    parser_name, _ = _parser_output_names(parser)
    storage_name = original_name(str(document.get("filename") or "document"))
    if Path(parser_name) == Path(storage_name) and (
        file_sha256(root.joinpath(*raw.parts)) != file_sha256(root.joinpath(*path.parts))
    ):
        raise _validation("解析文件与原件重名且内容不一致。")


def _validate_manifest(root: Path, manifest: dict[str, Any], actual_names: set[str]) -> tuple[dict, dict, dict]:
    if manifest.get("format") != BUNDLE_FORMAT or manifest.get("format_version") != BUNDLE_VERSION:
        raise _validation("unsupported knowledge bundle format", ErrorCode.KNOWLEDGE_BUNDLE_UNSUPPORTED)
    sources = manifest.get("sources")
    if not isinstance(sources, list) or not sources:
        raise _validation("knowledge bundle has no sources")
    declared_files = manifest.get("files")
    if not isinstance(declared_files, list):
        raise _validation("knowledge bundle file manifest is missing")
    declared: dict[str, dict[str, Any]] = {}
    for item in declared_files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise _validation("knowledge bundle file entry is invalid")
        name = _safe_archive_name(item["path"]).as_posix()
        if name == "bundle-manifest.json" or name in declared:
            raise _validation("knowledge bundle file manifest has duplicate or reserved entries")
        declared[name] = item
    expected_names = actual_names - {"bundle-manifest.json"}
    if (
        set(declared) != expected_names
        or not {
            "bundle-manifest.json",
            "metadata.json",
            "model-profiles.json",
        }
        <= actual_names
    ):
        raise _validation("knowledge bundle files do not match its manifest", ErrorCode.KNOWLEDGE_BUNDLE_INTEGRITY)
    for name, item in declared.items():
        path = root.joinpath(*PurePosixPath(name).parts)
        if (
            not path.is_file()
            or path.stat().st_size != item.get("size_bytes")
            or file_sha256(path) != item.get("sha256")
        ):
            raise _validation("knowledge bundle file integrity check failed", ErrorCode.KNOWLEDGE_BUNDLE_INTEGRITY)
    metadata = _load_json(root / "metadata.json")
    profiles = _load_json(root / "model-profiles.json")
    metadata_sources = metadata.get("sources")
    profile_sources = profiles.get("sources")
    if not isinstance(metadata_sources, list) or not isinstance(profile_sources, list):
        raise _validation("knowledge bundle metadata is incomplete")
    metadata_by_id = {str(item.get("id")): item for item in metadata_sources if isinstance(item, dict)}
    profile_ids = {str(item.get("source_id")) for item in profile_sources if isinstance(item, dict)}
    manifest_ids = {str(item.get("source_id")) for item in sources if isinstance(item, dict)}
    if len(metadata_by_id) != len(sources) or set(metadata_by_id) != manifest_ids or profile_ids != manifest_ids:
        raise _validation("knowledge bundle source metadata does not match its manifest")
    caches = {}
    slugs = set()
    for item in sources:
        if not isinstance(item, dict):
            raise _validation("knowledge bundle source entry is invalid")
        source_id = str(item.get("source_id") or "")
        slug = str(item.get("slug") or "")
        if (
            not source_id or _safe_archive_name(slug).name != slug or slug.casefold() in slugs
            or metadata_by_id[source_id].get("slug") != slug
        ):
            raise _validation("knowledge bundle source identity is invalid")
        slugs.add(slug.casefold())
        knowledge_name = _safe_archive_name(str(item.get("knowledge_path") or "")).as_posix()
        if knowledge_name != f"sources/{slug}/knowledge.octx":
            raise _validation("knowledge bundle structured payload path is invalid")
        digest = str(item.get("knowledge_sha256") or "")
        if digest != "sha256:" + file_sha256(root.joinpath(*PurePosixPath(knowledge_name).parts)):
            raise _validation("knowledge bundle structured payload digest is invalid")
        documents = metadata_by_id[source_id].get("documents")
        if not isinstance(documents, list) or not documents:
            raise _validation("knowledge bundle source has no current documents")
        snapshot_ids = [doc.get("snapshot_document_id") for doc in documents if isinstance(doc, dict)]
        if (
            len(snapshot_ids) != len(documents)
            or any(not isinstance(value, str) or not value for value in snapshot_ids)
            or len(set(snapshot_ids)) != len(snapshot_ids)
        ):
            raise _validation("knowledge bundle document identities are invalid")
        source_root = root / "sources" / slug
        if len({str(doc.get("id")) for doc in documents}) != len(documents):
            raise _validation("knowledge bundle document identifiers are duplicated")
        originals = manifest.get("include_originals", True) and item.get("originals_included", True)
        for document in documents:
            if not originals and document.get("original") is not None:
                raise _validation("knowledge bundle contains undeclared originals")
            _validate_document_files(source_root, document)
        caches[source_id] = bundle_image_vectors.inspect_cache(
            source_root, item, documents,
            allowed=bool(manifest.get("include_vectors", True) and originals),
            max_rows=len(actual_names),
        )
    return metadata, profiles, caches


def inspect_bundle_archive(archive_path: str | Path, destination: str | Path) -> dict[str, Any]:
    archive_path = long_path(archive_path)
    destination = long_path(Path(destination))
    if destination.exists():
        raise _validation("knowledge bundle extraction directory already exists")
    max_entries = settings.octx_max_entries
    max_file_size = settings.octx_max_file_mb * 1024 * 1024
    max_total = settings.octx_max_uncompressed_mb * 1024 * 1024
    max_ratio = settings.octx_max_compression_ratio
    try:
        with zipfile.ZipFile(archive_path) as archive:
            entries = archive.infolist()
            files = [entry for entry in entries if not entry.is_dir()]
            if len(files) > max_entries:
                raise _validation("knowledge bundle has too many entries")
            total = 0
            names: set[str] = set()
            for entry in files:
                name = _safe_archive_name(entry.filename).as_posix()
                if name in names:
                    raise _validation("knowledge bundle has duplicate paths")
                names.add(name)
                mode = entry.external_attr >> 16
                if stat.S_IFMT(mode) == stat.S_IFLNK or entry.flag_bits & 0x1:
                    raise _validation("knowledge bundle links and encrypted entries are not supported")
                if entry.file_size > max_file_size:
                    raise _validation("knowledge bundle entry exceeds the file size limit")
                total += entry.file_size
                if total > max_total:
                    raise _validation("knowledge bundle exceeds the uncompressed size limit")
                if entry.file_size and entry.file_size / max(1, entry.compress_size) > max_ratio:
                    raise _validation("knowledge bundle exceeds the compression ratio limit")
            destination.mkdir(parents=True, exist_ok=False, mode=0o700)
            for entry in files:
                relative = _safe_archive_name(entry.filename)
                target = destination.joinpath(*relative.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(entry) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
                target.chmod(0o600)
            manifest = _load_json(destination / "bundle-manifest.json")
            metadata, profiles, caches = _validate_manifest(destination, manifest, names)
    except ValidationError:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    except OSError as error:
        shutil.rmtree(destination, ignore_errors=True)
        if getattr(error, "winerror", None) == 206 or error.errno == errno.ENAMETOOLONG:
            raise _validation(
                "knowledge bundle path exceeds the filesystem limit", ErrorCode.KNOWLEDGE_BUNDLE_PATH_TOO_LONG,
            ) from error
        raise _validation("invalid or unsafe knowledge bundle Zip archive") from error
    except (zipfile.BadZipFile, NotImplementedError) as error:
        shutil.rmtree(destination, ignore_errors=True)
        raise _validation("invalid or unsafe knowledge bundle Zip archive") from error
    return {
        "root": destination, "manifest": manifest, "metadata": metadata, "model_profiles": profiles,
        "image_caches": caches,
    }


def _vector_totals(records: dict[str, int]) -> dict[str, int]:
    return {
        "chunk.heading": records.get("chunks", 0),
        "chunk.content": records.get("chunks", 0),
        "event.title": records.get("events", 0),
        "event.content": records.get("events", 0),
        "entity.name": records.get("entities", 0),
        "event_entity.relation": records.get("event_entities", 0),
    }


def _vector_reuse_summary(
    *,
    vector_valid: bool,
    record_counts: dict[str, int],
    compatible_counts: dict[str, int],
    reuse_enabled: bool,
) -> dict[str, Any]:
    totals = _vector_totals(record_counts)
    total = sum(totals.values())
    compatible = sum(compatible_counts.values())
    if not vector_valid or not total:
        identity_status = "missing"
    elif compatible == total:
        identity_status = "compatible"
    elif compatible:
        identity_status = "partial"
    else:
        identity_status = "incompatible"
    status = "disabled" if identity_status != "missing" and not reuse_enabled else identity_status
    reuse = compatible_counts if reuse_enabled and vector_valid else {}
    reused = sum(reuse.values())
    return {
        "vector_status": status,
        "vector_identity_status": identity_status,
        # A partially covered role belongs to both lists. Count vectors, not roles.
        "vector_reuse_roles": sorted(role for role, count in reuse.items() if count),
        "vector_rebuild_roles": sorted(role for role, count in totals.items() if count > reuse.get(role, 0)),
        "vector_counts": {"total": total, "reused": reused, "rebuilt": total - reused},
    }


def _source_revision(source: Source) -> int:
    value = source.updated_at or datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    fingerprint = hashlib.sha256(
        json.dumps(
            {
                "id": source.id,
                "name": source.name,
                "description": source.description,
                "source_type": source.source_type.value,
                "connector_kind": source.connector_kind.value,
                "config": source.config,
                "status": source.status.value,
                "document_count": source.document_count,
                "chunk_count": source.chunk_count,
                "event_count": source.event_count,
                "snapshot_revision": source.snapshot_revision,
                "partition": source.sag_source_config_id,
                "updated_at": value.isoformat(),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode()
    ).digest()
    return int.from_bytes(fingerprint[:8], "big") & ((1 << 63) - 1)


def _check_update_store(target: Source, data_dir: str) -> None:
    # Only resolve a local binding, never a path supplied by the ZIP.
    engine = (target.config or {}).get("engine", {})
    if isinstance(engine, dict):
        directory = engine.get("data_dir") or data_dir
        try:
            if isinstance(directory, (str, Path)) and resolved_path(directory) == resolved_path(data_dir):
                return
        except (OSError, RuntimeError, ValueError):
            pass
    raise ConflictError("目标信源使用独立存储，无法覆盖更新，请选择新建信源。")


async def _analyze_conflicts(
    session: AsyncSession, metadata: dict[str, Any], *, update_data_dir: str | None = None,
    target_source_ids: dict[str, str | None] | None = None,
) -> tuple[list[dict], dict[str, str], dict[str, int]]:
    """Reserve stable identities across the entire ZIP before considering any name."""
    sources = await session.scalars(select(Source).order_by(Source.id).execution_options(populate_existing=True))
    names = {str(item["id"]): str(item.get("name") or "").strip().casefold() for item in metadata["sources"]}
    by_id: dict[str, Source] = {}
    by_origin: dict[str, list[Source]] = defaultdict(list)
    by_name: dict[str, list[Source]] = defaultdict(list)
    for source in sources:
        binding = (source.config or {}).get("knowledge_bundle")
        origin = str(binding.get("origin_source_id") or "") if isinstance(binding, dict) else ""
        # A retiring identity must not redirect an overwrite to an unrelated namesake.
        if source.id in names:
            by_id[source.id] = source
        elif origin in names:
            matches = by_origin[origin]
            if not source.is_deleting:
                matches.append(source)
        elif not source.is_deleting and (name := source.name.strip().casefold()):
            by_name[name].append(source)
    unmatched_names = Counter(name for key, name in names.items() if key not in by_id and key not in by_origin)
    conflicts: list[dict] = []
    targets: dict[str, str] = {}
    revisions: dict[str, int] = {}
    ambiguous: set[str] = set()
    for item in metadata["sources"]:
        origin_id = str(item["id"])
        name = names[origin_id]
        if origin_id in by_id:
            if by_id[origin_id].is_deleting:
                continue
            matches = [by_id[origin_id]]
        else:
            matches = by_origin.get(origin_id, by_name.get(name))
        if not matches:
            continue
        for source in matches:
            if source.id not in revisions:
                revisions[source.id] = _source_revision(source)
        conflict = {"bundle_source_id": origin_id, "source_name": item.get("name")}
        conflicts.append(conflict)
        if len(matches) > 1 or (origin_id not in by_id and origin_id not in by_origin and unmatched_names[name] > 1):
            ambiguous.add(origin_id)
            conflict["target_candidates"] = [{"id": source.id, "name": source.name} for source in matches]
            # No selection during preview. An explicit null at confirmation creates a new source.
            selected = (target_source_ids or {}).get(origin_id)
            if selected is None:
                continue
            target = next((source for source in matches if source.id == selected), None)
            if target is None:
                raise ConflictError("所选覆盖目标已变化，请重新上传。", code=ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED)
        else:
            target = matches[0]
        if update_data_dir is not None:
            _check_update_store(target, update_data_dir)
        targets[origin_id] = target.id
        conflict.update(
            target_source_id=target.id, target_source_name=target.name, target_revision=revisions[target.id],
        )
    if target_source_ids is not None and set(target_source_ids) != ambiguous:
        raise ConflictError(
            "请为每个匹配不唯一的信源选择覆盖目标或新建。", code=ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED,
        )
    if len(set(targets.values())) != len(targets):
        raise ValidationError("每个本地信源只能被覆盖一次。")
    return conflicts, targets, revisions


def require_import_owner(transfer: OctxTransfer, user_id: str) -> None:
    """An old decision token proves neither who uploaded a ZIP nor who may resume it."""
    owner = (transfer.checkpoint or {}).get("requested_by_user_id")
    if not owner and transfer.status is OctxTransferStatus.DECISION_REQUIRED:
        raise ConflictError(
            "This import has no recorded uploader. Upload the ZIP again.",
            code=ErrorCode.KNOWLEDGE_BUNDLE_REUPLOAD_REQUIRED,
        )
    if not owner or owner != user_id:
        raise NotFoundError("knowledge bundle import transfer not found")


async def create_import_transfer(
    session: AsyncSession,
    upload: UploadFile,
    *,
    storage: KnowledgeBundleStorage,
    job_queue: JobQueue,
    requested_by_user_id: str,
) -> OctxTransfer:
    if not requested_by_user_id:
        raise ValidationError("knowledge bundle import requires an uploader")
    if not str(upload.filename or "").casefold().endswith(".zip"):
        raise ValidationError("knowledge bundle import requires a .zip file")
    transfer = OctxTransfer(
        direction=OctxTransferDirection.IMPORT,
        status=OctxTransferStatus.UPLOADED,
        progress=0.0,
        checkpoint={
            "transfer_kind": "knowledge_bundle",
            "requested_by_user_id": requested_by_user_id,
        },
        expires_at=datetime.now(UTC) + timedelta(hours=settings.octx_transfer_ttl_hours),
    )
    session.add(transfer)
    await session.flush()
    try:
        stored = await storage.stream_upload(upload, transfer.id)
    except ValueError as error:
        await session.rollback()
        raise ValidationError(str(error)) from error
    transfer.upload_sha256 = stored.sha256
    transfer.input_signature = stored.signature.to_dict()
    transfer.staging_key = stored.key
    transition_transfer(transfer, OctxTransferStatus.VALIDATING)
    transfer.progress = 0.02
    job = await _create_job(session, transfer, JobType.OCTX_PREFLIGHT)
    await session.commit()
    await session.refresh(transfer)
    await job_queue.enqueue(job.id)
    return transfer


async def _check_destination_images(sources: list[dict]) -> None:
    if not any((source.get("image_index") or {}).get("status") == "enabled" for source in sources):
        return
    try:
        await run_storage_io(
            image_index_store.image_index(settings).check_dimensions, settings.effective_embedding_schema_dimensions,
        )
    except image_index_store.ImageIndexDimensionMismatch as error:
        raise VectorSchemaConflict(error.actual, error.expected) from error
    except (image_index_store.DatabaseError, TimeoutError, ConnectionError):
        raise ServiceUnavailableError("图片向量存储暂时不可用") from None
    except (OSError, RuntimeError, ValueError) as error:
        raise VectorSchemaConflict() from error


def _document_vectors_compatible(source: dict, local: dict | None) -> bool:
    # Legacy bundles could claim the first document's model for a mixed source.
    # Each role has just one profile, so an unproven source needs regeneration.
    identity = export_vector_identity([document.get("vector_identity") for document in source["documents"]])
    return bool(
        identity and local and identity.get("input_version") == local.get("input_version")
        and vector_identities_compatible(identity, local)
    )


async def preflight_import(
    session: AsyncSession,
    transfer: OctxTransfer,
    *,
    storage: KnowledgeBundleStorage,
    runner: OctxRunner,
) -> OctxTransfer:
    if not is_knowledge_bundle_transfer(transfer) or transfer.direction is not OctxTransferDirection.IMPORT:
        raise ValidationError("not a knowledge bundle import transfer")
    if transfer.status is not OctxTransferStatus.VALIDATING:
        raise ValidationError("knowledge bundle import transfer is not validating")
    upload = stored_upload(transfer, storage)
    if not upload.unchanged():
        raise ValidationError("knowledge bundle upload changed after staging")
    extraction = storage.staging_dir(transfer.id) / "import-0" / "bundle"
    existing_extraction = long_path(extraction)
    if existing_extraction.exists():
        shutil.rmtree(existing_extraction)
    inspected = await run_storage_io(inspect_bundle_archive, upload.path, extraction)
    bundle_root = inspected["root"]
    manifest = inspected["manifest"]
    metadata = inspected["metadata"]
    bundle_sources = []
    reports = []
    profiles_by_id = {
        str(item.get("source_id")): item
        for item in inspected["model_profiles"]["sources"]
        if isinstance(item, dict)
    }
    local_identity = configured_embedding_identity(settings)
    profile_digest = restore_profile(settings, manifest["sources"])
    metadata_by_id = {str(item["id"]): item for item in metadata["sources"]}
    for source in manifest["sources"]:
        path = bundle_root.joinpath(*PurePosixPath(source["knowledge_path"]).parts)
        signature = FileSignature.from_path(path)
        validated = await runner.validate_package(
            StoredUpload(
                path=path,
                key=source["knowledge_path"],
                sha256=file_sha256(path),
                size_bytes=signature.size,
                signature=signature,
            )
        )
        structured = validated.capabilities.get("sag-structured")
        version = structured.get("version") if isinstance(structured, dict) else structured
        if version != "0.1":
            raise _validation("unsupported structured capability", ErrorCode.KNOWLEDGE_BUNDLE_UNSUPPORTED)
        vector_layer = (validated.report.get("capabilities") or {}).get("vectors")
        vector_valid = bool(isinstance(vector_layer, dict) and vector_layer.get("valid") is True)
        profile = profiles_by_id.get(str(source["source_id"]), {})
        vectors_included = bool(manifest.get("include_vectors", True)) and profile.get("vectors_included") is True
        source_id = str(source["source_id"])
        compatible_counts = (
            await run_storage_io(inspect_vector_reuse_counts, path, local_identity=local_identity)
            if vector_valid and vectors_included
            and _document_vectors_compatible(metadata_by_id[source_id], local_identity)
            else {}
        )
        image_index, image_digests, image_reuse_digests = await run_storage_io(
            bundle_image_vectors.preview_images, path.parent, source_id, metadata_by_id[source_id]["documents"],
            inspected["image_caches"][source_id], settings,
            originals=bool(manifest.get("include_originals", True) and source.get("originals_included", True)),
        )
        bundle_sources.append(
            {
                **source,
                "image_index": image_index,
                "image_digests": image_digests,
                "image_reuse_digests": image_reuse_digests,
                "vector_valid": vector_valid and vectors_included,
                **_vector_reuse_summary(
                    vector_valid=vector_valid and vectors_included,
                    record_counts=validated.record_counts,
                    compatible_counts=compatible_counts,
                    reuse_enabled=settings.octx_arrow_vector_reuse_enabled,
                ),
            }
        )
        reports.append({"source_id": source["source_id"], "valid": True, "record_counts": validated.record_counts})
    conflicts, targets, revisions = await _analyze_conflicts(session, metadata)
    await _check_destination_images(bundle_sources)
    previous = await resume_candidate(session, transfer, targets, revisions, profile_digest, preview=True)
    expires_at = datetime.now(UTC) + timedelta(minutes=15)
    token = issue_decision_token(
        DecisionTokenClaims(
            transfer_id=transfer.id,
            asset_id=transfer.upload_sha256 or "",
            source_revisions=revisions,
            highest_version=BUNDLE_VERSION,
            expires_at=expires_at,
        ),
        secret=settings.secret_key,
    )
    transfer.decision_expires_at = expires_at
    transfer.package_version = BUNDLE_VERSION
    transfer.package_digest = "sha256:" + str(transfer.upload_sha256)
    transfer.validation_report = {"valid": True, "sources": reports}
    transfer.progress = 0.1
    # Integrity checks above must see the original bytes, including old ZIPs.
    for item in metadata["sources"]:
        item["config"] = portable_source_config(item.get("config"))
    merge_checkpoint(
        transfer,
        bundle_metadata=metadata,
        model_profiles=inspected["model_profiles"],
        bundle_sources=bundle_sources,
        preview_profile=profile_digest,
        include_originals=bool(manifest.get("include_originals", True)),
        include_vectors=bool(manifest.get("include_vectors", True)),
        record_counts=dict(manifest.get("counts") or {}),
        conflicts=conflicts,
        conflict_targets=targets,
        allowed_actions=["new", *(["update"] if conflicts else []), "cancel"],
        decision_token=token,
        resume_candidate_id=previous.id if previous else None,
        progress_detail={
            "phase": "decision_required", "conflict_count": len(conflicts),
            **({"resume": resume_offer(previous)} if previous else {}),
        },
    )
    transition_transfer(transfer, OctxTransferStatus.DECISION_REQUIRED)
    await session.commit()
    await session.refresh(transfer)
    return transfer


async def submit_import_decision(
    session: AsyncSession,
    transfer_id: str,
    *,
    action: str,
    decision_token: str,
    job_queue: JobQueue,
    requested_by_user_id: str,
    reset_vectors: bool = False,
    resume: bool = True,
    target_source_ids: dict[str, str | None] | None = None,
) -> OctxTransfer:
    transfer = await session.scalar(select(OctxTransfer).where(OctxTransfer.id == transfer_id).with_for_update())
    if (
        transfer is None
        or not is_knowledge_bundle_transfer(transfer)
        or transfer.direction is not OctxTransferDirection.IMPORT
    ):
        raise NotFoundError("knowledge bundle import transfer not found")
    require_import_owner(transfer, requested_by_user_id)
    if transfer.status is not OctxTransferStatus.DECISION_REQUIRED:
        raise ConflictError("knowledge bundle import no longer accepts a decision")
    try:
        claims = verify_decision_token(decision_token, secret=settings.secret_key)
    except DecisionTokenError as error:
        raise ConflictError("knowledge bundle import decision is invalid or expired") from error
    if (
        claims.transfer_id != transfer.id
        or claims.asset_id != transfer.upload_sha256
        or claims.highest_version != BUNDLE_VERSION
    ):
        raise ConflictError("knowledge bundle import decision does not match this upload")
    await _claim_pending_decision(session, transfer)
    if action == "cancel":
        transition_transfer(transfer, OctxTransferStatus.CANCELLED)
        transfer.cancellation_requested = True
        await session.commit()
        await session.refresh(transfer)
        return transfer
    if action not in {"new", "update"}:
        raise ValidationError("knowledge bundle import action must be new, update, or cancel")
    metadata = dict((transfer.checkpoint or {}).get("bundle_metadata") or {})
    selections = (target_source_ids or {}) if action == "update" else None
    conflicts, targets, revisions = await _analyze_conflicts(
        session, metadata, update_data_dir=settings.effective_data_dir if action == "update" else None,
        target_source_ids=selections,
    )
    automatic = {key: value for key, value in targets.items() if key not in (selections or {})}
    if action == "update" and (
        revisions != claims.source_revisions or automatic != transfer.checkpoint.get("conflict_targets", automatic)
    ):
        raise ConflictError(
            "a target source changed after conflict analysis; upload the bundle again",
            code=ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED,
        )
    if action == "update" and not targets:
        raise ConflictError("knowledge bundle has no conflicting sources to update")
    profile = _checkpoint_profile(transfer.checkpoint)
    if transfer.checkpoint.get("preview_profile", profile) != profile or (
        "preview_profile" not in transfer.checkpoint and image_vectors.is_image_embedding_enabled(settings)
        and any(
            (doc.get("original") or {}).get("parser_artifact")
            for source in metadata["sources"] for doc in source["documents"]
        )
    ):
        raise _config_changed()
    previous = None
    if resume:
        previous = await claim_resume(
            session, transfer, targets, revisions, action=action, reset_vectors=reset_vectors, profile=profile,
        )
    if previous is None:
        await discard_saved_imports(session, transfer)
    saved = previous.checkpoint if previous else {}
    restore_targets = list(saved.get("restore_targets") or [])
    for item in ([] if previous else metadata["sources"]):
        origin_id = str(item["id"])
        target_id = targets.get(origin_id) if action == "update" else None
        restore_targets.append(
            {
                "source_id": origin_id,
                "target_source_id": target_id or new_id(),
                "source_config_id": f"kb_{new_id()[:24]}",
                "id_namespace": str(uuid.uuid4()),
                "document_ids": {str(document["id"]): new_id() for document in item["documents"]},
            }
        )
    transfer.selected_action = OctxImportAction.UPDATE if action == "update" else OctxImportAction.NEW
    transfer.target_source_id = (
        restore_targets[0]["target_source_id"] if action == "update" and len(restore_targets) == 1 else None
    )
    if previous:
        transfer.progress = previous.progress
    merge_checkpoint(
        transfer,
        restore_targets=restore_targets,
        restore_profile=profile,
        restore_state=saved.get("restore_state", {}),
        files_staged=bool(saved.get("files_staged")),
        resumed_from=previous.id if previous else None,
        conflicts=conflicts,
        conflict_targets=targets,
        target_source_ids=selections,
        confirmed_target_revisions=revisions if action == "update" else {},
        reset_vectors=reset_vectors,
        allowed_actions=[],
        progress_detail={**saved["progress_detail"], "resumed": True} if previous else {
            "phase": "queued", "action": action,
        },
    )
    transition_transfer(transfer, OctxTransferStatus.QUEUED)
    job = await _create_job(session, transfer, JobType.OCTX_IMPORT, source_id=transfer.target_source_id)
    await session.commit()
    await session.refresh(transfer)
    await job_queue.enqueue(job.id)
    return transfer


_MAX_RESTORE_NAME = 180


def _restore_filename(value: Any, fallback: str) -> str:
    """Bound a manifest-supplied name to a single safe path component.

    Manifest names are attacker-controlled and become file names under the upload directory.
    ``Path(".").name`` is empty, which would otherwise collapse the target to the destination
    directory itself, and long names would exceed the filesystem component limit.
    """
    if not isinstance(value, str) or not value:
        return fallback
    name = _safe_archive_name(value).name
    if not name:
        return fallback
    if len(name) <= _MAX_RESTORE_NAME:
        return name
    suffix = PurePosixPath(name).suffix
    if len(suffix) > 16:
        suffix = ""
    return f"{name[: _MAX_RESTORE_NAME - len(suffix)]}{suffix}"


def _copy_file(source: Path, target: Path) -> None:
    target = long_path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(long_path(source), target)
    target.chmod(0o600)


def _parser_output_names(parser: dict) -> tuple[str, str | None]:
    """A referenced asset directory and its parser file must retain the same stem."""
    for key in ("filename", "assets_filename"):
        if key in parser and _safe_archive_name(parser[key]).name != parser[key]:
            raise _validation("knowledge bundle parser filename is invalid")
    fallback = _safe_archive_name(parser["path"]).name
    if not parser.get("assets_path"):
        return _restore_filename(parser.get("filename"), fallback), None
    filename = parser.get("filename") or fallback
    assets = parser.get("assets_filename") or _safe_archive_name(parser["assets_path"]).name
    if assets != assets_dir_for(filename):
        raise _validation("解析文件和图片目录名称不匹配。")
    # Truncation would silently break links in both the Markdown and the OCTX.
    for name in (filename, assets):
        size = len(name.encode("utf-16-le")) // 2 if os.name == "nt" else len(os.fsencode(name))
        if size > 255:
            raise _validation("解析文件或图片目录名称超出文件系统限制。", ErrorCode.KNOWLEDGE_BUNDLE_PATH_TOO_LONG)
    return filename, assets


def _restore_document_files(
    source_metadata: dict[str, Any],
    target: dict[str, Any],
    plan_path: Path,
    *,
    bundle_source_root: Path,
    upload_root: Path,
    stop: threading.Event,
) -> dict[str, dict[str, Any]]:
    def copy_asset(source, destination):
        if stop.is_set():
            raise ConflictError("import cancelled during file restoration")
        return shutil.copy2(source, destination)

    restored: dict[str, dict[str, Any]] = {}
    destination = upload_root / storage_id(target["target_source_id"])
    long_path(destination).mkdir(parents=True, exist_ok=True, mode=0o700)
    # Open and close the SQLite plan on the same worker thread as the copy.
    with OctxPlanStore(plan_path, target["id_namespace"], create=False) as plan:
        publications = {
            str(doc["snapshot_document_id"]): plan.local_id("document", str(doc["snapshot_document_id"]))
            for doc in source_metadata["documents"]
        }
        plan_documents = {str(item["id"]): item for item in plan.iter_records("document")}
    for document in source_metadata["documents"]:
        if stop.is_set():
            raise ConflictError("import cancelled during file restoration")
        original_id = str(document["id"])
        snapshot_id = str(document["snapshot_document_id"])
        new_document_id = target["document_ids"][original_id]
        directory = destination / storage_id(new_document_id)
        original = document.get("original") if isinstance(document.get("original"), dict) else None
        storage_path: Path | None = None
        parser_path: Path | None = None
        legacy_name = None
        if original and isinstance(original.get("path"), str):
            source = bundle_source_root.joinpath(*_safe_archive_name(original["path"]).parts)
            legacy_name = bundle_image_vectors.legacy_markdown_name(bundle_source_root, document)
            if legacy_name:
                # The snapshot layout accepts the original basename and keeps
                # raw == parsed, including on reprocessing and image rebuilds.
                directory = directory / "version"
            storage_path = directory / (legacy_name or original_name(str(document.get("filename") or "document")))
            _copy_file(source, storage_path)
            for relative, image in _markdown_attachments(bundle_source_root, document, source):
                if stop.is_set():
                    raise ConflictError("import cancelled during file restoration")
                _copy_file(image, directory / relative)
            parser = original.get("parser_artifact")
            if isinstance(parser, dict) and isinstance(parser.get("path"), str):
                parsed_source = bundle_source_root.joinpath(*_safe_archive_name(parser["path"]).parts)
                parser_name, assets_name = _parser_output_names(parser)
                parser_path = directory / parser_name
                if parser_path == storage_path:
                    # Native Markdown may be its own parser output. A different
                    # parser payload must never overwrite the original file.
                    if file_sha256(parsed_source, stop=stop) != file_sha256(storage_path, stop=stop):
                        raise _validation("解析文件与原件重名且内容不一致。")
                else:
                    _copy_file(parsed_source, parser_path)
                if assets_name:
                    assets_source = bundle_source_root.joinpath(*_safe_archive_name(parser["assets_path"]).parts)
                    assets_target = parser_path.with_suffix(".assets")
                    write_target = long_path(assets_target)
                    if write_target.exists():
                        shutil.rmtree(write_target)
                    shutil.copytree(long_path(assets_source), write_target, copy_function=copy_asset)
        if storage_path is None:
            body = str(plan_documents[snapshot_id].get("body") or "")
            storage_path = directory / "snapshot.md"
            write_target = long_path(storage_path)
            write_target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_target.write_text(body, encoding="utf-8")
            write_target.chmod(0o600)
        operation_id = new_id()
        restored[original_id] = {
            "document_id": new_document_id,
            "snapshot_origin_id": legacy_name[:32] if legacy_name else None,
            "publication_id": publications[snapshot_id],
            "storage_path": str(storage_path),
            "size_bytes": long_path(storage_path).stat().st_size,
            "published_operation_id": operation_id,
            "parsed_path": str(parser_path) if parser_path else None,
        }
    return restored


async def _restore_images(
    progress: ImportProgress, item: dict, source: dict, cache: bundle_image_vectors.ImageCache | None,
) -> dict:
    """Prepare an unpublished set of image rows. A retry verifies already written rows in place."""
    preview = source.get("image_index", {})
    if preview.get("status") != "enabled":
        return preview
    transfer = progress.transfer
    checkpoint = transfer.checkpoint
    reset = checkpoint.get("reset_vectors")
    if reset:
        cache = None
    total = preview["total"]
    completed = reused = 0

    async def guard() -> None:
        await _ensure_transfer_active(progress.session, transfer, stage="restoring_images")
        if checkpoint["restore_profile"] != _checkpoint_profile(checkpoint):
            raise _config_changed()
        await progress.session.commit()

    async def record(verified: int, _total: int, _failed: int) -> None:
        await progress.save("restoring_images", completed + verified, total)

    await guard()
    adapter = image_vectors.build_multimodal_embedding_adapter(settings)
    if adapter is None:
        raise _config_changed()
    try:
        await progress.save("restoring_images", 0, total)
        for document in item["metadata"]["documents"]:
            snapshot_id = document["snapshot_document_id"]
            if snapshot_id not in source["image_digests"]:
                continue
            files = item["files"][str(document["id"])]
            if not files["parsed_path"]:
                raise BundleImagesIncomplete()
            inputs = await run_storage_io(
                image_vectors.restored_image_inputs, settings, item["target"]["target_source_id"],
                files["document_id"], files["publication_id"], Path(files["parsed_path"]), adapter,
                original_path=files["storage_path"],
            )
            portable = {}
            plan = await run_storage_io(
                image_vectors.prepare_image_index, **inputs, allow_missing_native_images=True,
                portable=portable if cache and cache.profile else None,
            )
            if not plan.scan.complete:
                raise BundleImagesIncomplete(plan.scan.missing_files, plan.scan.invalid_paths)
            if image_vectors.image_manifest_digest(plan.fingerprints) != source["image_digests"][snapshot_id]:
                raise _validation(
                    "图片或图注在预检后发生变化，请重新上传知识包。", ErrorCode.KNOWLEDGE_BUNDLE_INTEGRITY,
                )
            # Count the whole document on retries, including rows already persisted in the target.
            fingerprints, _ = bundle_image_vectors.match_images(
                cache, snapshot_id, adapter, plan.fingerprints, portable,
                reuse_enabled=settings.octx_arrow_vector_reuse_enabled,
            )
            if not reset and ("image_reuse_digests" in source or (cache and cache.profile)):
                expected = source.get("image_reuse_digests", {}).get(snapshot_id)
                if image_vectors.image_manifest_digest(fingerprints) != expected:
                    raise _validation(
                        "可复用的图片向量在预检后发生变化，请重新上传知识包。", ErrorCode.KNOWLEDGE_BUNDLE_INTEGRITY,
                    )
            matched = len(fingerprints)
            vectors = {}
            if cache and matched:
                vectors = await run_storage_io(cache.verified_vectors, snapshot_id, plan, fingerprints)
            count = await image_vectors.index_document_images(
                **inputs, plan=plan, batch_size=image_index_store.IMAGE_BATCH_SIZE,
                cached_vectors=vectors, cached_fingerprints=fingerprints,
                before_batch=guard, before_write=guard, on_progress=record,
            )
            files["image_counts"] = {
                "processed_images": count, "total_images": count, "reused_images": matched, "failed_images": 0,
            }
            completed += count
            reused += matched
        if completed != total or reused != (0 if reset else preview["reused"]):
            raise _validation("图片索引恢复结果与预检不一致。", ErrorCode.KNOWLEDGE_BUNDLE_INTEGRITY)
        await progress.save("restoring_images", completed, total)
        result = {**preview, "reused": reused, "rebuilt": completed - reused}
        if reset and completed:
            result["rebuild_reasons"] = {"reset_requested": completed}
        return result
    except image_index_store.ImageIndexDimensionMismatch as error:
        raise VectorSchemaConflict(error.actual, error.expected) from error
    except image_index_store.ImageIndexSchemaMismatch as error:
        raise VectorSchemaConflict() from error
    finally:
        await adapter.close()


async def _stage_plan(
    storage: KnowledgeBundleStorage, progress: ImportProgress, package: Path, path: Path,
    namespace: str, counts: dict,
) -> None:
    """Keep SQLite and hashing off the event loop, and publish only committed milestones."""
    path.parent.mkdir(parents=True, exist_ok=True)
    receipt = progress.source.get("building_plan") or {}
    key = path.relative_to(storage.root).as_posix()
    total = sum(int(counts.get(kind) or 0) for kind in (
        "documents", "chunks", "events", "entities", "chunk_events", "event_entities",
    ))
    loop = asyncio.get_running_loop()

    def build() -> None:
        def record(completed: int, size: int) -> None:
            save = progress.save("building_plan", completed, size, key=key, sha256=file_sha256(path))
            asyncio.run_coroutine_threadsafe(save, loop).result()

        if copy_saved_plan(storage, receipt, path) and receipt["completed"] == receipt["total"]:
            record(receipt["completed"], receipt["total"])
            return
        build_structured_plan(
            package, path, namespace, validate=False, expected_records=total, on_commit=record,
        )

    # The worker writes the plan and persists progress on this session's loop.
    await run_storage_io(build)


async def _retire_knowledge_target(
    session: AsyncSession, source: Source,
) -> tuple[SnapshotResource | None, list[dict]]:
    """An external bundle counts as a local change to an existing OCTX binding."""
    from sag_api.services.document_service import _document_cleanup_targets

    await touch_source_revision(session, source.id)
    installation, documents = await deactivate_import_target(session, source)
    targets = [
        {"source_id": source.id, "document_id": document.id, **await _document_cleanup_targets(session, document)}
        for document in documents
    ]
    for document in documents:
        await session.delete(document)
    # Keep an OCTX installation for rollback. For a local source, the transfer
    # cleans up documents and the publication transaction owns the partition.
    resource = None
    if installation is None:
        resource = retire_partition(session, source.id, source.sag_source_config_id, [])
    return resource, targets


async def execute_import(
    session: AsyncSession,
    transfer: OctxTransfer,
    *,
    storage: KnowledgeBundleStorage,
    engine_manager: Any,
    job_queue: JobQueue | None = None,
    attempt: int = 1,
) -> OctxTransfer:
    if not is_knowledge_bundle_transfer(transfer) or transfer.direction is not OctxTransferDirection.IMPORT:
        raise ValidationError("not a knowledge bundle import transfer")
    if transfer.status is not OctxTransferStatus.QUEUED:
        raise ValidationError("knowledge bundle import transfer is not queued")
    checkpoint = dict(transfer.checkpoint or {})
    metadata = dict(checkpoint.get("bundle_metadata") or {})
    targets = list(checkpoint.get("restore_targets") or [])
    if not metadata or not targets:
        raise ValidationError("knowledge bundle import has no confirmed restore plan")
    if checkpoint.get("restore_profile") and checkpoint["restore_profile"] != _checkpoint_profile(checkpoint):
        raise _config_changed()
    # Guard stale queued plans, including those requeued by an older worker after publication.
    if await session.scalar(select(Source.id).where(
        Source.sag_source_config_id.in_([target["source_config_id"] for target in targets]),
    ).limit(1)):
        raise ConflictError("restore partition already published", code=ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED)
    if transfer.selected_action is OctxImportAction.UPDATE:
        # Jobs confirmed before this guard was introduced can still be queued.
        _, current_targets, current_revisions = await _analyze_conflicts(
            session, metadata, update_data_dir=getattr(engine_manager, "settings", settings).data_dir,
            target_source_ids=checkpoint.get("target_source_ids") or {},
        )
        if (
            current_revisions != dict(checkpoint.get("confirmed_target_revisions") or {})
            or current_targets != checkpoint.get("conflict_targets")
        ):
            raise ConflictError(
                "a target source changed after confirmation; restart the import",
                code=ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED,
            )
    upload = stored_upload(transfer, storage)
    if not upload.unchanged():
        raise ValidationError("knowledge bundle upload changed after validation")
    attempt_dir = storage.staging_dir(transfer.id) / f"import-{max(1, attempt)}"
    if attempt_dir.exists():
        attempt_dir = attempt_dir.with_name(f"{attempt_dir.name}-{new_id()}")
    attempt_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    inspected = await run_storage_io(inspect_bundle_archive, upload.path, attempt_dir / "bundle")
    bundle_root = inspected["root"]
    metadata_by_id = {str(item["id"]): item for item in metadata["sources"]}
    bundle_source_by_id = {str(item["source_id"]): item for item in checkpoint["bundle_sources"]}
    await _check_destination_images(checkpoint["bundle_sources"])
    transition_transfer(transfer, OctxTransferStatus.IMPORTING)
    transfer.error = None
    if not checkpoint.get("restore_state"):
        transfer.progress = 0.15
        merge_checkpoint(transfer, progress_detail={"phase": "building_plan", "total_sources": len(targets)})
    await session.commit()

    staged = []
    for index, target in enumerate(targets):
        origin_id = target["source_id"]
        source_metadata = metadata_by_id[origin_id]
        progress = ImportProgress(session, transfer, index)
        plan_path = attempt_dir / "plans" / f"{index}.sqlite3"
        knowledge_path = bundle_root.joinpath(*PurePosixPath(bundle_source_by_id[origin_id]["knowledge_path"]).parts)
        await _stage_plan(
            storage, progress, knowledge_path, plan_path, target["id_namespace"],
            bundle_source_by_id[origin_id].get("counts") or {},
        )
        async with engine_manager.maintenance(target["source_config_id"]) as engine:
            imported = await import_structured_plan(
                plan_path,
                target["id_namespace"],
                source_config_id=target["source_config_id"],
                source_name=str(source_metadata.get("name") or "Imported source"),
                session_factory=engine.resources.relational.session_factory(),
                on_commit=progress.graph_commit,
                resume=bool(checkpoint.get("restore_state")),
            )
        staged.append(
            {
                "target": target,
                "metadata": source_metadata,
                "plan_path": plan_path,
                "knowledge_path": knowledge_path,
                "imported": imported,
            }
        )
    transition_transfer(transfer, OctxTransferStatus.INDEXING)
    transfer.progress = max(transfer.progress, 0.45)
    await session.commit()
    local_identity = configured_embedding_identity(settings)
    for index, item in enumerate(staged):
        target = item["target"]
        imported = item["imported"]
        progress = ImportProgress(session, transfer, index)
        expected = {
            kind: int(imported.counts.get(kind) or 0) for kind in ("chunks", "events", "entities", "event_entities")
        }
        vector_checkpoint = dict(progress.source.get("restoring_vectors", {}).get("cursor") or {})
        reuse = (
            not checkpoint.get("reset_vectors") and bool(checkpoint.get("include_vectors", True))
            and settings.octx_arrow_vector_reuse_enabled
            and _document_vectors_compatible(item["metadata"], local_identity)
        )
        # The Arrow reader writes its own SQLite indexes. Keep the saved plan immutable.
        vector_plan = item["plan_path"]
        if reuse:
            vector_plan = vector_plan.with_suffix(".vectors.sqlite3")
            await run_storage_io(shutil.copyfile, item["plan_path"], vector_plan)
        # Other sources can evict this partition after the graph stage.
        async with engine_manager.maintenance(target["source_config_id"]) as engine:
            if configured_embedding_identity(settings) != local_identity:
                raise _config_changed()
            resources = engine.resources
            vector_stats = await rebuild_vectors(
                target["source_config_id"],
                vector_checkpoint,
                reuse_batch_size=settings.octx_reused_vector_batch_size,
                enable_vector_reuse=reuse,
                verify_checkpoint=True,
                on_checkpoint=progress.vector_callback(sum(expected.values())),
                session_factory=resources.relational.session_factory(),
                embedding_client=resources.embedding,
                vector_store=resources.vector,
                package_path=item["knowledge_path"],
                plan_path=vector_plan,
                prevalidated_vector_valid=bool(bundle_source_by_id[target["source_id"]].get("vector_valid")),
                local_embedding_identity=local_identity,
            )
        if any(int(vector_stats.get(kind, -1)) != count for kind, count in expected.items()):
            raise ValidationError("knowledge bundle vector restoration is incomplete")
        item["vector_checkpoint"] = vector_checkpoint
        item["smoke"] = await smoke_test_installation(
            target["source_config_id"],
            expected_counts=expected,
            engine_manager=engine_manager,
        )
        # Staging used the default language. The published source may override it
        # or inherit a local override on update. Bind its first live handle afresh.
        await engine_manager.release(target["source_config_id"])
    # Persist ownership before creating anything outside the transfer's staging
    # directory. Failed attempts remain resumable until cancelled or superseded.
    merge_checkpoint(transfer, files_staged=True)
    await session.commit()
    upload_root = Path(settings.upload_dir)
    for index, item in enumerate(staged):
        await _ensure_transfer_active(session, transfer, stage="restoring_files")
        source_root = bundle_root / "sources" / item["metadata"]["slug"]
        stop = threading.Event()
        item["files"] = await run_bundle_step(
            session, transfer, "restoring_files", asyncio.to_thread(
                _restore_document_files, item["metadata"], item["target"], item["plan_path"],
                bundle_source_root=source_root, upload_root=upload_root, stop=stop,
            ), stop=stop,
        )
        origin_id = item["target"]["source_id"]
        item["image_index"] = await _restore_images(
            ImportProgress(session, transfer, index), item, bundle_source_by_id[origin_id],
            inspected["image_caches"][origin_id],
        )

    await _ensure_transfer_active(session, transfer, stage="before_activation")
    transition_transfer(transfer, OctxTransferStatus.SWITCHING)
    transfer.progress = 0.85
    merge_checkpoint(transfer, progress_detail={"phase": "activating"})
    await session.commit()

    from sag_api.services.universe_service import universe_refresh_transaction

    async with universe_refresh_transaction(
        session, published_source_ids=tuple(target["target_source_id"] for target in targets),
        reason="knowledge_bundle_imported",
    ) as (_, created):
        replaced, old_cleanup_targets, retained_partition_ids = await _publish_bundle(
            session, transfer, checkpoint, metadata, staged, local_identity, engine_manager,
        )
    try:
        if job_queue is not None:
            for job in created:
                try:
                    await job_queue.enqueue_durably(job.id)
                except Exception:
                    logger.exception("知识宇宙刷新任务已保存，等待重新派发 job=%s", job.id)
        await session.refresh(transfer)
        if old_cleanup_targets:
            await collect_bundle_documents(session, transfer, settings)
            await session.commit()
    finally:
        # The switch committed. A failed refresh must not strand the previous
        # source's files and rows, nor cause a second switch on a queue retry.
        await _collect_replaced_sources(
            replaced,
            old_cleanup_targets,
            sessions=async_sessionmaker(session.bind, expire_on_commit=False),
            retained_partition_ids=retained_partition_ids,
            engine_manager=engine_manager,
        )
    return transfer


async def _publish_bundle(
    session: AsyncSession, transfer: OctxTransfer, checkpoint: dict, metadata: dict, staged: list[dict],
    local_identity: dict | None, engine_manager: Any,
) -> tuple[list[tuple[str, str, str]], list[dict], list[str]]:
    await _ensure_transfer_active(session, transfer, stage="before_publish")
    if checkpoint.get("restore_profile") and checkpoint["restore_profile"] != _checkpoint_profile(checkpoint):
        raise _config_changed()
    if transfer.selected_action is OctxImportAction.UPDATE:
        _, current_targets, revisions = await _analyze_conflicts(
            session, metadata, update_data_dir=getattr(engine_manager, "settings", settings).data_dir,
            target_source_ids=checkpoint.get("target_source_ids") or {},
        )
        if revisions != checkpoint["confirmed_target_revisions"] or current_targets != checkpoint["conflict_targets"]:
            raise ConflictError(
                "a target source changed during import; restart the import",
                code=ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED,
            )
    imported_sources = []
    retirements: list[SnapshotResource] = []
    retained_partition_ids = []
    old_cleanup_targets: list[dict] = []
    for item in staged:
        target = item["target"]
        source_metadata = item["metadata"]
        source = await session.get(Source, target["target_source_id"])
        if source is not None and (
            transfer.selected_action != OctxImportAction.UPDATE
            or source.sag_source_config_id == target["source_config_id"]
        ):
            raise ConflictError("restore target already in use", code=ErrorCode.KNOWLEDGE_BUNDLE_TARGET_CHANGED)
        if source is not None and source.is_deleting:
            raise ConflictError("an import target is being deleted")
        # Recheck saved pre-upgrade checkpoints as well as fresh uploads.
        portable = portable_source_config(source_metadata.get("config"))
        if source is None:
            source = Source(
                id=target["target_source_id"],
                name=str(source_metadata.get("name") or "Imported source")[:200],
                description=str(source_metadata.get("description") or ""),
                source_type=SourceType(str(source_metadata.get("source_type") or SourceType.DOCUMENT.value)),
                connector_kind=ConnectorKind(
                    str(source_metadata.get("connector_kind") or ConnectorKind.FILE_UPLOAD.value)
                ),
                sag_source_config_id=target["source_config_id"],
                config=portable,
                status=SourceStatus.ACTIVE,
            )
            session.add(source)
            await session.flush()
        else:
            retirement, cleanup_targets = await _retire_knowledge_target(session, source)
            if retirement is None:
                retained_partition_ids.append(source.sag_source_config_id)
            else:
                retirements.append(retirement)
            old_cleanup_targets.extend(cleanup_targets)
            if "engine" in portable:
                local_engine = (source.config or {}).get("engine") or {}
                portable["engine"] = {**local_engine, **portable["engine"]}
            source.config = {**dict(source.config or {}), **portable}
            source.name = str(source_metadata.get("name") or source.name)[:200]
            source.description = str(source_metadata.get("description") or "")
            source.source_type = SourceType(str(source_metadata.get("source_type") or source.source_type.value))
            source.connector_kind = ConnectorKind(
                str(source_metadata.get("connector_kind") or source.connector_kind.value)
            )
            source.sag_source_config_id = target["source_config_id"]
            source.status = SourceStatus.ACTIVE
            await session.flush()
        source.config = {
            **dict(source.config or {}),
            "knowledge_bundle": {"origin_source_id": target["source_id"], "format_version": BUNDLE_VERSION},
        }
        replace_vector_identity_record(source, local_identity if isinstance(local_identity, dict) else None)
        counts = dict(item["imported"].counts)
        source.document_count = int(counts.get("documents") or 0)
        source.chunk_count = int(counts.get("chunks") or 0)
        source.event_count = int(counts.get("events") or 0)
        with OctxPlanStore(item["plan_path"], target["id_namespace"], create=False) as plan:
            for document_metadata in source_metadata["documents"]:
                original_id = str(document_metadata["id"])
                snapshot_id = str(document_metadata["snapshot_document_id"])
                files = item["files"][original_id]
                chunk_count, event_count = plan.document_counts(snapshot_id)
                document = Document(
                    id=files["document_id"],
                    snapshot_origin_id=files.get("snapshot_origin_id"),
                    source_id=source.id,
                    filename=str(document_metadata.get("filename") or "document.md")[:512],
                    content_type=str(document_metadata.get("content_type") or "application/octet-stream")[:128],
                    size_bytes=files["size_bytes"],
                    storage_path=files["storage_path"],
                    status=DocumentStatus.READY,
                    chunk_count=chunk_count,
                    event_count=event_count,
                    progress=100,
                    processing_stage="ready",
                    processed_chunks=chunk_count,
                    total_chunks=chunk_count,
                    token_usage=int(document_metadata.get("token_usage") or 0),
                    sag_source_id=files["publication_id"],
                    published_operation_id=files["published_operation_id"],
                    octx_document_id=snapshot_id,
                    is_active=True,
                    extraction_model=document_metadata.get("extraction_model"),
                    vector_identity=dict(local_identity) if isinstance(local_identity, dict) else None,
                    parser_provider=document_metadata.get("parser_provider"),
                    mineru_provider=document_metadata.get("mineru_provider"),
                    mineru_model=document_metadata.get("mineru_model"),
                    parser_status=document_metadata.get("parser_status"),
                    fallback_from=document_metadata.get("fallback_from"),
                    fallback_reason=document_metadata.get("fallback_reason"),
                    **files.get("image_counts", {}),
                )
                session.add(document)
                await session.flush()
                if files["parsed_path"]:
                    now = datetime.now(UTC)
                    session.add(
                        Job(
                            type=JobType.PROCESS_DOCUMENT,
                            source_id=source.id,
                            document_id=document.id,
                            status=JobStatus.SUCCEEDED,
                            progress=1.0,
                            attempts=1,
                            payload={
                                "process_request": {"context": {"operation_id": files["published_operation_id"]}},
                                "parsed_artifact": {"path": files["parsed_path"]},
                                "artifact_paths": [files["storage_path"], files["parsed_path"]],
                            },
                            started_at=now,
                            finished_at=now,
                        )
                    )
        total_vectors = sum(_vector_totals(counts).values())
        reused_vectors = sum(item["vector_checkpoint"].get("reused_by_kind", {}).values())
        imported_sources.append(
            {
                "bundle_source_id": target["source_id"],
                "source_id": source.id,
                "name": source.name,
                "document_count": source.document_count,
                "vector_mode": (
                    "rebuilt" if not reused_vectors else "reused" if reused_vectors == total_vectors else "mixed"
                ),
                "vector_counts": {
                    "total": total_vectors, "reused": reused_vectors, "rebuilt": total_vectors - reused_vectors,
                },
                "image_index": item["image_index"],
            }
        )
    transfer.target_source_id = imported_sources[0]["source_id"] if len(imported_sources) == 1 else None
    transfer.progress = 1.0
    merge_checkpoint(
        transfer,
        imported_sources=imported_sources,
        files_staged=False,
        retired_image_documents=[entry["document_id"] for entry in old_cleanup_targets] or None,
        progress_detail={
            "phase": "complete",
            "completed_sources": len(imported_sources),
            "total_sources": len(imported_sources),
        },
    )
    transition_transfer(transfer, OctxTransferStatus.READY)
    replaced = [(record.id, record.source_id, record.partition_id) for record in retirements]
    return replaced, old_cleanup_targets, retained_partition_ids


async def _collect_replaced_sources(
    retirements: list[tuple[str, str, str]],
    cleanup_targets: list[dict],
    *,
    sessions: async_sessionmaker,
    retained_partition_ids: list[str],
    engine_manager: Any,
) -> None:
    """Attempt collection under the import lease. A failed partition remains queued for GC."""
    from sag_api.parsing.service import remove_parsed_sidecars
    from sag_api.services.deletion_cleanup import remove_documents_upload_prefix_files

    for resource_id, source_id, partition_id in retirements:
        try:
            # A failed refresh may have left the publication session unusable.
            async with sessions() as collector:
                resource = await collector.get(SnapshotResource, resource_id)
                source = await collector.get(Source, source_id)
                if (
                    source is None or source.is_deleting or resource is None
                    or resource.source_id != source_id or resource.partition_id != partition_id
                ):
                    continue
                await collect_resource(collector, source, resource, engine_manager)
        except Exception:
            logger.warning(
                "deferred knowledge bundle partition cleanup resource=%s", resource_id, exc_info=True
            )
    for partition_id in retained_partition_ids:
        try:
            await engine_manager.release(partition_id)
        except Exception:
            logger.warning(
                "failed to release replaced knowledge bundle partition=%s", partition_id, exc_info=True
            )
    retired: dict[str, list[str]] = {}
    for targets in cleanup_targets:
        retired.setdefault(targets["source_id"], []).append(targets["document_id"])
        for path in targets["artifact_paths"]:
            try:
                remove_parsed_sidecars(path)
            except Exception:
                logger.warning("failed to remove replaced knowledge bundle file=%s", path, exc_info=True)
        for directory in targets["candidate_directories"]:
            try:
                shutil.rmtree(long_path(directory), ignore_errors=True)
            except Exception:
                logger.warning(
                    "failed to remove replaced knowledge bundle directory=%s", directory, exc_info=True
                )
    # Only the guarded upload sweep may discover legacy UUID directories.
    # It validates both the source and candidate parents before descending.
    for source_id, document_ids in retired.items():
        try:
            await run_storage_io(remove_documents_upload_prefix_files, settings.upload_dir, source_id, document_ids)
        except OSError:
            logger.warning("failed to remove retired uploads source=%s", source_id, exc_info=True)
