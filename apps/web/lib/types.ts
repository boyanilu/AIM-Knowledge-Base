import type {
  SearchStrategy,
  SearchStrategyDisabledMap,
} from "./retrieval-config";

export interface User {
  id: string;
  email: string;
  name: string;
  created_at: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  user: User;
}

export type AuthMode = "local" | "password";

export interface AuthStatus {
  mode: AuthMode;
  registration_required: boolean;
  registration_open: boolean;
}

export type StorageChoice = "fresh";
export type StorageBootstrapPhase =
  | "ready"
  | "choice_required"
  | "processing"
  | "failed";

export interface StorageBootstrapStatus {
  phase: StorageBootstrapPhase;
  detected_version: string | null;
  target_version: string;
  choices: StorageChoice[];
  stage: string | null;
  error: string | null;
  recoverable: boolean;
  runtime_ready: boolean;
  /** Present only when the status request is authenticated. */
  accepted_choice?: StorageChoice | null;
  /** Present only when the status request is authenticated. */
  preserved_path?: string | null;
  /** Present only when the status request is authenticated. */
  diagnostic_path?: string | null;
}

export type SourceStatus = "active" | "paused" | "error" | "deleting" | "delete_failed";
export type SourceType = "document" | "web" | "message" | "audio";
export type DocumentParser = "auto" | "markitdown" | "mineru" | "anydoc";
export type EffectiveDocumentParser = Exclude<DocumentParser, "auto">;
export type ParserProvider = "mineru" | "markitdown" | "anydoc" | "original";
export type ParserFallbackSource = "mineru" | "anydoc";
export type MineruProvider = MinerUProvider;
export type MineruModel = "vlm" | "pipeline" | "2.5" | "default" | "flash" | "basic" | "standard" | "advanced";
export type ParserStatus =
  | "uploading"
  | "queued"
  | "running"
  | "done"
  | "fallback"
  | "failed";
export interface Source {
  id: string;
  name: string;
  description: string;
  source_type: SourceType;
  connector_kind: string;
  status: SourceStatus;
  hidden?: boolean;
  extraction_models?: string[];
  embedding_models?: { model: string; dimensions?: number | null }[];
  deletion_job?: BackgroundJob | null;
  snapshot_count?: number;
  snapshot_revision?: number;
  active_snapshot_id?: string | null;
  snapshot_operation_id?: string | null;
  document_count: number;
  chunk_count: number;
  event_count: number;
  created_at: string;
  updated_at: string;
}

export interface SourceSnapshot {
  id: string;
  name: string;
  note: string;
  created_at: string;
  updated_at: string;
  size_bytes: number;
  document_count: number;
  chunk_count: number;
  event_count: number;
  excluded_count: number;
  extraction_models: string[];
  embedding_model: string | null;
  embedding_dimensions: number | null;
  includes_vectors: boolean;
  requires_rebuild: boolean;
}

export interface SnapshotOperation {
  id: string;
  kind: "create" | "restore";
  snapshot_id: string;
  status: BackgroundJob["status"];
  progress: number;
  elapsed_ms: number | null;
  error: string | null;
}

export interface SourceSnapshots {
  source_id: string;
  revision: number;
  active_snapshot_id: string | null;
  ready_count: number;
  excluded_count: number;
  busy_count: number;
  incomplete_image_documents?: string | null;
  total_bytes: number;
  snapshots: SourceSnapshot[];
  /** Most recent operation, including operations that already finished. */
  operation: SnapshotOperation | null;
}

export interface SnapshotDetail {
  snapshot: SourceSnapshot;
  revision: number;
  documents: Array<{
    id: string;
    filename: string;
    size_bytes: number;
    chunk_count: number;
    event_count: number;
    /** Changes that applying this snapshot would make to the live source. */
    change: "unchanged" | "added" | "changed" | "removed";
  }>;
}

export interface Connector {
  kind: string;
  title: string;
  description: string;
  supports_sync: boolean;
  config_fields: Array<Record<string, unknown>>;
}

export type DocumentStatus =
  | "pending"
  | "loading"
  | "extracting"
  | "pausing"
  | "paused"
  | "deleting"
  | "delete_failed"
  | "ready"
  | "failed";

