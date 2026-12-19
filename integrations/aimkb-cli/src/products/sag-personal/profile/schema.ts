import { z } from "zod";

// Larger delays overflow Node's timers and can expire almost immediately.
export const MAX_TIMEOUT_MS = 2_147_483_647;
const timeoutMs = z.number().int().min(1).max(MAX_TIMEOUT_MS);

export const profileSchema = z.object({
  url: z.string(),
  credentialRef: z.string().min(1),
  apiBasePath: z.string().optional(),
  deployment: z.enum(["standard", "fnos"]).optional(),
  authMode: z.enum(["legacy", "device"]).optional(),
  credentialStore: z.enum(["keychain", "file"]).optional(),
  sessionFile: z.string().optional(),
  webUrl: z.string().optional(),
  timeouts: z
    .object({
      connectionMs: timeoutMs,
      retrievalMs: timeoutMs,
      uploadMs: timeoutMs,
      jobWaitMs: timeoutMs,
    })
    .optional(),
  defaults: z.object({
    output: z.enum(["human", "json"]).optional(),
    maxReadChars: z.number().int().min(1).max(200_000).optional(),
  }).optional(),
});
export const cliConfigSchema = z.object({
  version: z.literal(2),
  currentProfile: z.string().optional(),
  profiles: z.record(z.string(), profileSchema),
});
export type Profile = z.infer<typeof profileSchema>;
/** v1 is accepted only as a migration input. All persisted output is v2. */
export type CliConfig = Omit<z.infer<typeof cliConfigSchema>, "version"> & {
  version: 1 | 2;
};
export const emptyConfig = (): CliConfig => ({ version: 2, profiles: {} });

export function getOwnProfile(config: CliConfig, name: string): Profile | undefined {
  return Object.hasOwn(config.profiles, name) ? config.profiles[name] : undefined;
}
