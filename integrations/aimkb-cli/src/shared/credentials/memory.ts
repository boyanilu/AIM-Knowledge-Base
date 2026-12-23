import type { CredentialStore } from "./store.js";

export class MemoryCredentialStore implements CredentialStore {
  readonly kind = "memory" as const;
  readonly #values = new Map<string, string>();

  async get(reference: string): Promise<string | null> {
    return this.#values.get(reference) ?? null;
  }

  async set(reference: string, value: string): Promise<void> {
    this.#values.set(reference, value);
  }

  async delete(reference: string): Promise<boolean> {
    return this.#values.delete(reference);
  }
}