export interface Doc {
  id: string;
  source_id: string;
  filename: string;
  content_type: string;
  size_bytes: number;
  status: DocumentStatus;
  /** A complete published version remains readable during candidate processing. */
  has_publication: boolean;
  extraction_model?: { provider?: string | null; model: string } | null;
  embedding_model?: { provider?: string | null; model: string; dimensions?: number | null } | null;
  deletion_job?: BackgroundJob | null;
  chunk_count: number;
  event_count: number;
  progress: number;
  /** Current stage and observed counts for display. Verified images include reused images. */
  processing_stage?: string | null;
  processed_chunks?: number | null;
  total_chunks?: number | null;
  processed_images?: number | null;
  total_images?: number | null;
  reused_images?: number | null;
  failed_images?: number | null;
  token_usage: number;
  error: string | null;
  /** 失败责任层（api / llm / engine / storage / network），仅失败时有值。 */
  error_layer?: string | null;
  /** 失败链路环节（parse / load / extract / persist 等），仅失败时有值。 */
  error_stage?: string | null;
  parser_provider?: ParserProvider | null;
  mineru_provider?: MineruProvider | null;
  mineru_model?: MineruModel | null;
  parser_status?: ParserStatus | null;
  fallback_from?: ParserFallbackSource | null;
  fallback_reason?: string | null;
  /** False when an OCTX package contains parsed content but not the original attachment bytes. */
  original_file_available?: boolean;
  created_at: string;
  updated_at: string;
}

export interface CitationEventRef {
  id?: string | null;
  title: string;
  /** Extracted event body. This is the citation card copy. */
  content?: string | null;
  /** Retained for persisted data and non-visual consumers; never used as event body. */
  summary?: string | null;
  category?: string | null;
  start_time?: string | null;
}

export interface ImageCitationRef {
  /** Canonical, publication-bound resource URL. */
  image_url: string;
  match_kind: string;
  /** One-based position in the current message. */
  input_index?: number;
}

export interface Citation {
  n: number;
  /** Missing on legacy messages; legacy citations are internal knowledge references. */
  kind?: "internal" | "external";
  chunk_id: string | null;
  /** Source section heading; never treat this as an extracted event title. */
  heading: string;
  /** Explicit external-result summary. Legacy internal values are not event summaries. */
  summary?: string;
  /** Real extracted events associated with this knowledge chunk, ordered by relevance. */
  event_refs?: CitationEventRef[];
  image_refs?: ImageCitationRef[];
  /** A physical condition row is bound to the published PCD index, without a chunk ID. */
  pcd?: Pick<PcdHit, "index_id" | "filename" | "code" | "page" | "row_no"> & { simulated?: boolean };
  /** Source chunk used to locate the original passage; not rendered as event copy. */
  snippet: string;
  score: number;
  /** A directly linked image passage has no text ranking score. */
  score_source?: string;
  source_id: string | null;
  source_name?: string | null;
  /** Present for external tool/web references only. */
  url?: string | null;
  title?: string | null;
  source?: string | null;
  /** Whether the answer placed this reference next to a specific claim. */
  mapped?: boolean;
  claim_level?: "claim" | "run";
}

export type BindingTargetType = "source" | "mcp_server";

export interface Persona {
  system_prompt?: string;
  greeting?: string;
  tools?: string[];
}

export interface ActivityItem {
  type: "document" | "thread";
  id: string;
  source_id?: string;
  title: string;
  subtitle: string | null;
  status: DocumentStatus | null;
  at: string;
}

export interface Agent {
  id: string;
  name: string;
  avatar: string;
  persona: Persona;
  is_default?: boolean;
  created_at: string;
  updated_at: string;
}

export interface Binding {
  id: string;
  target_type: BindingTargetType;
  target_id: string;
  config: Record<string, unknown>;
}

export type ModelProviderId = "openai" | "anthropic" | "gemini" | "responses";
export type ResponsesProviderId = "openai" | "azure" | "bedrock_runtime" | "bedrock_mantle";

export interface ModelProviderSpec {
  id: ModelProviderId;
  display_name: string;
  protocol: string;
  default_model: string;
  default_base_url: string | null;
  default_context_window: number;
  default_temperature: number;
  temperature_configurable: boolean;
  can_reuse_embedding_credentials: boolean;
  api_key_placeholder: string;
}

export type MinerUProvider = "302" | "official" | "self_hosted";

export interface ChatbotConnection {
  enabled: boolean;
  base_url: string;
  api_key_set: boolean;
  credential_source: string;
  provider?: ModelProviderId;
  responses_provider?: ResponsesProviderId;
  responses_endpoint?: string;
  responses_api_version?: string;
  responses_send_temperature?: boolean;
  model?: string;
  schema_dimensions?: number;
  request_dimensions?: number | null;
}

export interface ChatbotConfig {
  locked: boolean;
  encryption_configured: boolean;
  llm: ChatbotConnection & { provider: ModelProviderId; model: string };
  embedding: ChatbotConnection & { model: string; schema_dimensions: number; request_dimensions: number | null };
}

