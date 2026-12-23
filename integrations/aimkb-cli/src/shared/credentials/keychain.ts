import { CliError, exitCodes } from "../cli/errors.js";
import type { CredentialStore } from "./store.js";
import { MemoryCredentialStore } from "./memory.js";

export interface KeyringEntry {
  getPassword(): string | null;
  setPassword(value: string): void;
  deletePassword(): boolean;
}

export type KeyringEntryFactory = (service: string, account: string) => KeyringEntry;

export class KeychainCredentialStore implements CredentialStore {
  readonly kind = "keychain" as const;

  constructor(
    private readonly entryFactory: KeyringEntryFactory,
    readonly serviceName: string,
  ) {}

  private async access<T>(reference: string, operation: (entry: KeyringEntry) => T): Promise<T> {
    try {
      return await operation(this.entryFactory(this.serviceName, reference));
    } catch {
      // Native errors can contain the account or credential, including in debug output.
      throw new CliError("CONFIG_CONFLICT", "Cannot access the system keychain", {
        exitCode: exitCodes.configConflict,
        hint: "Unlock the system keychain and allow AIM-KB CLI to access it, then retry.",
      });
    }
  }

  get(reference: string): Promise<string | null> {
    return this.access(reference, entry => entry.getPassword());
  }

  set(reference: string, value: string): Promise<void> {
    return this.access(reference, entry => entry.setPassword(value));
  }

  delete(reference: string): Promise<boolean> {
    return this.access(reference, entry => entry.deletePassword());
  }
}

export async function createKeychainCredentialStore(
  serviceName: string,
): Promise<KeychainCredentialStore> {
  const { Entry } = await import("@napi-rs/keyring");
  return new KeychainCredentialStore(
    (service, account) => new Entry(service, account),
    serviceName,
  );
}

export interface CredentialStoreSelection {
  store: CredentialStore;
  warning?: string;
}

export async function createCredentialStore(
  loadKeychain: () => Promise<CredentialStore>,
): Promise<CredentialStoreSelection> {
  try {
    return { store: await loadKeychain() };
  } catch {
    return {
      store: new MemoryCredentialStore(),
      warning: "System keychain is unavailable. Saved keychain credentials cannot be used.",
    };
  }
}
