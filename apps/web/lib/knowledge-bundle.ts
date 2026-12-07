import type {
  KnowledgeBundleSource,
  KnowledgeBundleTransfer,
  KnowledgeBundleTransferStatus,
  Source,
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

export function knowledgeBundleSources(transfer: KnowledgeBundleTransfer) {
  return transfer.sources
    ?? transfer.manifest?.sources
    ?? transfer.bundle_metadata?.sources
    ?? transfer.imported_sources
    ?? [];
}

export interface KnowledgeBundleConflictMatch {
  source: KnowledgeBundleSource;
  existingSource: Source | null;
  targetSourceId?: string;
}

export function detectKnowledgeBundleConflicts(
  transfer: KnowledgeBundleTransfer,
  existingSources: readonly Source[],
): KnowledgeBundleConflictMatch[] {
  const existingById = new Map(existingSources.map((source) => [source.id, source]));
  const existingByName = new Map(
    existingSources.map((source) => [source.name.trim().toLowerCase(), source]),
  );

  const matches: KnowledgeBundleConflictMatch[] = [];
  const matchedDeclarations = new Set<object>();
  for (const source of knowledgeBundleSources(transfer)) {
    const sourceId = source.source_id ?? source.id;
    const conflict = transfer.conflicts?.find((item) =>
      (sourceId && (item.source_id === sourceId || item.bundle_source_id === sourceId)) ||
      (item.source_name ?? item.name)?.trim().toLowerCase() === source.name.trim().toLowerCase(),
    );
    const declaredTargetId = conflict?.existing_source_id ?? conflict?.target_source_id;
    const existingSource = (declaredTargetId ? existingById.get(declaredTargetId) : undefined)
      ?? existingByName.get(source.name.trim().toLowerCase())
      ?? null;
    if (!conflict && !existingSource) continue;
    if (conflict) matchedDeclarations.add(conflict);
    matches.push({
      source,
      existingSource,
      targetSourceId: declaredTargetId ?? existingSource?.id,
    });
  }

  for (const conflict of transfer.conflicts ?? []) {
    if (matchedDeclarations.has(conflict)) continue;
    const name = conflict.source_name ?? conflict.name ?? conflict.target_source_name;
    if (!name) continue;
    const targetSourceId = conflict.existing_source_id ?? conflict.target_source_id;
    const existingSource = (targetSourceId ? existingById.get(targetSourceId) : undefined)
      ?? existingByName.get(name.trim().toLowerCase())
      ?? null;
    matches.push({
      source: {
        source_id: conflict.bundle_source_id ?? conflict.source_id,
        name,
      },
      existingSource,
      targetSourceId: targetSourceId ?? existingSource?.id,
    });
  }
  return matches;
}

export function isSupportedKnowledgeBundleFile(file: File) {
  return /\.(?:zip|octx)$/i.test(file.name);
}

export function isLegacyKnowledgeBundleFile(file: File) {
  return /\.octx$/i.test(file.name);
}

export function knowledgeBundleArtifactFilename(transfer: KnowledgeBundleTransfer) {
  const serverName = transfer.artifact_filename ?? transfer.artifact_name;
  const stem = (serverName || `knowledge-bundle-${transfer.id}`)
    .replace(/\.zip$/i, "")
    .replace(/[<>:"/\\|?*\u0000-\u001F]/g, "_")
    .replace(/[. ]+$/g, "")
    .slice(0, 120) || "knowledge-bundle";
  return `${stem}.zip`;
}
