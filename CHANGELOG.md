# Changelog

> **Origin**: Independent development of AIM Knowledge Base began on **2026-11-24**, based on [Zleap-AI/SAG](https://github.com/Zleap-AI/SAG) commit [`cc784f5`](https://github.com/Zleap-AI/SAG/commit/cc784f54203b6b2e169cf4c3100a4f158712a888). That commit is the second commit after SAG **v1.9.2** (`v1.9.2-2-gcc784f5`) and the parent of the first AIM commit [`eb71426`](https://github.com/boyanilu/AIM-Knowledge-Base/commit/eb714268e5cb6e2c3adf3c342494c12546876e55).
>
> This file tracks changes in AIM Knowledge Base only and does not include SAG historical changelogs.

This project follows Semantic Versioning. Subsequent releases and installation packages for AIM Knowledge Base will be published on [Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases).

## [Unreleased]

## [0.0.3] - 2026-12-10

### Added

- **Multimodal Image Parsing, Rendering, and Cross-Modal Search** (#3, #12, #14, #15):
  - Safely persist, serve, and render Markdown asset images produced during document parsing (e.g., MinerU) scoped by document publication (#3).
  - Implemented comprehensive multimodal embedding and search powered by `qwen3-vl-embedding`; added sidecar LanceDB image vector indexing and multimodal retrieval (text-to-image, image-to-image), decoupling image vectors from text vectors with generational isolation and rebuild support (#12, #14).
  - Added drag-and-drop image upload in Web search and chat inputs; enabled related image displays in both list and graph search views, and embedded retrieved knowledge base images in chat agent answers; stabilized streaming image placeholders (#12, #15).
- **Full Knowledge Bundle Export and Import** (#18, #19, #20):
  - Supported export and import of self-contained knowledge bundles (`.zip`) containing original files, parsing artifacts, and vector data, complete with a structured transfer task list and interactive decision UI (#18).
  - Added an optional vector reset (`reset_vectors`) trigger during bundle import when vector configurations mismatch, aligning preflight checks with execution-stage reuse decisions (#19).
- **One-Click Vector Rebuild and Model Provenance** (#11, #13):
  - Recorded and displayed processing model provenance (extraction and embedding models) for sources and documents, differentiating current configurations from historical models (#11, #17).
  - Added full knowledge base vector rebuild capability in Settings, displaying vector dimensions and rebuild statuses to regenerate all text and image vectors upon model or parameter changes (#13, #14).
- **DSH Plugin Ecosystem Evolution: `dsh-brand` and `@aim-lab/dsh-kg`** (#4, #17, #21, #23):
  - Added AIM-Lab branding plugin `integrations/dsh-brand` (#4).
  - Added and polished knowledge graph QA plugin `@aim-lab/dsh-kg` (formerly `dsh-kg`) along with the `kg-knowledge-qa` Skill, supporting local connection discovery, document ingestion/search/reading, multimodal image hits, `hasMore` truncation hints, and displaying retrieved knowledge base images as DSH attachments (#17, #21, #23).
  - Upgraded `@aim-lab/dsh-kg` to adapt to DSH Host `0.2.2-rc.5`, and removed the deprecated `dsh-sag` plugin and obsolete CI/release workflows (#23).
- **Configuration and Runtime Environment Updates** (#15, #21, #23):
  - Added `SAG_EMBEDDING_MAX_TOKENS` environment variable to configure the per-input token limit for embedding models (#23).
  - Updated environment defaults: increased `SAG_MAX_UPLOAD_MB=256`, added `SAG_LLM_EXTRA_BODY` pass-through, set `SAG_EMBEDDING_DIMENSIONS=2560`, and adjusted self-hosted MinerU tier and polling timeout defaults (#15, #21, #23).

### Fixed & Changed

- **Web Interface and UX Enhancements** (#9, #17, #23):
  - Refined workspace UI, navigation shell modes, and Knowledge Universe graph rendering budgets; improved layout measurement and login redirect handling (#17).
  - Fixed rendering issues caused by fused display math delimiters (`$$$$`) (#23).
  - Improved chat message text selection contrast (#9).
- **Knowledge Bundle Transfer Lifecycle and Long-Path Hardening** (#20):
  - Added ASGI request body size limit middleware to reject oversized bundle uploads before disk staging with HTTP `413`; trimmed polling payloads and exposed skipped source warnings in export dialogs.
  - Implemented cleanup (GC) for expired export artifacts and reclaimed documents/partitions when updating existing sources; resolved long path issues on Windows during bundle archive inspection and extraction.
- **Windows and Cross-Platform Reliability** (#5, #22):
  - Resolved `[WinError 5] Access is denied` on Windows during MinerU sidecar directory replacement by quarantining old directories before cleanup (#22).
  - Unified line endings via `.gitattributes` and ensured cross-platform compatibility for text parsing and plugin package checks (#5, #17).
- **Test and CI Stability** (#6, #18, #21, #23):
  - Added retry logic for source MCP engine timeouts, pruned redundant coverage, and stabilized bundle roundtrip and DSH-KG CI/acceptance suites (#6, #18, #21, #23).

## [0.0.2] - 2026-11-30

> Corresponding release PR #2 (`boyanilu/dev` merged into `main`), featuring MinerU 4.2 Tasks API, Qwen3-VL text embeddings, and AIMLab branding.

### Added

- **Qwen3-VL Text Embeddings** (#2):
  - Added pure-text embedding support for `qwen3-vl-embedding`; switching embedding models requires rebuilding existing knowledge base vectors even when dimensions match.
- **MinerU 4.2 Tasks API Support** (#2):
  - Migrated self-hosted MinerU client to the 4.2 Tasks API, improving parsing job recovery and robustness.
- **AIMLab Branding** (#2):
  - Branded the knowledge base for AIMLab and renamed the default assistant to AIDesigner.