export interface ChatbotConfigPatch {
  llm?: Partial<Pick<ChatbotConnection, "enabled" | "provider" | "base_url" | "model" | "responses_provider" | "responses_endpoint" | "responses_api_version" | "responses_send_temperature">> & { api_key?: string };
  embedding?: Partial<Pick<ChatbotConnection, "enabled" | "base_url">> & { api_key?: string };
}

export type EmbeddingResetDraft = Pick<ModelConfigPatch,
  "embedding_model" | "embedding_base_url" | "embedding_api_key" | "embedding_dimensions">;

export type EmbeddingResetScope = "all" | "images_only";

interface EmbeddingResetIdentity {
  model: string;
  provider: string | null;
  dimensions: number;
}

interface EmbeddingResetInventory {
  // Earlier API versions only report the model, document and source counts.
  scope?: EmbeddingResetScope;
  image_references?: number;
  image_filtered?: number;
  image_total?: number;
  image_reused?: number;
  image_pending?: number;
  image_failed?: number;
  image_failures?: Array<{
    source_id: string;
    document_id: string;
    filename: string;
    error_type: string;
  }>;
  target: EmbeddingResetIdentity;
  source_count: number;
  document_count: number;
}

export interface EmbeddingResetPreview extends EmbeddingResetInventory {
  confirmation_token: string;
  distribution: {
    model: string | null;
    provider: string | null;
    dimensions: number | null;
    document_count: number;
  }[];
}

export interface EmbeddingResetJob extends EmbeddingResetInventory {
  id: string;
  status: "queued" | "running" | "paused" | "failed" | "succeeded";
  stage: string;
  failed_stage?: string | null;
  progress: number;
  completed_documents?: number;
  completed_sources: number;
  completed_vectors: number;
  total_vectors: number;
  current_source: string | null;
  error: string | null;
  image_indexed: number;
}

export interface VectorSchemaStatus {
  status: "unsupported" | "missing" | "compatible" | "repairable" | "rebuild_required" | "busy" | "protected" | "unknown";
  expected_dimensions: number;
  index_dimensions: number[];
}

export interface ModelConfig {
  llm_provider: ModelProviderId;
  llm_responses_provider?: ResponsesProviderId;
  llm_responses_endpoint?: string;
  llm_responses_api_version?: string;
  llm_responses_send_temperature?: boolean;
  llm_base_url: string | null;
  llm_model: string;
  llm_context_window: number;
  llm_temperature: number;
  llm_max_tokens: number;
  llm_timeout_ms: number;
  llm_max_retries: number;
  llm_structured_output_mode?: "auto" | "json_schema" | "json_object" | "prompt_only";
  llm_api_key_set: boolean;
  embedding_model: string;
  embedding_base_url: string | null;
  embedding_dimensions: number | null;
  embedding_max_tokens?: number;
  embedding_api_key_set: boolean;
  document_parser: DocumentParser;
  mineru_provider: MinerUProvider;
  mineru_base_url: string | null;
  mineru_version: "2.0" | "2.5";
  mineru_official_model: "pipeline" | "vlm";
  mineru_api_key_set: boolean;
  effective_document_parser: EffectiveDocumentParser;
  document_extract_concurrency: number;
  document_chunk_max_tokens: number;
  document_chunk_mode: "standard" | "heading_strict";
  search_strategy: SearchStrategy;
  jev_endpoint?: string | null;
  jev_model?: string;
  jev_api_key_set?: boolean;
  jev_ranking_timeout_seconds?: number;
  jev_failure_policy?: "error" | "fallback_to_score";
  search_top_k: number;
  sag_language: "zh" | "en";
  sources: Partial<Record<Exclude<keyof ModelConfig, "sources" | "locked_fields">, "default" | "database" | "environment_policy">>;
  locked_fields: string[];
}

export type ModelConfigPatch = Partial<{
  llm_provider: ModelConfig["llm_provider"];
  llm_responses_provider: ResponsesProviderId;
  llm_responses_endpoint: string;
  llm_responses_api_version: string;
  llm_responses_send_temperature: boolean;
  llm_base_url: string | null;
  llm_api_key: string;
  llm_model: string;
  llm_context_window: number;
  llm_temperature: number;
  llm_max_tokens: number;
  llm_timeout_ms: number;
  llm_max_retries: number;
  llm_structured_output_mode?: "auto" | "json_schema" | "json_object" | "prompt_only";
  embedding_model: string;
  embedding_base_url: string;
  embedding_api_key: string;
  embedding_dimensions: number | null;
  document_parser: DocumentParser;
  mineru_provider: MinerUProvider;
  mineru_base_url: string | null;
  mineru_version: "2.0" | "2.5";
  mineru_official_model: "pipeline" | "vlm";
  mineru_api_key: string;
  document_extract_concurrency: number;
  document_chunk_max_tokens: number;
  document_chunk_mode: "standard" | "heading_strict";
  search_strategy: SearchStrategy;
  jev_endpoint: string | null;
  jev_model: string;
  jev_api_key: string;
  jev_ranking_timeout_seconds: number;
  jev_failure_policy: "error" | "fallback_to_score";
  search_top_k: number;
  sag_language: "zh" | "en";
}>;

