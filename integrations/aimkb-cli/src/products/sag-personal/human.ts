import {
  isRecord,
  renderFallbackHuman,
  renderQuietHuman,
} from "../../shared/output/human.js";
import { redact } from "../../shared/output/redaction.js";
import type { CapabilitiesReport } from "./diagnostics/capabilities.js";
import type { DoctorReport } from "./diagnostics/doctor.js";
import type { PcdResult } from "./knowledge/pcd.js";
import { MAX_SEARCH_TOP_K } from "./knowledge/search.js";
import { resolveSearchImage, type ImageEndpoint } from "./knowledge/search-images.js";
import type { ConnectionOptions } from "./profile/resolve.js";

function renderCapabilities(report: CapabilitiesReport): string {
  const { server, connector, cli } = report;
  const list = (items: readonly string[] | null) =>
    items === null ? "unknown" : items.join(", ") || "none";
  const upload = ({ extensions, maxMb }: typeof server.upload) =>
    (extensions?.length === 0 ? "unrestricted extensions" : list(extensions)) +
    " / limit " + (maxMb === null ? "unknown" : maxMb + " MiB");
  const disabled = server.disabledStrategies === null ? null
    : Object.entries(server.disabledStrategies).map(([name, detail]) => {
        const reason = [detail.reason, detail.message].filter(Boolean).join(" - ");
        return name + " (" + (reason || "reason unknown") + ")";
      });
  const image = server.imageEmbeddingEnabled;
  const verified = Object.keys(report.permissions).filter((name) => report.permissions[name] === "allowed");
  return [
    (report.product ?? "AIM-KB") + " " + report.mode + " | " + report.status,
    "Sources: " + report.sourceCount + " visible, " + report.searchableSourceCount + " eligible for search",
    "Server capabilities: " + server.status,
    "  Default strategy: " + (server.defaultStrategy ?? "unknown"),
    "  Enabled strategies: " + list(server.searchStrategies),
    "  Disabled strategies: " + list(disabled),
    "  Image embedding: " + (image === null ? "unknown" : image ? "enabled" : "disabled"),
    "  Upload: " + upload(server.upload),
    "Connector: " + connector.status,
    "  Default source: " + (connector.defaultSourceId ?? connector.defaultSourceStatus),
    "  Declared operations: " + list(connector.capabilities),
    "  Upload: " + upload(connector.upload),
    "Verified access: " + list(verified) + " (other permissions unknown)",
    "CLI search strategies: " + list(cli.searchStrategies),
    "CLI operations: " + list(cli.implemented),
    "CLI client-v1 only: " + list(cli.clientV1Only),
    "CLI local upload limit: set by the local server",
    "CLI client-v1 upload limit: " + cli.clientV1UploadMaxMiB + " MiB (server may allow less)",
    "CLI not implemented: " + list(cli.notImplemented),
  ].join("\n") + "\n";
}

function renderDoctor(report: DoctorReport): string {
  const lines = [
    `AIM-KB doctor: ${report.status.toUpperCase()}`,
    `URL: ${report.url}`,
    ...report.checks.map(
      (check) =>
        `${check.status === "pass" ? "✓" : check.status === "warn" ? "!" : "✗"} ${check.name}: ${check.detail}${check.hint ? ` — ${check.hint}` : ""}`,
    ),
  ];
  return `${lines.join("\n")}\n`;
}

function renderSearchStatus(stats: Record<string, unknown>, topK?: number): string {
  const strategy = (name: unknown) =>
    typeof name === "string" && /^[a-z0-9_.-]+$/iu.test(name.trim()) ? name.trim() : "not reported";
  const flag = (value: unknown) => value === true ? "yes" : value === false ? "no" : "not reported";
  const requested = strategy(stats.requested_strategy);
  const effective = strategy(stats.effective_strategy);
  // JEV can fall back during scoring without changing the effective strategy.
  const jevFallback = stats.fallback_used === true && requested === "multi_jev" && effective === "multi_jev";
  const lines = [
    `Requested strategy: ${requested} | Effective strategy: ${effective}`,
    `Fallback: ${flag(stats.fallback_used)}${jevFallback ? " (JEV scoring incomplete)" : ""} | More matches: ${flag(stats.has_more)}`,
  ];
  if (stats.has_more === true) {
    const atLimit = topK === MAX_SEARCH_TOP_K || stats.requested_top_k === MAX_SEARCH_TOP_K;
    lines.push(atLimit
      ? `Results truncated. --top-k is at its maximum of ${MAX_SEARCH_TOP_K}. Narrow the query or restrict the search with --source.`
      : `Results truncated. Narrow the search or raise --top-k (maximum ${MAX_SEARCH_TOP_K}).`);
  }
  return lines.join("\n");
}

