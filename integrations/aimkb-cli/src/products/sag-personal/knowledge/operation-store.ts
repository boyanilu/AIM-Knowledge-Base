import { createHash, randomUUID } from "node:crypto";
import { mkdir, open, readFile, rename, unlink } from "node:fs/promises";
import path from "node:path";
import { z } from "zod";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import {
  withPersonalLock,
  syncPersonalDirectory,
} from "../authentication/session-store.js";
function canonical(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (value && typeof value === "object")
    return `{${Object.entries(value)
      .filter(([, item]) => item !== undefined)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([key, item]) => `${JSON.stringify(key)}:${canonical(item)}`)
      .join(",")}}`;
  return JSON.stringify(value) ?? "null";
}
export function operationDigest(value: unknown) {
  return createHash("sha256").update(canonical(value)).digest("hex");
}

export const operationKeySchema = z.string().regex(/^[A-Za-z0-9._:-]{8,200}$/u);
export const rejectedSubmission = z.literal([400, 401, 403, 404, 405, 413, 415, 422, 429]);

export function validateOperationKey(key: string, secrets: Array<string | undefined> = []) {
  if (!operationKeySchema.safeParse(key).success)
    throw new CliError(
      "INVALID_ARGUMENT",
      "Operation keys must contain 8–200 letters, digits, dots, underscores, colons or hyphens",
      {
        exitCode: exitCodes.invalidArgument,
      },
    );
  if (key.startsWith("sag_local_") || secrets.some(value => value && key.includes(value)))
    throw new CliError("INVALID_ARGUMENT", "Use a non-secret operation key", {
      exitCode: exitCodes.invalidArgument,
    });
}

export async function saveJournal(filePath: string, state: unknown) {
  await mkdir(path.dirname(filePath), { recursive: true, mode: 0o700 });
  const temporary = `${filePath}.${randomUUID()}.tmp`;
  const handle = await open(temporary, "wx", 0o600);
  try {
    await handle.writeFile(JSON.stringify(state));
    await handle.sync();
    await handle.close();
    await rename(temporary, filePath);
    await syncPersonalDirectory(path.dirname(filePath));
  } catch (error) {
    await handle.close().catch(() => undefined);
    await unlink(temporary).catch(() => undefined);
    throw error;
  }
}

const entrySchema = z.object({
  key: z.string(),
  endpoint: z.string(),
  subject: z.string().min(1).optional(),
  serverId: z.string().min(1).optional(),
  operation: z.string(),
  digest: z.string(),
  attempted: z.boolean(),
  completed: z.boolean(),
  createdAt: z.string(),
});
const schema = z.object({ version: z.literal(1), entries: z.array(entrySchema) });
export type PersonalOperationEntry = z.infer<typeof entrySchema>;
export interface PersonalOperationOwner {
  subject: string;
  serverId: string;
  sessionId: string;
}
export class PersonalOperationStore {
  constructor(readonly filePath: string) {}
  async #read() {
    try {
      return schema.parse(JSON.parse(await readFile(this.filePath, "utf8")));
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT")
        return { version: 1 as const, entries: [] };
      throw new CliError("CONFIG_CONFLICT", "Personal operation journal is invalid", {
        exitCode: exitCodes.configConflict,
      });
    }
  }
  // Claim before returning to the writer. Only the winner may dispatch a
  // mutation. Every other process must query the original server operation.
  async claim(
    endpoint: string,
    operation: string,
    digest: string,
    explicitKey?: string,
    owner?: PersonalOperationOwner,
    secrets?: Array<string | undefined>,
    previousDigest?: string,
  ): Promise<{ entry: PersonalOperationEntry; claimed: boolean }> {
    return withPersonalLock(this.filePath, async () => {
      const state = await this.#read();
      if (explicitKey !== undefined) validateOperationKey(explicitKey, secrets);
      if (owner && (!owner.subject || !owner.serverId || !owner.sessionId))
        throw new CliError("CONFIG_CONFLICT", "Cannot verify operation ownership", {
          exitCode: exitCodes.configConflict,
        });
      const matchesOwner = (entry: PersonalOperationEntry) =>
        entry.endpoint === endpoint &&
        entry.subject === owner?.subject &&
        entry.serverId === owner?.serverId;
      const matchesInput = (entry: PersonalOperationEntry) =>
        entry.operation === operation && (entry.digest === digest || entry.digest === previousDigest);
      // Old journals contain only a session ID. The current authenticated session
      // can prove that one session's owner, but cannot prove an earlier session's.
      if (owner) {
        const legacy = state.entries.filter(
          (entry) =>
            !entry.subject &&
            !entry.completed &&
            (entry.endpoint === endpoint ||
              entry.endpoint.startsWith(`${endpoint}#session=`)) &&
            (matchesInput(entry) || entry.key === explicitKey),
        );
        const unknown = legacy.find(
          (entry) => entry.endpoint !== `${endpoint}#session=${owner.sessionId}`,
        );
        if (unknown)
          throw new CliError(
            "CONFIG_CONFLICT",
            "An unfinished legacy operation has unverified account ownership",
            {
              exitCode: exitCodes.configConflict,
              details: { operationKey: unknown.key },
              hint: `Keep the original key ${unknown.key}. Query its outcome with the original account and inspect the target before resolving the legacy journal entry.`,
            },
          );
        if (legacy.length) {
          for (const entry of legacy) {
            entry.endpoint = endpoint;
            entry.subject = owner.subject;
            entry.serverId = owner.serverId;
          }
          await saveJournal(this.filePath, state);
        }
      }
      const existing = explicitKey
        ? state.entries.find((entry) => entry.key === explicitKey)
        : state.entries.find(
            (entry) => !entry.completed && matchesOwner(entry) && matchesInput(entry),
          );
      if (existing) {
        if (!matchesOwner(existing) || !matchesInput(existing))
          throw new CliError(
            "CONFIG_CONFLICT",
            "Operation key belongs to a different endpoint, target or content",
            { exitCode: exitCodes.configConflict },
          );
        const claimed = !existing.attempted && !existing.completed;
        // Remember a verified legacy spelling so later retries can use the trimmed target.
        if (claimed || existing.digest !== digest) {
          existing.digest = digest;
          if (claimed) existing.attempted = true;
          await saveJournal(this.filePath, state);
        }
        return { entry: existing, claimed };
      }
      const entry = {
        key: explicitKey ?? randomUUID(),
        endpoint,
        ...(owner ? { subject: owner.subject, serverId: owner.serverId } : {}),
        operation,
        digest,
        attempted: true,
        completed: false,
        createdAt: new Date().toISOString(),
      };
      state.entries.push(entry);
      await saveJournal(this.filePath, state);
      return { entry, claimed: true };
    });
  }
  async completed(key: string) {
    await withPersonalLock(this.filePath, async () => {
      const state = await this.#read();
      const entry = state.entries.find((item) => item.key === key);
      if (!entry)
        throw new CliError("CONFIG_CONFLICT", "Operation journal entry is missing", {
          exitCode: exitCodes.configConflict,
        });
      entry.attempted = true;
      entry.completed = true;
      await saveJournal(this.filePath, state);
    });
  }
}