export interface ModelSetupStatus {
  required: boolean;
  environment_configured: boolean;
  database_configured: boolean;
}

export interface SystemPreferences {
  timezone: string;
}

export interface McpToolDetail {
  name: string;
  label: string;
  description: string;
}

export interface SourceMcpDescriptor {
  source_id: string;
  source_name: string;
  tools: string[];
  tool_details: McpToolDetail[];
  http: {
    transport: string;
    url: string;
    headers?: Record<string, string>;
    note: string;
  };
  stdio: { command: string; args: string[]; env: Record<string, string>; note: string };
}

export interface KnowledgeMcpDescriptor {
  name: string;
  scope: "knowledge_base";
  source_count: number;
  tools: string[];
  tool_details: McpToolDetail[];
  http: {
    transport: string;
    url: string;
    headers: Record<string, string>;
    note: string;
  };
  stdio: { command: string; args: string[]; env: Record<string, string>; note: string };
}

export interface DshIntegrationDescriptor {
  schemaVersion: 1;
  capabilities: string[];
  upload: { maxMb: number; extensions: string[] };
  defaultSourceId: string | null;
}

export interface Thread {
  id: string;
  agent_id: string;
  archived?: boolean;
  title: string;
  created_at: string;
  updated_at: string;
}

type ImageRoutes = Record<string, { count: number; error?: string | null }>;

export interface MessageStep {
  kind: "thinking" | "tool" | "answer";
  step: number;
  name?: string;
  label?: string;
  args?: string;
  arguments?: Record<string, unknown>;
  details?: {
    count?: number;
    scope?: "knowledge" | "internet";
    sources?: { id?: string; name?: string }[];
    image_mode?: string;
    image_count?: number;
    image_error?: string | null;
    image_routes?: ImageRoutes;
    image_inputs?: { input_index: number; count: number; error: string | null; routes?: ImageRoutes }[];
    image_matches?: {
      rank?: number;
      input_index?: number;
      image_url?: string;
      match_kind?: string;
      n?: number | null;
      context_status?: string;
      chunk_id?: string;
      reason?: string;
      heading?: string;
      caption?: string;
      filename?: string;
      panel?: string;
      source_id?: string;
      source_name?: string;
      routes?: { mode: string; rank: number }[];
    }[];
    matches?: {
      n?: number;
      chunk_id?: string | null;
      heading?: string;
      snippet?: string;
      score?: number;
      score_source?: string;
      source_id?: string | null;
      source_name?: string;
    }[];
    output_preview?: string;
    retrieval_stats?: Record<string, unknown>;
  };
  ms?: number;
  count?: number;
  error?: string;
}

export interface MessageAttachment {
  id: string;
  name?: string;
  media_type?: string;
}

export type MessageStatus = "ok" | "failed" | "cancelled";

export interface MessageError {
  message?: string;
  code?: string;
  [key: string]: unknown;
}

export interface MessageSourceScope {
  id: string;
  name: string;
}

export interface Message {
  id: string;
  thread_id: string;
  run_id?: string | null;
  request_id?: string | null;
  reply_to_id?: string | null;
  role: "user" | "assistant" | "system";
  content: string;
  citations: Citation[];
  attachments?: MessageAttachment[];
  /** Explicit source snapshots; [] means default, null/absent means legacy unknown. */
  source_scope?: MessageSourceScope[] | null;
  steps?: MessageStep[];
  prompt_preview?: string;
  status?: MessageStatus;
  error?: MessageError | null;
  created_at: string;
}

export interface MessagePage {
  items: Message[];
  next_cursor: string | null;
  has_more: boolean;
}

export interface Entity {
  id: string;
  name: string;
  type: string;
  description: string;
  heat: number;
}

export interface SourceGraphDocument {
  id: string;
  filename: string;
  status: DocumentStatus;
  chunk_count: number;
  event_count: number;
  created_at: string;
}

export interface SourceGraphEvent {
  id: string;
  document_id: string | null;
  title: string;
  summary: string;
  category: string;
  rank: number;
  parent_id: string | null;
  chunk_id: string | null;
  start_time: string | null;
}

export type SourceGraphNodeKind = "document" | "event" | "entity";
export type SourceGraphRelationKind = "contains" | "subevent" | "mentions";

