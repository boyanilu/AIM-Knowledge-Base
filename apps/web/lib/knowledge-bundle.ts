import type {
  KnowledgeBundleTransfer,
  KnowledgeBundleTransferStatus,
} from "./types";

const PENDING_STATUSES = new Set<KnowledgeBundleTransferStatus>([
  "UPLOADED",
  "VALIDATING",
  "QUEUED",
  "RUNNING",
  "IMPORTING",
  "INDEXING",
  "SWITCHING",
  "EXPORTING",
  "PACKAGING",
]);

export function normalizedKnowledgeBundleStatus(
  status: KnowledgeBundleTransferStatus,
): KnowledgeBundleTransferStatus {
  return status.toUpperCase() as KnowledgeBundleTransferStatus;
}

export function isKnowledgeBundleTransferPending(
  status: KnowledgeBundleTransferStatus,
) {
  return PENDING_STATUSES.has(normalizedKnowledgeBundleStatus(status));
}

export function knowledgeBundleProgressPercent(progress: number) {
  if (!Number.isFinite(progress) || progress <= 0) return 0;
  const percent = progress <= 1 ? progress * 100 : progress;
  return Math.max(0, Math.min(100, Math.round(percent)));
}

export function isSupportedKnowledgeBundleFile(file: File) {
  return /\.(?:zip|octx)$/i.test(file.name);
}

export function isLegacyKnowledgeBundleFile(file: File) {
  return /\.octx$/i.test(file.name);
}

export function knowledgeBundleArtifactFilename(transfer: KnowledgeBundleTransfer) {
  const stem = (transfer.artifact_name || `knowledge-bundle-${transfer.id}`)
    .replace(/\.zip$/i, "")
    .replace(/[<>:"/\\|?*\u0000-\u001F]/g, "_")
    .replace(/[. ]+$/g, "")
    .slice(0, 120) || "knowledge-bundle";
  return `${stem}.zip`;
}
