import { readFile, stat } from "node:fs/promises";
import type { DocumentIngest } from "@zleap-ai/sag-sdk/personal";
import { z } from "zod";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";

export interface IngestOptions {
  source: string;
  text?: string;
  textFile?: string;
  messagesFile?: string;
  title?: string;
}

const invalid = (message: string) =>
  new CliError("INVALID_ARGUMENT", message, { exitCode: exitCodes.invalidArgument });

// Check whitespace without modifying Markdown indentation, hard breaks or newlines.
// JSON escapes can represent unpaired surrogates even in a valid UTF-8 file.
const unicode = z.string().refine(value => !/[\uD800-\uDFFF]/u.test(value));
const body = unicode.refine(value => value.trim().length > 0);
// Local MessageItem accepts null for missing metadata. The SDK only accepts
// optional strings. Keep extra device fields in the original operation digest
// and let the SDK project them out of its HTTP payload as before.
const metadata = unicode.optional();
const deviceMessages = z.array(z.looseObject({
  text: body, author: metadata, role: metadata, ts: metadata, thread: metadata,
})).min(1);
const localMetadata = unicode.nullable().transform(value => value ?? undefined).optional();
const messages = z.array(z.object({
  text: body, author: localMetadata, role: localMetadata, ts: localMetadata, thread: localMetadata,
})).min(1);

export const ingestFields = {
  text: body.optional(), title: unicode.optional(), messages: messages.optional(),
};

async function readUtf8(file: string, preserveBom = false) {
  if (!file.trim()) throw invalid("Expected a non-empty input file path");
  let bytes: Buffer;
  try {
    if (!(await stat(file)).isFile()) throw invalid("Expected a regular input file");
    bytes = await readFile(file);
  } catch (error) {
    if (error instanceof CliError) throw error;
    if ((error as NodeJS.ErrnoException).code === "ENOENT")
      throw new CliError("FILE_NOT_FOUND", "Input file not found", { exitCode: exitCodes.invalidArgument });
    throw invalid("Cannot read the input file");
  }
  try {
    // Preserve the legacy device text-file fingerprint, including a leading BOM.
    return new TextDecoder("utf-8", { fatal: true, ignoreBOM: preserveBom }).decode(bytes);
  } catch {
    throw invalid("Expected a UTF-8 input file");
  }
}

// A backend validation error or processing failure may quote the entire input.
// Keep the verified status, operation key and locally generated recovery steps.
export function ingestFailure(error: CliError) {
  const { status, details } = error.metadata;
  const job = details?.job;
  const response = status !== undefined && details?.stage !== undefined;
  if (!response && !job) return error;
  const message = !response ? error.message
    : details.accepted ? "Ingestion accepted. Could not verify processing status (HTTP " + status + ")."
    : "Could not verify the ingestion response (HTTP " + status + ").";
  return new CliError(error.code, message, {
    exitCode: error.exitCode, hint: error.hint, status,
    details: {
      ...details,
      ...(job && typeof job === "object" ? { job: { ...job, error: "[withheld]" } } : {}),
    },
  });
}

export async function readIngest(options: IngestOptions, local: boolean): Promise<DocumentIngest> {
  const { text, textFile, messagesFile, title } = options;
  if ([text, textFile, messagesFile].filter(value => value !== undefined).length !== 1)
    throw invalid("Choose exactly one of --text, --text-file or --messages-file");
  if (!unicode.optional().safeParse(title).success) throw invalid("Invalid Unicode in --title");
  const header = (local ? title?.trim() : title) ? { title } : {};
  if (messagesFile !== undefined) {
    const content = await readUtf8(messagesFile);
    let value: unknown;
    try {
      value = JSON.parse(content);
    } catch {
      // Native JSON errors can quote the submitted messages.
      throw invalid("Expected a JSON array in --messages-file");
    }
    const parsed = (local ? messages : deviceMessages).safeParse(value);
    if (!parsed.success) throw invalid("Expected a non-empty message array with non-blank text and optional string metadata");
    return { ...header, messages: parsed.data };
  }
  const content = textFile !== undefined ? await readUtf8(textFile, !local) : text;
  const parsed = body.safeParse(content);
  if (!parsed.success) throw invalid("Expected non-blank Unicode text");
  return { ...header, text: parsed.data };
}
