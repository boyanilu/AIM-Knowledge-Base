import {
  createCredentialStore as selectCredentialStore,
  createKeychainCredentialStore as createSharedKeychainCredentialStore,
  type CredentialStoreSelection,
} from "../../../shared/credentials/keychain.js";
import type { CredentialStore } from "../../../shared/credentials/store.js";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { credentialLockPath, withPersonalLock } from "./session-store.js";

export const PERSONAL_SERVICE_NAME = "@aimlab/aimkb-cli";
const previousService = "@aim-lab/aimkb-cli";
const upstreamService = "@zleap-ai/sag-cli";

function migrationError() {
  return new CliError("CONFIG_CONFLICT", "Cannot finish updating the system keychain", {
    exitCode: exitCodes.configConflict,
    hint: "Unlock the system keychain and retry before switching accounts.",
  });
}

export async function createKeychainCredentialStore(): Promise<CredentialStore> {
  const current = await createSharedKeychainCredentialStore(PERSONAL_SERVICE_NAME);
  const previous = await createSharedKeychainCredentialStore(previousService);
  const upstream = await createSharedKeychainCredentialStore(upstreamService);
  // The previous CLI uses the upstream lock for all keys and an outer
  // session lock only for device refreshes. Acquire those in the same order.
  const exclusive = <T>(key: string, action: () => Promise<T>) => {
    const write = () => withPersonalLock(credentialLockPath(upstreamService, key), action);
    return key.endsWith("/device")
      ? withPersonalLock(credentialLockPath(previousService, key), write)
      : write();
  };
  const remove = async (store: CredentialStore, key: string) => {
    const removed = await store.delete(key);
    if (!removed && await store.get(key) != null) throw migrationError();
    return removed;
  };
  return {
    kind: current.kind,
    serviceName: current.serviceName,
    async get(key, validateLegacy) {
      const saved = await current.get(key);
      if (saved != null || !validateLegacy) return saved;
      return exclusive(key, async () => {
        const existing = await current.get(key);
        if (existing != null) return existing;
        for (const source of [previous, upstream]) {
          const value = await source.get(key);
          if (value == null) continue;
          validateLegacy(value);
          await current.set(key, value);
          if (await current.get(key) !== value) throw migrationError();
          await remove(source, key);
          return value;
        }
        return null;
      });
    },
    set: (key, value) => exclusive(key, () => current.set(key, value)),
    delete: key => exclusive(key, async () => {
      // Remove older fallbacks first so a failed logout cannot revive a stale login.
      for (const source of [upstream, previous]) {
        if (await source.get(key) != null) await remove(source, key);
      }
      return remove(current, key);
    }),
  };
}

export async function createCredentialStore(
  loadKeychain: () => Promise<CredentialStore> = createKeychainCredentialStore,
): Promise<CredentialStoreSelection> {
  return selectCredentialStore(loadKeychain);
}
