<h1 align="center">AIM Knowledge Base</h1>

**Upgrading from 0.0.7 to 0.0.8** keeps existing documents, chat history and vectors with the default SQLite and LanceDB storage. Leave embedding settings unchanged to reuse the vectors. The first keyword search on each text column may take longer as LanceDB updates its full-text index. See [backend upgrades](docs/engine-backends.md#upgrades) before updating a server with external storage.

<p align="center">
  <strong>English</strong> · <a href="README-CN.md">简体中文</a>
</p>

<p align="center">
  <a href="https://github.com/boyanilu/AIM-Knowledge-Base/releases"><img alt="AIM Knowledge Base" src="https://img.shields.io/badge/AIM-v0.0.15-18181b" /></a>
  <img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-3776ab" />
  <img alt="Node" src="https://img.shields.io/badge/Node-20%2B-339933" />
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-MIT-18181b" /></a>
</p>

<p align="center"><strong>An open-source knowledge base for enterprises, individuals, and Agents.</strong></p>

<p align="center">
  Turn scattered documents and data into knowledge that is searchable, connected, and traceable.
</p>

## Contents

<p align="center">
  <a href="#project">Project</a> ·
  <a href="#technology">Technology</a> ·
  <a href="#user-guide">User Guide</a> ·
  <a href="#developer-guide">Developer Guide</a>
</p>

---

<a id="project"></a>

## Project

### Changelog

See the [CHANGELOG.md](CHANGELOG.md) for AIM Knowledge Base changes.

### AIM Knowledge Base in one minute

AIM Knowledge Base is derived from [SAG](https://github.com/Zleap-AI/SAG) and retains its event-entity indexing and query-time dynamic hyperedge architecture.

The SAG architecture delivers semantic retrieval and relational reasoning in one system, without maintaining separate traditional RAG and GraphRAG systems or merging two retrieval paths.

AIM Knowledge Base builds on this foundation to provide a complete knowledge base application for enterprises, individuals, and Agents:

**sources and documents → structured knowledge → search and source tracing → cited Agent answers → reuse through API or MCP**

Upload a document once. AIM Knowledge Base parses it, splits it into chunks, embeds it, extracts events and entities, and keeps every retrieval result connected to the original text. You can then search across sources, inspect the event-entity graph, ask questions with citations, or expose the same knowledge to another application.

| Capability | What it gives you |
| --- | --- |
| Knowledge ingestion | File and web sources, document parsing, chunking, embedding, event/entity extraction, background processing |
| Search | Cross-source or source-scoped retrieval with Fast (`vector` / `multi_es_fast`), Precise (`multi`), and optional JEV reranking (`multi_jev`) modes |
| Source tracing | Open any result or citation back to the exact original chunk |
| Knowledge graph | Inspect events, entities, and their queryable associations |
| Agent chat | Multi-turn answers grounded in selected sources, with clickable citations |
| Integration | Self-hosted REST/OpenAPI, OpenAI-compatible chat, MCP, and the `aimlab-sag` Python package |

The product is deliberately local-first and single-user. It starts with SQLite and LanceDB, requires no external database, and keeps a clear path to PostgreSQL/pgvector and other production backends.

---

<a id="technology"></a>

## Technology

### The SAG architecture

Traditional dense RAG retrieves chunks mainly by semantic similarity. GraphRAG adds offline graph construction, but pays for triple extraction, entity merging, relation normalization, global maintenance, and difficult incremental updates.

SAG introduces its own data model and execution path instead of wrapping those two systems:

```text
chunk → one semantically complete event
chunk → multiple indexing entities
event ↔ entities → one latent hyperedge
```

- **Event** carries the complete meaning of a chunk. It is not fragmented into independent triples.
- **Entity** is a lightweight index and expansion point, not a replacement for the event's meaning.
- **Query-time dynamic hyperedge** is created locally when SQL joins events that share entities around the current query. SAG does not pre-build or globally maintain those hyperedges.
- **Original evidence** remains the output boundary. Selected events always map back to source chunks for generation and citation.

The semantic and structural paths inside SAG are native parts of the SAG pipeline. They are not a traditional RAG service and a GraphRAG service running side by side.

### How retrieval works

**Offline indexing**

1. Parse a document into semantically coherent chunks.
2. Extract one event and multiple entities from each chunk in parallel.
3. Persist chunks, events, entities, and event-entity associations to relational storage.
4. Persist chunk, event, and entity representations to vector/full-text indexes.

**Online retrieval**

1. Find seed entities and events using semantic and lexical signals.
2. Use SQL joins over shared entities to expand from seed events into a local candidate space.
3. Instantiate only the hyperedges relevant to this query; no global graph traversal or rebuild is required.
4. Select the strongest event and direct-chunk candidates, deduplicate them, and return the original evidence chunks.

This makes incremental writes natural: a new chunk adds its own event, entities, and associations without recomputing a global graph.

---

<a id="user-guide"></a>

## User Guide

### Quick start (Docker, self-hosted)

Requirements: Docker Desktop, or Docker Engine with Compose v2.

```bash
git clone https://github.com/boyanilu/AIM-Knowledge-Base.git
cd AIM-Knowledge-Base
docker compose up -d --build
```

No API key, Python runtime, Node runtime, or external database is required to boot the application. When both services are healthy, open:

- Web application: [http://localhost:3000](http://localhost:3000)
- API documentation: [http://localhost:8000/docs](http://localhost:8000/docs)

On first launch:

1. Enter your name to create or restore the local identity.
2. Choose 302.AI or DeepSeek quick setup, or open **Settings → Model** to configure your model connections.
3. Create a source, upload documents, and wait until their status is **Ready**.
4. Search, open the original source, or start a cited conversation.

DeepSeek uses Flash in non-thinking mode. Either setup supports embeddings from 302.AI, Zhipu, or Alibaba Cloud Bailian; enter a separate Key when using a different provider.

The UI and services still start without model credentials. Embeddings are required for indexing/vector retrieval; the LLM is required for event extraction, query understanding, and generated answers.

#### Model settings precedence

`SAG_LLM_*` values in Docker Compose or `.env` provide the initial model configuration. After an administrator saves model settings in the web UI, the persisted Settings value is used for subsequent extraction and generation jobs without a restart.

Quick setup suggests `qwen3.8-flash` for generation. Deployments without an explicit generation model retain `qwen3.6-flash`. Docker Compose defaults to DashScope's `qwen3-vl-embedding` with 2560 dimensions for text and images. Set `SAG_EMBEDDING_API_KEY` in the root `.env` to your DashScope key or configure the [embedding connection](docs/chatbot-connections.md#configuration) in Settings. Quick setup applies the selected provider's embedding preset.

When upgrading, keep your embedding model, endpoint, API key, dimensions and `SAG_EMBEDDING_MAX_TOKENS` setting. Use `SAG_EMBEDDING_MODEL=Qwen/Qwen3-Embedding-4B`, `SAG_EMBEDDING_BASE_URL=https://api.302ai.cn/v1` and `SAG_EMBEDDING_DIMENSIONS=1024` in the root `.env` only if your index uses those earlier defaults.

Check **Embedding input token limit** under **Settings → Model → Embedding model**. If AIM reports a dimension mismatch and offers **Reinitialize empty index**, you can [repair the empty index](docs/chatbot-connections.md#rebuilding-vectors) without calling the model. To change the model or dimensions for published documents, test the connection, select **All vectors** and choose **Rebuild knowledge base vectors**.

With `qwen3-vl-embedding` already configured, select **Missing image vectors only** to [repair the image index](docs/chatbot-connections.md#rebuilding-vectors) from saved parser output. Previewing this scope makes no model calls.

Compose defaults to pixel verification and a single retrieval pass. In the root `.env`, set `SAG_CHAT_IMAGE_VERIFICATION=graded` to try experimental matching of crops and near duplicates. Set `SAG_CHAT_IMAGE_DUAL_RECALL=true` to add an image-only lookup for questions with one image and text. This can incur an extra embedding charge. Recreate the API container after changing either option.

To make the deployment configuration mandatory, set `SAG_LOCK_LLM_CONFIG=true`. SAG then shows the generation fields as locked in Settings and continues to use the `SAG_LLM_*` values. Change Docker Compose or `.env` and recreate the API container to update a locked configuration. API keys remain deployment-managed and are never returned by the Settings API.

For separate chat and query endpoints, enable **Chatbot LLM** or **Query embedding** on the same page. Both are optional and leave document extraction/indexing on the original connections. Query embeddings share the original model and vector dimensions. See [optional chatbot connections](docs/chatbot-connections.md) for deployment settings, credential storage, and recovery.

Select **OpenAI-compatible**, then choose the **Responses API** format for original generation or the optional chatbot LLM to use OpenAI-compatible, Azure, or Bedrock Responses endpoints. See [Responses API setup](docs/responses-api.md) for endpoint configuration, reasoning controls, authentication, and verification.

Use **Test** to check an unsaved original or optional model connection before saving it. Success shows a green check with the model or embedding dimensions; failure shows a red error. Testing does not save the draft. Successful optional connection saves apply to subsequent operations, while operations already running keep their captured configuration. During background document processing, queries can reuse an initialized compatible engine to reduce waiting. See [optional chatbot connections](docs/chatbot-connections.md) for the runtime details.

### Import knowledge

Create a source and add Markdown, text, PDF, Office, or other supported documents. SAG normalizes documents to Markdown, then runs chunking, embedding, event extraction, and entity extraction in the background.

The document list and details show upload, extraction and image indexing progress. Published text is searchable while image indexing continues. After a failure, **Reprocess** resumes from the saved checkpoint. If only image indexing failed, it retries just that step. To parse the original file again, confirm **Restart the entire document**. The published version stays searchable until its replacement is ready.

Open **Snapshots** on a source's detail page to save its ready documents, graph and index. Review the document changes before switching versions. Save any current changes you want to keep first. See the [source snapshots guide (Chinese)](docs/source-versions.md).

To move a library between installations, keep the original embedding settings on the source computer. Select **Include original files** and **Include vector index data** in **Export Knowledge Bundle**. **Export vector indexes** shows its own progress. The ZIP includes referenced images already stored in the Markdown document's own directory. Uploading a Markdown file alone does not upload images from your computer.

For each source, the import preview shows how many image vectors can be reused across endpoints and why others need rebuilding. If you cannot confirm both endpoints serve the same model weights, choose **Reset vectors**. Rebuilding may incur charges. Image search requires the parsed images in the ZIP. See [transferring image indexes (Chinese)](docs/multimodal-qa.md#用知识包迁移图片索引).

When you use **Import bundle** to restore a source ZIP, the dialog shows overall progress and the segments saved in the current stage. Each source has 1 to 10 segments per stage for the import plan, knowledge graph, and vector index, based on record count. The original sources remain available during an update. The new data goes live once all sources pass validation.

After a restart, the backend automatically resumes interrupted imports with retries left. If an import fails, follow the instructions for the failed stage. To use saved progress, upload the same ZIP under the same account and select the previous import and vector options. If the checkpoint still matches, choose **Resume import** or **Resume overwrite**. Clear the checkbox to start over. Changes to the target or embedding settings can require a fresh import.

By default, completed or failed tasks become eligible for staging cleanup 24 hours after upload, including time offline. A fresh upload can rebuild the temporary plan and reuse valid graph and vector checkpoints.

If an older import awaiting confirmation has no recorded uploader, upload the ZIP again. The new import starts from the beginning because the previous progress cannot be attributed to your account.

PDF files use MinerU when it is configured and fall back to local MarkItDown when it is unavailable or fails. Other Office and text formats use MarkItDown by default.

You can also switch the parsing method to **AnyDoc** in settings (or set `SAG_DOCUMENT_PARSER=anydoc`): docx/pptx/epub/pdf/csv are converted on this machine by [AnyDoc](https://github.com/firecrawl/anydoc), nothing is uploaded, and no hosted OCR runs. XLS/XLSX retain local MarkItDown conversion to preserve Excel record groups and searchable chunks; the actual parser is recorded. Only files explicitly rejected as unsupported fall back to MarkItDown; other conversion errors are reported as failures. CSV is first decoded with SAG's encoding detection and normalized to UTF-8 before AnyDoc sees it, so non-UTF-8 Chinese CSV does not turn into mojibake. A scanned or image-only PDF is reported as needing OCR for the whole file (with page numbers) — switch to a configured MinerU and reprocess it; no partial text is cached. The default `auto` behaviour is unchanged.

#### Parse PDFs with a local MinerU service

SAG detects the self-hosted MinerU V1 Tasks API (4.2.3, 4.4.6 and 4.5.6) and the older 3.4.5 API. See the [MinerU setup guide](docs/mineru-setup.md) for installation, the new 4.5 model bundle, host and Docker configuration, and verification.

### Search and verify the source

Search across sources or restrict the query to selected sources. Without an explicit selection, global search and default Agent retrieval use up to 16 candidate sources by default. Use `@` to target the sources you need. Every result can open the original chunk beside the ranked result, so retrieval quality is inspectable before an Agent uses it.

### Ask with citations

The Agent searches the knowledge sources in the current scope, streams the answer, and attaches clickable citations. The same conversation path is also available through an OpenAI-compatible endpoint.

With image embeddings configured, search by image or attach up to four images to a chat message. Send images alone for an explanation or select **Ask about this image** on an earlier upload. Open a figure citation to check its passage or preview the parsed image. Similar figures can come from different documents. See [multimodal search and figure citations (Chinese)](docs/multimodal-qa.md).

The [aircraft manufacturing edition](setup.md) includes [PCD exact search (Chinese)](docs/pcd-search.md) for drilling and riveting records. Filter by document number, fastener, equipment and ordered material layers, then open the PDF page to check the matching row.

Select sources with `@` to narrow a question's knowledge scope. Each question keeps its selected-source badges in conversation history, and Retry reuses that saved scope. The badges show the selected search scope; the answer's citations show the evidence actually used. See [source scope in chat history](docs/chat-source-scope.md).

Use **New conversation** in the sidebar to open a blank draft from any page. The draft stays selected when returning to chat, even while an older conversation finishes generating. Existing conversations remain in history; a new thread is saved when you send the first question. SAG generates one answer at a time, so wait for the ongoing answer to finish or stop it before sending in the new draft.

### Explore mode

Explore mode unfolds the entire knowledge base into an interactive knowledge universe. Search events and entities, travel through their relationships, and open event details or original sources without leaving the same view.

### Explore the event-entity graph

Switch a source from list view to graph view to inspect the events, entities, and associations produced by the SAG index.

### Query personal knowledge with Codex or Claude Code

[Install the personal CLI](integrations/aimkb-cli/README.en.md) from [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) or [build it from source and sign in](docs/aimkb-cli.en.md). Ask your agent to read the [aimkb-cli skill](skills/aimkb-cli/SKILL.md) and run the local CLI to search the selected source and check the original text.

### MCP guide

To connect directly to the backend, open **Settings → Integrations → Knowledge MCP** in SAG and choose HTTP or a local command. Keep the JWT in the HTTP configuration private. Use `source_id` to limit access to one source.

### Use KG in DeepSeek Harness

Connect your knowledge base to [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) with `@aimlab/dsh-kg`. The plugin has its own version. Plugin **0.0.10** was tested with **DeepSeek Harness 0.4.0-rc.2**. It accepts DSH 0.x releases from `0.3.0-rc.1` onward, including prereleases.

Start KG. Download the matching archive from [GitHub Releases](https://github.com/boyanilu/AIM-Knowledge-Base/releases) or [build it locally](integrations/dsh-kg/docs/releasing.md). If your Web profile contains `@aim-lab/dsh-kg`, run `dsh plugin --profile web remove @aim-lab/dsh-kg` first. Install the new archive in each [active profile](integrations/dsh-kg/docs/usage.md#install-and-start) and restart DSH. For older releases, use the filename in that release's notes.

```sh
dsh plugin --profile web add ./aimlab-dsh-kg-0.0.10.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

Ask dsh: “Search KG for the upload limit and cite the original text.” See the [plugin usage guide](integrations/dsh-kg/docs/usage.md) for connection options and supported capabilities.

On DSH 0.4, install [multiple customer branding plugins](integrations/dsh-brand/README.md) together and enable one at a time under **Plugins → Installed**. Switching brands keeps the current KG connection and chats. The optional [no-web-search preset](integrations/dsh-no-web-search-preset/README.md) disables the built-in `web_search` and `web_fetch` tools and leaves the default preset unchanged.

### Use SAG as a model (OpenAI-compatible)

SAG exposes an OpenAI Chat Completions endpoint with the same retrieval and citation behavior as the built-in chat:

```bash
curl -s http://localhost:8000/api/v1/openai/<AGENT_ID>/chat/completions \
  -H "Authorization: Bearer <SAG_JWT>" \
  -H "Content-Type: application/json" \
  -d '{"messages":[{"role":"user","content":"What is this material about?"}]}'
```

The response is a standard `chat.completion` with an additional `sag.citations` field. Web access is off by default. Set `"web_enabled": true` to allow configured web and external tools for this request. This setting takes precedence over the legacy `knowledge_only` flag.

Set `"stream": true` to receive SSE chunks. The stream sends the assistant role first and waits for the final answer before sending text, so intermediate tool messages stay out of the answer. A truncated answer retains its text with `finish_reason: "length"`. A cancelled or interrupted run returns an error with any available partial text.

### Use SAG as a Dify external knowledge base

SAG can connect to Dify's **Connect to an External Knowledge Base** feature through a dedicated compatibility endpoint, with no Dify source-code changes. For the API key, Docker network, Source ID, and Dify console configuration, see [`docs/dify-integration.en.md`](docs/dify-integration.en.md).

### Operate and update

**Upgrading from 0.0.6 to 0.0.7** requires no file moves or index rebuild. Leave document and snapshot directories under their original names. AIM reads both the old UUID names and the new [Base32 names (Chinese)](docs/document-storage.md#原地升级).

Pause writes and back up the database, uploads and engine data together. Keep the existing `.env`, Compose project name and volumes. These commands assume the default deployment. Keep all original Compose options for other deployments. The [trial backends](docs/engine-backends.md) have additional backup requirements and may need a fresh index after an upgrade.

```bash
docker compose ps                  # api and web should be healthy
docker compose logs -f api web     # follow logs
docker compose restart             # restart services
docker compose down                # stop and keep all data

git pull --ff-only                 # update the source checkout
docker compose up -d --build       # rebuild without deleting volumes
curl -fsS http://localhost:8000/api/v1/system/ready
curl -fsS http://localhost:8000/
```

Adjust the API port if needed. Wait for `ready`, verify the version at the root URL, open an existing document and run a known search. Review failures under **Settings → Diagnostics → Recent errors**. The account that asked a question can select **Export diagnostics for this turn** below the answer. [Check the file before sharing it](docs/quickstart.md#查看错误日志) because it contains the question, answer and prompt preview.

Default persistence:

| Runtime | Application metadata | Knowledge engine | Location |
| --- | --- | --- | --- |
| Docker default | SQLite | SQLite + LanceDB | Docker volume `sagdata` |
| Local development | SQLite | SQLite + LanceDB | `apps/api/.data/` |
| PostgreSQL override | PostgreSQL | PostgreSQL + pgvector | `pgdata` and `sagdata` volumes |

Text and image vectors share the selected vector backend. Keep `sagdata` for originals and parsed files, plus `pgdata` for a PostgreSQL deployment. Preserve their container paths. On pgvector, startup [copies legacy LanceDB image vectors](docs/multimodal-qa.md#升级图片向量存储) without calling the model. Local installations keep the existing LanceDB image table. Use a [knowledge bundle](docs/multimodal-qa.md#用知识包迁移图片索引) when changing operating systems or upload directories.

**Chinese search upgrade** · Back up the installation before upgrading. LanceDB replaces each old full-text index with an ICU index on first lexical use. The first query may take longer, and rankings may change. This step reuses the embeddings. Old Elasticsearch mappings without `cjk` and `standard` analysis require a [fresh trial deployment and reimport](docs/engine-backends.md#upgrades). ES and native OceanBase vector tables do not import legacy local image vectors automatically.

`docker compose down` preserves data. **`docker compose down -v` permanently deletes the database, knowledge index, and uploaded files.**

### Network and production safety

The default Compose configuration binds ports 3000 and 8000 to `127.0.0.1` and uses `SAG_AUTH_MODE=local`: the name is a local identity, not password authentication. Do not expose this default mode to an untrusted network.

For custom ports or a trusted LAN address:

```bash
cp .env.example .env
# Edit BIND_ADDRESS, WEB_PORT, API_PORT, SAG_CORS_ORIGINS, and NEXT_PUBLIC_API_BASE.
# For remote access, also set SAG_AUTH_MODE=password and keep SAG_ALLOW_REGISTRATION=false.
docker compose up -d --build
```

On first launch, `password` mode guides you through creating an email and password. Later sign-ins require both credentials and never fall back to a name or the first user. `SAG_ALLOW_REGISTRATION=false` still permits the first credential account, then closes registration.

`NEXT_PUBLIC_API_BASE` is compiled into the web image, so changing it requires `--build`. A server deployment should also use a strong `SAG_SECRET_KEY`, HTTPS, and protection such as VPN, IP allowlisting, or reverse-proxy rate limiting. The personal CLI uses an existing user name in `local` mode and browser device approval in `password` mode.

---

<a id="developer-guide"></a>

## Developer Guide

See the [product requirements (Chinese)](docs/product-requirements.md) for expected behavior when verifying sources, documents, search, chat and integrations.

### System boundaries

AIM Knowledge Base uses Next.js for the frontend and FastAPI for the backend. You can connect a different frontend to this API or embed [AIM Knowledge Engine](https://github.com/boyanilu/AIM-Knowledge-Engine) in your own Python service.

### Repository map

```text
apps/
├── web/                    Next.js 15 + React 19 product UI
├── desktop/                Electron shell, packaging, and local runtime lifecycle
└── api/
    ├── sag_api/
    │   ├── api/v1/         FastAPI HTTP routes and serialization
    │   ├── connectors/     File/web source connectors and registry
    │   ├── parsing/        MarkItDown and MinerU normalization
    │   ├── jobs/           Background ingest → extract state machine
    │   ├── sag/            aimlab-sag adapter for engine lifecycle and queries
    │   ├── generation/     Retrieved evidence → streamed cited answer
    │   ├── mcp/            Knowledge MCP server and HTTP mount
    │   ├── services/       Application/domain orchestration
    │   └── tools/          Built-in and remote MCP Agent tools
    └── sag_agent/          Framework-independent Agent runtime core
deploy/                     Deployment initialization assets
integrations/               Personal AIM-KB CLI, DeepSeek Harness KG plugin, embedded runtime, branding and preset
docs/assets/readme/         README screenshots and diagrams
```

The central dependency rule is simple: application code reaches the engine through `apps/api/sag_api/sag/`; the engine does not know about FastAPI, the Web UI, users, conversations, or citations.

### Local development

On Windows, use the [PowerShell quick start (Chinese)](docs/quickstart.md) to launch an edition with Node or run the legacy API and Web app in separate terminals. The guide also covers local MinerU, port changes and troubleshooting.

The rocket design, aircraft manufacturing and general editions can run side by side with separate databases, uploads, indexes and sign-ins. See the [setup guide (Chinese)](setup.md) for launcher options, desktop, DSH and CLI configuration.

In Bash, start the backend and frontend in separate terminals from the repository root.

```bash
# Terminal 1: API at http://localhost:8000
cd apps/api
python -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
uvicorn sag_api.main:app --reload
```

```bash
# Terminal 2: Web at http://localhost:3000
cd apps/web
npm install
npm run dev
```

Useful checks:

```bash
cd apps/api && pytest
cd apps/api && ruff check .
cd apps/web && npm run typecheck
cd apps/web && npm run build
```

### Desktop client

For Windows x64, open the [latest release](https://github.com/boyanilu/AIM-Knowledge-Base/releases/latest) and follow the Windows link to the installer (`AIM-Knowledge-Base-Setup-*-win-x64.exe`) if the release is a patch. After v0.0.9, only maintainer-selected `X.Y.0` releases ship a new installer. It includes the Next.js workbench and local FastAPI backend. See the [desktop guide](apps/desktop/README.md) for installation, updates and data locations.

### Use AIM Knowledge Engine directly

[AIM Knowledge Engine](https://github.com/boyanilu/AIM-Knowledge-Engine) implements the SAG algorithm. Its Python distribution is `aimlab-sag` and its import path is `aimlab.sag`. Engine versions start at `0.0.1`. The engine supports Python 3.11+ under the MIT license. The API, Windows desktop backend and embedded DSH runtime use the same [aimlab-sag 0.1.5 release on PyPI](https://pypi.org/project/aimlab-sag/0.1.5/). The lock files pin the SHA-256 hashes of the wheel and source distribution.

From the platform root, install the locked version as shown below. Keep any extras your installation uses, including `--extra postgres` for PostgreSQL. The package rename preserves `SAG_` settings and storage formats. Existing indexes remain usable with the same model and vector dimensions.

```bash
cd apps/api
uv sync --frozen --python 3.12
uv run --no-sync python -c "import aimlab.sag as sag; print(sag.__version__)"
```

With an existing `knowledge.md` and working model credentials, run the complete ingest → extract → search lifecycle:

```python
import asyncio
from pathlib import Path

from aimlab.sag import DataEngine, EngineConfig
from aimlab.sag.config import EmbeddingConfig, LLMConfig
from aimlab.sag.pipeline import SearchOptions, SearchRequest, SearchScope


async def main() -> None:
    config = EngineConfig(
        storage_mode="normal",
        llm=LLMConfig(
            api_key="sk-...",
            base_url="https://your-openai-compatible-host/v1",
            model="qwen3.8-flash",
        ),
        # When api_key/base_url are omitted, embedding reuses the LLM endpoint.
        embedding=EmbeddingConfig(model="Qwen/Qwen3-Embedding-4B"),
        language="en",
    )

    # One DataEngine instance represents one logical data source.
    async with DataEngine(config, data_source_id="knowledge-demo") as engine:
        chunks = await engine.ingest(Path("knowledge.md"))
        events = await engine.extract(chunks)
        request = SearchRequest(
            query="Why is SAG effective for multi-hop retrieval?",
            scope=SearchScope(data_source_ids=(chunks.data_source_id,)),
            options=SearchOptions(strategy="full_expand", top_k=5, return_type="chunk"),
        )
        result = await engine.search(request)

        print(chunks.chunk_count, events.event_count)
        for hit in result.chunks:
            print(hit.content[:200])


asyncio.run(main())
```

Local storage is created automatically under `./.zleap/`. Add that directory to `.gitignore`.

#### Configuration

Use one configuration style, not both:

| Style | Construction | Best for |
| --- | --- | --- |
| Parameter injection | `EngineConfig(storage_mode="normal", llm=..., embedding=...)` | Libraries, notebooks, explicit application wiring |
| Environment | `EngineConfig.from_env()` or `from_env(env_file=".env")` | Containers and 12-factor services |

Minimal environment configuration:

```bash
export SAG_STORAGE_MODE=normal
export OPENAI_API_KEY=sk-...
export OPENAI_BASE_URL=https://your-openai-compatible-host/v1
export LLM_MODEL=qwen3.8-flash
export EMBEDDING_MODEL=Qwen/Qwen3-Embedding-4B
```

```python
from aimlab.sag import EngineConfig

config = EngineConfig.from_env()
```

`EngineConfig(...)` does not read environment variables implicitly. Use explicit parameters or `from_env()`. A separate embedding endpoint can be set with `EmbeddingConfig(api_key=..., base_url=..., model=...)`.

#### Public `DataEngine` API

| API | Purpose |
| --- | --- |
| `await engine.start()` | Initialize connections; local SQLite/LanceDB schema is created automatically |
| `await engine.aclose()` | Close engine resources; handled automatically by `async with` |
| `await engine.parse(source, options=None)` | Parse a `FileSource`, `TextSource`, or other `SourceInput` into a `ParsedSource` without persisting it |
| `await engine.chunk(parsed, options=None)` | Chunk a `ParsedSource` into a `ChunkSet` without persisting it |
| `await engine.ingest(source, ...)` | Parse, chunk, embed, and persist a path, text, or `SourceInput`; return a `ChunkSetRef` |
| `await engine.extract(target, options=None)` | Extract and persist events/entities from a `ChunkSetRef` or `PersistedChunkSelector`; return an `EventSetRef` |
| `await engine.search(request)` | Search with an explicit `SearchRequest` (query, scope, options); return a `SearchResult` with `chunks`, `events`, and `stats` |
| `await engine.init_schema()` | Idempotently initialize production schemas; not needed for the default local stack |

Pipeline request and result types are available from `aimlab.sag.pipeline`: `ParsedSource`, `ChunkSet`, `ChunkSetRef`, `EventSetRef`, `SearchRequest`, and `SearchResult`. All engine exceptions derive from `SagError` in `aimlab.sag.exceptions`, so application boundaries can catch one base type.

#### Retrieval modes

| UI label | App/API strategy | Implementation |
| --- | --- | --- |
| Fast (vector) | `vector` | Direct retrieval by semantic similarity for a faster response |
| Fast (multi_es-fast) | `multi_es_fast` | BM25 entity recall and event multi-hop retrieval, skipping LLM reranking |
| Precise | `multi` | Combines entity relationships with LLM reranking for more complete results |
| JEV reranking | `multi_jev` | Scores recalled and graph-expanded evidence through an independent JEV service |

The API maps `multi` to the engine's `full_expand` and `multi_es_fast` to `pruned_expand_rff`. Both need lexical search, including when entity extraction returns no matches. LanceDB and Elasticsearch support all four modes. The native OceanBase vector backend requires 4.3.5.1 or newer and verification of all seven NGRAM(2) full-text indexes. Until verification, on earlier releases and with pgvector, only `vector` is available. AIM falls back to `vector` for the two multi-channel modes and preserves the saved settings. An unavailable `multi_jev` request returns an error.

Only the [default edition](docs/edition-implementation-plan.md) enables JEV reranking. Web deployments without an edition profile and the public desktop app retain this feature. Configure 302.AI, TypeSafe, or a custom JEV service in **Settings → Knowledge → Retrieval** (default model `jev-latest`, separate API key), then select **JEV reranking**. Saving the service alone does not enable it. The default deadline is 30 seconds. Failures return an error unless coarse fallback is enabled.

Check `search_strategies` and `search_strategies_disabled` in `GET /api/v1/system/capabilities`. PostgreSQL relational storage can use JEV with a supported vector backend. Enabling JEV alone requires no reindexing. See the [historical SAG benchmark results and cost estimates](https://github.com/boyanilu/AIM-Knowledge-Base/blob/cc784f54203b6b2e169cf4c3100a4f158712a888/CHANGELOG.md#jev-reranking).

#### Storage backends

| Deployment | Relational storage | Vector storage | Package extra |
| --- | --- | --- | --- |
| Local default | SQLite | LanceDB | none |
| Server (trial) | DM8 | LanceDB | `aimlab-sag[dm]` |
| Server (trial) | openGauss in PG mode | LanceDB | `aimlab-sag[opengauss]` |
| Server (trial) | OceanBase CE in MySQL mode | LanceDB | `aimlab-sag[mysql]` |
| Single database | PostgreSQL | pgvector | `aimlab-sag[postgres]` |
| Split storage (trial) | PostgreSQL | Elasticsearch 8.x | `aimlab-sag[postgres,es]` |
| Split storage (trial) | MySQL or OceanBase | Elasticsearch 8.x | `aimlab-sag[mysql,es]` |
| Single engine database (trial) | OceanBase | OceanBase vector | `aimlab-sag[mysql]` |

For server-hosted AIM metadata and knowledge data, see [DM8, openGauss and OceanBase configuration](docs/server-databases.md). Install the corresponding API extra. Use a dedicated metadata database or schema and a separate one for the engine. Each running instance selects one backend pair. The edition launcher opts in with `--server-storage` and reads its private configuration from the edition directory.

See [Elasticsearch and OceanBase trials](docs/engine-backends.md) for Compose examples, API drivers, MySQL and OceanBase TLS options, search limits and backups. Back up the API metadata, uploads and all vector generations together.

For PostgreSQL, set the embedding dimensions to match the model. pgvector keeps its cosine HNSW indexes for up to 2,000 dimensions. Wider vectors, including the 2,560-dimensional Compose preset, use full-precision exact search and may take longer on large collections.

Changing `EngineConfig` changes the backend without changing ingest/extract/search calls. Each `DataEngine` instance owns its connections and resources; close it with `async with` or `aclose()`.

For the full package configuration, extras, examples, and changelog, see the [AIM Knowledge Engine repository](https://github.com/boyanilu/AIM-Knowledge-Engine).

### Build your own frontend with the SAG backend

A browser cannot import a Python package directly. A custom frontend should call a Python HTTP service that owns `DataEngine`. This repository's FastAPI backend is that reference service, and it is already separated from the Next.js UI.

The self-hosted API is available after starting SAG:

| Entry | Address |
| --- | --- |
| API base | `http://localhost:8000/api/v1` |
| Interactive OpenAPI | [http://localhost:8000/docs](http://localhost:8000/docs) |
| OpenAPI schema | [http://localhost:8000/openapi.json](http://localhost:8000/openapi.json) |
| MCP Streamable HTTP | `http://localhost:8000/mcp/` |

This is a **self-hosted API**, not a hosted public cloud API. In the default `local` mode, most routes use a SAG JWT issued after name login:

```bash
curl -s http://localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"name":"Developer"}'
```

Copy `access_token` from the response and send it as:

```http
Authorization: Bearer <SAG_TOKEN>
```

With `SAG_AUTH_MODE=password`, create the first credential through `POST /auth/register`, then sign in with email and password:

```bash
curl -s http://localhost:8000/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"owner@example.com","password":"<YOUR_PASSWORD>"}'
```

#### API map

| Area | Main routes | Purpose |
| --- | --- | --- |
| System | `GET /system/health`, `/system/ready`, `/system/capabilities` | Health and active engine capabilities |
| Identity | `POST /auth/login`, `GET /auth/me` | Local identity and JWT |
| Sources | `GET/POST /sources`, `GET/PATCH/DELETE /sources/{id}` | Source lifecycle |
| Documents | `/sources/{id}/documents` and `/documents/ingest` | File upload, continuous text/message ingestion, reprocessing, deletion |
| Search | `POST /search`, `POST /sources/{id}/search` | Global or source-scoped `vector`/`multi` retrieval |
| Graph | `GET /sources/{id}/entities`, `/sources/{id}/graph` | Event-entity inspection |
| Agents | `/agents`, `/threads`, `/ask` | Agent configuration, conversations, SSE runs, citations |
| OpenAI-compatible | `POST /openai/{agent_id}/chat/completions` | Use any SAG Agent as a cited model, streamed or non-streamed |
| MCP | `/mcp/` or `/mcp/?source_id={id}` | Expose the whole knowledge base or one source to an MCP host |

Create a source, ingest text, and search it:

```bash
BASE=http://localhost:8000/api/v1
TOKEN=<SAG_TOKEN>

SOURCE_ID=$(curl -s -X POST "$BASE/sources" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"Product docs"}' | jq -r .id)

curl -s -X POST "$BASE/sources/$SOURCE_ID/documents/ingest" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"title":"SAG","text":"SAG uses event-entity indexing and query-time dynamic hyperedges."}'

curl -s -X POST "$BASE/sources/$SOURCE_ID/search" \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"query":"How does SAG retrieve knowledge?","strategy":"multi","top_k":5}'
```

Document ingestion is processed by the background job queue. Check the returned document status or its job before expecting search results.

For a frontend served from another origin, add it to `SAG_CORS_ORIGINS`. If the API address changes, rebuild the Web image with the matching `NEXT_PUBLIC_API_BASE`.

### PostgreSQL/pgvector deployment

The optional override configures PostgreSQL for application metadata and engine storage, with pgvector for vectors. It does not copy data from a local deployment.

```bash
cp .env.example .env
openssl rand -hex 32   # set SAG_SECRET_KEY
openssl rand -hex 24   # set POSTGRES_PASSWORD

docker compose -f compose.yaml -f compose.postgres.yaml config -q
docker compose -f compose.yaml -f compose.postgres.yaml up -d --build
```

Set real `SAG_CORS_ORIGINS` and `NEXT_PUBLIC_API_BASE` values before server deployment. Back up both `pgdata` and `sagdata` before upgrades.