export interface SearchDisplayOptions extends ImageEndpoint {
  topK?: number;
}

function renderSearchImages(images: unknown, endpoint: ImageEndpoint): string {
  if (!Array.isArray(images) || !images.length) return "";
  const field = (value: unknown) => typeof value === "string"
    ? value.replace(/[\p{Cc}\u2028\u2029]+/gu, " ").trim() : "";
  const items = images.map((item, index) => {
    const image = isRecord(item) ? item : {};
    const id = field(image.id);
    const name = field(image.source_name);
    const sourceId = field(image.source_id);
    const source = name && sourceId && name !== sourceId ? `${name} (${sourceId})` : name || sourceId;
    const document = field(image.document_id);
    const heading = field(image.heading);
    const caption = field(image.caption);
    const link = resolveSearchImage(image.image_url, image.source_id, endpoint);
    return [
      `[${index + 1}]${id ? " " + id : ""}`,
      source && "  Source: " + source,
      document && "  Document: " + document,
      heading && "  Heading: " + heading,
      caption && "  Caption: " + caption,
      "url" in link ? "  URL: " + link.url : "  URL unavailable: " + link.error,
    ].filter(Boolean).join("\n");
  });
  return "Images:\n" + items.join("\n\n");
}

function renderSearch(value: Record<string, unknown>, options?: SearchDisplayOptions): string {
  const summary = typeof value.summary === "string" ? value.summary : "";
  const sections = Array.isArray(value.sections) ? value.sections.filter(isRecord) : [];
  const lines = [
    renderSearchStatus(isRecord(value.stats) ? value.stats : {}, options?.topK),
    summary,
    sections.length === 0 ? "No text matches returned." : "",
    ...sections.map((section) => {
      const source = section.source_name || section.source_id || "Unknown source";
      const heading = section.heading || "Result";
      const content = section.content || "";
      const reference = typeof section.evidence_ref === "string" ? `\nevidence_ref: ${section.evidence_ref}` : "";
      return `[${source}] ${heading}\n${content}${reference}`;
    }),
    // Images and sections are independent ranked lists, with no implicit pairing.
    options && renderSearchImages(value.images, options),
  ].filter(Boolean);
  return `${lines.join("\n\n")}\n`;
}

function renderPcd(data: PcdResult, quiet: boolean) {
  const lines = quiet ? [] : [
    data.document_count + " matched documents · " + data.row_count + " rows · " +
    data.indexed_documents + " indexed · " + data.incomplete_documents + " need review",
  ];
  if (!quiet && data.group_by !== "document" && data.group_by !== "row")
    lines.push(data.result_count + " distinct values · " + data.group_by);
  for (const hit of data.hits) {
    const rows = "rows" in hit ? hit.rows : [hit];
    const warnings = [hit.simulated && "simulated", hit.method === "ocr" && "OCR",
      rows.some(row => row.outside_range) && "outside stated range"].filter(Boolean);
    const location = hit.code + " · " + hit.revision_state + " · p." + hit.page +
      (rows.length > 1 ? " rows " : " row ") + rows.map(row => row.row_no).join(", ") +
      (warnings.length ? " [" + warnings.join(", ") + "]" : "");
    if ("value" in hit) {
      const value = hit.value + (data.group_by.endsWith("_mm") ? " mm" : "");
      lines.push(quiet ? value : value + " · " + hit.document_count + " documents · " +
        hit.row_count + " rows · example: " + location);
      continue;
    }
    lines.push(location);
    if (!quiet) {
      lines.push("  " + hit.source_name + " / " + hit.filename + " · " + hit.fastener + " · " + hit.device);
      if ("layers" in hit) lines.push("  " + hit.layers.map(layer => layer.material + " " + layer.thickness_mm + " mm").join(" → ") +
        " = " + hit.total_mm + " mm");
    }
  }
  if (!quiet && data.next_offset !== null) lines.push("Continue with --offset " + data.next_offset);
  return lines.length ? lines.join("\n") + "\n" : "";
}

