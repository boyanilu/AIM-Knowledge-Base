# Contributing to AIM Knowledge Base

## Environment

Local development uses Python 3.12 with uv and Node.js 24 with npm.

- In `apps/api`, run `uv sync --frozen --extra dev --python 3.12`. If `.env` is missing, copy [`.env.example`](apps/api/.env.example) to `.env` before starting the server with `uv run --no-sync uvicorn sag_api.main:app --reload --host 0.0.0.0 --port 8000`.
- In `apps/web`, run `npm ci` and `npm run dev` with npm 10 or 11. For [desktop development](apps/desktop/README.md), also run `npm ci` in `apps/desktop`.
- For DSH, see the [plugin toolchain and build instructions](integrations/dsh-kg/docs/releasing.md#verify-and-pack).

## Engine worktrees

Use a separate task directory outside both primary checkouts. Start in a linked
Knowledge Base worktree on a feature branch. If the worktree is detached, create
the branch there first.

```sh
python scripts/pair_worktree.py
python scripts/pair_worktree.py --check
```

The [pairing tool](scripts/pair_worktree.py) finds each official repository on
`origin` or, for [forks](#external-contributors), `upstream`. It creates a sibling
`AIM-Knowledge-Engine` worktree from the engine's latest `dev` using the same
branch name. A matching pair is reused. A path or branch conflict stops the
command. `--check` verifies the pair without fetching or creating anything.

If the primary clones have different parents, pass `--engine-repo PATH` to both
commands. That path identifies the source clone. Make changes only in the two
reported worktrees.

## Checks

Before submitting a PR, run the relevant checks in each affected directory.

| Area | Checks |
| --- | --- |
| API (`apps/api`) | Run `uv run --no-sync ruff check sag_api/ sag_agent/ tests/` and the affected tests, for example `uv run --no-sync python -m pytest -q tests/test_document_publication_reads.py`. |
| Web (`apps/web`) | Run `npm run typecheck`, `npm run lint`, `npm run test:unit` and `npm run build`. Add `npm run i18n:check` for translations. Cover loading, empty and error states for UI changes. |
| Desktop (`apps/desktop`) | Run `npm run typecheck`, `npm test` and `npm run build`. |
| [Personal AIM-KB CLI](integrations/aimkb-cli/README.en.md) | In `integrations/aimkb-cli`, run `npm ci --ignore-scripts`, `npm run typecheck`, `npm run pack`, `npm test` and `npm run test:pack`. For CLI and API compatibility, run `uv run --no-sync python -m pytest -q tests/aimkb_cli_smoke.py` in `apps/api` after building the CLI. |
| DSH plugin (`integrations/dsh-kg`) | Select the relevant [plugin checks](integrations/dsh-kg/README.md#开发验证). For packaging changes, run `pnpm run pack` and `pnpm run check:pack`. |
| Worktree pairing (repository root) | Run `python -m unittest scripts.tests.test_pair_worktree`. |
| Documentation (repository root) | Verify links and commands, then run `git diff --check`. |

## Pull requests

- Branch from the latest `dev` of [boyanilu/AIM-Knowledge-Base](https://github.com/boyanilu/AIM-Knowledge-Base) and target `dev` for feature PRs. Only maintainers may open release PRs from `dev` to `main`.
- Keep changes focused. Exclude secrets, local configuration, local data and unrelated generated files.
- Verify the repository and branch before pushing or opening a PR. Never push directly to `dev` or `main`.
- Describe the purpose, changes, related issues and test results. Rerun affected checks after resolving conflicts.
- Merge only after CI passes and a maintainer approves.

Group related changes on `dev` for each release to `main`. After v0.0.9, patches ship
source, CLI and DSH packages. Maintainers select `X.Y.0` versions for Windows releases.
Pushing a tag alone does not publish a release. See the [release steps](apps/desktop/README.md#github-发布流程).

### External contributors

Fork the repository and push feature branches only to your fork (`origin`). Use the main repository as `upstream`. Replace `YOUR_GITHUB_USERNAME` with your account.

```bash
git clone git@github.com:YOUR_GITHUB_USERNAME/AIM-Knowledge-Base.git
cd AIM-Knowledge-Base
git remote add upstream git@github.com:boyanilu/AIM-Knowledge-Base.git
git fetch upstream
git switch --no-track -c feat/short-description upstream/dev
```

After committing your changes, push the branch and open the PR.

```bash
git push -u origin feat/short-description
gh pr create --repo boyanilu/AIM-Knowledge-Base --base dev --head YOUR_GITHUB_USERNAME:feat/short-description --fill
```

## Issues

Include reproduction steps, expected and actual behavior, and your OS, Python and Node.js versions.
