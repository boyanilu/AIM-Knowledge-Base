import { lstat, open, stat, unlink } from "node:fs/promises";
import { basename, dirname, parse, resolve } from "node:path";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import type { SagClientOptions } from "./client.js";
import { downloadImage } from "./local-api.js";

function destinationError(error: unknown): never {
  const code = (error as NodeJS.ErrnoException)?.code;
  if (code === "EEXIST") {
    throw new CliError("FILE_CHANGED", "Destination already exists. Choose a different --dest.", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  if (code === "ENOENT" || code === "ENOTDIR") {
    throw new CliError("FILE_NOT_FOUND", "The parent directory of --dest must exist", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  if (code === "EPERM" || code === "EACCES") {
    throw new CliError("PERMISSION_DENIED", "Cannot write to the destination directory", {
      exitCode: exitCodes.permissionDenied,
    });
  }
  throw new CliError("INTERNAL_ERROR", "Cannot save the image to --dest", { exitCode: exitCodes.internalError });
}

async function destination(value: string): Promise<string> {
  const path = resolve(value);
  const windows = process.platform === "win32";
  if (!value.trim() || /[\p{Cc}]|[\\/]$/u.test(value)
    || (windows && (path.startsWith("\\\\") || path.slice(parse(path).root.length).includes(":")
      || /[. ]$/u.test(path) || /^(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|$)/iu.test(basename(path))))) {
    throw new CliError("INVALID_ARGUMENT", "Expected a local file path for --dest", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  if (!(await stat(dirname(path)).catch(destinationError)).isDirectory()) destinationError({ code: "ENOTDIR" });
  try {
    await lstat(path); // Includes dangling symlinks.
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") destinationError(error);
    return path;
  }
  destinationError({ code: "EEXIST" });
}

// Only create a file after validating the complete response. Exclusive open
// also protects against a competing file created during the GET.
async function saveNewFile(path: string, bytes: Buffer) {
  const file = await open(path, "wx", 0o600);
  let created;
  try {
    try {
      created = await file.stat({ bigint: true });
      await file.writeFile(bytes);
    } finally {
      await file.close();
    }
  } catch (error) {
    // Do not remove a different file placed at this path during a failed write.
    const current = await lstat(path, { bigint: true });
    if (created && current.dev === created.dev && current.ino === created.ino) await unlink(path);
    throw error;
  }
}

export async function readImage(options: SagClientOptions, resource: string, dest: string) {
  const path = await destination(dest);
  const { target, bytes } = await downloadImage(options, resource);
  await saveNewFile(path, bytes).catch(destinationError);
  return {
    path, media_type: target.mediaType, bytes: bytes.length,
    source_id: target.sourceId, name: target.name, image_url: target.url,
  };
}
