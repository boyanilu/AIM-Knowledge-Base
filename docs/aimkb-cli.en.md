# Use the AIM-KB CLI with Codex and Claude Code

[简体中文](aimkb-cli.md) · [Build and test](../integrations/aimkb-cli/README.en.md) · [Personal skill](../skills/aimkb-cli/SKILL.md)

Both agents run the `aimkb` command in a terminal. Start AIM Knowledge Base and make sure the OS account running the agent can reach the service.

## Build and sign in

From the repository root, use Node.js 24 and npm. On Windows you can use `npm.cmd`.

```sh
npm --prefix integrations/aimkb-cli ci --ignore-scripts
npm --prefix integrations/aimkb-cli run build
node ./integrations/aimkb-cli/dist/cli.js --json version
node ./integrations/aimkb-cli/dist/cli.js --json auth status
```

Check that the version response has `schema="aimkb.cli.v1"` and `data.name="aimkb"`. When upgrading, update any copies of the skill in your projects and any scripts that validate the output. Scripts using `--output ndjson` should check each line for `schema="aimkb.skill.ndjson.v1"`.

If necessary, run `node ./integrations/aimkb-cli/dist/cli.js auth login` yourself. Enter your existing name in local mode or approve the device in your browser in password mode. Check `data.authenticated` and `data.user.id` with `auth status`. Use the same `--profile` or `--url` for each command when working with multiple accounts or deployments.

## Invoke the skill

Try this prompt from the repository root.

> Read skills/aimkb-cli/SKILL.md. Use the local personal CLI to find the label requirements in the Assembly Manual knowledge base. Check the original text and cite your sources. Only read the data.

For automatic discovery, copy the same [SKILL.md](../skills/aimkb-cli/SKILL.md) to the appropriate project location. Review any existing file before replacing it.

| Host | Project file | Invocation in a new session |
| --- | --- | --- |
| [Codex](https://developers.openai.com/codex/skills/) | `.agents/skills/aimkb-cli/SKILL.md` | `$aimkb-cli` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `.claude/skills/aimkb-cli/SKILL.md` | `/aimkb-cli` |

Allow the agent to run Node.js and reach the selected AIM Knowledge Base instance. Keep credentials out of chat, skills and the repository.

## Use an archive in another project

1. Run `npm --prefix integrations/aimkb-cli run pack` here. Find the local `.tgz` under `integrations/aimkb-cli/artifacts/`.
2. In your project run `npm install --no-save --ignore-scripts <local-archive-path>`. Check the entry with `node ./node_modules/@aim-lab/aimkb-cli/dist/cli.js --json version`.
3. Copy the skill from `node_modules/@aim-lab/aimkb-cli/dist/skills/aimkb-cli/`. Check the identity with the same executable before using `--json source list`, `--json search "labels" --source A` and `--json read-chunk --evidence-ref REF`. Replace A and REF with the verified source ID and the reference returned by search.
