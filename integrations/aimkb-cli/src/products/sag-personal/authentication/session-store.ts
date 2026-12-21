import os from "node:os";
import { createHash, randomUUID } from "node:crypto";
import { chmod, lstat, mkdir, open, readFile, realpath, rename, unlink } from "node:fs/promises";
import path from "node:path";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { lock } from "proper-lockfile";
import {
  personalTokenSchema,
  type PersonalSessionState,
  type PersonalSessionStore,
} from "@zleap-ai/sag-sdk/personal";
import { z } from "zod";
import type { CredentialStore } from "../../../shared/credentials/store.js";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
const stateSchema = z.object({
  endpoint: z.string().url(),
  token: personalTokenSchema.optional(),
  pendingDevice: z
    .object({
      deviceCode: z.string(),
      codeVerifier: z.string(),
      userCode: z.string(),
      verificationUri: z.string(),
      expiresAt: z.string().datetime({ offset: true }),
      interval: z.number().nonnegative(),
    })
    .optional(),
  pendingExchange: z
    .object({
      key: z.string(),
      ticket: z.string(),
      verifier: z.string(),
      createdAt: z.string().datetime({ offset: true }),
    })
    .optional(),
  pendingRefresh: z
    .object({
      key: z.string(),
      createdAt: z.string().datetime({ offset: true }),
      generation: z.number().int().nonnegative(),
    })
    .optional(),
});
const conflict = () =>
  new CliError("CONFIG_CONFLICT", "Personal session store is invalid or unavailable", {
    exitCode: exitCodes.configConflict,
    hint: "Choose a new dedicated session directory owned only by the current account.",
  });
async function privatePath(
  target: string,
  directory: boolean,
  restrict = true,
): Promise<void> {
  const info = await lstat(target);
  if (info.isSymbolicLink() || (directory ? !info.isDirectory() : !info.isFile()))
    throw conflict();
  if (process.platform !== "win32") {
    if (typeof process.getuid === "function" && info.uid !== process.getuid())
      throw conflict();
    if (directory && !restrict) {
      if ((info.mode & 0o077) !== 0) throw conflict();
    } else await chmod(target, directory ? 0o700 : 0o600);
    return;
  }
  // Protect and verify the current service account ACL before writing any secret.
  const escaped = target.replaceAll("'", "''");
  // Agents can inherit a PowerShell module path incompatible with Windows
  // PowerShell. Use its built-in .NET ACL methods without loading Get-Acl.
  const script = `
$ErrorActionPreference='Stop'
$sidType=[System.Security.Principal.SecurityIdentifier]
$sid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User
$item=[System.IO.${directory ? "DirectoryInfo" : "FileInfo"}]::new('${escaped}')
$acl=$item.GetAccessControl()
${restrict ? `
$acl.SetAccessRuleProtection($true,$false)
foreach($r in $acl.GetAccessRules($true,$false,$sidType)){$acl.RemoveAccessRuleSpecific($r)}
$acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new($sid,'FullControl','Allow'))
$acl.SetOwner($sid)
$item.SetAccessControl($acl)
$acl=$item.GetAccessControl()
` : ""}
if($acl.GetOwner($sidType).Value -ne $sid.Value){throw 'Unexpected session owner'}
$rules=$acl.GetAccessRules($true,$true,$sidType)
if(-not $rules.Count){throw 'Missing session ACL'}
foreach($r in $rules){
  if($r.IdentityReference.Value -ne $sid.Value){throw 'Unexpected session ACL'}
}`;

  try {
    await promisify(execFile)(
      path.join(process.env.SystemRoot ?? "C:\\Windows", "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
      [
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        Buffer.from(script, "utf16le").toString("base64"),
      ],
      { windowsHide: true },
    );
  } catch {
    throw conflict();
  }
}
async function ensurePrivateDirectory(directory: string) {
  const created = await mkdir(directory, { recursive: true, mode: 0o700 });
  await privatePath(directory, true, created !== undefined);
}
export async function withPersonalLock<T>(
  target: string,
  operation: () => Promise<T>,
): Promise<T> {
  // The session or journal may not exist yet. Resolve parent aliases before
  // hashing so all spellings of the same path take the same lock.
  const parent = path.dirname(target);
  await mkdir(parent, { recursive: true, mode: 0o700 });
  const directory = await realpath(parent);
  const name = path.basename(target);
  const foldCase = process.platform === "win32" || process.platform === "darwin";
  const canonical = path.join(directory, foldCase ? name.toLowerCase() : name);
  const lockDirectory = path.join(directory, ".personal-locks");
  await ensurePrivateDirectory(lockDirectory);
  const lockTarget = path.join(
    lockDirectory,
    createHash("sha256").update(canonical).digest("hex"),
  );
  return withFileLock(lockTarget, operation, conflict);
}

