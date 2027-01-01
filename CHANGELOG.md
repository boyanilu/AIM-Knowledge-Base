# Changelog

> **Origin**: Independent development of AIM Knowledge Base began on **2026-11-24**, based on [Zleap-AI/SAG](https://github.com/Zleap-AI/SAG) commit [`cc784f5`](https://github.com/Zleap-AI/SAG/commit/cc784f54203b6b2e169cf4c3100a4f158712a888). That commit is the second commit after SAG **v1.9.2** (`v1.9.2-2-gcc784f5`) and the parent of the first AIM commit [`eb71426`](https://github.com/boyanilu/AIM-Knowledge-Base/commit/eb714268e5cb6e2c3adf3c342494c12546876e55).
>
> This file tracks changes in AIM Knowledge Base only and does not include SAG historical changelogs.

AIM Knowledge Base follows Semantic Versioning independently of SAG. Each [release](https://github.com/boyanilu/AIM-Knowledge-Base/releases) uses a `vX.Y.Z` tag. The API, Web app and desktop client share that version.

## [Unreleased]

## [0.0.15] - 2027-01-01

### Knowledge package exports on OceanBase

- The API and embedded DSH runtime now use [aimlab-sag 0.1.5 from PyPI](https://pypi.org/project/aimlab-sag/0.1.5/). Counting entities during a knowledge package export could exceed the OceanBase query timeout immediately after a bulk import. The exporter now finds the distinct entities linked to visible events before reading their rows. It also avoids a redundant lookup when exporting the links.
- Document selection, visibility, row order and the archive format are unchanged. Existing timeout settings, retrieval defaults and vector indexes stay in place. See the [server database guide](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.15/docs/server-databases.md) for setup and checks after a bulk import.

### Deployment

- Stop writers and back up databases, indexes, files and configuration together. Run `uv sync --frozen` with your usual extras in `apps/api`, rebuild the Web app and restart the API. For embedded DSH, install KG 0.0.10, rerun [setup-runtime](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.15/integrations/dsh-kg/packages/dsh-kg/docs/embedded.md) with the required driver and select the new interpreter.
- No migration or reindexing is required. To roll back, restore 0.0.14 and its matching runtime. Exports on that version may encounter the original timeout.
- This release ships source, CLI 0.11.2, DSH KG 0.0.10, brand 0.1.5 and no-web-search preset 1.0.3. The [Windows installer](https://github.com/boyanilu/AIM-Knowledge-Base/releases/tag/v0.0.8) and desktop update channel stay at 0.0.8.

## [0.0.14] - 2027-01-01

### DM8 reliability

- The API and embedded DSH runtime now pin [aimlab-sag 0.1.4 from PyPI](https://pypi.org/project/aimlab-sag/0.1.4/). The DM8 driver receives its login timeout in milliseconds. The default 10 seconds previously reached the driver as 10 milliseconds and could cause a source to time out during concurrent searches. The fix applies to both metadata and engine databases.
- The API can reuse up to ten DM8 engine connections after a burst. The previous pool kept five. Peak connections per pool stay at ten, and the metadata pool keeps its current limits. Account for the extra idle sessions when sizing multiple processes.
- Existing database formats, vector indexes and retrieval settings are unchanged. The [server database guide](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.14/docs/server-databases.md) covers DM8 connection checks and OceanBase performance after a bulk import.

### Deployment

- Back up the databases, indexes, files and configuration together. Stop writers, run `uv sync --frozen` with your usual extras in `apps/api`, rebuild the Web app and restart the API. For embedded DSH, install KG 0.0.9 and rerun [setup-runtime](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.14/integrations/dsh-kg/packages/dsh-kg/docs/embedded.md) with your database driver. Select the new interpreter.
- No database migration or reindexing is required. To roll back, restore 0.0.13 and its matching runtime. The previous version retains the short DM8 timeout.
- This release ships source, CLI 0.11.2, DSH KG 0.0.9, brand 0.1.5 and no-web-search preset 1.0.3. The [Windows installer](https://github.com/boyanilu/AIM-Knowledge-Base/releases/tag/v0.0.8) and desktop update channel stay at 0.0.8.

## [0.0.13] - 2027-01-01

### Server storage

- AIM editions can now use OceanBase CE for application metadata and engine relations with LanceDB for text, image and full-text indexes. The API and the embedded DSH runtime still use [aimlab-sag 0.1.3 from PyPI](https://pypi.org/project/aimlab-sag/0.1.3/). Existing SQLite, DM8, openGauss and native OceanBase configurations keep their storage layout.
- The edition launcher checks the selected vector provider against the installation marker before opening a database. It accepts existing native OceanBase installations and rejects an in-place switch between the two vector stores.
- The DSH KG 0.0.8 package documents both OceanBase options for embedded deployments. The personal CLI, DSH branding and no-web-search preset keep their existing versions.

### Deployment

- For a new OceanBase and LanceDB deployment, install the API `mysql` extra, use two empty databases and set `SAG_SAG_VECTOR_PROVIDER=lancedb` in a fresh instance directory. See the [server database guide](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.13/docs/server-databases.md).
- Stop writers and back up the databases, indexes, files, configuration and directory markers together. To change vector providers, import into a separate installation. Verify search, images, citations and permissions there before switching traffic. To roll back, restore the matching software and backup.

## [0.0.12] - 2027-01-01

### Upgrade notes

- Stop writers and back up the database, vectors, files and configuration together. Update the API and Web app together. For source installs, run `uv sync --frozen` with your usual extras in `apps/api` and `npm ci` in `apps/web` before rebuilding. The API and embedded DSH runtime now pin [aimlab-sag 0.1.3 on PyPI](https://pypi.org/project/aimlab-sag/0.1.3/).
- Existing SQLite and LanceDB installations keep their defaults. To try a [server database](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.12/docs/server-databases.md), install the matching driver and start with separate empty storage for each deployment. Changing the connection settings does not move existing data. Keep the previous software and matching backup for rollback.
- Install the personal CLI 0.11.2 and [update the DSH packages you use](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.12/integrations/dsh-kg/docs/releasing.md). This release includes KG 0.0.7, brand 0.1.5 and no-web-search preset 1.0.3. For embedded mode, rerun [setup-runtime](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.12/integrations/dsh-kg/packages/dsh-kg/docs/embedded.md) with the required driver and select the printed interpreter.
- This patch ships source, the CLI and the three DSH packages. The [Windows installer](https://github.com/boyanilu/AIM-Knowledge-Base/releases/tag/v0.0.8) and desktop update channel stay at 0.0.8.

### Added

- Platform metadata and engine tables can use DM8 or openGauss with LanceDB, or an OceanBase MySQL-mode tenant with native text and image vectors. The API, edition launcher and embedded DSH runtime support these configurations (#134).
- The aircraft edition includes [PCD drafting and checking demos](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.12/docs/pcd-demo-pages.md). Both use built-in examples and leave your library unchanged (#130).

### Changed

- Fast hybrid search reuses one query vector across sources with matching embedding settings. Both fast modes can reuse it when retrieving events in the same global search (#135, #136, #138). OceanBase can share entity name scans within a request while keeping independent scores and limits per source. Each search keeps its own results and publication filters. Failed, cancelled and invalid embedding responses are excluded from reuse.
- PCD parameter search computes grouped counts and example rows together. Server searches reuse the publication checks to reduce database round trips. Pagination still reports the total even beyond the last result.
- All editions support fast and precise search. JEV reranking is available in the general edition. Settings, tools and the CLI follow the connected edition's capabilities (#133).
- DSH uses shorter brand titles and larger sidebar names (#131).

### Fixed

- DM8 can list saved explorations and count the steps in each one (#137).
- Recent activity and document lists use the same order as the document graph when import times match. Recent activity fetches only the fields it displays (#139).
- DSH repairs stray spaces in citation links returned by tools so users can reopen the cited document (#132).

## [0.0.11] - 2026-12-31

### Upgrade notes

- Finish pending imports where possible. Stop writers and back up your library, indexes, attachments and configuration together. Update the API and Web app together. For source installs, run `uv sync --frozen` in `apps/api` with your usual extras and `npm ci` in `apps/web` with npm 10 or 11 before rebuilding. This refreshes the SWC helpers used by Next.js (#117).
- The API and embedded DSH runtime now use [aimlab-sag 0.1.2](https://pypi.org/project/aimlab-sag/0.1.2/). Existing healthy indexes can stay in place. A changed processing configuration may require restarting an unfinished job. Reimport affected workbooks from the originals to recover previously omitted cells. Restore the matching backup and software versions if you need to roll back.
- **PCD search now returns one result per file by default.** Clients that expect one result per condition must send `"group_by": "row"` or use `--group-by row` in the CLI. Keep the same filters and grouping when following `next_offset`. Install `aimlab-aimkb-cli-0.11.1.tgz` for the new options (#125) and fixes to source and identifier handling. Run `aimkb --json version` to confirm the update.
- Keep your existing DSH profile and [update the packages you use](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.11/integrations/dsh-kg/docs/releasing.md). The brand plugin 0.1.4 and no-web-search preset 1.0.3 require DSH `>=0.4.0-rc.1 <1.0.0-0`. The KG plugin 0.0.6 also supports DSH 0.3 hosts from `0.3.0-rc.1` with Cordis 4.2 or 4.3 (#124).
- Install this release's KG archive even if you already installed a development build of 0.0.6. For embedded mode, rerun [setup-runtime](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.11/integrations/dsh-kg/packages/dsh-kg/docs/embedded.md) and use the printed interpreter path. Keep the old runtime for rollback.

### Changed

- Conversations move to the top on a new exchange. Renaming keeps their position. You can remove a saved failed or cancelled answer while keeping the original question and other replies. OpenAI-compatible streaming delivers just the final answer after tool use, so the first text can arrive later.
- Diagnostics report the application, API package and engine versions separately. Retired `SAG_DOCUMENT_EVENT_ENTITY_ATTEMPTS` and `SAG_DOCUMENT_STRICT_FILTERING` settings now produce a warning.
- In the aircraft edition, [PCD search](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.11/docs/pcd-search.md) keeps all matching rows from a file on the same page. Filters still have to match a single row. Web, chat, the CLI and local DSH can also list individual conditions or distinct parameter values with counts and an example source (#125).
- In the aircraft edition, opening a PCD citation in Web chat shows the cited row in the document sidebar. Use **Full PDF** to browse or download the original, **Locate row** to return to the citation, or **Markdown** to read the parsed document. Markdown highlights a row only when its full contents match exactly once. PCD search still opens the original page in a dialog (#127).
- DSH can keep several [edition-specific brand plugins](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.11/integrations/dsh-brand/README.md) installed together. Enable one and start a new conversation to use its rocket design, aircraft manufacturing or general Q&A skill. Switching brands keeps the current knowledge base connection and permissions (#124, #125).
- The [local startup guide](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.11/docs/quickstart.md) covers the edition launcher, separate API and Web startup, data locations and troubleshooting (#120, #123).
- Public Windows builds now use the default AIM name and icon while retaining the existing application ID and data directory. This patch ships source, the CLI and three DSH packages. The Windows installer and desktop update channel stay unchanged (#122).

### Fixed

- Startup verifies the actual backup and published data before a workspace switch. The settings page stays available to repair a vector dimension mismatch.
- Imports preserve CSV text and spreadsheet row locations. Excel text codes retain leading zeros. Empty cells stay empty and literal values such as `NA` or `NaN` remain visible.
- Folder imports keep relative paths on the client for review. Each upload sends the selected file's name and contents. Bulk choices preserve individual decisions.
- A cancelled or superseded job can no longer publish over a newer result. When the original file is missing or unreadable, retrying preserves the document's failure details. The job pauses for confirmation only after it can read the input.
- Resuming a knowledge bundle preserves the selected overwrite targets, original images, body text and keyword data.
- Search and chat respect the selected sources across pages, retries and late image uploads. Formula rendering preserves root indices.
- Graph and timeline views keep the current filters and page counts when requests overlap. Expansion and snapshot notices stay above the navigation controls. Cancelling a page request clears its loading message.
- Precise search keeps eligible results in the model's order, including when the model gives ranks without scores. Document filters work across more than 1,000 published inputs.
- When a compatible chat stream ends early, the conversation keeps the partial answer and reports the interruption. Unfinished tool requests no longer run.
- A rejected message keeps its draft text and images. Retrying the same draft reuses each available upload and resends only missing images. A temporary attachment check failure leaves the draft intact.
- The floating assistant's hidden toolbar no longer blocks the conversation list. You can move the pointer to a command without losing the toolbar. Buttons and keyboard shortcuts keep the requested panel open when entering Explore.
- PCD indexing reuses verified work after timeouts and hides unchecked rows until validation succeeds. A search now asks for a retry if a publication changes between counting and reading a page.
- PCD chat labels citations from simulated records and identifies the affected sources when the answer omits the label. Review notes distinguish out-of-range rows from citation numbers.
- PCD chat checks which equipment, fastener or material layer a number belongs to so that a repeated value cannot silently narrow the results. CLI users can pass `--identifier` for a document number or repeat `--source-id` for ambiguous source IDs.
- Desktop builds verify the selected edition before assembling resources. Connection changes and update retries retain the last usable state.
- A single PCD keyword can trigger exact search in aircraft chat. Questions about a CPS standard alone search the standard text. Chat and local DSH link PCD results to the original page and highlight the matching row when coordinates are available (#118, #121, #125).

## [0.0.10] - 2026-12-29

### Upgrade notes

- Back up your data and configuration, then update the API and Web app together. Keep your usual startup command to reopen your existing library. Selecting an edition, including `default`, opens a separate data directory. Follow the [edition guide](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.10/docs/edition-implementation-plan.md) before moving data. The engine stays on `aimlab-sag` 0.1.1. An upgrade from 0.0.9 requires no full vector rebuild (#109).
- Patch releases ship source, the personal CLI and three DSH packages. Windows installers and desktop updates ship separately for selected `X.Y.0` releases (#106). The CLI and DSH package versions and filenames have not changed. Download the new archives into an empty directory and reinstall the packages you use to get the new features (#109, #110).
- If you upgrade a self-hosted MinerU service to 4.5, [download and verify the new models](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.10/docs/mineru-setup.md) before restarting it. Existing services can stay on their current version (#112).

### Added

- The [edition launcher](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.10/setup.md) runs the rocket design, aircraft manufacturing and general editions side by side with separate libraries, settings, sign-ins and conversations. Web and desktop show the knowledge base title, while DSH uses the agent name. Desktop builds share the AIM taskbar icon (#109, #111, #113).
- The aircraft edition adds [PCD exact search](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.10/docs/pcd-search.md) in Web, chat, the CLI and local DSH. Match complete identifiers and ordered material layers on a single production row, then check the row against the original PDF in Web. For existing PDFs, choose **Index existing files** → **Build index**. This uses saved documents and parsed tables without model calls or vector changes (#110).

### Fixed

- Knowledge bundles retain valid vectors when some are missing. Import shows the expected reuse and rebuild counts per source before confirmation and the actual counts afterward. Rebuilding may incur embedding charges. Re-export older bundles from the original library to recover vectors omitted from those archives (#114).
- MinerU 4.5 inline figure links now jump to the correct image across document sections. Excerpts without the image show a plain label. Rebuilding the PCD index also recovers complete drawing numbers joined by OCR in a drawing cell (#112).
- Responses API streams continue past unfamiliar events and report their counts in turn diagnostics. Incomplete or refused turns cannot trigger tool calls. Configured Ollama endpoints can process extraction schemas with large length limits while AIM still validates the result (#108, #109).
- A source refresh requested while a graph rebuild finishes is now preserved (#110).

## [0.0.9] - 2026-12-29

### Upgrade notes

- **No Windows installer for 0.0.9.** This release includes source archives, the personal CLI and three DSH packages. The [0.0.8 Windows installer](https://github.com/boyanilu/AIM-Knowledge-Base/releases/tag/v0.0.8) and desktop update channel stay unchanged. The fixes below are available from source.
- For a source installation, back up your data and configuration, then update the API and Web app together. Upgrading from 0.0.8 keeps `aimlab-sag` 0.1.1 from PyPI and reuses existing libraries and saved conversations without a migration or a full reindex.

### Fixed

- Saved chat citations can open the original text after a snapshot restore when the same source, document version and chunk can be verified. If the original is unavailable, the chat shows any excerpt saved with the answer and warns that it may be incomplete. Refreshing an unchanged answer keeps its preview open (#104).
- Windows builds from source now bundle verified tokenizer data so local tokenization works without fetching replacement files on first use (#101).
- Entering a source in exploration mode now shows its first event window on the first click (#102).

## [0.0.8] - 2026-12-28

### Upgrade notes

- Stop writers and back up the database, uploads, configuration and engine data together. Keep existing paths and volumes. For Docker Compose, rebuild both API and Web. Restore the previous version and its matching backup together to roll back (#86, #94, #96).
- The API, Desktop and both DSH embedded runtimes now use [AIM Knowledge Engine 0.1.1 from PyPI](https://pypi.org/project/aimlab-sag/0.1.1/) (`aimlab-sag`). Local SQLite and LanceDB libraries reuse existing documents, conversations and vectors. No full reindex is needed. The first lexical search on each column can take longer while LanceDB replaces its full-text index with ICU. Chinese matches and ranking can change (#85, #86, #94, #96).
- For pgvector, keep the original data volume mounted at the same path. Startup copies existing local image vectors without model calls only when the destination image table is absent. Check legacy MySQL 8 timeline indexes before upgrading. Incompatible Elasticsearch or OceanBase trial stores require a fresh import, which can incur model charges. See the [backend upgrade guide](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.8/docs/engine-backends.md#upgrades) (#86, #94).
- The personal CLI and all three DSH packages moved to `@aimlab` with unchanged package versions. Remove the corresponding old package before installing its replacement. For DSH, switch to the standard preset before removing the old preset, keep `DSH_HOME` and restart each affected profile. See the [package upgrade instructions](https://github.com/boyanilu/AIM-Knowledge-Base/blob/v0.0.8/integrations/dsh-kg/docs/releasing.md) (#89).
- DSH embedded users need to update the Python sidecar and point `pythonCommand` or `DSH_KG_PYTHON` at the new interpreter. Local mode continues to use the server API (#85, #94, #96).

### Changed

- Web and DSH local-mode citations can show the original MinerU crop for a selected display equation. Vision-capable agents can check ambiguous symbols on demand (#88).
- DSH embedded mode can search `lite` libraries through event vectors. Use `--postgres` during sidecar setup for an existing pgvector store (#85, #94).
- Web and Windows now display 火箭设计知识库. Windows retains the existing application ID and upgrade path (#87, #90).
- A confirmation explains what deleting a document or a source removes. Deleting an individual document keeps existing snapshots (#91).
- Contributors can pair Knowledge Base and engine worktrees on the same branch with `scripts/pair_worktree.py` (#95).

### Fixed

- Searches keep each source paired with its active revision. Web, agents and MCP recheck publication and visibility before returning evidence, including after partition switches on long-lived MCP connections. On pgvector, ParadeDB and OceanBase, filtered vector searches rank eligible rows by exact distance. Broad filters can take longer (#94, #96).
- New sources become visible after configuration checks and storage initialization. Interrupted deletions keep retired data hidden. Transfers preserve OCTX references and zero-weight graph links. Replaying affected local writes repairs duplicate vector rows (#94, #96).
- Retrieval keeps Responses endpoint settings and credentials together. Text and image searches use the selected query embedding connection. Image search stops retrying permanent provider errors (#96).
- SQLite chat history keeps rapid messages in order in both the UI and model context. Pages requested with a pre-upgrade cursor no longer repeat messages at the same timestamp (#97).
- Closing the app during document processing no longer leaves a worker waiting for another job. Interrupted work stays available for recovery on restart. Cancelled tasks release their database locks and processing leases.

## [0.0.7] - 2026-12-26

### Upgrade notes

- Back up the database, uploads and engine data together. Upgrading from 0.0.6 requires no file moves or index rebuild. Keep the original document and snapshot directory names. For Docker Compose, keep the volumes and rebuild the API and Web images (#73, #75).
- To transfer an image index, keep the original embedding settings on the source computer and export a new ZIP with **Include original files** and **Include vector index data**. Image vectors from 0.0.6 ZIPs still require matching local fingerprints. If you cannot confirm both endpoints serve the same model weights, select **Reset vectors**. This rebuilds text, graph and eligible image vectors and may incur charges (#74).
- Use 0.0.7 or later to restore snapshots with local Markdown images. Older versions can omit those images during restore. For images missing from earlier snapshots or ZIPs, recover the files from the original library (#77).
- New Windows Desktop workspaces without custom embedding settings use an 8,192-token input limit for `qwen3-vl-embedding`. Existing settings stay intact. Check **Embedding input token limit** under **Settings → Model → Embedding model** before switching models (#73).
- To get the citation fixes in DSH Desktop and Web, download this release's `aim-lab-dsh-kg-0.0.5.tgz` to a new directory. The filename is unchanged. Run `dsh plugin --profile web add ./aim-lab-dsh-kg-0.0.5.tgz` there for Web. For Desktop, use its bundled CLI with `--profile desktop`. Restart DSH. No reindexing is needed (#82).

### Changed

- Knowledge bundles can reuse image vectors across endpoints when the model, dimensions, processing rules and inputs match. The preview shows how many images need new vectors and why. AIM checks each batch again before writing it (#74).
- Reprocessing, snapshots and ZIP exports with originals preserve images that a Markdown document references in its own directory, including HTML image links. Uploading a Markdown file alone does not upload linked files. Only published parser assets enter the image index (#77).
- Import errors identify the failed stage and suggest a recovery step. To resume saved progress, upload the same ZIP with the same account and options. AIM checks the target and embedding configuration before offering to resume (#73).
- Under **Manage failed imports**, the uploader can permanently discard unpublished data and saved progress for a failed import. Published sources stay available (#80).

### Fixed

- AIM uses shorter Base32 directory names for new documents and snapshots and supports long Windows paths during import, image access and restore. Existing UUID directories remain readable and downloads keep the original filenames (#75).
- Windows Desktop resolves the upload directory consistently for new images, earlier chat attachments and legacy document previews. Backup, recovery and index checks now handle Windows SQLite paths correctly (#73).
- For a dimension mismatch in an empty local LanceDB index, **Reinitialize empty index** applies the saved settings without calling the model. AIM protects pending data, snapshots and unfinished imports. Libraries with published documents require **All vectors** to change dimensions (#73).
- Retrying a job after publication preserves the imported files and index. AIM can resume imports interrupted by the 0.0.6 image scan error, checks Markdown attachment conflicts before import and respects case-sensitive model version suffixes when reusing image vectors (#80).
- Windows Desktop can start when the system MIME registry is inaccessible. The API now serves published images with consistent media types so the CLI can download WebP files (#81).
- DSH renders adjacent equations separately and loads the full cited passage before scrolling to it. Highlights stay aligned with the original text and table rows (#82).

### Maintenance

- Stable version tags now publish the Windows x64 Desktop installer and in-app update feed after the CLI and DSH packages. Retries verify the files against the original build before updating the feed and leave a matching feed unchanged (#72, #80, #81).
- The contributor guides clarify the SAG adapter and DSH package checks (#76).
- The API and Compose environment examples cover request timeouts, self-hosted MinerU and document processing. The API example now leaves `SAG_LLM_EXTRA_BODY` commented out (#78).

## [0.0.6] - 2026-12-23

### Upgrade notes

- Back up the database, uploads and engine data together. The API adds document, job and message columns at startup. For Docker Compose, keep the volumes and rebuild the API and Web images (#63, #65).
- Image search requires `qwen3-vl-embedding`. To repair an existing image index, select **Missing image vectors only** under **Settings → Model → Embedding model**. The preview makes no model calls. After confirmation, AIM reuses saved parser output and preserves text and graph vectors. Embedding charges may apply. Changing the model or dimensions requires **All vectors** (#63, #66).
- To enable the new DeepSeek Harness (DSH) features, download `aim-lab-dsh-kg-0.0.5.tgz` **from this release** into a new directory. AIM 0.0.5 used the same filename. Run `dsh plugin --profile web add ./aim-lab-dsh-kg-0.0.5.tgz` there, repeat for each active profile and restart DSH (#60, #61, #66).
- When migrating a knowledge base, select both **Include original files** and **Include vector index data** in the ZIP export. Import previews show which image vectors can be reused. Confirming an import with missing or incompatible vectors can send images and their associated text to the embedding service and incur charges. An export without the original files cannot restore image search (#68).
- On Windows, DSH and the personal CLI now discover the local API through `%APPDATA%\AIM-KB\connection.json`. For a custom location, set `SAG_DSH_CONNECTION_FILE` to the same absolute path for all three. Keep the file private because it contains the plugin token. The CLI signs in separately (#56, #61).
- For personal knowledge queries and document operations, update SAG CLI scripts to call `aimkb`. The new schema identifiers are `aimkb.cli.v1` for JSON and `aimkb.skill.ndjson.v1` for NDJSON. On first use, `aimkb` can move a saved keychain login. The old CLI may then require a new sign-in (#56).

### Added

- Search with up to four images in one chat message. Upload images alone for an explanation or select **Ask about this image** on an earlier upload. In DSH local mode, `kg_search` accepts one image from the current message per call via `image_index` (#66).
- Image verification defaults to comparing pixels. Set `SAG_CHAT_IMAGE_VERIFICATION=graded` to try experimental near-duplicate and partial matches. For chat questions with one image and text, `SAG_CHAT_IMAGE_DUAL_RECALL=true` adds an image-only lookup that may incur an extra embedding charge. Compose reads both settings from the root `.env` when the API container is created (#66).
- Use `aimkb` and its bundled skill with Codex or Claude Code to search selected knowledge bases, check cited passages, retrieve images and manage documents (#56).
- In DSH Desktop and Web, open **Knowledge base connection** to detect a local server, enter an address and port or import `agent-connection.json`. DSH keeps the previous connection if REST or MCP verification fails (#60).
- Filter API, browser, streaming and background errors under **Settings → Diagnostics → Recent errors**. The history excludes message text. Only the account that asked a question can export that turn’s diagnostics. Review the question, answer and prompt preview before sharing the JSON (#65).

### Changed

- Track extraction and image indexing progress. **Reprocess** resumes from the last checkpoint. If only image indexing failed, it retries that step. **Restart the entire document** requires confirmation and keeps the published version searchable until its replacement is ready (#63).
- Knowledge bundle ZIPs can carry per-source image vectors in `image-vectors.arrow`. Imports reuse compatible vectors by default and verify progress again when resuming. **Reset vectors** rebuilds text, graph and eligible image vectors (#68).
- **Export vector indexes** now shows progress separately from text and graph extraction. The export dialog identifies the current vector type and shows when AIM is waiting for images or exporting their vectors (#69).
- Both example environment files now use `SAG_EMBEDDING_MAX_TOKENS=8192`. Leaving it unset still uses 512. Keep your existing setting when upgrading.
- Windows Desktop preserves data, configuration and logs across updates and uninstalls. Reinstall in the same folder to reuse your library. New workspaces default to Bailian’s `qwen3-vl-embedding` with 2560 dimensions. Existing settings stay intact. Press `Ctrl+Shift+W` to locate your data or authorize a local MinerU port (#62).

### Fixed

- AIM indexes previously missed images referenced in Markdown and HTML. Published text stays searchable during image indexing. Knowledge bundle exports stop if a selected document has an incomplete image index (#63).
- Image lookup can recover published image links split across adjacent text chunks (#68).
- Chat uses the uploaded images and your original wording for image retrieval. Chat and search check similarity and source location separately, so a similar figure can link to its own passage in the correct document version without displacing ranked text results (#66).
- Retrying a valid vector rebuild confirmation returns the original job and its status even after the new index takes effect (#64).
- Workers can no longer overwrite progress after another worker takes over a job. AIM also prevents duplicate maintenance runs for the same source (#65).

### Distribution

- Stable GitHub Releases now include the personal `@aim-lab/aimkb-cli` archive and installation command alongside the three DSH packages. The CLI has its own version, starting at 0.11.0 (#67).
- Desktop builds and in-app updates now target Windows x64 only. Maintainers can publish the unsigned installer separately after the stable GitHub Release is available (#67).

## [0.0.5] - 2026-12-18

### Upgrade notes

- Back up the application database, uploads and engine data together. The API adds snapshot tables and columns on startup. For Docker Compose, keep the existing volumes and rebuild both the API and Web images (#53).
- Save any changes you want to keep before switching snapshots. Switching replaces the current documents, graph and index. If AIM cannot reuse a verified index or compatible saved vectors, it rebuilds the index with the current embedding model, which may incur charges (#53).
- To enable citation previews, upgrade the API, install `aim-lab-dsh-kg-0.0.5.tgz` in your existing DeepSeek Harness (DSH) profile and restart DSH. Keep the new filename so DSH loads the updated plugin. Older servers and embedded mode still provide text citations (#55).
- The KG plugin 0.0.5, Web branding plugin 0.1.3 and no-web-search preset 1.0.2 work together on [DSH 0.3.0-rc.4](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.3.0-rc.4). You can keep your existing rc.4 installation.

### Added

- Save a source’s ready, published documents as a snapshot and compare added, changed and removed documents before restoring it. AIM verifies the new data before switching, preserving the source ID and settings (#53).
- Open a citation in the DSH sidebar to read the published Markdown with the matching passage highlighted, or view the original PDF or Markdown when available. Answers can include selected illustrations with linked captions and keep related panels together (#55).

### Changed

- The KG Q&A skill checks for missing list items and table rows across passages before giving a total. It follows up within the requested scope and identifies gaps when the evidence is incomplete (#52).
- Stable version tags now publish source archives, release notes and three installable DSH packages on GitHub. The knowledge base plugin, branding plugin and no-web-search preset each keep their own version. Maintainers run desktop builds, installer publication and dependency cache warming manually (#51).

### Maintenance

- Added a Chinese PowerShell startup guide in `docs/startup.md`, simplified contributor instructions and removed inherited SAG code ownership rules (#54).

## [0.0.4] - 2026-12-14

### Upgrade notes

- Docker Compose now defaults to DashScope’s `qwen3-vl-embedding` with 2560 dimensions. Keep your existing model, endpoint, API key and dimensions until you rebuild the index. For an index built with the previous defaults, set `SAG_EMBEDDING_MODEL=Qwen/Qwen3-Embedding-4B`, `SAG_EMBEDDING_BASE_URL=https://api.302ai.cn/v1` and `SAG_EMBEDDING_DIMENSIONS=1024` in the root `.env` before upgrading (#32).
- Embeddings can reuse an OpenAI-compatible LLM key only when both endpoints share the same scheme, host and effective port. Otherwise, set `SAG_EMBEDDING_API_KEY` or save a separate key in Settings (#32).
- Docker Compose allows two hours for MinerU polling by default. Set `SAG_HTTP_PROXY` and `SAG_HTTPS_PROXY` to enable API proxy forwarding. Set `SAG_JOB_CONCURRENCY` to at least 1 (#32).
- AIM detects the task API for self-hosted MinerU 3.4.5 and the V1 Tasks API for 4.2.3 and 4.4.6. Keep the existing provider and base URL. Allow the relevant health check (`/v1/health` or `/health`) through your reverse proxy. AIM can also check `/openapi.json`. Each protocol has separate task IDs and parse caches (#36, #47).
- Reinstall the DeepSeek Harness (DSH) integrations you use in your existing profile. The KG plugin 0.0.4, Web branding plugin 0.1.3 and no-web-search preset 1.0.2 accept DSH `>=0.3.0-rc.1 <1.0.0-0` and were tested with `0.3.0-rc.2`. Use Node.js `^24.22.3` or `>=26.13.1` (#37, #39).

### Added

- Track four stages of document processing, see how many chunks have been extracted and follow deletion through five stages (#25, #29, #31).
- Hide sources from default search, chat, agent and MCP queries while keeping them available for explicit selection (#27).
- Configure public URLs, upload limits, job concurrency, search settings and knowledge bundle limits through Docker Compose (#32).
- Disable the built-in `web_search` and `web_fetch` tools with an optional DSH preset (#33).
- Configure self-hosted MinerU in Web settings. AIM clears the old API key when you change the self-hosted URL or switch between hosted and self-hosted MinerU (#36).
- Resume interrupted Knowledge Bundle imports from saved progress. After a failed import, upload the same ZIP with the same account and confirm whether to resume or start over. Resuming requires matching import settings and unchanged update targets (#45, #46).

### Changed

- Closing the export dialog cancels a pending export. Once the ZIP is ready, closing the dialog stops download preparation and leaves the ZIP available until it expires (#42).
- Large ZIP imports batch SQLite writes and save progress while building the import plan and restoring the knowledge graph and vectors. Sources become visible together after validation (#43, #45).
- Only the uploader can inspect, confirm, cancel or resume a ZIP import. Upload the ZIP again if an older import awaiting confirmation has no recorded uploader (#46).
- Source cards show a compact deletion status. Open it to inspect cleanup progress for each partition and vector table (#45, #46).
- The KG Q&A skill avoids redundant searches and reads, allows a focused retry when evidence is missing, and shows requested figures with citations to the original documents (#40, #41, #44).

### Fixed

- Images in imported documents now open from the published Markdown. Re-exporting with **Include original files** preserves the parsed Markdown and images. To replace an incomplete ZIP, export again from a source that still has those files (#46, #48).
- Interrupted exports can recover a completed ZIP after verifying its checksum. Temporary files are cleaned up after completion, failure or cancellation. The server checks for expired transfers at startup and every 15 minutes, and retries locked files on Windows (#42, #44).
- OCTX exports skip events without entities (#28). Imports can reuse vectors across endpoints when normalized model names, dimensions and other compatibility settings match. Model name comparisons ignore case and provider prefixes (#30).
- Deleting documents and sources cleans up associated files and image vectors. Whole-source deletion also removes orphaned LanceDB vectors when the graph is already empty (#31, #45, #46).
- The Web and desktop sidebars now show the version from the Web package. Release checks, README badges and desktop updates use AIM Knowledge Base versions and the project's own GitHub repository (#35).
- When MinerU splits long PDF pages, AIM uses the pagination plan to restore the original page numbers in the heading index (#36).

### Maintenance

- Updated all stages of the Web Docker image to Node.js 24 (#32).
- Stabilized API tests for job queues, streaming and teardown (#33).
- Updated the agent guide for DSH packaging, presets and skills (#34). Documented the MinerU and DSH upgrade steps (#38).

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
