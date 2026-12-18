from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import shutil
import stat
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
from sag_api.db.base import new_id
from sag_api.db.models import Document, Job, OctxTransfer, Source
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
from sag_api.sag.octx_importer import build_structured_plan, import_structured_plan
from sag_api.sag.octx_plan_store import OctxPlanStore
from sag_api.sag.octx_smoke_test import smoke_test_installation
from sag_api.sag.octx_vector_protocol import configured_embedding_identity, replace_vector_identity_record
from sag_api.sag.octx_vector_rebuilder import rebuild_vectors
from sag_api.sag.octx_vector_reuse import VectorRoleCompatibility, inspect_vector_compatibility
from sag_api.services.knowledge_bundle_export import (
    BUNDLE_FORMAT,
    BUNDLE_VERSION,
    KnowledgeBundleStorage,
    file_sha256,
    is_knowledge_bundle_transfer,
    long_path,
    sanitize_config,
    stored_upload,
)
from sag_api.services.knowledge_bundle_resume import (
    ImportProgress,
    claim_resume,
    copy_saved_plan,
    restore_profile,
    resume_candidate,
    resume_offer,
)
from sag_api.services.octx_checkpoint import merge_checkpoint
from sag_api.services.octx_gc_service import delete_source_partition
from sag_api.services.octx_transfer_common import _claim_pending_decision, _create_job, _ensure_transfer_active
from sag_api.services.octx_transfer_service import deactivate_import_target
from sag_api.services.source_operation_service import touch_source_revision

if TYPE_CHECKING:
    from sag_api.jobs import JobQueue
    from sag_api.octx.runner import OctxRunner

logger = logging.getLogger(__name__)


def _validation(message: str) -> ValidationError:
    return ValidationError(message, code="knowledge_bundle_invalid")


def _safe_archive_name(value: str) -> PurePosixPath:
    if not value or "\\" in value or "\x00" in value:
        raise _validation("knowledge bundle contains an unsafe path")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
        or (path.parts and ":" in path.parts[0])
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


def _validate_manifest(root: Path, manifest: dict[str, Any], actual_names: set[str]) -> tuple[dict, dict]:
    if manifest.get("format") != BUNDLE_FORMAT or manifest.get("format_version") != BUNDLE_VERSION:
        raise _validation("unsupported knowledge bundle format")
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
        raise _validation("knowledge bundle files do not match its manifest")
    for name, item in declared.items():
        path = root.joinpath(*PurePosixPath(name).parts)
        if (
            not path.is_file()
            or path.stat().st_size != item.get("size_bytes")
            or file_sha256(path) != item.get("sha256")
        ):
            raise _validation(f"knowledge bundle file integrity check failed: {name}")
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
    for item in sources:
        if not isinstance(item, dict):
            raise _validation("knowledge bundle source entry is invalid")
        source_id = str(item.get("source_id") or "")
        slug = str(item.get("slug") or "")
        if not source_id or not slug or metadata_by_id[source_id].get("slug") != slug:
            raise _validation("knowledge bundle source identity is invalid")
        knowledge_name = _safe_archive_name(str(item.get("knowledge_path") or "")).as_posix()
        if knowledge_name != f"sources/{slug}/knowledge.octx":
            raise _validation("knowledge bundle structured payload path is invalid")
        digest = str(item.get("knowledge_sha256") or "")
        if digest != "sha256:" + file_sha256(root.joinpath(*PurePosixPath(knowledge_name).parts)):
            raise _validation("knowledge bundle structured payload digest is invalid")
        documents = metadata_by_id[source_id].get("documents")
        if not isinstance(documents, list) or not documents:
            raise _validation("knowledge bundle source has no current documents")
        snapshot_ids = [
            str(document.get("snapshot_document_id") or "") for document in documents if isinstance(document, dict)
        ]
        if (
            len(snapshot_ids) != len(documents)
            or any(not value for value in snapshot_ids)
            or len(set(snapshot_ids)) != len(snapshot_ids)
        ):
            raise _validation("knowledge bundle document identities are invalid")
    return metadata, profiles


