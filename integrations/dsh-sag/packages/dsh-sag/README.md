# @zleap-ai/dsh-sag

dsh-sag lets DeepSeek Harness use your SAG knowledge base for search, reading, upload, text ingestion, document management, and knowledge-bundle transfers.

## Compatibility

- This source package: `0.2.0`; DeepSeek Harness: `0.2.0-rc.2`.
- Node.js: `^22.19.0` or `>=24.0.0`; Node.js 24 is recommended. Both `dsh` and `pnpm` must be on PATH.
- SAG must include **Settings → Integrations → Agent plugin** and the local connector API.
- Embedded engine: `zleap-sag==0.15.0`. See [advanced configuration](docs/embedded.md).

The previously published `0.1.1` plugin is for older dsh hosts and cannot be installed on dsh 0.2. Other host versions have not been verified.

## Quick start

Start SAG. For a fresh dsh installation, run `npm install --global @deepseek-ai/dsh@0.2.0-rc.2`.

### Install from npm

Install the plugin from npm. The following commands apply after `0.2.0` is published to npm.

```sh
dsh plugin --profile web add @zleap-ai/dsh-sag@0.2.0
dsh plugin --profile web exec dsh-sag doctor
dsh --profile web
```

When `doctor` reports that SAG is connected, start or restart Web. Local discovery usually connects automatically, without Python or manual credentials.

## Connect SAG

If discovery fails, save a connection using one of these routes:

```sh
# Discover a running local SAG automatically
dsh plugin --profile web exec dsh-sag setup

# Use the connection file downloaded from Settings → Integrations → Agent plugin
dsh plugin --profile web exec dsh-sag setup ./agent-connection.json

# Specify the local SAG address
dsh plugin --profile web exec dsh-sag setup --url http://127.0.0.1:8000
```

For the exported-file option, run the command in that file's directory or replace `./agent-connection.json` with its actual path. Run `dsh plugin --profile web exec dsh-sag doctor`, then restart dsh. Use the same profile and `DSH_HOME` for every command. Replace `web` consistently for a custom profile.

## Ask dsh naturally

- “Search SAG for the upload limit and cite the original text.”
- “Upload `/Users/me/Documents/product-manual.pdf` to SAG, then summarize it after processing finishes.”
- “Save the following meeting decisions as a note in SAG: …”
- “Export all SAG sources to `/Users/me/Documents/knowledge-bundle.zip`.”
- “Import `/Users/me/Documents/knowledge-bundle.zip` without overwriting existing sources.”

SAG advertises its available operations; missing capabilities are not called. Document deletion requires user approval.

## Knowledge-bundle transfers

The `sag_export_knowledge_bundle` and `sag_import_knowledge_bundle` tools wait for the backend transfer to finish. Exports require either `source_ids` or `all_sources: true`; originals and vectors are included by default. Imports default to `create_new`, while `overwrite` updates conflicting sources.

The CLI provides the same workflow and checks the SAG connection before starting:

```sh
# Save to ./knowledge-bundle-<timestamp>.zip
dsh-sag export --all

# Select sources and omit originals or vectors when needed
dsh-sag export --source source-1 --source source-2 --output ./knowledge-bundle.zip --no-originals --no-vectors

# Create new sources by default, or explicitly overwrite conflicts
dsh-sag import ./knowledge-bundle.zip
dsh-sag import ./knowledge-bundle.zip --overwrite
```

When the plugin is invoked through a dsh profile, prefix these commands with `dsh plugin --profile web exec`, for example `dsh plugin --profile web exec dsh-sag export --all`.

## Source installation for development

To develop or debug plugin changes, build a local package from the root of your AIM Knowledge Base checkout.

```sh
cd integrations/dsh-sag
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/zleap-ai-dsh-sag-0.2.0.tgz
```

Then run `dsh plugin --profile web exec dsh-sag doctor` and start or restart that profile.

## Upgrade and recovery

After upgrading the host, explicitly install the matching plugin. An unversioned `update` can retain an exact old version. After installing `0.2.0`, run `setup` and `doctor` again; credentials remain in dsh Credentials.

If a plugin prevents Web startup, remove it first:

```sh
dsh plugin --profile web remove @zleap-ai/dsh-sag
dsh --profile web
```

Removing the plugin does not delete SAG documents. Preserve the rest of your dsh configuration. If you manually added Cordis entries, remove only the plugin's own entries.

Source and independent releases live in the [AIM Knowledge Base repository](https://github.com/boyanilu/AIM-Knowledge-Base/tree/main/integrations/dsh-sag). To manage the Python engine directly, see [embedded mode](docs/embedded.md).
