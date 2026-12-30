"""Checkpoint and hand off unpublished ZIP imports without inheriting an old decision."""

from __future__ import annotations

import hashlib
import json
import shutil
from copy import deepcopy
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from sag_api.core.config import Settings
from sag_api.core.errors import ConflictError
from sag_api.db.models import OctxTransfer, Source
from sag_api.enums import OctxImportAction, OctxTransferDirection, OctxTransferStatus
from sag_api.sag.image_vectors import vector_target
from sag_api.sag.octx_importer import import_segment_ends
from sag_api.sag.octx_vector_protocol import configured_embedding_identity
from sag_api.services.knowledge_bundle_errors import RESTART_REQUIRED, public_import_error
from sag_api.services.knowledge_bundle_export import TRANSFER_KIND, KnowledgeBundleStorage, file_sha256
from sag_api.services.octx_checkpoint import has_import_progress, merge_checkpoint
from sag_api.services.octx_transfer_common import _ensure_transfer_active


def restore_profile(settings: Settings, sources: list[dict] | None = None) -> str:
    # Change the format version when the mapping or cursor semantics change.
    profile = [
        3, configured_embedding_identity(settings), settings.sag_vector_provider,
        vector_target(settings), settings.octx_arrow_vector_reuse_enabled,
    ]
    # Older clients can read the same Arrow columns but make a different reuse decision.
    # Only invalidate those checkpoints, leaving legacy ZIPs resumable.
    portable = [(source.get("image_vectors") or {}).get("portable") for source in sources or ()]
    if any(portable):
        versioned = any(isinstance(item, dict) and ":" in str(item.get("model")) for item in portable)
        profile.append("portable-images.v2" if versioned else "portable-images.v1")
    return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()


def has_saved_progress(transfer: OctxTransfer) -> bool:
    saved = transfer.checkpoint or {}
    return bool(
        transfer.status is OctxTransferStatus.FAILED and not transfer.cancellation_requested
        and transfer.selected_action and transfer.upload_sha256 and saved.get("requested_by_user_id")
        and saved.get("restore_targets") and has_import_progress(saved, staged=bool(transfer.staging_key))
    )


def requires_restart(transfer: OctxTransfer) -> bool:
    phase = (transfer.checkpoint.get("progress_detail") or {}).get("phase")
    return public_import_error(transfer.error, phase=phase)["code"] in RESTART_REQUIRED


async def resume_candidate(
    session: AsyncSession,
    transfer: OctxTransfer,
    targets: dict[str, str],
    revisions: dict[str, int],
    profile: str,
    *,
    preview: bool = False,
) -> OctxTransfer | None:
    """Only the latest confirmed attempt for this owner and byte-identical ZIP may be continued."""
    owner = (transfer.checkpoint or {}).get("requested_by_user_id")
    if not owner or not transfer.upload_sha256:
        return None
    previous = await session.scalar(
        select(OctxTransfer).where(
            OctxTransfer.id != transfer.id,
            OctxTransfer.direction == OctxTransferDirection.IMPORT,
            OctxTransfer.upload_sha256 == transfer.upload_sha256,
            OctxTransfer.selected_action.is_not(None),
            OctxTransfer.checkpoint["transfer_kind"].as_string() == TRANSFER_KIND,
            OctxTransfer.checkpoint["requested_by_user_id"].as_string() == owner,
        ).order_by(OctxTransfer.created_at.desc(), OctxTransfer.id.desc()).limit(1)
        .execution_options(populate_existing=True)
    )
    if previous is None or not has_saved_progress(previous):
        return None
    if requires_restart(previous):
        return None
    saved = previous.checkpoint
    plans = saved["restore_targets"]
    if saved.get("restore_profile") != profile:
        return None
    if previous.selected_action is OctxImportAction.UPDATE:
        expected = saved.get("conflict_targets")
        if preview and expected and (choices := saved.get("target_source_ids")):
            # Preview knows only unique matches. Claiming still requires every
            # ambiguous choice to be confirmed again against this exact ZIP.
            expected = {key: value for key, value in expected.items() if key not in choices}
        if revisions != saved.get("confirmed_target_revisions") or targets != expected:
            return None
    # A partition that has been published must never accept another write.
    if await session.scalar(select(Source.id).where(
        Source.sag_source_config_id.in_([plan["source_config_id"] for plan in plans]),
    ).limit(1)):
        return None
    return previous


def resume_offer(previous: OctxTransfer) -> dict:
    detail = previous.checkpoint.get("progress_detail") or {}
    choices = previous.checkpoint.get("target_source_ids")
    return {
        "action": previous.selected_action.value,
        **({"target_source_ids": choices} if choices else {}),
        "reset_vectors": bool(previous.checkpoint.get("reset_vectors")),
        "progress": previous.progress,
        **{key: detail[key] for key in (
            "phase", "source_index", "total_sources", "completed_segments", "total_segments",
            "completed_records", "total_records",
        ) if key in detail},
    }


