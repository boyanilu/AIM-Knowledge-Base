from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from sag_api.enums import OctxTransferDirection, OctxTransferStatus
from sag_api.services.knowledge_bundle_errors import public_import_error

# 只有需要人工决策或已完成时，客户端才真正消费信源下的文档明细。
# 其余状态下轮询频率高（600ms），只返回信源摘要，避免响应体随文档数量膨胀。
_DETAIL_STATUSES = frozenset(
    {OctxTransferStatus.DECISION_REQUIRED, OctxTransferStatus.READY}
)


class KnowledgeBundleExportCreate(BaseModel):
    source_ids: list[str] = Field(default_factory=list, max_length=256)
    all_sources: bool = False
    include_originals: bool = True
    include_vectors: bool = True

    @field_validator("source_ids")
    @classmethod
    def _normalize_source_ids(cls, value: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(item.strip() for item in value if item.strip()))
        if len(normalized) != len(value):
            raise ValueError("source_ids must be non-empty and unique")
        return normalized

    @model_validator(mode="after")
    def _validate_selection(self):
        if self.all_sources and self.source_ids:
            raise ValueError("source_ids and all_sources are mutually exclusive")
        if not self.all_sources and not self.source_ids:
            raise ValueError("select source_ids or all_sources")
        return self


class FailedImportOut(BaseModel):
    id: str
    created_at: datetime
    source_name: str | None


class KnowledgeBundleImportDecision(BaseModel):
    action: Literal["new", "update", "cancel"]
    decision_token: str = Field(min_length=1)
    target_source_ids: dict[str, str | None] | None = None
    reset_vectors: bool = False
    resume: bool = True


class KnowledgeBundleTransferOut(BaseModel):
    transfer_id: str
    direction: OctxTransferDirection
    status: OctxTransferStatus
    progress: float
    source_ids: list[str] = Field(default_factory=list)
    sources: list[dict] = Field(default_factory=list)
    skipped_sources: list[dict] = Field(default_factory=list)
    imported_sources: list[dict] = Field(default_factory=list)
    include_originals: bool = True
    include_vectors: bool = True
    reset_vectors: bool = False
    allowed_actions: list[str] = Field(default_factory=list)
    decision_token: str | None = None
    conflicts: list[dict] = Field(default_factory=list)
    record_counts: dict = Field(default_factory=dict)
    progress_detail: dict = Field(default_factory=dict)
    validation_report: dict | None = None
    package_digest: str | None = None
    artifact_name: str | None = None
    warnings: list = Field(default_factory=list)
    error: dict | None = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_transfer(cls, transfer) -> KnowledgeBundleTransferOut:
        checkpoint = dict(transfer.checkpoint or {})
        progress_detail = dict(checkpoint.get("progress_detail") or {})
        error = transfer.error
        if transfer.direction == OctxTransferDirection.IMPORT:
            if error is not None:
                error = public_import_error(error, phase=progress_detail.get("phase"))
            progress_detail.pop("can_resume", None)
            progress_detail.pop("restore_config_changed", None)
            if transfer.status == OctxTransferStatus.FAILED and checkpoint.get("restore_state"):
                from sag_api.services.knowledge_bundle_import import failed_restore_detail

                progress_detail.update(failed_restore_detail(transfer))
        raw_sources = list(
            checkpoint.get("bundle_metadata", {}).get("sources")
            or checkpoint.get("sources")
            or []
        )
        manifests = {
            str(item.get("source_id")): item
            for item in checkpoint.get("bundle_sources") or []
            if isinstance(item, dict)
        }
        profiles = {
            str(item.get("source_id")): item
            for item in checkpoint.get("model_profiles", {}).get("sources") or []
            if isinstance(item, dict)
        }
        restored = {
            str(item["bundle_source_id"]): item
            for item in checkpoint.get("imported_sources") or []
            if item.get("bundle_source_id")
        }
        sources = []
        for raw in raw_sources:
            if not isinstance(raw, dict):
                continue
            item = dict(raw)
            source_id = str(item.get("source_id") or item.get("id") or "")
            item["source_id"] = source_id
            if manifest := manifests.get(source_id):
                for key in (
                    "counts",
                    "originals_included",
                    "vector_valid",
                    "vector_status",
                    "vector_identity_status",
                    "vector_reuse_roles",
                    "vector_rebuild_roles",
                    "vector_counts",
                    "image_index",
                ):
                    if key in manifest:
                        item[key] = manifest[key]
            if profile := profiles.get(source_id):
                for key in (
                    "extraction_model",
                    "extraction_models",
                    "embedding_model",
                    "vectors_included",
                    "vector_roles",
                ):
                    if key in profile:
                        item[key] = profile[key]
            if result := restored.get(source_id):
                for key in ("image_index", "vector_counts"):
                    if result.get(key):
                        item[key] = result[key]
            counts = item.get("counts")
            if isinstance(counts, dict) and counts.get("documents") is not None:
                item["document_count"] = counts["documents"]
            if transfer.status not in _DETAIL_STATUSES:
                item.pop("documents", None)
            sources.append(item)
        return cls(
            transfer_id=transfer.id,
            direction=transfer.direction,
            status=transfer.status,
            progress=transfer.progress,
            source_ids=[str(item.get("source_id") or item.get("id")) for item in sources],
            sources=sources,
            skipped_sources=list(checkpoint.get("skipped_sources") or []),
            imported_sources=list(checkpoint.get("imported_sources") or []),
            include_originals=bool(checkpoint.get("include_originals", True)),
            include_vectors=bool(checkpoint.get("include_vectors", True)),
            reset_vectors=bool(checkpoint.get("reset_vectors", False)),
            allowed_actions=list(checkpoint.get("allowed_actions") or []),
            decision_token=checkpoint.get("decision_token"),
            conflicts=list(checkpoint.get("conflicts") or []),
            record_counts=dict(checkpoint.get("record_counts") or {}),
            progress_detail=progress_detail,
            validation_report=transfer.validation_report,
            package_digest=transfer.package_digest,
            artifact_name=(f"knowledge-bundle-{transfer.id}.zip" if transfer.artifact_key else None),
            warnings=list(transfer.warnings or []),
            error=error,
            created_at=transfer.created_at,
            updated_at=transfer.updated_at,
        )