// Non-secret journals can share the mutex implementation. Credential stores
// still go through withPersonalLock and its private-directory ACL checks.
export async function withFileLock<T>(
  lockTarget: string,
  operation: () => Promise<T>,
  unavailable: () => CliError,
): Promise<T> {
  let release: () => Promise<void>;
  try {
    release = await lock(lockTarget, {
      realpath: false,
      stale: 30000,
      update: 5000,
      retries: { retries: 120, factor: 1, minTimeout: 250, maxTimeout: 250 },
    });
  } catch {
    throw unavailable();
  }
  try {
    return await operation();
  } finally {
    await release();
  }
}
export class FileSessionStore implements PersonalSessionStore {
  constructor(readonly filePath: string) {
    if (!path.isAbsolute(filePath)) throw conflict();
  }
  async exclusive<T>(operation: () => Promise<T>): Promise<T> {
    await ensurePrivateDirectory(path.dirname(this.filePath));
    return withPersonalLock(this.filePath, operation);
  }
  async read(): Promise<PersonalSessionState | null> {
    try {
      await privatePath(path.dirname(this.filePath), true, false);
      // New files are protected before any secret is written. Reapplying
      // Set-Acl to an existing Windows file can require extra privileges.
      await privatePath(this.filePath, false, false);
      return stateSchema.parse(JSON.parse(await readFile(this.filePath, "utf8")));
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") return null;
      throw conflict();
    }
  }
  async save(state: PersonalSessionState): Promise<void> {
    const validated = stateSchema.parse(state);
    assertProgress(await this.read(), state);
    await ensurePrivateDirectory(path.dirname(this.filePath));
    const temporary = `${this.filePath}.${randomUUID()}.tmp`;
    const handle = await open(temporary, "wx", 0o600);
    try {
      await privatePath(temporary, false);
      await handle.writeFile(JSON.stringify(validated), "utf8");
      await handle.sync();
      await handle.close();
      await rename(temporary, this.filePath);
      await syncPersonalDirectory(path.dirname(this.filePath));
    } catch (error) {
      await handle.close().catch(() => undefined);
      await unlink(temporary).catch(() => undefined);
      throw error;
    }
  }
  async remove(): Promise<void> {
    await unlink(this.filePath).catch((error: NodeJS.ErrnoException) => {
      if (error.code !== "ENOENT") throw error;
    });
  }
}
export function credentialLockPath(service: string, key: string) {
  return path.join(os.userInfo().homedir, ".sag-cli-credential-locks",
    createHash("sha256").update(service + "\0" + key).digest("hex") + ".session");
}

function parseSession(value: string) {
  try {
    return stateSchema.parse(JSON.parse(value));
  } catch {
    throw conflict();
  }
}

export class CredentialSessionStore implements PersonalSessionStore {
  readonly #lockPath: string;
  constructor(
    readonly credentials: CredentialStore,
    readonly reference: string,
    readonly endpoint: string,
  ) {
    this.#lockPath = credentialLockPath(credentials.serviceName ?? credentials.kind, reference + "/device");
  }
  exclusive<T>(operation: () => Promise<T>): Promise<T> {
    return withPersonalLock(this.#lockPath, operation);
  }
  async read(): Promise<PersonalSessionState | null> {
    const value = await this.credentials.get(`${this.reference}/device`, previous => {
      if (parseSession(previous).endpoint !== this.endpoint) throw conflict();
    });
    return value == null ? null : parseSession(value);
  }
  async save(state: PersonalSessionState): Promise<void> {
    assertProgress(await this.read(), state);
    await this.credentials.set(
      `${this.reference}/device`,
      JSON.stringify(stateSchema.parse(state)),
    );
  }
  async remove(): Promise<void> {
    await this.credentials.delete(`${this.reference}/device`);
  }
}

function assertProgress(
  previous: PersonalSessionState | null,
  next: PersonalSessionState,
) {
  if (previous && previous.endpoint !== next.endpoint) throw conflict();
  if (
    previous?.token &&
    next.token &&
    previous.token.session_id === next.token.session_id
  ) {
    if (next.token.generation < previous.token.generation) throw conflict();
    if (
      next.token.generation === previous.token.generation &&
      (next.token.access_token !== previous.token.access_token ||
        next.token.refresh_token !== previous.token.refresh_token)
    )
      throw conflict();
  }
}

export async function syncPersonalDirectory(directory: string) {
  if (process.platform === "win32") return;
  const handle = await open(directory, "r");
  try {
    await handle.sync();
  } finally {
    await handle.close();
  }
}
