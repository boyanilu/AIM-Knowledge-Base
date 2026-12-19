import { redact } from "./redaction.js";

export function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function renderRows(rows: Record<string, unknown>[]): string {
  if (!rows.length) return "No results.\n";
  const preferredColumns = [
    "current",
    "id",
    "name",
    "filename",
    "status",
    "url",
    "endpoint",
    "document_count",
    "chunk_count",
    "progress",
  ];
  const available = new Set(rows.flatMap((row) => Object.keys(row)));
  const columns = preferredColumns.filter((column) => available.has(column));
  const selected = columns.length ? columns : Object.keys(rows[0] ?? {});
  const widths = selected.map((column) =>
    Math.max(column.length, ...rows.map((row) => String(row[column] ?? "").length)),
  );
  const line = (values: unknown[]) =>
    values
      .map((value, index) => String(value ?? "").padEnd(widths[index] ?? 0))
      .join("  ")
      .trimEnd();
  return `${[
    line(selected),
    line(widths.map((width) => "-".repeat(width))),
    ...rows.map((row) => line(selected.map((column) => row[column]))),
  ].join("\n")}\n`;
}

export function renderQuietHuman(value: unknown): string | undefined {
  if (Array.isArray(value)) {
    return `${value
      .map((item) =>
        isRecord(item) ? (item.id ?? item.name ?? JSON.stringify(item)) : item,
      )
      .join("\n")}\n`;
  }
  if (isRecord(value) && typeof value.summary === "string") {
    return `${value.summary}\n`;
  }
  return undefined;
}

export function renderFallbackHuman(value: unknown, quiet = false): string {
  value = redact(value);
  if (quiet) {
    const rendered = renderQuietHuman(value);
    if (rendered !== undefined) return rendered;
  }
  if (Array.isArray(value) && value.every(isRecord)) return renderRows(value);
  if (typeof value === "string") return `${value}\n`;
  return `${JSON.stringify(value, null, 2)}\n`;
}
