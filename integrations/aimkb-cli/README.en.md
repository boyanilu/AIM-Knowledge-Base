# Personal AIM-KB CLI

[简体中文](README.md) · [Personal queries and document operations in Chinese](docs/aimkb-personal-agent.zh-CN.md)

Codex and Claude Code can run `aimkb` in a terminal and read its JSON output. With Node.js 24 and npm, download `aimlab-aimkb-cli-*.tgz` from a [GitHub Release](https://github.com/boyanilu/AIM-Knowledge-Base/releases) that includes it. If you installed `@aim-lab/aimkb-cli` globally, run `npm uninstall -g @aim-lab/aimkb-cli` first so the new package can install the same `aimkb` command. From the download directory, run the command in the release notes. For CLI 0.11.1 run

```sh
npm install -g --ignore-scripts ./aimlab-aimkb-cli-0.11.1.tgz
aimkb --json version
aimkb --json auth status
```

Check that `data.name` is `aimkb` and `data.version` matches the archive. The CLI has its own version and includes the skill. It requires a running AIM service for knowledge operations and works independently of DSH and the desktop client.

When upgrading, replace `sag` with `aimkb` in scripts. Subcommands and arguments stay the same. The CLI keeps the existing config directory, `SAG_CLI_CONFIG`, profiles and operation journals.

The CLI uses the `@aimlab/aimkb-cli` keychain service. If a login is missing, it checks `@aim-lab/aimkb-cli` first, then `@zleap-ai/sag-cli`. It reads back the new entry before removing the matching old one. Running `auth logout` clears that login under all three names and leaves other profiles alone. Explicit session files and `SAG_TOKEN` bypass migration.

Update the skill and any scripts that check `schema`. The value is now `aimkb.cli.v1` for `--json` and `aimkb.skill.ndjson.v1` for each `--output ndjson` record.

## Run from source

Use Node.js 24 and npm in `integrations/aimkb-cli`. Use `npm.cmd` if PowerShell blocks `npm.ps1`.

```sh
npm ci --ignore-scripts
npm run build
node ./dist/cli.js --json version
node ./dist/cli.js --json auth status
```

On Windows, the backend writes `%APPDATA%\AIM-KB\connection.json` at startup. The CLI and DSH plugin share this file for local discovery. The CLI uses only `apiUrl` and signs in separately. Keep the file private because it contains the plugin's access token.

Start AIM Knowledge Base and check your identity. If needed, run `node ./dist/cli.js auth login` as the OS user who runs the agent. Enter your existing user name in local mode or approve the device in your browser in password mode. Use `--no-browser` for manual approval. Check `auth status` again. Desktop account changes do not change CLI sessions.

```sh
node ./dist/cli.js --json source list
node ./dist/cli.js --json search "label specifications" --source A
node ./dist/cli.js --json read-chunk --evidence-ref REF
```

Use the verified source ID for `A` and the returned `evidence_ref` for `REF`. Read `data` only when the exit code is zero, `schema` is `aimkb.cli.v1` and `ok` is true.

Use `aimkb --json document status D1 --source A` to check one document. Published text can remain `searchable` when image indexing fails. A source is marked searchable when it has at least one document and all its documents are searchable. For a failed document, an authorized local `document reprocess` retries only the images if indexing failed or resumes other work from its checkpoint. Confirm a fresh parse of a failed document in the AIM-KB UI.

## Connect to a selected edition

Build the CLI and start the selected edition. From the repository root, sign in separately for each edition, data directory and API port. Use the exact existing local username. Replace `b` with `a` for edition A.

```sh
node scripts/edition.mjs aimkb b -- auth login
node scripts/edition.mjs aimkb b -- --json auth status
node scripts/edition.mjs aimkb b -- --json source list
node scripts/edition.mjs aimkb b -- --json pcd search PCD-T1-FX5-RI-07-001 --source ID
node scripts/edition.mjs aimkb b -- pcd search --device R-020-L01 --layer-count 2 --entry M1-T8 --entry-mm 1.80 --exit M2-T3 --exit-mm 1.6 --source ID
```

The last two commands use fictional examples for edition B. Replace `ID` with a visible source ID. Device sessions require a source. A local username session can omit it to search all visible sources.

`--source ID1 ID2` treats each following value as a source ID until the next option. Use `--identifier PCD-X-07`, `--device R-020-L01` or `--ref CPS2003` for filters. You can also put the document number before `--source` or use `--source ID -- PCD-X-07`. The CLI stops before sending a request if a number like these follows a source ID without a flag. If the number is a source ID, use `--source-id ID1 --source-id CPS2003`. Multiple values for `--source` without an identifier trigger a reminder on stderr. JSON stays on stdout.

Pages contain files by default. Add `--group-by row` for individual conditions or `--group-by total_mm` for distinct total thicknesses. Keep the grouping and filters when passing the previous `next_offset` to `--offset`. Check the document, page, row and simulation flag. Run `pcd search --help` for all filters.

If you started with `--data-home`, `--api-port` or `--web-port`, put the same options before the double dash. The CLI checks the selected server and features and rejects alternate URLs, profiles and token overrides.

## Use with an agent

Ask the agent to read `skills/aimkb-cli/SKILL.md` from the repository root. The build copies these instructions into `dist/skills/aimkb-cli/SKILL.md`. For automatic discovery, copy that skill directory to `.agents/skills/aimkb-cli` for Codex or `.claude/skills/aimkb-cli` for Claude Code in your project. The agent needs permission to run Node.js and reach the service.

## Verify and package

| Command | Purpose |
| --- | --- |
| `npm run typecheck` | Check TypeScript in strict mode |
| `npm run pack` | Build and verify archive contents in `artifacts/` |
| `npm test` | Run the personal CLI suite, including evidence compatibility with the sibling `dsh-kg` source |
| `npm run test:pack` | Install the archive in a temporary project and verify the executable, skill and mock knowledge workflow |

In another project, run `npm install --no-save --ignore-scripts <local-archive-path>` and use `node ./node_modules/@aimlab/aimkb-cli/dist/cli.js`. Building and testing leave global commands untouched.

This component derives from the source map shipped in `@zleap-ai/sag-cli@0.11.0` and retains the [upstream MIT license](LICENSE). The lockfile pins the SDK.
