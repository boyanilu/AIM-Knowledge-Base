# Using dsh-kg

[简体中文](usage.zh.md) · [Integration overview](../README.md)

`@aimlab/dsh-kg` lets DeepSeek Harness search and read your KG knowledge base, upload files, save text, and manage sources and documents. This KG build is distributed as a local package archive.

The default `local` mode connects to a running KG application. It uses KG REST operations and checks retrieval capabilities through MCP; no Python runtime is needed in dsh.

## Compatibility

Plugin **0.0.10** was tested with DeepSeek Harness **0.4.0-rc.2**. The host range is `>=0.3.0-rc.1 <1.0.0-0`. Once you install this plugin, a later DSH 0.x release or prerelease alone does not require reinstallation.

Prepare Node.js 24.22.3 and pnpm 11.7.0, with `dsh` and `pnpm` on PATH. KG must include **Settings → Integrations → Agent plugin** and the connector API.

## Install and start

Start KG first. If you need to install dsh, run the following command.

```sh
npm install --global @deepseek-ai/dsh@0.4.0-rc.2
```

When moving from `@aim-lab/dsh-kg`, run `dsh plugin --profile web remove @aim-lab/dsh-kg` before installing the new archive. Keep the same `DSH_HOME` and change any explicit package names in `cordis.patch.yml` to `@aimlab/dsh-kg`. Repeat for each active profile. For Desktop, use its bundled CLI and replace `web` with `desktop`.

```sh
dsh plugin --profile web add ./aimlab-dsh-kg-0.0.10.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

Once `doctor` reports `KG 已连接`, use KG in the dsh conversation. Local discovery usually connects automatically without manual credentials.

For DSH Desktop, open the app once to initialize its profile, then quit it completely, including the tray process. Use the CLI bundled with the app to run `dsh plugin --profile desktop add ./aimlab-dsh-kg-0.0.10.tgz` and reopen the app. Keep the archive in a stable location. The Web and Desktop profiles have separate plugin lists.

## Save a connection

### Desktop and Web

Open **Plugins → Installed plugins → AIM Knowledge Base → Knowledge base connection**. The default `local` mode connects to a local or remote AIM server. The `embedded` Python engine runs independently of this setting.

| Scenario | Action |
| --- | --- |
| Find a local server | Select **Auto-detect** and check the address. |
| Use another local port | Enter `http://127.0.0.1` in **Backend address** and the actual port, such as `18000`, in **Port**. You can also paste the full URL. |
| Connect to a new remote server or change the host, protocol, path or token | Sign in to AIM and download `agent-connection.json` from **Settings → Integrations → Agent plugin → Download configuration**. Select **Import file** in DSH. Keep the file private because it contains an access token. Use HTTPS for remote connections whenever possible. |
| Change only the port on a saved remote server | Edit the port and confirm that it belongs to the same service before the plugin sends the saved credential to it. |

**Test connection** checks only the selected address. **Save** checks REST and MCP again and keeps the previous settings if verification fails. The next knowledge base operation uses the new connection. The plugin updates both `/api/v1` and `/mcp/` and retains a shared reverse proxy path prefix. Leave the port blank to use the protocol default.

DSH Credentials stores connections saved through this page separately for each profile. Existing shared credentials from `setup` remain readable. Import the file on each computer and repeat the import after rotating the connector token in AIM.

### Command line

```sh
# Discover a running local KG
dsh plugin --profile web exec dsh-kg setup

# Use the file exported from the Agent plugin settings
dsh plugin --profile web exec dsh-kg setup ./agent-connection.json

# Specify the local KG address
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

For the exported-file route, run the command in that file's directory or replace `./agent-connection.json` with its actual path. Run `dsh plugin --profile web exec dsh-kg doctor`, then start or restart dsh.

Use the same profile and `DSH_HOME` throughout. For a custom profile, replace `web` consistently in every command.

### Headless limitations

The default Headless profile in DSH `0.4.0-rc.2` disables the `credentials` service required by local mode. In that case, the session has no KG tools even if `doctor` connects successfully. If this profile may use DSH credentials, enable the existing entry in `$DSH_HOME/profiles/headless/cordis.patch.yml`. The plugin leaves this choice to you.

```yaml
- id: credentials
  disabled: false
