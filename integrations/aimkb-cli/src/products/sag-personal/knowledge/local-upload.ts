import { createReadStream, statSync, type BigIntStats } from "node:fs";
import { stat } from "node:fs/promises";
import path from "node:path";
import { SagClient, type SagClientOptions } from "@zleap-ai/sag-sdk/personal";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { toPersonalCliError } from "./client.js";

const mime = new Map([
  ["txt", "text/plain"], ["md", "text/markdown"], ["markdown", "text/markdown"],
  ["json", "application/json"], ["pdf", "application/pdf"],
]);
const extension = (name: string) => name.includes(".") ? name.slice(name.lastIndexOf(".") + 1).toLowerCase() : "";
const invalid = (message: string) => new CliError("INVALID_ARGUMENT", message, { exitCode: exitCodes.invalidArgument });
const fileChanged = () => new CliError("FILE_CHANGED", "Upload file changed while preparing the request", {
  exitCode: exitCodes.invalidArgument,
});

// Read only metadata until the service has supplied its current admission rules.
export class LocalUpload {
  readonly name: string;
  readonly size: number;

  private constructor(private readonly location: string, private readonly initial: BigIntStats) {
    this.name = path.basename(location);
    this.size = Number(initial.size);
  }

  static async open(input: string) {
    if (!input.trim()) throw invalid("Specify one upload file");
    const location = path.resolve(input);
    const initial = await stat(location, { bigint: true }).catch(() => null);
    if (!initial) throw new CliError("FILE_NOT_FOUND", "Cannot read the upload file", {
      exitCode: exitCodes.invalidArgument,
    });
    if (!initial.isFile()) throw invalid("Upload requires one regular file");
    if (!initial.size) throw invalid("Cannot upload an empty file");
    return new LocalUpload(location, initial);
  }

  assertUnchanged() {
    let current: BigIntStats;
    try {
      current = statSync(this.location, { bigint: true });
    } catch {
      throw fileChanged();
    }
    const { dev, ino, size, mtimeNs, ctimeNs } = this.initial;
    if (!current.isFile() || current.dev !== dev || current.ino !== ino || current.size !== size
      || current.mtimeNs !== mtimeNs || current.ctimeNs !== ctimeNs) throw fileChanged();
  }

  // Freeze the exact bounded bytes used for both the digest and the multipart.
  // A change after submission starts cannot alter the bytes already authorized.
  async snapshot(signal?: AbortSignal) {
    this.assertUnchanged();
    const parts: Blob[] = [];
    try {
      const input = createReadStream(this.location, { end: this.size - 1, signal });
      for await (const chunk of input) parts.push(new Blob([chunk]));
    } catch {
      if (signal?.aborted) throw new CliError("REQUEST_CANCELLED", "Upload preparation cancelled", {
        exitCode: exitCodes.interrupted,
      });
      this.assertUnchanged();
      throw new CliError("FILE_NOT_FOUND", "Cannot read the upload file", { exitCode: exitCodes.invalidArgument });
    }
    this.assertUnchanged();
    const file = new File(parts, this.name, { type: mime.get(extension(this.name)) ?? "application/octet-stream" });
    if (file.size !== this.size) throw fileChanged();
    return file;
  }
}

// This is the user API. Neither DSH's configured ceiling nor the SDK's
// client-v1 upload helper limits this multipart transport.
export async function prepareLocalUpload(options: SagClientOptions, file: File | LocalUpload, signal?: AbortSignal) {
  if (!file.size) throw invalid("Cannot upload an empty file");
  const info = await new SagClient(options).capabilities({ signal }).catch(error => {
    const mapped = toPersonalCliError(error);
    throw new CliError(mapped.code, "Cannot read SAG upload limits. File was not submitted.", {
      exitCode: mapped.exitCode, status: mapped.metadata.status,
    });
  });
  const mb = info.max_upload_mb;
  const extensions = info.allowed_upload_exts;
  if (typeof mb !== "number" || !Number.isSafeInteger(mb) || mb <= 0 || !Number.isSafeInteger(mb * 1024 * 1024)
    || !Array.isArray(extensions) || !extensions.every(ext => typeof ext === "string" && /^\.?[^.\s/\\]+$/u.test(ext))) {
    throw new CliError("INVALID_RESPONSE", "Missing or invalid SAG upload limits. File was not submitted.", {
      exitCode: exitCodes.internalError,
    });
  }
  // The server explicitly treats an empty extension list as unrestricted.
  if (extensions.length && !extensions.some(ext => ext.toLowerCase().replace(/^\./u, "") === extension(file.name))) {
    throw new CliError("UNSUPPORTED_FILE_TYPE", "File extension is not allowed by the local SAG service", {
      exitCode: exitCodes.invalidArgument, hint: "Check the allowed extensions with aimkb capabilities.",
    });
  }
  if (file.size > mb * 1024 * 1024) {
    throw new CliError("FILE_TOO_LARGE", "The local SAG upload limit is " + mb + " MiB", {
      exitCode: exitCodes.invalidArgument, details: { maxBytes: mb * 1024 * 1024, sizeBytes: file.size },
    });
  }
  return file instanceof LocalUpload ? file.snapshot(signal) : file;
}