def inspect_bundle_archive(archive_path: str | Path, destination: str | Path) -> dict[str, Any]:
    archive_path = Path(archive_path)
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
            metadata, profiles = _validate_manifest(destination, manifest, names)
    except ValidationError:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    except OSError as error:
        shutil.rmtree(destination, ignore_errors=True)
        if getattr(error, "winerror", None) == 206 or error.errno == errno.ENAMETOOLONG:
            raise _validation("knowledge bundle path exceeds the filesystem limit") from error
        raise _validation("invalid or unsafe knowledge bundle Zip archive") from error
    except (zipfile.BadZipFile, NotImplementedError) as error:
        shutil.rmtree(destination, ignore_errors=True)
        raise _validation("invalid or unsafe knowledge bundle Zip archive") from error
    return {"root": destination, "manifest": manifest, "metadata": metadata, "model_profiles": profiles}


def _vector_reuse_summary(
    *,
    vector_valid: bool,
    vectors_included: bool,
    compatibility: VectorRoleCompatibility,
    reuse_enabled: bool,
) -> dict[str, Any]:
    if not vector_valid or not vectors_included:
        identity_status = "missing"
    elif compatibility.compatible_roles == compatibility.roles and compatibility.roles:
        identity_status = "compatible"
    elif compatibility.compatible_roles:
        identity_status = "partial"
    else:
        identity_status = "incompatible"
    status = "disabled" if identity_status != "missing" and not reuse_enabled else identity_status
    reusable_roles = (
        compatibility.compatible_roles
        if reuse_enabled and identity_status != "missing"
        else frozenset()
    )
    return {
        "vector_status": status,
        "vector_identity_status": identity_status,
        "vector_reuse_roles": sorted(reusable_roles),
        "vector_rebuild_roles": sorted(compatibility.roles - reusable_roles),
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


async def _analyze_conflicts(
    session: AsyncSession, metadata: dict[str, Any]
) -> tuple[list[dict], dict[str, str], dict[str, int]]:
    sources = list((await session.scalars(select(Source).execution_options(populate_existing=True))).all())
    by_id = {source.id: source for source in sources}
    conflicts: list[dict] = []
    targets: dict[str, str] = {}
    revisions: dict[str, int] = {}
    claimed_target_ids: set[str] = set()
    for item in metadata["sources"]:
        origin_id = str(item["id"])
        target = by_id.get(origin_id)
        if target is None:
            target = next(
                (
                    source
                    for source in sources
                    if str((source.config or {}).get("knowledge_bundle", {}).get("origin_source_id") or "") == origin_id
                ),
                None,
            )
        if target is None:
            normalized_name = str(item.get("name") or "").strip().casefold()
            matches = [
                source
                for source in sources
                if normalized_name
                and source.id not in claimed_target_ids
                and not source.is_deleting
                and source.name.strip().casefold() == normalized_name
            ]
            if len(matches) == 1:
                target = matches[0]
        if target is None or target.is_deleting or target.id in claimed_target_ids:
            continue
        claimed_target_ids.add(target.id)
        targets[origin_id] = target.id
        revisions[target.id] = _source_revision(target)
        conflicts.append(
            {
                "bundle_source_id": origin_id,
                "source_name": item.get("name"),
                "target_source_id": target.id,
                "target_source_name": target.name,
                "target_revision": revisions[target.id],
            }
        )
    return conflicts, targets, revisions


def require_import_owner(transfer: OctxTransfer, user_id: str) -> None:
    """An old decision token proves neither who uploaded a ZIP nor who may resume it."""
    owner = (transfer.checkpoint or {}).get("requested_by_user_id")
    if not owner and transfer.status is OctxTransferStatus.DECISION_REQUIRED:
        raise ConflictError(
            "This import has no recorded uploader. Upload the ZIP again.",
            code="knowledge_bundle_reupload_required",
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
    inspected = await asyncio.to_thread(inspect_bundle_archive, upload.path, extraction)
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
            raise _validation("knowledge bundle structured capability is unsupported")
        vector_layer = (validated.report.get("capabilities") or {}).get("vectors")
        vector_valid = bool(isinstance(vector_layer, dict) and vector_layer.get("valid") is True)
        profile = profiles_by_id.get(str(source["source_id"]), {})
        vectors_included = profile.get("vectors_included") is True
        compatibility = (
            inspect_vector_compatibility(path, local_identity=local_identity)
            if vector_valid and vectors_included
            else VectorRoleCompatibility(frozenset(), frozenset())
        )
        bundle_sources.append(
            {
                **source,
                "vector_valid": vector_valid,
                **_vector_reuse_summary(
                    vector_valid=vector_valid,
                    vectors_included=vectors_included,
                    compatibility=compatibility,
                    reuse_enabled=settings.octx_arrow_vector_reuse_enabled,
                ),
            }
        )
        reports.append({"source_id": source["source_id"], "valid": True, "record_counts": validated.record_counts})
    conflicts, targets, revisions = await _analyze_conflicts(session, metadata)
    previous = await resume_candidate(session, transfer, targets, revisions, restore_profile(settings))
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
    merge_checkpoint(
        transfer,
        bundle_metadata=metadata,
        model_profiles=inspected["model_profiles"],
        bundle_sources=bundle_sources,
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
    conflicts, targets, revisions = await _analyze_conflicts(session, metadata)
    if action == "update" and not conflicts:
        raise ConflictError("knowledge bundle has no conflicting sources to update")
    if action == "update" and revisions != claims.source_revisions:
        raise ConflictError("a target source changed after conflict analysis; upload the bundle again")
    profile = restore_profile(settings)
    previous = None
    if resume:
        previous = await claim_resume(
            session, transfer, targets, revisions, action=action, reset_vectors=reset_vectors, profile=profile,
        )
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
        resumed_from=previous.id if previous else None,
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
    shutil.copyfile(source, target)
    target.chmod(0o600)


def _restore_document_files(
    source_metadata: dict[str, Any],
    target: dict[str, Any],
    plan: OctxPlanStore,
    *,
    bundle_source_root: Path,
    upload_root: Path,
) -> dict[str, dict[str, Any]]:
    restored: dict[str, dict[str, Any]] = {}
    destination = upload_root / target["target_source_id"]
    long_path(destination).mkdir(parents=True, exist_ok=True, mode=0o700)
    plan_documents = {str(item["id"]): item for item in plan.iter_records("document")}
    for document in source_metadata["documents"]:
        original_id = str(document["id"])
        snapshot_id = str(document["snapshot_document_id"])
        new_document_id = target["document_ids"][original_id]
        original = document.get("original") if isinstance(document.get("original"), dict) else None
        storage_path: Path | None = None
        parser_path: Path | None = None
        if original and isinstance(original.get("path"), str):
            source = bundle_source_root.joinpath(*_safe_archive_name(original["path"]).parts)
            filename = Path(str(document.get("filename") or "document")).name
            storage_path = destination / f"{new_document_id}_{filename}"
            _copy_file(source, storage_path)
            parser = original.get("parser_artifact")
            if isinstance(parser, dict) and isinstance(parser.get("path"), str):
                parsed_source = bundle_source_root.joinpath(*_safe_archive_name(parser["path"]).parts)
                # Keep a retry's parser artifacts separate from the currently published document.
                artifacts = destination / new_document_id
                parser_path = artifacts / _restore_filename(parser.get("filename"), parsed_source.name)
                _copy_file(parsed_source, parser_path)
                if isinstance(parser.get("assets_path"), str):
                    assets_source = bundle_source_root.joinpath(*_safe_archive_name(parser["assets_path"]).parts)
                    assets_target = artifacts / _restore_filename(parser.get("assets_filename"), assets_source.name)
                    write_target = long_path(assets_target)
                    if write_target.exists():
                        shutil.rmtree(write_target)
                    shutil.copytree(assets_source, write_target)
        if storage_path is None:
            body = str(plan_documents[snapshot_id].get("body") or "")
            storage_path = destination / f"{new_document_id}_snapshot.md"
            write_target = long_path(storage_path)
            write_target.write_text(body, encoding="utf-8")
            write_target.chmod(0o600)
        operation_id = new_id()
        restored[original_id] = {
            "document_id": new_document_id,
            "storage_path": str(storage_path),
            "size_bytes": long_path(storage_path).stat().st_size,
            "published_operation_id": operation_id,
            "parsed_path": str(parser_path) if parser_path else None,
        }
    return restored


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

    await asyncio.to_thread(build)


async def _retire_knowledge_target(session: AsyncSession, source: Source) -> tuple[bool, list[dict]]:
    """An external bundle counts as a local change to an existing OCTX binding."""
    from sag_api.services.document_service import _document_cleanup_targets

    await touch_source_revision(session, source.id)
    installation, documents = await deactivate_import_target(session, source)
    targets = [await _document_cleanup_targets(session, document) for document in documents]
    for document in documents:
        await session.delete(document)
    return installation is not None, targets


async def execute_import(
    session: AsyncSession,
    transfer: OctxTransfer,
    *,
    storage: KnowledgeBundleStorage,
    engine_manager: Any,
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
    if checkpoint.get("restore_profile") and checkpoint["restore_profile"] != restore_profile(settings):
        raise ConflictError("Embedding or vector storage configuration changed. Upload the bundle again.")
    if transfer.selected_action is OctxImportAction.UPDATE:
        _conflicts, _targets, current_revisions = await _analyze_conflicts(session, metadata)
        if current_revisions != dict(checkpoint.get("confirmed_target_revisions") or {}):
            raise ConflictError("a target source changed after confirmation; restart the import")
    upload = stored_upload(transfer, storage)
    if not upload.unchanged():
        raise ValidationError("knowledge bundle upload changed after validation")
    attempt_dir = storage.staging_dir(transfer.id) / f"import-{max(1, attempt)}"
    if attempt_dir.exists():
        attempt_dir = attempt_dir.with_name(f"{attempt_dir.name}-{new_id()}")
    attempt_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    inspected = await asyncio.to_thread(inspect_bundle_archive, upload.path, attempt_dir / "bundle")
    bundle_root = inspected["root"]
    metadata_by_id = {str(item["id"]): item for item in metadata["sources"]}
    bundle_source_by_id = {str(item["source_id"]): item for item in checkpoint["bundle_sources"]}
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
        session_factory = await engine_manager.get_sag_session_factory(target["source_config_id"])
        imported = await import_structured_plan(
            plan_path,
            target["id_namespace"],
            source_config_id=target["source_config_id"],
            source_name=str(source_metadata.get("name") or "Imported source"),
            session_factory=session_factory,
            on_commit=progress.graph_commit,
            resume=bool(checkpoint.get("restore_state")),
        )
        staged.append(
            {
                "target": target,
                "metadata": source_metadata,
                "plan_path": plan_path,
                "knowledge_path": knowledge_path,
                "session_factory": session_factory,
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
        reuse = (not checkpoint.get("reset_vectors") and bool(checkpoint.get("include_vectors", True))
                 and settings.octx_arrow_vector_reuse_enabled)
        # The Arrow reader writes its own SQLite indexes. Keep the saved plan immutable.
        vector_plan = item["plan_path"]
        if reuse:
            vector_plan = vector_plan.with_suffix(".vectors.sqlite3")
            await asyncio.to_thread(shutil.copyfile, item["plan_path"], vector_plan)
        await engine_manager.provision(target["source_config_id"])
        vector_stats = await rebuild_vectors(
            target["source_config_id"],
            vector_checkpoint,
            reuse_batch_size=settings.octx_reused_vector_batch_size,
            enable_vector_reuse=reuse,
            verify_checkpoint=True,
            on_checkpoint=progress.vector_callback(sum(expected.values())),
            session_factory=item["session_factory"],
            embedding_client=await engine_manager.get_sag_embedding(target["source_config_id"]),
            vector_store=await engine_manager._vector_store(target["source_config_id"]),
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
            sag_session_factory=item["session_factory"],
        )
    await _ensure_transfer_active(session, transfer, stage="before_activation")
    transition_transfer(transfer, OctxTransferStatus.SWITCHING)
    transfer.progress = 0.85
    merge_checkpoint(transfer, progress_detail={"phase": "activating"})
    await session.commit()
    upload_root = Path(settings.upload_dir)
    for item in staged:
        source_root = bundle_root / "sources" / item["metadata"]["slug"]
        with OctxPlanStore(item["plan_path"], item["target"]["id_namespace"], create=False) as plan:
            item["files"] = _restore_document_files(
                item["metadata"],
                item["target"],
                plan,
                bundle_source_root=source_root,
                upload_root=upload_root,
            )

    await _ensure_transfer_active(session, transfer, stage="before_publish")
    if checkpoint.get("restore_profile") and checkpoint["restore_profile"] != restore_profile(settings):
        raise ConflictError("Embedding or vector storage configuration changed during import.")
    if transfer.selected_action is OctxImportAction.UPDATE:
        _, current_targets, revisions = await _analyze_conflicts(session, metadata)
        if revisions != checkpoint["confirmed_target_revisions"] or current_targets != checkpoint["conflict_targets"]:
            raise ConflictError("a target source changed during import; restart the import")
    imported_sources = []
    old_partition_ids = []
    retained_partition_ids = []
    old_cleanup_targets: list[dict] = []
    for item in staged:
        target = item["target"]
        source_metadata = item["metadata"]
        source = await session.get(Source, target["target_source_id"])
        if source is not None and source.is_deleting:
            raise ConflictError("an import target is being deleted")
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
                config=sanitize_config(source_metadata.get("config") or {}),
                status=SourceStatus.ACTIVE,
            )
            session.add(source)
            await session.flush()
        else:
            retained, cleanup_targets = await _retire_knowledge_target(session, source)
            if retained:
                retained_partition_ids.append(source.sag_source_config_id)
            else:
                old_partition_ids.append(source.sag_source_config_id)
            old_cleanup_targets.extend(cleanup_targets)
            portable = sanitize_config(source_metadata.get("config") or {})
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
                    sag_source_id=plan.local_id("document", snapshot_id),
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
        imported_sources.append(
            {
                "bundle_source_id": target["source_id"],
                "source_id": source.id,
                "name": source.name,
                "document_count": source.document_count,
                "vector_mode": "reused" if item["vector_checkpoint"].get("reusable_roles") else "rebuilt",
            }
        )
    transfer.target_source_id = imported_sources[0]["source_id"] if len(imported_sources) == 1 else None
    transfer.progress = 1.0
    merge_checkpoint(
        transfer,
        imported_sources=imported_sources,
        progress_detail={
            "phase": "complete",
            "completed_sources": len(imported_sources),
            "total_sources": len(imported_sources),
        },
    )
    transition_transfer(transfer, OctxTransferStatus.READY)
    await session.commit()
    await session.refresh(transfer)
    await _collect_replaced_sources(
        old_partition_ids,
        old_cleanup_targets,
        retained_partition_ids=retained_partition_ids,
        engine_manager=engine_manager,
    )
    return transfer


async def _collect_replaced_sources(
    partition_ids: list[str],
    cleanup_targets: list[dict],
    *,
    retained_partition_ids: list[str],
    engine_manager: Any,
) -> None:
    """Best-effort removal of the partition, documents, and files an update replaced."""
    from sag_api.parsing.service import remove_parsed_sidecars

    for partition_id in partition_ids:
        try:
            await delete_source_partition(
                partition_id,
                sag_session_factory=await engine_manager.get_sag_session_factory(partition_id),
                vector_client=await engine_manager._vector_store(partition_id),
            )
        except Exception:
            logger.warning(
                "failed to delete replaced knowledge bundle partition=%s", partition_id, exc_info=True
            )
    for partition_id in (*partition_ids, *retained_partition_ids):
        try:
            await engine_manager.release(partition_id)
        except Exception:
            logger.warning(
                "failed to release replaced knowledge bundle partition=%s", partition_id, exc_info=True
            )
    for targets in cleanup_targets:
        for path in targets["artifact_paths"]:
            try:
                remove_parsed_sidecars(path)
            except Exception:
                logger.warning("failed to remove replaced knowledge bundle file=%s", path, exc_info=True)
        for directory in targets["candidate_directories"]:
            try:
                shutil.rmtree(directory, ignore_errors=True)
            except Exception:
                logger.warning(
                    "failed to remove replaced knowledge bundle directory=%s", directory, exc_info=True
                )