```

The Headless command line accepts text tasks only and provides no graphical citation preview. Image search requires a host that accepts attachments in the current user message, such as Desktop or Web.

## Tools in local mode

The plugin registers these 12 tools. Knowledge-base and document operations check the capabilities advertised by the connected KG before calling their endpoints.

| Tool | What it does |
| --- | --- |
| `kg_status` | Check the KG connection and report available capabilities. |
| `kg_list_sources` | List knowledge bases and their stable IDs. |
| `kg_create_source` | Create a knowledge base for uploaded files or text. |
| `kg_search` | Search knowledge bases and return evidence references, image hits, and a truncation hint. |
| `kg_read` | Read a bounded page of the source chunk identified by a search `evidence_ref`. |
| `kg_read_image` | Download a located KG image with the saved connector credential and return a durable DSH image attachment. |
| `kg_list_documents` | List documents and their processing states in a knowledge base. |
| `kg_get_document` | Inspect one document and its current processing state. |
| `kg_reprocess_document` | Queue document reprocessing and return the accepted job state. |
| `kg_delete_document` | Delete a document after dsh user approval. |
| `kg_upload_file` | Upload one local file allowed by KG and return its processing state. |
| `kg_ingest_text` | Save text as a document and return its processing state. |

Upload, text ingestion and reprocessing run asynchronously. Use document inspection to check progress, and search the document once its status is `ready`. KG declares the allowed file types; file size must satisfy both KG and plugin limits.

For uploads, text ingestion and document operations, specify the target knowledge base when more than one exists and no default is configured.

Answers can cite the text returned by `kg_search` directly. Local keyword hits may be excerpts. `kg_read` can recover omitted text or links within the same chunk. If the user requests a read, the tool truncates the output, or an excerpt lacks a specific detail needed for the answer, pass the exact `evidence_ref` and use the returned offset only as needed. For a missing passage elsewhere, search for that specific detail. A `hasMore` flag means more results matched. Stop once the evidence answers the question. Deployments with image embeddings also return image hits, each carrying its caption, heading, source name, and original image URL.

When you ask to search by image and KG advertises `knowledge.search.image`, local mode sends the selected image and the original text of the current user message to the connected KG. The text may be empty. Search one still PNG, JPEG, WebP or GIF per call. The server accepts up to 10 MiB and 8,388,608 pixels. DSH attachment limits also apply. Paths, URLs, earlier attachments and tool results cannot supply the input.

Image hits can be cited on their own. Matching uses the attachment stored by DSH, which may resize or transcode images. The `matchKind` field distinguishes identical pixels (`exact`), close copies (`near_duplicate`), a matching region (`partial_match`), similar candidates (`similar`) and unverified hits (`unverified`). An image mapped to a unique chunk shares that passage's citation. Otherwise use the available document citation. An `imageError` means the search was incomplete. It cannot establish that the image is absent.

In DSH Desktop and Web, `kg_search` and `kg_read` include a ready-to-copy `figure_markdown` for available illustrations. The model chooses which images help explain the answer and where to place them. Citing a passage alone displays no images.

The plugin resolves selected images from this turn's results through the existing connector and saves them as DSH attachments. Panels with a shared title stay together. Click the caption to open the source. No extra search, chunk read, document preview or model request is needed.

To inspect a particular image, call `kg_read_image` with the exact `imageUrl` from an image hit or a KG asset link verified beside its caption in source text. The plugin accepts only image asset addresses on the connected KG origin and enforces the DSH attachment size limit. The browser loads the attachment without exposing the connector token or requiring a public image URL.

### Check a formula against its original image

In local mode, open a citation, select the formula in the header and click **View original formula**. Search, text reads and opening the citation do not download formula images. Switching formulas while the image is visible loads only the selected crop.

For a model check, ask a vision-capable model to compare the printed symbols with the recognized text. If the server advertises `knowledge.read.formula`, call `kg_read_image` with the hit's `evidence_ref` and a `formula_index`. Count display equations from 1 in the full chunk, regardless of the printed equation numbers. Use `kg_read` first if the excerpt omits part of the chunk. For inline math, missing MinerU crops or ambiguous matches, consult the original document.

## Question-answering skill

The [kg-knowledge-qa skill](../../../skills/kg-knowledge-qa/SKILL.md) adapts retrieval to the question and the available evidence. It respects the user's scope, depth and call limits. Otherwise the skill sets no fixed number of rounds or calls. It can answer from sufficient evidence or follow promising leads to resolve gaps.

| Request | When to continue or answer |
| --- | --- |
| List categories, steps or table entries | Check the introduction, numbering, last item and following text in the same source. If the list breaks at a chunk boundary, search for the continuation using distinctive wording, known items or the section heading. |
| Compare sources, check a calculation or resolve a conflict | Independent searches can run in parallel. Check applicable conditions, distinguish quotations from deductions and cite both sides of unresolved conflicts. |
| Broaden the search | Look for missing passages, independent support or counterexamples. Retain the existing KB and document restrictions unless the user changes them. |

For example, a textbook introduces a list of categories and the chunk ends with a semicolon after item 2. Increasing the `kg_read` offset cannot reach the next chunk. Use `kg_search` in the relevant KB with the original wording and known items, then check the other hits from that section. If the ending remains unavailable, report the verified items and leave the total open.

### Choosing search parameters

The Web agent can select a strategy through a persona or global JEV settings. Ask dsh to use the knowledge base's configured default to omit `strategy`. An explicit choice applies to that search.

| `kg_search` argument | Selection |
| --- | --- |
| `query` | Required and nonblank for text search. Local and embedded modes accept up to 4,000 Unicode code points. Include the subject, conditions, proper names and exact identifiers. Distinctive wording from a hit can guide follow-up searches. |
| `image_index` (local) | One-based image number in the current user message. The plugin uses the original user text and ignores `query`. Use a separate text search for rewritten terms. |
| `source_ids` (local) | Pass a nonempty array of KB IDs. Resolve names with `kg_list_sources`. Put book titles in `query`. If omitted, the server selects visible sources within the same cap. |
| `strategy` (local) | Prefer `vector` for semantic Q&A. Use `multi_es_fast` for lexical entity matching and multi-hop events without LLM reranking, `multi` for relationship expansion with LLM reranking, or `multi_jev` for configured JEV scoring. Both `multi_es_fast` and `multi_jev` require lexical search support. |
| `namespaces` (embedded) | Array of up to 100 configured namespace IDs. Omit to search all configured namespaces. If you have more than 100, specify a smaller set per search. |
| `mode` (embedded) | Omit to use `defaultMode`, normally `fast` for vector search. `precise` uses full expansion on backends with BM25, such as LanceDB. On plain pgvector both modes use vector search. Keep the original storage mode. Vector search uses chunks in `normal` and returns source chunks linked to matching events in `lite`. |
| `limit` | Maximum evidence items per request. Local accepts integers 1 through 50 and defaults to the server's `top_k`. Embedded accepts positive integers, capped at `maxResults` (default 20). Omitting it uses that cap. |

Local text and image searches accept up to 16 distinct sources per request by default. Deployments can set `SAG_SEARCH_SOURCE_CANDIDATE_LIMIT` from 1 to 256. If the server returns `too_many_search_sources`, narrow the selection to the reported cap. `limit` controls the number of results only.

For lists, comparisons or passages spanning chunks, consider a larger `limit` from the start. If results repeat, drift off topic or leave gaps, adjust the query, result count or retrieval strategy. The numbers in the examples below are illustrative.

### Open a citation

Click `[1]` in a dsh answer to open the complete read-only Markdown in the right sidebar. The viewer highlights the cited passage. Click the line range to return to it or **Source** to jump to its first line in the native text viewer. If only a unique heading matches, the viewer jumps to that heading. Otherwise it opens the document without guessing a location. When available, **Original PDF** opens the uploaded file in the native reader and **Original Markdown** opens the uploaded text. PDFs open at the beginning because a chunk has no reliable page mapping.

In local mode, a KG server advertising `knowledge.citation_preview` lets `kg_search` and `kg_read` return `citation_href` for eligible hits. Use the exact path in both inline citations and source lists. Reuse a number for the same passage. Reserve `evidence_ref` for tool calls. When no link is available, including in embedded mode or on older servers, give the number, document title and known location.

Link each inline number separately, including adjacent references like `[1][2]`. In the source list, link the number and title together. When DSH finishes a text block, the plugin fills in missing links in either direction using the numbered links in that block. It leaves a number alone when its target is missing or ambiguous.

Links belong to the original session and connection. Each click checks access and the publication version. Search again if a document was deleted or replaced. Before opening a citation the plugin stores only a locator under `$DSH_HOME/state/dsh-kg/citations/`. The native viewer shows the path of a read-only local copy under `$DSH_HOME/cache/dsh-kg/previews/`. The default `DSH_HOME` is `~/.dsh`. Nothing is written back to KG.

Preview responses are limited to 32 MiB. When opening previews, the plugin checks the cache at most once an hour. It removes copies unused for 24 hours and retains the most recently used copies within a 512 MiB budget. Clearing this cache leaves the citation locators available for the next authorized click.

For an explicitly requested figure, the model can embed the image path supplied by DSH in the answer. On Windows, start with the drive letter, as in `![Floor plan](<C:/My Files/plan.png>)`. If the host supplies no usable path, expand the `kg_read_image` tool result to view the returned attachment.

### Knowledge bases, documents and hits

| Tool | Required arguments | Optional arguments and value sources |
| --- | --- | --- |
| `kg_list_sources`, `kg_status` | None. Pass `{}`. | None. Use the first to resolve a KB name or list KBs, and the second for connection diagnostics. |
| `kg_list_documents` | None | `source_id` is one string from `sources[].id`. Omit it only for the intended default or sole KB. |
| `kg_get_document` | `document_id` is a string from that KB's `documents[].id`. | Same `source_id` rule. Skip this call if the list already shows the requested status. |
| `kg_read` | `evidence_ref` is the exact reference string from one hit. | `offset` counts Unicode characters from zero. The positive integer `max_chars` defaults to the configured `maxReadChars` cap (normally 40,000). Embedded mode also accepts the boolean `include_events` for related event summaries, default `false`. |
| `kg_read_image` | For an illustration, pass the complete `image_url` including query parameters. For a formula, pass `evidence_ref` and a one-based `formula_index`. | The optional `caption` string defaults to the filename. |

The `source_ids` array in `kg_search` restricts searches to knowledge bases. Book titles and filenames in `query` are search terms. Other documents in the same KB may still match. For a single-document request, check the title and provenance of each hit. Use only the requested document, ignore other hits and flag any gap you cannot verify.

For example, “Use only the Room A notice to tell me when the room closes on weekdays. Do not mention other documents.” Report the time and citation from the notice even if a duty schedule in the same KB gives another time.

### Examples for common tools

Each row shows a separate call. Replace `src-demo` with a `sources[].id` from `kg_list_sources({})` and `doc-7` with a `documents[].id` from that KB. Search for a book by title and topic directly. If the user restricts the search to a named KB, resolve its ID first and ask for clarification if necessary.

| Request | Tool | JSON arguments |
| --- | --- | --- |
| Find a passage by title and topic | `kg_search` | `{"query":"Engineering Drawing section line direction","strategy":"vector"}` |
| Locate the second attached image in one KB | `kg_search` | `{"image_index":2,"source_ids":["src-demo"]}` |
| Search the selected KB for axial elongation | `kg_search` | `{"query":"uniform bar axial elongation","source_ids":["src-demo"],"strategy":"vector","limit":8}` |
| Search for the independent relation in the same turn | `kg_search` | `{"query":"circular shaft angle of twist","source_ids":["src-demo"],"strategy":"vector","limit":8}` |
| Read the first 500 characters of a requested hit | `kg_read` | `{"evidence_ref":"<evidence_ref>","offset":0,"max_chars":500}` |
| Display an image with a custom caption | `kg_read_image` | `{"image_url":"<imageUrl>","caption":"Axial deformation"}` |
| Verify the second display equation in a passage | `kg_read_image` | `{"evidence_ref":"<evidence_ref>","formula_index":2}` |
| List documents in one KB | `kg_list_documents` | `{"source_id":"src-demo"}` |
| Check the processing status of a document | `kg_get_document` | `{"source_id":"src-demo","document_id":"doc-7"}` |
| Search a configured namespace in embedded mode | `kg_search` | `{"query":"drawing scale","namespaces":["manual"],"mode":"fast","limit":8}` |

Replace `<evidence_ref>` and `<imageUrl>` with the exact values from the corresponding hits and `manual` with a configured namespace ID. Never send angle brackets or example IDs as arguments.

### Installation paths

An [edition-specific brand](../../dsh-brand/README.md#按甲方加载问答技能) registers its own `kg-knowledge-qa` skill. Enable one brand at a time and start a new conversation after switching. The KG connection and tool permissions stay unchanged. A project copy with the same name takes precedence. Follow the manual steps below for the standalone generic skill.

dsh discovers `<name>/SKILL.md` bundles in `<project>/.dsh/skills`, `~/.dsh/skills` (`$DSH_HOME/skills`), and `~/.agents/skills`.

From the repository root, install it into the current project:

```sh
mkdir -p .dsh/skills
cp -r skills/kg-knowledge-qa .dsh/skills/
```

Copy it to `~/.dsh/skills/` instead to enable it everywhere. Start a new session or restart dsh to load it. Check that the `kg_*` tools are registered.

Ask naturally. For unrestricted factual questions the model can load the skill and search in the same round. You can also start a new conversation with `/kg-knowledge-qa What is the upload limit in the product manual?` The prefix loads the skill with the message, saving a separate `skill` tool call. Follow-ups need no prefix.

## Ask dsh naturally

- “Search KG for the upload limit and cite the original text.”
- “Upload `./product-manual.pdf` to the Product docs knowledge base, then summarize it when processing is ready.”
- “Save the following meeting decisions as a note in KG.”
- “List documents in Product docs and reprocess the failed document.”

dsh uses the registered tools to carry out these tasks. Document deletion prompts for user approval.

## Embedded mode

Advanced deployments can let dsh manage a Python sidecar running exactly `aimlab-sag==0.1.5`. This mode registers only `kg_search` and `kg_read` for the configured namespaces.

Prepare Python 3.11+, uv, the engine environment and namespace configuration using the [embedded guide](../packages/dsh-kg/docs/embedded.md). When upgrading an existing sidecar, rerun `setup-runtime.mjs` and use the returned interpreter for `pythonCommand`. Keep the same `DATA_DIR`, embedding model and dimensions.

For an index built with `qwen3-vl-embedding`, keep `EMBEDDING_MODEL=qwen3-vl-embedding` and the original embedding endpoint. The engine automatically selects the bundled DashScope client for text queries. Embedded mode still accepts text queries only.

To read an existing PostgreSQL + pgvector engine store, add `--postgres` to the setup command and use the separate interpreter it prints. Set `RELATIONAL_PROVIDER=postgres` and `VECTOR_PROVIDER=pgvector` in the sidecar environment file. Supply `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD` and `DB_NAME` for relational storage and `PGVECTOR_HOST`, `PGVECTOR_PORT`, `PGVECTOR_USER`, `PGVECTOR_PASSWORD` and `PGVECTOR_DATABASE` for vectors. Both connections need the engine's existing schema.

## Source installation for development

To develop or debug plugin changes, build a local package from the plugin workspace containing pnpm-workspace.yaml.

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/aimlab-dsh-kg-0.0.10.tgz
```

Then run `dsh plugin --profile web exec dsh-kg doctor` and start or restart that profile.

See the [package user guide](../packages/dsh-kg/README.md) for upgrade and recovery and the [build guide](releasing.md) for packaging and verifying the local archive.
