export interface CredentialStore {
  readonly kind: "keychain" | "memory";
  readonly serviceName?: string;
  get(reference: string, validateLegacy?: (value: string) => void): Promise<string | null>;
  set(reference: string, value: string): Promise<void>;
  delete(reference: string): Promise<boolean>;
}
