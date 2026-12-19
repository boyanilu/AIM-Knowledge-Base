import type { SagClient } from "./client.js";

// Paused or failed processing does not prevent reading existing documents.
export function isAvailableSource(source: { status: string }): boolean {
  return source.status !== "deleting" && source.status !== "delete_failed";
}

export type SourceClient = Pick<
  SagClient,
  "listSources" | "getSource" | "sourceStatus"
>;
export function listSources(client: SourceClient) {
  return client.listSources();
}
export function getSource(client: SourceClient, sourceId: string) {
  return client.getSource(sourceId);
}
export function sourceStatus(client: SourceClient, sourceId?: string) {
  return client.sourceStatus(sourceId);
}
