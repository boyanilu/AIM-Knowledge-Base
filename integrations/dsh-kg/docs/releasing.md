# DSH packages for AIM releases

The [release workflow](../../../.github/workflows/release.yml) attaches three DSH archives and the [personal AIM-KB CLI](../../aimkb-cli/README.en.md) to each new stable AIM [GitHub Release](https://github.com/boyanilu/AIM-Knowledge-Base/releases). Each filename uses the version in its own package manifest. The workflow leaves existing releases unchanged and does not publish to npm.

| Package | Release asset |
| --- | --- |
| [Knowledge base](../README.md) | `aimlab-dsh-kg-<version>.tgz` |
| [Branding](../../dsh-brand/README.md) | `aimlab-dsh-brand-<version>.tgz` |
| [No-web-search preset](../../dsh-no-web-search-preset/README.md) | `aimlab-dsh-no-web-search-preset-<version>.tgz` |

Download the packages you want. When upgrading from the old scopes, remove only the corresponding old packages first. For example, run `dsh plugin --profile web remove @aim-lab/dsh-kg` for KG. The previous branding and preset packages were `@aim-lab/dsh-brand` and `@local/dsh-no-web-search-preset`. Switch back to the standard preset before removing the old preset.

Keep the same `DSH_HOME` and update any explicit package names in profile patches. Run `dsh plugin --profile web add ./<filename>.tgz` for each archive in your download directory, then restart the Web profile. The preset is optional and leaves the standard preset selected.

## Compatibility

`@aimlab/dsh-kg` is a private local build derived from AIM Knowledge Base. Plugin `0.0.10` uses [DSH 0.4.0-rc.2](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.4.0-rc.2) for development and CI. Embedded mode uses [AIM Knowledge Engine](https://github.com/boyanilu/AIM-Knowledge-Engine) (`aimlab-sag==0.1.5`). The application and plugins have independent versions.

| Package | `engines.dsh` | Host requirements |
| --- | --- | --- |
| Knowledge base `0.0.10` | `>=0.3.0-rc.1 <1.0.0-0` | Shares Cordis 4.2 or 4.3 with the host. |
| Branding `0.1.5` | `>=0.4.0-rc.1 <1.0.0-0` | Uses the standalone `conversation.hero.headline` slot. |
| No-web-search preset `1.0.3` | `>=0.4.0-rc.1 <1.0.0-0` | Follows the 0.4 standard preset, including progress updates and the new subagent layout. |

[DSH includes prereleases in range checks](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.4.0-rc.2/packages/boot/app-boot/src/plugin-compatibility.ts#L51-L61), so the upper bound also excludes 1.0 prereleases. KG mirrors its range in its DSH peers. The exact development dependencies in the [manifest](../packages/dsh-kg/package.json) and lockfile keep builds reproducible. CI takes its test host version from `@deepseek-ai/dsh-app-boot` in `devDependencies`.

Keep the runtime range when refreshing the test host unless a required API changes. A new DSH minor, patch or RC alone does not require repackaging.

The host provides the [native tool registry](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.2/docs/upgrade-guide/v0.2.3-alpha.2/tool-registry-roots/guide.zh.md) and [system prompt services](https://github.com/deepseek-ai/deepseek-harness/blob/dsh-v0.3.0-rc.2/docs/upgrade-guide/v0.2.2-rc.5/system-prompt-integrations/guide.zh.md). Isolated plugin tests mount both in [tool-host.ts](../packages/dsh-kg/tests/tool-host.ts).

## Verify and pack

Use Node.js 24.22.3, pnpm 11.7.0, uv and a DSH installation in the declared range. In the workspace containing `pnpm-workspace.yaml`, select the checks relevant to your changes during development. Before submitting a PR, follow the [required checks](../../../CONTRIBUTING.md#checks).

```sh
pnpm install --frozen-lockfile
pnpm run lint
pnpm run typecheck
pnpm run test
pnpm run test:python
pnpm run test:release
pnpm run check:release
pnpm run check:pack
```

`check:pack` builds the plugin, packs it and installs the tarball in a clean profile. It checks reproducibility, CLI behavior, Web startup and shutdown, invalid configuration rejection and shared Cordis identity. Set `DSH_BIN` to select a host outside PATH.

For a standalone archive in `artifacts/` or to test the packaging command itself, run `pnpm run pack`. For routine package verification, `check:pack` is sufficient.

To check all three Web integrations in the full repository, use the following commands in place of the single-plugin check. They verify the default preset and compare the installed plugins, allowing only the two Web tool switches and the extra persona instructions to differ. They also install [two customer brands](../../dsh-brand/README.md) together, select each in turn and check that the profile retains both packages and the saved KG connection. Customer archives stay outside the public release directory.

```sh
npm --prefix ../dsh-brand run pack
pnpm run check:pack --with-web-integrations
```

The release workflow adds `--pack-destination "$RUNNER_TEMP/packages/dsh"` to keep the exact archives it tested. The CLI is verified separately in `$RUNNER_TEMP/packages/cli`. For a local run, supply a new directory path under an existing parent. A failed check stops publication. The publish job rechecks the tag, filenames and packed manifests before creating the release.

The live acceptance script exercises the real KG API and pinned AIM Knowledge Engine with temporary storage, dynamic loopback ports and deterministic local model responses.

```sh
uv sync --project ../../apps/api --frozen --extra dev
pnpm run build
node scripts/run-live-kg.mjs
```

The script checks that all 12 registered KG tools are called. It verifies upload, processing, search, reading, a missing image asset, deletion approval, profile persistence and API restart. The evidence directory contains the results and process logs. The local model fixture does not measure external model quality.
