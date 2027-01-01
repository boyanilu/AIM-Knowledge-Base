# @aimlab/dsh-kg

dsh-kg lets DeepSeek Harness use your KG knowledge base for search, reading, authenticated image display, upload, text ingestion, and document management.

In local mode, connect to a KG server advertising `knowledge.citation_preview`. Click a citation in the dsh graphical client to open the read-only document in the sidebar, see the cited Markdown passage and line range, and open the original PDF or Markdown when available.

## Compatibility

- Plugin `0.0.10` was tested with DeepSeek Harness `0.4.0-rc.2`. It accepts `>=0.3.0-rc.1 <1.0.0-0`, including prereleases.
- Use Node.js `^24.22.3` or `>=26.13.1`. This build was tested with Node.js 24.22.3 and pnpm 11.7.0. Keep both `dsh` and `pnpm` on PATH.
- KG must support the Agent plugin settings and connector API.
- Embedded mode uses `aimlab-sag==0.1.5`. See [advanced configuration](docs/embedded.md).

## Quick start

Start KG. For a fresh dsh installation, run `npm install --global @deepseek-ai/dsh@0.4.0-rc.2`.

### Install the local archive

If this profile contains `@aim-lab/dsh-kg`, run `dsh plugin --profile web remove @aim-lab/dsh-kg` first to avoid loading two copies. Update any explicit package name in `cordis.patch.yml` to `@aimlab/dsh-kg`. Run these commands from the directory containing the local package archive.

```sh
dsh plugin --profile web add ./aimlab-dsh-kg-0.0.10.tgz
dsh plugin --profile web exec dsh-kg doctor
dsh --profile web
```

When `doctor` reports that KG is connected, start or restart Web. Local discovery usually connects automatically, without Python or manual credentials.

On Windows, the plugin looks for `%APPDATA%\AIM-KB\connection.json` by default. The personal CLI can share this file. If your backend still writes to the old location, set `SAG_DSH_CONNECTION_FILE` to the full path of the new file and restart the backend and DSH. Keep the file private because it contains an access token.

## Connect KG

In DSH Desktop or Web, open **Plugins → Installed plugins → AIM Knowledge Base → Knowledge base connection**. Select **Auto-detect** or enter a backend address and port, such as `http://127.0.0.1` and `18000`. For a new remote server, download `agent-connection.json` from **Settings → Integrations → Agent plugin → Download configuration** in AIM, then select **Import file**. Keep this file private because it contains an access token.

**Test connection** leaves your configuration unchanged. **Save** verifies REST and MCP before applying the connection to the current profile. If only the remote port changes, confirm the new port belongs to the same service. Import a new file when changing the host, protocol or path.

The command line also supports these setup options.

```sh
# Discover a running local KG automatically
dsh plugin --profile web exec dsh-kg setup

# Use a connection file exported from the Agent plugin settings
dsh plugin --profile web exec dsh-kg setup ./agent-connection.json

# Specify the local KG address
dsh plugin --profile web exec dsh-kg setup --url http://127.0.0.1:8000
```

For the exported-file option, run the command in that file's directory or replace `./agent-connection.json` with its actual path. Run `dsh plugin --profile web exec dsh-kg doctor`, then restart dsh. Use the same profile and `DSH_HOME` for every command. Replace `web` consistently for a custom profile.

## Ask dsh naturally

- “Search KG for the upload limit and cite the original text.”
- “Find Figure 1-3 in the missile design guide and display the image.”
- “Look up the second image attached to this message in KG, cite its source and explain how closely it matches.”
- “Upload `/Users/me/Documents/product-manual.pdf` to KG, then summarize it after processing finishes.”
- “Save the following meeting decisions as a note in KG: …”

In local mode, image searches send the selected image and the current user's message text to the connected KG when it advertises `knowledge.search.image`. Document deletion requires user approval.

## Source installation for development

To develop or debug plugin changes, build a local package from the plugin workspace containing pnpm-workspace.yaml.

```sh
pnpm install --frozen-lockfile
pnpm run pack
dsh plugin --profile web add ./artifacts/aimlab-dsh-kg-0.0.10.tgz
```

Then run `dsh plugin --profile web exec dsh-kg doctor` and start or restart that profile.

## Upgrade and recovery

Save the new `aimlab-dsh-kg-0.0.10.tgz` in a new directory. Overwriting an older archive at the same path can leave the previous code installed. From the new directory, repeat the [`add` command](#install-the-local-archive) for each active profile with the same `DSH_HOME` to reuse saved credentials. In embedded mode, [install the new Python sidecar](docs/embedded.md) before restarting DSH. In local mode, restart DSH and run `doctor` to check the connection. If it cannot connect, check that KG is running and repeat `setup`.

If a plugin prevents Web startup, remove it first:

```sh
dsh plugin --profile web remove @aimlab/dsh-kg
dsh --profile web
```

Removing the plugin does not delete KG documents. Preserve the rest of your dsh configuration. If you manually added Cordis entries, remove only the plugin's own entries.

This local build is derived from the [AIM Knowledge Base repository](https://github.com/boyanilu/AIM-Knowledge-Base). To manage the Python engine directly, see [embedded mode](docs/embedded.md).