export interface SourceGraphRelation {
  source_id: string;
  source_kind: SourceGraphNodeKind;
  target_id: string;
  target_kind: SourceGraphNodeKind;
  kind: SourceGraphRelationKind;
  weight: number;
  description: string;
}

export interface SourceGraphResponse {
  documents: SourceGraphDocument[];
  events: SourceGraphEvent[];
  entities: Entity[];
  relations: SourceGraphRelation[];
  counts: {
    documents: number;
    events: number;
    entities: number;
    shown_documents: number;
    shown_events: number;
    shown_entities: number;
    shown_relations: number;
  };
  truncated: boolean;
}

export interface Section {
  chunk_id: string | null;
  heading: string;
  content: string;
  score: number;
  rank: number;
  source_id: string | null;
  source_name?: string | null;
}

export interface SearchEvent extends SourceGraphEvent {
  source_id: string | null;
  source_name?: string | null;
  score: number;
}

export interface ImageHit {
  id: string;
  source_id: string;
  source_name?: string | null;
  document_id: string;
  image_url: string;
  chunk_id?: string | null;
  match_kind?: string | null;
  context_status?: string | null;
  reason?: string | null;
  caption: string;
  heading: string;
  score: number;
}

export type PcdGrouping = "document" | "row" | "device" | "fastener" | "revision" | "drawing" | "item" | "ref" |
  "layer_count" | "material" | "entry" | "middle" | "exit" | "thickness_mm" | "entry_mm" | "middle_mm" |
  "exit_mm" | "total_mm";

export type PcdSearchRequest = Partial<Record<
  "identifier" | "fastener" | "device" | "drawing" | "item" | "ref" | "revision" |
  "entry" | "middle" | "exit" | "entry_mm" | "middle_mm" | "exit_mm" | "total_mm",
  string
>> & {
  source_ids?: string[];
  revision_mode?: "all" | "current" | "historical" | "unknown";
  row_no?: number;
  layer_count?: 2 | 3;
  group_by?: PcdGrouping;
  offset?: number;
  page_size?: number;
};

export interface PcdIndexResponse {
  scanned: number;
  indexed: number;
  incomplete: number;
  next_id: string | null;
}

interface PcdOrigin {
  index_id: string;
  source_id: string;
  source_name: string;
  document_id: string;
  filename: string;
  code: string;
  revision: string;
  revision_state: "current" | "historical" | "unknown";
  method: "text" | "ocr";
  simulated: boolean;
  page: number;
}

interface PcdFile extends PcdOrigin {
  fastener: string;
  device: string;
  drawings: string[];
  references: Record<string, string>;
}

interface PcdLocation {
  row_no: number;
  outside_range: boolean;
  raw: string;
  bbox: [number, number, number, number] | null;
}

interface PcdRow extends PcdLocation {
  layers: { side: "entry" | "middle" | "exit"; material: string; thickness_mm: string }[];
  total_mm: string;
}

export type PcdHit = PcdFile & PcdRow;
export type PcdDocumentHit = PcdFile & { rows: PcdRow[] };
export type PcdValueHit = PcdOrigin & PcdLocation & { value: string; document_count: number; row_count: number };

export interface PcdSearchResponse {
  indexed_documents: number;
  incomplete_documents: number;
  issues: { source_name: string; filename: string; rejected_rows: number[] }[];
  document_count: number;
  row_count: number;
  group_by: PcdGrouping;
  result_count: number;
  hits: (PcdHit | PcdDocumentHit | PcdValueHit)[];
  next_offset: number | null;
}

export interface SearchResponse {
  query: string;
  sections: Section[];
  events: SearchEvent[];
  entities: Entity[];
  relations: SourceGraphRelation[];
  source_hits: SearchSourceHit[];
  images?: ImageHit[];
  summary: string;
  exploration_id: string | null;
  stats: Record<string, unknown>;
}

export interface SearchSourceHit {
  source_id: string;
  source_name: string | null;
  event_hits: number;
  max_score: number;
  latest_event_time: string | null;
}

export type UniverseNodeKind = "event" | "entity";
export type UniverseActivationOrigin = "search" | "assistant" | "browse";

export interface UniversePartition {
  id: string;
  source_id: string;
  parent_id: string | null;
  kind: "source" | "topic";
  key: string;
  label: string;
  x: number;
  y: number;
  z: number;
  radius: number;
  node_count: number;
  event_count: number;
  entity_count: number;
  relation_count: number;
  density: number;
  time_buckets: Array<{ start: string; end: string; count: number }>;
  importance: number;
}