function renderOutline(value: Record<string, unknown>): string {
  const filename = typeof value.filename === "string" ? value.filename : "Unknown";
  const items = Array.isArray(value.outline) ? value.outline.filter(isRecord) : [];
  const lines = items.map(
    (item) =>
      `${String(item.rank ?? 0).padStart(3)}. ${item.heading || "(untitled)"}  (chunk_id=${item.chunk_id})`,
  );
  return `${filename}\n${lines.join("\n")}\n`;
}

function renderGrep(value: Record<string, unknown>): string {
  const matches = Array.isArray(value.matches) ? value.matches.filter(isRecord) : [];
  const lines = matches.map(
    (match, index) => `[${index + 1}] ${match.heading || "Match"}\n${match.snippet}`,
  );
  return lines.length ? `${lines.join("\n\n")}\n` : "No matches.\n";
}

function renderRead(value: Record<string, unknown>): string {
  const filename = typeof value.filename === "string" ? value.filename : "Unknown";
  const total = typeof value.total_lines === "number" ? value.total_lines : 0;
  const offset = typeof value.offset === "number" ? value.offset : 1;
  const lines = Array.isArray(value.lines) ? value.lines.map(String) : [];
  const header = `${filename} · lines ${offset}-${offset + lines.length - 1} / ${total}`;
  return `${header}\n${lines.join("")}`;
}

function renderChunk(value: Record<string, unknown>, content: string, connection: ConnectionOptions): string {
  const header = `${value.title} · source ${value.source_id} · chunk ${value.chunk_id}`
    + ` · offset ${value.offset} / ${value.total_chars} code points`;
  const body = content || (value.total_chars === 0 ? "[Empty chunk]" : "[End of chunk]");
  const result = header + "\n" + body + (body.endsWith("\n") ? "" : "\n");
  if (typeof value.next_offset !== "number") return result;
  const paging = `--offset ${value.next_offset} --max-chars ${value.max_chars}`;
  // A reference has no server identity. Preserve the validated profile, and
  // never interpolate a user-supplied URL into a copyable shell command.
  if (connection.url && !connection.profile) {
    return result + "\nContinue: rerun the same command with the same --url and set " + paging + "\n";
  }
  const profile = connection.profile ? " --profile " + connection.profile : "";
  return result + `\nContinue: aimkb${profile} read-chunk --evidence-ref ${value.evidence_ref} ${paging}\n`;
}

function renderEntityContext(value: Record<string, unknown>): string {
  const name = typeof value.name === "string" ? value.name : "Unknown";
  const type = typeof value.type === "string" ? value.type : "";
  const source = typeof value.source_name === "string" ? value.source_name : "";
  const context = typeof value.context === "string" ? value.context : "";
  const match = value.match_type === "substring" ? " [substring match]" : "";
  return `Entity: ${name}${type ? ` (${type})` : ""}${match}\nSource: ${source}\n\n${context}\n`;
}

