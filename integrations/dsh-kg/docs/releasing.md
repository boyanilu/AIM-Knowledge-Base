# DSH packages for AIM releases

The [release workflow](../../../.github/workflows/release.yml) attaches three DSH archives and the [personal AIM-KB CLI](../../aimkb-cli/README.en.md) to each new stable AIM [GitHub Release](https://github.com/boyanilu/AIM-Knowledge-Base/releases). Each filename uses the version in its own package manifest. The workflow leaves existing releases unchanged and does not publish to npm.

| Package | Release asset |
| --- | --- |
| [Knowledge base](../README.md) | `aim-lab-dsh-kg-<version>.tgz` |
| [Branding](../../dsh-brand/README.md) | `aim-lab-dsh-brand-<version>.tgz` |
| [No-web-search preset](../../dsh-no-web-search-preset/README.md) | `local-dsh-no-web-search-preset-<version>.tgz` |

Download the packages you want. Run `dsh plugin --profile web add ./<filename>.tgz` for each archive in your download directory, then restart the Web profile. The preset is optional and leaves the standard preset selected.

## Compatibility

`@aim-lab/dsh-kg` is a private local build derived from AIM Knowledge Base. Plugin `0.0.5` uses [DSH 0.3.0-rc.2](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.3.0-rc.2) for development and CI. Embedded mode uses zleap-sag `0.15.0`. The application and plugins have independent versions.

All three archives were tested together in clean Web profiles on DSH `0.3.0-rc.3` and [DSH 0.3.0-rc.4](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.3.0-rc.4). On both hosts, the KG plugin upgraded from `0.0.4` to `0.0.5` and all 12 tools worked after installation.

KG, Web branding and the no-web-search preset declare `engines.dsh` as `>=0.3.0-rc.1 <1.0.0-0`. [DSH includes prereleases in range checks](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.2/packages/boot/app-boot/src/plugin-compatibility.ts#L51-L61), so the upper bound also excludes 1.0 prereleases. KG mirrors the range in its DSH peers. The exact development dependencies in the [manifest](../packages/dsh-kg/package.json) and lockfile keep builds reproducible. CI takes its test host version from `@deepseek-ai/dsh-app-boot` in `devDependencies`.

Keep the runtime range when refreshing the test host unless a required API changes. A new DSH minor, patch or RC alone does not require repackaging.

The host provides the [native tool registry](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.2/docs/upgrade-guide/v0.2.3-alpha.2/tool-registry-roots/guide.zh.md) and [system prompt services](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.2/docs/upgrade-guide/v0.2.2-rc.5/system-prompt-integrations/guide.zh.md). Isolated plugin tests mount both in [tool-host.ts](../packages/dsh-kg/tests/tool-host.ts).

## Verify and pack

Use Node.js 24.22.3, pnpm 11.7.0, uv and a DSH installation in the declared range. Run in the plugin workspace containing `pnpm-workspace.yaml`.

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

`pack` builds the standalone CLI, regenerates notices, synchronizes the Python runtime and writes `artifacts/aim-lab-dsh-kg-0.0.5.tgz`. `check:pack` installs the actual tarball into a clean profile and verifies CLI behavior, Web startup/shutdown, invalid configuration rejection and shared Cordis identity. Set `DSH_BIN` to select a host outside PATH. These checks do not by themselves validate a real KG deployment or external model quality.

In the full repository, run the combined Web check from `integrations/dsh-kg`. It installs the three archives into a clean profile, checks that the default remains standard and compares the preset plugins against the installed host, allowing only the two Web tool switches and the extra persona instructions to differ.

```sh
npm --prefix ../dsh-brand run pack
pnpm run check:pack --with-web-integrations
```

The release workflow adds `--pack-destination "$RUNNER_TEMP/packages/dsh"` to keep the exact archives it tested. The CLI is verified separately in `$RUNNER_TEMP/packages/cli`. For a local run, supply a new directory path under an existing parent. A failed check stops publication. The publish job rechecks the tag, filenames and packed manifests before creating the release.

The live acceptance script can exercise the real KG API and published engine with temporary storage, dynamic loopback ports and deterministic local model responses:

```sh
uv sync --project ../../apps/api --frozen --extra dev
pnpm run build
node scripts/run-live-kg.mjs
```

The script checks that all 12 registered KG tools are called. It verifies upload, processing, search, reading, a missing image asset, deletion approval, profile persistence and API restart. The evidence directory contains the results and process logs. The local model fixture does not measure external model quality.
