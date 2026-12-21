import type {
  SagEntityContext,
  SagGrepResponse,
  SagOutline,
  SagReadResponse,
} from "@zleap-ai/sag-sdk/personal";

export interface KnowledgeClient {
  outline(sourceId: string, documentId: string): Promise<SagOutline>;
  grep(sourceId: string, pattern: string, limit?: number): Promise<SagGrepResponse>;
  readDocument(
    sourceId: string,
    documentId: string,
    offset?: number,
    limit?: number,
  ): Promise<SagReadResponse>;
  getEntityContext(sourceId: string, name: string): Promise<SagEntityContext>;
}

export async function outline(
  client: KnowledgeClient,
  sourceId: string,
  documentId: string,
): Promise<SagOutline> {
  return client.outline(sourceId, documentId);
}

export async function grep(
  client: KnowledgeClient,
  sourceId: string,
  pattern: string,
  limit?: number,
): Promise<SagGrepResponse> {
  return client.grep(sourceId, pattern, limit);
}

export async function read(
  client: KnowledgeClient,
  sourceId: string,
  documentId: string,
  offset?: number,
  limit?: number,
): Promise<SagReadResponse> {
  return client.readDocument(sourceId, documentId, offset, limit);
}

export async function getEntityContext(
  client: KnowledgeClient,
  sourceId: string,
  name: string,
): Promise<SagEntityContext> {
  return client.getEntityContext(sourceId, name);
}
