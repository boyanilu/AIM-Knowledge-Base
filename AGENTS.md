# AIM Knowledge Base agent guide

Follow [CONTRIBUTING.md](CONTRIBUTING.md) for setup and PRs. Target `boyanilu/AIM-Knowledge-Base:dev` for feature PRs. Never push directly to `dev` or `main`. See the [repository map](README.md#repository-map) and [SAG history](CHANGELOG.md).

## Project boundaries

- Access `zleap-sag` through [the API adapter](apps/api/sag_api/sag/). Keep HTTP, UI, identity, conversations and citations in the application.
- Keep project guides in [docs/](docs/), including [MinerU setup](docs/mineru-setup.md). Put third-party development references in [references/](references/) and list them in [the index](references/README.md).

## Checks

Select [checks by affected area](CONTRIBUTING.md#checks). Run the full backend suite only when the user explicitly requests it.
