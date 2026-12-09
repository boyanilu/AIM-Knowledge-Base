# @zleap-ai/dsh-kg

dsh-kg lets DeepSeek Harness use your KG knowledge base for search, reading, authenticated image display, upload, text ingestion, and document management.

## Compatibility

- This source package: `0.2.0`; DeepSeek Harness: `0.2.0-rc.2`.
- Node.js: `^22.19.0` or `>=24.0.0`; Node.js 24 is recommended. Both `dsh` and `pnpm` must be on PATH.
- KG must include the Connect dsh setting and local connector API.
- Embedded engine: `zleap-sag==0.15.0`. See [advanced configuration](docs/embedded.md).

The previously published `0.1.1` plugin is for older dsh hosts and cannot be installed on dsh 0.2. Other host versions have not been verified.

## Quick start

Start KG. For a fresh dsh installation, run `npm install --global @deepseek-ai/dsh@0.2.0-rc.2`.

### Install the local archive

Run these commands from the directory containing the local package archive.

```sh
dsh plugin --profile web add ./zleap-ai-dsh-kg-0.2.0.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

When `doctor` reports that KG is connected, start or restart Web. Local discovery usually connects automatically, without Python or manual credentials.

## Connect KG

If discovery fails, save a connection using one of these routes:

```sh
# Discover a running local KG automatically
dsh plugin --profile web exec dsh-kg setup

# Use a connection file exported from KG's Connect dsh settings
dsh plugin --profile web exec dsh-kg setup ./kg-dsh.json

# Specify the local KG address
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

For the exported-file option, run the command in that file's directory or replace `./kg-dsh.json` with its actual path. Run `dsh plugin --profile web exec dsh-kg doctor`, then restart dsh. Use the same profile and `DSH_HOME` for every command. Replace `web` consistently for a custom profile.

## Ask dsh naturally

- “Search KG for the upload limit and cite the original text.”
- “Find Figure 1-3 in the missile design guide and display the image.”
- “Upload `/Users/me/Documents/product-manual.pdf` to KG, then summarize it after processing finishes.”
- “Save the following meeting decisions as a note in KG: …”

KG advertises its available operations; missing capabilities are not called. Document deletion requires user approval.

## Source installation for development

To develop or debug plugin changes, build a local package from the plugin workspace containing pnpm-workspace.yaml.

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/zleap-ai-dsh-kg-0.2.0.tgz
```

Then run `dsh plugin --profile web exec dsh-kg doctor` and start or restart that profile.

## Upgrade and recovery

After upgrading the host, explicitly install the matching plugin. An unversioned `update` can retain an exact old version. After installing `0.2.0`, run `setup` and `doctor` again; credentials remain in dsh Credentials.

If a plugin prevents Web startup, remove it first:

```sh
dsh plugin --profile web remove @zleap-ai/dsh-kg
dsh --profile web
```

Removing the plugin does not delete KG documents. Preserve the rest of your dsh configuration. If you manually added Cordis entries, remove only the plugin's own entries.

This local build is derived from the [AIM Knowledge Base repository](https://github.com/boyanilu/AIM-Knowledge-Base). To manage the Python engine directly, see [embedded mode](docs/embedded.md).
