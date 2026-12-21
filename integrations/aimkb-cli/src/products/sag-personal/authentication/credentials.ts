import {
  createCredentialStore as selectCredentialStore,
  createKeychainCredentialStore as createSharedKeychainCredentialStore,
  type CredentialStoreSelection,
} from "../../../shared/credentials/keychain.js";
import type { CredentialStore } from "../../../shared/credentials/store.js";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { credentialLockPath, withPersonalLock } from "./session-store.js";

export const PERSONAL_SERVICE_NAME = "@aim-lab/aimkb-cli";
const previousService = "@zleap-ai/sag-cli";

function migrationError() {
  return new CliError("CONFIG_CONFLICT", "Cannot finish updating the system keychain", {
    exitCode: exitCodes.configConflict,
    hint: "Unlock the system keychain and retry before switching accounts.",
  });
}

export async function createKeychainCredentialStore(): Promise<CredentialStore> {
  const current = await createSharedKeychainCredentialStore(PERSONAL_SERVICE_NAME);
  const previous = await createSharedKeychainCredentialStore(previousService);
  // Serialize promotion, login and logout across processes. The previous
  // service's device lock also coordinates with an upgrade during a refresh.
  const exclusive = <T>(key: string, action: () => Promise<T>) =>
    withPersonalLock(credentialLockPath(previousService, key), action);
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
        const value = await previous.get(key);
        if (value == null) return null;
        validateLegacy(value);
        await current.set(key, value);
        if (await current.get(key) !== value) throw migrationError();
        await remove(previous, key);
        return value;
      });
    },
    set: (key, value) => exclusive(key, () => current.set(key, value)),
    delete: key => exclusive(key, async () => {
      // Clear the fallback first, even if both services already had a login.
      if (await previous.get(key) != null) await remove(previous, key);
      return remove(current, key);
    }),
  };
}

export async function createCredentialStore(
  loadKeychain: () => Promise<CredentialStore> = createKeychainCredentialStore,
): Promise<CredentialStoreSelection> {
  return selectCredentialStore(loadKeychain);
}