export interface UniverseManifest {
  version: string | null;
  status: "empty" | "building" | "ready" | "stale" | "failed";
  stale: boolean;
  as_of: string | null;
  bounds: {
    min_x?: number;
    min_y?: number;
    min_z?: number;
    max_x?: number;
    max_y?: number;
    max_z?: number;
  };
  partitions: UniversePartition[];
  counts: {
    sources?: number;
    partitions?: number;
    events?: number;
    entities?: number;
    nodes?: number;
    relations?: number;
  };
  policy: UniversePolicy;
}

export interface UniversePolicy {
  source_limit: number;
  timeline_event_page_size: number;
  event_entity_limit: number;
  lod_orbit_px: number;
  lod_near_px: number;
  lod_deep_px: number;
  lod_hysteresis_px: number;
  lod_debounce_ms: number;
  proxy_budget_desktop: number;
  proxy_budget_mobile: number;
  node_budget_desktop: number;
  node_budget_mobile: number;
  edge_budget_desktop: number;
  edge_budget_mobile: number;
}

export interface UniverseRelation {
  source_id: string;
  from_id: string;
  to_id: string;
  kind: "mentions" | "subevent";
  weight: number;
  description: string;
}

export interface UniverseEvidence {
  source_id: string;
  source_name: string;
  document_id: string | null;
  document_name: string | null;
  chunk_id: string | null;
  heading: string;
  content: string;
}

export interface UniverseNodeDetail {
  id: string;
  kind: UniverseNodeKind;
  source_id: string;
  source_name: string;
  label: string;
  description: string;
  category: string;
  start_time: string | null;
  evidence: UniverseEvidence | null;
}

export interface UniverseActivationNode {
  id: string;
  kind: UniverseNodeKind;
  source_id?: string | null;
  label: string;
  description?: string;
  category?: string;
  chunk_id?: string | null;
  start_time?: string | null;
  importance?: number;
  related_count?: number;
  citation_numbers?: number[];
  state?: "latent" | "active";
}

export interface UniverseActivation {
  epoch?: number;
  origin?: UniverseActivationOrigin;
  query: string;
  nodes: UniverseActivationNode[];
  relations: UniverseRelation[];
  source_hits?: SearchSourceHit[];
}

export interface UniversePatchNode {
  id: string;
  kind: UniverseNodeKind;
  source_id: string;
  label: string;
  description: string;
  category: string;
  chunk_id: string | null;
  start_time: string | null;
  importance: number;
  related_count: number;
  state: "latent" | "active";
}

export interface UniverseGraphPatch {
  schema_version: 2;
  epoch: number;
  source_id: string;
  source_revision: string;
  snapshot_id: string;
  request_cursor: string | null;
  page_id: string;
  bundle_id: string;
  anchor: UniversePatchNode;
  nodes: UniversePatchNode[];
  relations: UniverseRelation[];
  page: {
    returned: number;
    has_more: boolean;
    next_cursor: string | null;
  };
  as_of: string;
}

export interface UniverseTimelineEventNode extends UniversePatchNode {
  kind: "event";
}

export interface UniverseTimelineEntityNode extends UniversePatchNode {
  kind: "entity";
}

export interface UniverseTimelineRelation extends UniverseRelation {
  kind: "mentions";
}

export type UniverseTimelineDirection = "older" | "newer";

export interface UniverseTimelineSlice {
  schema_version: 3;
  epoch: number;
  source_id: string;
  source_revision: string;
  snapshot_id: string;
  request_direction: UniverseTimelineDirection;
  request_cursor: string | null;
  page_id: string;
  bundles: Array<{
    bundle_id: string;
    /** Snapshot-stable position in the source's exploration order; 0 = newest. */
    ordinal: number;
    event: UniverseTimelineEventNode;
    nodes: UniverseTimelineEntityNode[];
    relations: UniverseTimelineRelation[];
    neighbor_page: {
      total_unique: number;
      returned_unique: number;
      complete: boolean;
      next_cursor: string | null;
    };
    cursor_before: string | null;
    cursor_after: string | null;
  }>;
  /** Snapshot-stable event total: the counting axis' length for this source. */
  total_events: number;
  page: {
    returned_bundles: number;
    returned_unique_nodes: number;
    returned_relations: number;
    direction: UniverseTimelineDirection;
    has_newer: boolean;
    newer_cursor: string | null;
    has_older: boolean;
    older_cursor: string | null;
    has_more: boolean;
    next_cursor: string | null;
  };
  as_of: string;
}

export interface VectorTableProgress {
  kind: "entities" | "events" | "associations" | "chunks" | "other";
  status: "pending" | "deleted" | "skipped";
  deleted_rows: number | null;
  elapsed_ms: number | null;
}

export interface SourceDeletionProgress {
  partition: number;
  partitions: { tables: VectorTableProgress[]; completed: boolean }[];
}

