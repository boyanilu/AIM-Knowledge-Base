# Using dsh-kg

[简体中文](usage.zh.md) · [Integration overview](../README.md)

`@zleap-ai/dsh-kg` lets DeepSeek Harness search and read your KG knowledge base, upload files, save text, and manage sources and documents. This KG build is distributed as a local package archive.

The default `local` mode connects to a running KG application. It uses KG REST operations and checks retrieval capabilities through MCP; no Python runtime is needed in dsh.

## Compatibility

The current dsh-kg **0.2.0** supports DeepSeek Harness **0.2.0-rc.2**.

Prepare Node.js 24 and pnpm 11.7.0, with `dsh` and `pnpm` on PATH. KG must include **Settings → Integrations → Connect dsh** and the local connector API.

## Install and start

Start KG first. To install the supported dsh host, run the following command.

```sh
npm install --global @deepseek-ai/dsh@0.2.0-rc.2
```

Run these commands from the directory containing the local package archive.

```sh
dsh plugin --profile web add ./zleap-ai-dsh-kg-0.2.0.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

Once `doctor` reports `KG 已连接`, use KG in the dsh conversation. Local discovery usually connects automatically without manual credentials.

## Save a connection

If discovery fails, choose one of these routes.

```sh
# Discover a running local KG
dsh plugin --profile web exec dsh-kg setup

# Use the file exported from KG's Connect dsh settings
dsh plugin --profile web exec dsh-kg setup ./kg-dsh.json

# Specify the local KG address
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

For the exported-file route, run the command in that file's directory or replace `./kg-dsh.json` with its actual path. Run `dsh plugin --profile web exec dsh-kg doctor`, then start or restart dsh.

Use the same profile and `DSH_HOME` throughout. For a custom profile, replace `web` consistently in every command.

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

For uploads, text ingestion and document operations, specify the target knowledge base when more than one exists and no default is configured. Use `kg_search` before `kg_read`; pass the returned `evidence_ref` unchanged and continue reading with the returned next offset.

When KG matched more evidence than `kg_search` returned, the result sets `hasMore`; refine the query or raise the limit before concluding that nothing else matches. Deployments with image embeddings also return image hits, each carrying its caption, heading, source name, and original image URL.

To display an image, call `kg_read_image` with the exact `imageUrl` from an image hit, or an explicit KG asset image link verified beside its caption in source text. The plugin accepts only image asset addresses on the connected KG origin, enforces the DSH attachment size limit, and saves the bytes through the DSH attachment service. The browser view loads that attachment through the session-authorized image loader; it does not expose the connector token or require a public image URL.

## Question-answering skill

The repository's `skills/kg-knowledge-qa/` directory is a companion skill for knowledge-base Q&A. It fixes how the agent scopes a search, selects supporting evidence, numbers citations, and handles images, which removes most exploratory retrieval rounds. dsh discovers `<name>/SKILL.md` bundles in `<project>/.dsh/skills`, `~/.dsh/skills` (`$DSH_HOME/skills`), and `~/.agents/skills`.

From the repository root, install it into the current project:

```sh
mkdir -p .dsh/skills
cp -r skills/kg-knowledge-qa .dsh/skills/
```

Copy it to `~/.dsh/skills/` instead to enable it everywhere. Start a new session or restart dsh to load it; the skill applies only while the `kg_*` tools are registered.

## Ask dsh naturally

- “Search KG for the upload limit and cite the original text.”
- “Upload `./product-manual.pdf` to the Product docs knowledge base, then summarize it when processing is ready.”
- “Save the following meeting decisions as a note in KG.”
- “List documents in Product docs and reprocess the failed document.”

dsh uses the registered tools to carry out these tasks. Document deletion prompts for user approval.

## Embedded mode

Advanced deployments can let dsh manage a Python sidecar running exactly `zleap-sag==0.15.0`. This mode registers only `kg_search` and `kg_read` for the configured namespaces.

Prepare Python 3.11+, uv, the engine environment and namespace configuration using the [embedded guide](../packages/dsh-kg/docs/embedded.md).

## Source installation for development

To develop or debug plugin changes, build a local package from the plugin workspace containing pnpm-workspace.yaml.

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/zleap-ai-dsh-kg-0.2.0.tgz
```

Then run `dsh plugin --profile web exec dsh-kg doctor` and start or restart that profile.

See the [package user guide](../packages/dsh-kg/README.md) for upgrade and recovery, and the [independent release guide](releasing.md) for verification and npm publication.