async def claim_resume(
    session: AsyncSession, transfer: OctxTransfer, targets: dict[str, str], revisions: dict[str, int],
    *, action: str, reset_vectors: bool, profile: str,
) -> OctxTransfer | None:
    checkpoint = transfer.checkpoint
    offer = (checkpoint.get("progress_detail") or {}).get("resume")
    if not offer or offer["action"] != action or offer["reset_vectors"] != reset_vectors:
        return None
    previous = await resume_candidate(session, transfer, targets, revisions, profile)
    if previous is None or previous.id != checkpoint.get("resume_candidate_id"):
        raise ConflictError("Saved import is no longer available. Upload the ZIP again or start over.")
    # This claim and the new job are committed together. SQLite ignores FOR UPDATE.
    claimed = await session.execute(
        update(OctxTransfer).where(
            OctxTransfer.id == previous.id,
            OctxTransfer.status == OctxTransferStatus.FAILED,
            OctxTransfer.cancellation_requested.is_(False),
            OctxTransfer.checkpoint["resumed_by"].as_string().is_(None),
        ).values(checkpoint={**previous.checkpoint, "resumed_by": transfer.id})
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        raise ConflictError("Another upload has already continued this import.")
    return previous


async def discard_saved_imports(session: AsyncSession, transfer: OctxTransfer) -> None:
    """Starting over retires only unclaimed attempts for this uploader and identical ZIP."""
    owner = transfer.checkpoint.get("requested_by_user_id")
    if not owner or not transfer.upload_sha256:
        return
    await session.execute(
        update(OctxTransfer).where(
            OctxTransfer.direction == OctxTransferDirection.IMPORT,
            OctxTransfer.upload_sha256 == transfer.upload_sha256,
            OctxTransfer.status == OctxTransferStatus.FAILED,
            OctxTransfer.checkpoint["transfer_kind"].as_string() == TRANSFER_KIND,
            OctxTransfer.checkpoint["requested_by_user_id"].as_string() == owner,
            OctxTransfer.checkpoint["restore_targets"][0]["source_config_id"].as_string().is_not(None),
            OctxTransfer.checkpoint["resumed_by"].as_string().is_(None),
        ).values(cancellation_requested=True).execution_options(synchronize_session=False)
    )


def copy_saved_plan(storage: KnowledgeBundleStorage, receipt: dict, destination: Path) -> bool:
    """The plan is a cache. Rebuild it from the new validated archive if it has changed or expired."""
    if not receipt.get("key") or not receipt.get("sha256"):
        return False
    try:
        source = storage.resolve_key(receipt["key"])
        shutil.copyfile(source, destination)
        if file_sha256(destination) == receipt["sha256"]:
            return True
    except (OSError, ValueError):
        pass
    destination.unlink(missing_ok=True)
    return False


class ImportProgress:
    """Persist small per-source receipts, separately from the public, path-free progress detail."""

    def __init__(self, session: AsyncSession, transfer: OctxTransfer, index: int):
        self.session = session
        self.transfer = transfer
        self.index = index
        self.total_sources = len(transfer.checkpoint["restore_targets"])
        self.state = dict(transfer.checkpoint.get("restore_state") or {})
        self.source = dict(self.state.get(str(index)) or {})
        self.state[str(index)] = self.source

    async def graph_commit(self, completed: int, total: int) -> None:
        await self.save("restoring_structure", completed, total)

    def vector_callback(self, total: int):
        async def save_cursor(cursor: dict) -> None:
            if cursor.get("batch_state") == "completed":
                await self.save("restoring_vectors", sum(cursor["counts"].values()), total, cursor=cursor)

        return save_cursor

    async def save(self, phase: str, completed: int, total: int, **private) -> None:
        segments = import_segment_ends(total)
        done = sum(end <= completed for end in segments)
        prior = self.source.get(phase) or {}
        if phase == "restoring_vectors" and done <= prior.get("segments", 0):
            return
        await _ensure_transfer_active(self.session, self.transfer, stage=phase)
        self.source[phase] = {
            "completed": completed, "total": total, "segments": done, **deepcopy(private),
        }
        # Preserve the existing phase weights. Never rewind the visible progress
        # while revalidating an earlier stage on a retry.
        fraction = completed / total if total else 1
        if phase == "restoring_images":
            progress = 0.80 + 0.05 * (self.index + fraction) / self.total_sources
        elif phase == "restoring_vectors":
            progress = 0.45 + 0.35 * (self.index + fraction) / self.total_sources
        else:
            within_source = 0.3 * fraction if phase == "building_plan" else 0.3 + 0.7 * fraction
            progress = 0.15 + 0.25 * (self.index + within_source) / self.total_sources
        detail = {
            "phase": phase, "source_index": self.index + 1, "total_sources": self.total_sources,
            "completed_records": completed, "total_records": total,
            "completed_segments": done, "total_segments": len(segments),
            "resumed": bool(self.transfer.checkpoint.get("resumed_from")),
        }
        if progress < self.transfer.progress:
            detail = self.transfer.checkpoint["progress_detail"]
        self.transfer.progress = max(progress, self.transfer.progress)
        merge_checkpoint(self.transfer, restore_state=deepcopy(self.state), progress_detail=detail)
        await self.session.commit()