export interface BackgroundJob {
  id: string;
  type: string;
  status: "queued" | "running" | "succeeded" | "failed" | "paused";
  source_id: string | null;
  document_id: string | null;
  progress: number;
  stage?: string | null;
  deletion_progress?: SourceDeletionProgress | null;
  attempts: number;
  error: string | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface ExplorationSession {
  id: string;
  title: string;
  source_ids: string[];
  created_at: string;
  updated_at: string;
  step_count: number;
}

export interface ExplorationStep {
  id: string;
  session_id: string;
  query: string;
  summary: string;
  source_ids: string[];
  event_refs: SearchEvent[];
  entity_refs: Entity[];
  relation_refs: SourceGraphRelation[];
  evidence_refs: Array<Record<string, unknown>>;
  camera: Record<string, unknown>;
  created_at: string;
}

export interface ExplorationDetail {
  session: ExplorationSession;
  steps: ExplorationStep[];
}

export interface Capabilities {
  llm_configured: boolean;
  llm_provider: ModelProviderId;
  llm_responses_provider?: ResponsesProviderId;
  llm_responses_endpoint?: string;
  llm_responses_api_version?: string;
  llm_responses_send_temperature?: boolean;
  llm_model: string;
  extraction_model?: string;
  context_window?: number;
  embedding_model: string;
  image_embedding_enabled?: boolean;
  vector_provider: string;
  language: string;
  search_strategy: SearchStrategy;
  search_source_candidate_limit?: number;
  /**
   * Strategies the backend currently accepts. When the field is missing
   * (older API), the client falls back to the full enum defined by
   * SEARCH_STRATEGIES.
   */
  search_strategies?: SearchStrategy[];
  /**
   * Strategies the backend advertises but cannot serve on the active
   * vector provider — used to gray the option out with an explanation.
   */
  search_strategies_disabled?: SearchStrategyDisabledMap;
  document_parser: DocumentParser;
  effective_document_parser: EffectiveDocumentParser;
  mineru_configured: boolean;
  max_upload_mb: number;
  allowed_upload_exts?: string[];
  timezone: string;
}

export type KnowledgeBundleTransferDirection = "import" | "export";

export type KnowledgeBundleTransferStatus =
  | "UPLOADED"
  | "VALIDATING"
  | "QUEUED"
  | "RUNNING"
  | "DECISION_REQUIRED"
  | "IMPORTING"
  | "INDEXING"
  | "SWITCHING"
  | "EXPORTING"
  | "PACKAGING"
  | "READY"
  | "FAILED"
  | "CANCELLED"
  | "EXPIRED";

export interface KnowledgeBundleModelInfo {
  model: string;
  dimensions?: number | null;
}

export type KnowledgeBundleModel = string | KnowledgeBundleModelInfo;

export interface KnowledgeBundleVectorCounts {
  total: number;
  reused: number;
  rebuilt: number;
}

export interface KnowledgeBundleImageIndex extends KnowledgeBundleVectorCounts {
  status: "enabled" | "disabled" | "empty" | "no_originals";
  rebuild_reasons?: Record<string, number>;
}

export interface KnowledgeBundleSource {
  id?: string;
  source_id?: string;
  slug?: string;
  name?: string;
  document_count?: number;
  documents?: Record<string, unknown>[];
  counts?: Record<string, number>;
  originals_included?: boolean;
  extraction_model?: KnowledgeBundleModel | null;
  extraction_models?: KnowledgeBundleModel[];
  embedding_model?: KnowledgeBundleModel | null;
  vectors_included?: boolean;
  vector_status?: "compatible" | "partial" | "missing" | "incompatible" | "disabled";
  vector_identity_status?: "compatible" | "partial" | "missing" | "incompatible";
  vector_reuse_roles?: string[];
  vector_rebuild_roles?: string[];
  vector_counts?: KnowledgeBundleVectorCounts;
  image_index?: KnowledgeBundleImageIndex;
}

export interface KnowledgeBundleConflict {
  bundle_source_id?: string;
  source_name?: string;
  target_source_id?: string;
  target_source_name?: string;
  target_candidates?: { id: string; name: string }[];
}

export interface KnowledgeBundleSkippedSource {
  source_id?: string;
  name?: string;
  reason?: string;
}

export interface KnowledgeBundleWarning {
  source_id?: string;
  document_id?: string;
  code?: string;
  count?: number;
}

export interface KnowledgeBundleSegment {
  phase?: string;
  source_index?: number;
  total_sources?: number;
  completed_records?: number;
  total_records?: number;
  completed_segments?: number;
  total_segments?: number;
}

export interface KnowledgeBundleResume extends KnowledgeBundleSegment {
  action: "new" | "update";
  target_source_ids?: Record<string, string | null>;
  reset_vectors: boolean;
  progress: number;
}

export interface FailedBundleImport {
  id: string;
  created_at: string;
  source_name: string | null;
}

export interface KnowledgeBundleTransfer {
  id: string;
  direction: KnowledgeBundleTransferDirection;
  status: KnowledgeBundleTransferStatus;
  progress: number;
  source_ids?: string[];
  sources: KnowledgeBundleSource[];
  skipped_sources?: KnowledgeBundleSkippedSource[];
  imported_sources: KnowledgeBundleSource[];
  include_originals: boolean;
  include_vectors: boolean;
  reset_vectors?: boolean;
  conflicts: KnowledgeBundleConflict[];
  allowed_actions: string[];
  decision_token: string | null;
  artifact_name: string | null;
  record_counts?: Record<string, number>;
  progress_detail?: Record<string, unknown> & KnowledgeBundleSegment & {
    resume?: KnowledgeBundleResume;
    resumed?: boolean;
    can_resume?: boolean;
    restore_config_changed?: boolean;
  };
  validation_report?: Record<string, unknown> | null;
  warnings?: KnowledgeBundleWarning[];
  error?: {
    job_id?: string;
    code?: string;
    message?: string;
    stage?: string;
    layer?: string;
    retryable?: boolean;
    details?: {
      index_dimensions?: number;
      expected_dimensions?: number;
      missing_files?: number;
      invalid_paths?: number;
    };
  } | null;
  created_at?: string;
  updated_at?: string;
}

export interface KnowledgeBundleExportRequest {
  source_ids?: string[];
  all_sources?: boolean;
  include_originals?: boolean;
  include_vectors?: boolean;
}

export interface KnowledgeBundleImportDecision {
  action: "create_new" | "overwrite";
  target_source_ids?: Record<string, string | null>;
  reset_vectors?: boolean;
  resume?: boolean;
}

export type OctxTransferDirection = "import" | "export";

export type OctxTransferStatus =
  | "uploaded"
  | "validating"
  | "decision_required"
  | "queued"
  | "importing"
  | "indexing"
  | "switching"
  | "exporting"
  | "packaging"
  | "ready"
  | "failed"
  | "cancelled"
  | "expired";

export type OctxImportAction = "update" | "new" | "cancel";
export type OctxExportAction = "export_ready_only" | "cancel";

export interface OctxExcludedDocument {
  id: string;
  filename: string;
  status: string;
}

export interface OctxTransferError {
  code?: string;
  message?: string;
  layer?: string;
  stage?: string;
  retryable?: boolean;
  details?: {
    documents?: Array<{ id: string; filename: string; event_count: number }>;
    event_count?: number;
    recovery_action?: string;
  };
}

export interface OctxTransfer {
  id: string;
  direction: OctxTransferDirection;
  status: OctxTransferStatus;
  progress: number;
  asset: { id: string; name?: string | null } | null;
  release:
    | { id: string | null; version: string | null; package_digest: string | null }
    | null;
  target_source_id: string | null;
  installation_id: string | null;
  allowed_actions: string[];
  decision_token: string | null;
  conflicts: Record<string, unknown>[];
  excluded_documents: OctxExcludedDocument[];
  record_counts: Record<string, number>;
  capabilities: Record<string, unknown>;
  progress_detail?: {
    phase?: string;
    completed_documents?: number;
    total_documents?: number;
    current_document?: string | null;
    current_kind?: "chunks" | "events" | "entities" | "event_entities" | null;
    current_batch_size?: number;
    completed_vectors?: number;
    total_vectors?: number;
    vector_mode?: "reuse" | "generate" | "mixed";
    written_records?: number;
    role_total_records?: number;
    reused_records?: number;
    generated_records?: number;
    reusable_vector_roles?: string[];
    batch_state?: "started" | "completed" | null;
    duration_seconds?: number;
    kind?: string | null;
    completed?: number;
    total?: number;
  };
  export_scope?: "source" | "document";
  document_id?: string | null;
  document_name?: string | null;
  validation_report: Record<string, unknown> | null;
  warnings: unknown[];
  error: OctxTransferError | null;
  cancellation_requested: boolean;
  created_at: string;
  updated_at: string;
}


export interface ClientAccessInfo {
  protocol: "client-v1"; deployment: "standard" | "fnos"; server_id: string; api_url: string | null;
  verification_uri: string | null; scope: string; access_days: number; refresh_days: number; absolute_days: number;
}
export interface ClientDevicePreview { client_name: string; user_code: string; scope: string; expires_in: number }
export interface ClientAccessSession {
  session_id: string; client_name: string; scope: string; generation: number;
  access_expires_at: string; refresh_expires_at: string; absolute_expires_at: string;
  revoked_at: string | null; last_used_at: string | null;
}
