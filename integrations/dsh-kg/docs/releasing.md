# Build a local KG archive

`@zleap-ai/dsh-kg` is a private local build derived from AIM Knowledge Base. Plugin `0.2.0` targets dsh `0.2.0-rc.2` and embeds zleap-sag `0.15.0`; the application's Web/API/Desktop version is independent.

## Verify and pack

Use Node.js 24, pnpm 11.7.0, uv and an exact dsh 0.2.0-rc.2 installation. Run in the plugin workspace containing `pnpm-workspace.yaml`.

```sh
pnpm install --frozen-lockfile
pnpm run lint
pnpm run typecheck
pnpm run test
pnpm run test:python
pnpm run test:release
pnpm run check:release
pnpm run check:pack
pnpm run pack
```

`pack` builds the standalone CLI, regenerates notices, synchronizes the Python runtime and writes `artifacts/zleap-ai-dsh-kg-0.2.0.tgz`. `check:pack` installs the actual tarball into a clean profile and verifies CLI behavior, Web startup/shutdown, invalid configuration rejection and shared Cordis identity. Set `DSH_BIN` to the exact host executable being tested. These checks do not by themselves validate a real KG deployment or external model quality.

The live acceptance script can exercise the real KG API and published engine with temporary storage, dynamic loopback ports and deterministic local model responses:

```sh
uv sync --project ../../apps/api --frozen --extra dev
pnpm run build
node scripts/run-live-kg.mjs
```

This checks all 11 registered tools, upload/processing/search/read, profile persistence and API restart. The printed evidence directory contains the result and process logs. It does not assess external model quality.
