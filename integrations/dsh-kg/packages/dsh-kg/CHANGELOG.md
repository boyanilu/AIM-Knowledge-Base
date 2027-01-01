# Changelog

## @aimlab/dsh-kg 0.0.10

- Pin the embedded runtime to `aimlab-sag==0.1.5`. This engine patch improves entity and link queries during knowledge package exports. The KG tools, search ranking and data format stay the same.
- [Run setup again](docs/embedded.md) with your database driver and point the plugin at the new interpreter. Keep the previous runtime for rollback. Local mode continues to use the running AIM API.

## @aimlab/dsh-kg 0.0.9

- Pin the embedded runtime to `aimlab-sag==0.1.4` for the DM8 login timeout fix. Run [the setup script](docs/embedded.md) with the driver you use and point the plugin to the new interpreter. Keep the previous runtime for rollback. Local mode still connects to the running AIM API.

## @aimlab/dsh-kg 0.0.8

- Document the two OceanBase storage options in [the embedded setup guide](docs/embedded.md). Use the existing OceanBase driver with a local LanceDB directory or with native OceanBase vectors. The runtime and its dependencies are unchanged.

## @aimlab/dsh-kg 0.0.7

- Embedded mode uses `aimlab-sag==0.1.3`. [Set up the runtime](docs/embedded.md) with `--dm`, `--opengauss` or `--oceanbase` to install an optional driver. Each driver has its own environment. Keep the previous interpreter and storage together for rollback.
- Limit retrieval options to the connected edition's features. Repair stray spaces in citation links returned by tools.

## @aimlab/dsh-kg 0.0.6

- Embedded mode uses `aimlab-sag==0.1.2`. [Set up the new sidecar](docs/embedded.md) and point `pythonCommand` at its interpreter. Keep the existing data directory and embedding configuration.
- Embedded searches accept up to 100 namespaces and 4,000 Unicode code points per query. If the profile has more namespaces, select a subset for each search.
- Local connections now keep deployment path prefixes when opening images. Discovery timeouts also cover reading the response body.
- Build and test with DeepSeek Harness [0.4.0-rc.2](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.4.0-rc.2), Cordis 4.3 and Schemastery 3.21. The KG plugin also accepts hosts with Cordis 4.2.
- Resolve the bundled DSH version for `dsh-kg` commands launched by the desktop CLI, even when the standalone CLI is missing or has a different version.
- Keep the same package name and profile to reuse the saved knowledge base connection. Install the customer interface separately.

## @aimlab/dsh-kg 0.0.5

### Bundled with AIM 0.0.8

- The package is now `@aimlab/dsh-kg`. [Remove the previous package](README.md#install-the-local-archive) before installing the renamed archive in the same profile.
- Embedded mode now uses AIM Knowledge Engine (`aimlab-sag==0.1.1`). [Install the new sidecar](docs/embedded.md) and update `pythonCommand` when upgrading from an earlier build. Local mode still connects directly to the KG server.
- In local mode, use `kg_read_image` with a formula reference to check the original MinerU crop of a display equation (#88).
- Add `--postgres` during setup to use an existing PostgreSQL + pgvector store. Both search modes use vector search on plain pgvector.
- Retrieve linked source chunks through event vectors in `lite` stores without changing the storage mode or calling a chat model for vector searches.
- Give Windows more time to verify the DSH parent process when saving a connection on a cold start. The profile writer lock and ownership checks still apply.

## @aim-lab/dsh-kg 0.0.5

### Bundled with AIM 0.0.7

- DSH Desktop and Web now render adjacent equations separately and highlight the cited lines even when the passage extends beyond the initially loaded text (#82).
- Save this release's `aim-lab-dsh-kg-0.0.5.tgz` in a new directory. Follow the [installation instructions](README.md#install-the-local-archive) for each active profile and restart DSH.

### Bundled with AIM 0.0.6

- Download this release's `aim-lab-dsh-kg-0.0.5.tgz` to a new directory. The package version and filename match the previous release. Run the [installation commands](README.md#install-the-local-archive) from the new directory in each active profile and restart DSH.
- Configure the backend in DSH Desktop or Web. Detect a local server, set its address and port, or import a connection file. Saving checks REST and MCP and preserves the previous connection on failure (#60).
- On Windows, discover the local API through `%APPDATA%\AIM-KB\connection.json`, shared with the personal CLI (#61).
- In local mode, pass `image_index` to `kg_search` to search with one image from the current message and the original question when the backend advertises `knowledge.search.image` (#66).

### Bundled with AIM 0.0.5

- Verified the upgrade from 0.0.4 and all 12 KG tools on DeepSeek Harness `0.3.0-rc.3` and `0.3.0-rc.4`. Development and CI still use `0.3.0-rc.2`.
- Open cited passages in the DSH sidebar and inspect the original PDF or Markdown when the connected server supports citation previews (#55).
- Show selected illustrations with linked captions and check for missing evidence across split lists and tables (#52, #55).
- Install the new archive under its versioned filename in the existing profile. Replacing an older archive at the same path can leave the old plugin installed.

## @aim-lab/dsh-kg 0.0.4

- Build and test against DeepSeek Harness [0.3.0-rc.2](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.3.0-rc.2). The runtime accepts `>=0.3.0-rc.1 <1.0.0-0`, including later prereleases.
- Install this archive once in your existing profile to replace the previous exact version pin. Keep the same `DSH_HOME` to reuse your connection.

## @aim-lab/dsh-kg 0.0.3

- Target DeepSeek Harness [0.3.0-rc.1](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.3.0-rc.1). Use Node.js `^24.22.3` or `>=26.13.1`.
- Use the public tool presentation API and verify the plugin with the native tool registry and session projection services.
- Reinstall the matching archive in your existing profile and run `dsh plugin --profile web exec dsh-kg doctor`. The embedded engine remains at `zleap-sag==0.15.0`.

## @aim-lab/dsh-kg 0.0.2

- Renamed the package to `@aim-lab/dsh-kg` and adopted a version independent of AIM Knowledge Base.
- Updated the local archive for DeepSeek Harness `0.2.2-rc.5`.

## @zleap-ai/dsh-kg 0.2.0

- Rename the bundle, CLI, tools, settings and embedded runtime to KG.
- Keep the existing application protocol and external Python engine compatible.

## Upstream history

### 0.2.0

- Move the original integration into the application repository.
- Adapt settings and CLI persistence to DeepSeek Harness 0.2.0-rc.2 profiles. Older hosts should keep plugin 0.1.1.
- Upgrade the embedded engine to zleap-sag 0.14.0 and document its new embedding dimension configuration.
- Add independent CI/release tags and source-tarball installation instructions.

## 0.1.1 - 2026-09-11

- Keep settings namespace branding type-only so dsh host helper-export changes cannot prevent plugin startup.
- Validate the packaged bundle against the dsh host selected by `DSH_BIN` instead of a fixed historical version.

## 0.1.0 - 2026-08-29

- Validate the published bundle against the npm `latest` DeepSeek Harness `0.1.1-rc.2` release.
- Publish the original plugin as an installable DeepSeek Harness profile bundle.
- Discover and configure a running local KG through `setup` and `doctor`.
- Expose search, reading, knowledge-source, upload, ingestion, and document-management tools.
- Store connection metadata and credentials through dsh host services.
- Keep the Python sidecar available as an explicit advanced embedded mode.