function renderTask(value: Record<string, unknown>): string {
  const reprocess = value.operation === "documents.reprocess";
  const deletion = value.operation === "documents.delete";
  const job = isRecord(value.job) ? value.job : reprocess || deletion ? undefined : "attempts" in value ? value : undefined;
  const doc = isRecord(value.document) ? value.document : undefined;
  const jobId = job?.id ?? value.jobId ?? value.job_id;
  const sourceId = job?.source_id ?? doc?.source_id ?? value.sourceId ?? value.source_id;
  const documentId = job?.document_id ?? doc?.id ?? value.documentId ?? value.document_id;
  const lines = ["Request accepted" + (value.outcome === "confirmed" ? " (confirmed)" : "")];
  if (value.operationKey) lines.push("Operation key  " + value.operationKey);
  if (sourceId) lines.push("Source  " + sourceId);
  if (documentId) lines.push("Document  " + documentId);
  if (deletion && value.filename) lines.push("Target  " + value.sourceName + " / " + value.filename);
  if (value.operation === "documents.upload" && value.status) lines.push("Document at upload  " + value.status);
  if (value.operation === "documents.ingest" && value.status) lines.push("Document at submission  " + value.status);
  if (job) {
    const progress = typeof job.progress === "number" ? " · " + Math.round(job.progress * 100) + "%" : "";
    lines.push("Job " + jobId + " · " + job.type + " · " + job.status + progress);
    if (job.error) lines.push("Job error  " + job.error);
  } else if ((reprocess || deletion) && jobId && value.status) {
    lines.push("Job " + jobId + " · " + value.type + " · " + value.status + " at submission");
  } else if (jobId) lines.push("Job " + jobId + " · status not checked");
  if (doc) lines.push("Document status  " + doc.status + " · " + doc.progress + "%");
  if (typeof doc?.processed_images === "number" && typeof doc.total_images === "number") {
    const reused = typeof doc.reused_images === "number" ? " · reused " + doc.reused_images : "";
    const failed = typeof doc.failed_images === "number" ? " · failed " + doc.failed_images : "";
    lines.push("Images  " + doc.processed_images + "/" + doc.total_images + reused + failed);
  }
  if (job || doc) {
    if ((job ?? doc)?.status === "paused") lines.push("Paused. Waiting stopped.");
    else if (value.jobFinished === true) lines.push("Job finished.");
    else if (value.jobFinished === false) lines.push("Job still in progress.");
    else lines.push("No job ID returned. Only the document was checked.");
  }
  if (deletion) lines.push(value.deletionVerified === true
    ? "Deletion verified. Cleanup succeeded and the document is absent from the source list."
    : "Cleanup has not been verified. Check the job and source list before any further action.");
  else lines.push("Knowledge availability  " + (value.knowledgeAvailable === true ? "published"
    : value.knowledgeAvailable === false ? "not published" : "unverified"));
  if (value.restartRequired && value.hint) lines.push(String(value.hint));
  if (Array.isArray(value.checks)) lines.push(...value.checks.map(String));
  return lines.join("\n") + "\n";
}

export function renderPersonalHuman(
  value: unknown, quiet = false, search?: SearchDisplayOptions, connection: ConnectionOptions = {},
): string {
  value = redact(value);
  if (isRecord(value) && "indexed_documents" in value && "row_count" in value && Array.isArray(value.hits)) {
    return renderPcd(value as unknown as PcdResult, quiet);
  }
  if (isRecord(value) && typeof value.path === "string" && "media_type" in value
    && "image_url" in value && "bytes" in value && "source_id" in value) {
    if (quiet) return value.path + "\n";
    return `Saved: ${value.path}\n${value.media_type} · ${value.bytes} bytes\n`
      + `Source: ${value.source_id}\nURL: ${value.image_url}\n`;
  }
  if (isRecord(value) && "evidence_ref" in value && "chunk_id" in value
    && "total_chars" in value && typeof value.content === "string") {
    return quiet ? value.content : renderChunk(value, value.content, connection);
  }
  if (quiet) {
    const rendered = renderQuietHuman(value);
    if (rendered !== undefined) return rendered;
  }
  if (isRecord(value) && value.operation === "sources.create" && value.verified === true) {
    if (quiet) return value.id + "\n";
    return [
      "Source creation confirmed", "ID  " + value.id, "Name  " + JSON.stringify(value.name),
      "Status  " + value.status, "Connector  " + value.connector_kind,
      "Operation key  " + value.operationKey,
      ...(Array.isArray(value.checks) && value.checks[1] ? ["Check  " + value.checks[1]] : []),
    ].join("\n") + "\n";
  }
  if (isRecord(value) && value.accepted === true && "jobFinished" in value) return renderTask(value);
  if (isRecord(value) && "server" in value && "connector" in value && "cli" in value && "permissions" in value) {
    return renderCapabilities(value as unknown as CapabilitiesReport);
  }
  if (isRecord(value) && Array.isArray(value.checks) && "summary" in value) {
    return renderDoctor(value as unknown as DoctorReport);
  }
  if (isRecord(value) && Array.isArray(value.sections) && "query" in value) {
    return renderSearch(value, search);
  }
  if (isRecord(value) && Array.isArray(value.outline) && "filename" in value) {
    return renderOutline(value);
  }
  if (isRecord(value) && Array.isArray(value.matches) && "pattern" in value) {
    return renderGrep(value);
  }
  if (isRecord(value) && Array.isArray(value.lines) && "total_lines" in value) {
    return renderRead(value);
  }
  if (isRecord(value) && "entity_id" in value && "context" in value) {
    return renderEntityContext(value);
  }
  return renderFallbackHuman(value, false);
}
