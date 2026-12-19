import type { CredentialStore } from "../../shared/credentials/store.js";
import type { SagClient, SagClientOptions } from "./knowledge/client.js";
import type { ConfigStore } from "./profile/store.js";

export interface PersonalSagRuntime {
  environment: NodeJS.ProcessEnv;
  configStore: ConfigStore;
  credentialStore: CredentialStore;
  createClient(options: SagClientOptions): SagClient;
  promptName(): Promise<string>;
  confirm(message: string): Promise<boolean>;
  openBrowser(url: string): Promise<void>;
  writeStdout(value: string): void;
  writeStderr(value: string): void;
  writeNdjson(data: unknown): void;
}
