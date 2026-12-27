# AIM Knowledge Base agent guide

Follow the [setup instructions](CONTRIBUTING.md#environment) and [branch and PR rules](CONTRIBUTING.md#pull-requests). See the [repository map](README.md#repository-map) and [SAG history](CHANGELOG.md).

## Project boundaries

Use the [product requirements](docs/product-requirements.md) to check user-visible behavior.

- Prefer [the API adapter](apps/api/sag_api/sag/) for `aimlab-sag` calls.
- Keep project guides in [docs/](docs/), including [MinerU setup](docs/mineru-setup.md). Put third-party development references in [references/](references/) and list them in [the index](references/README.md).

## Checks

During development, check the affected behavior. Before submitting a PR, run the [checks for each affected area](CONTRIBUTING.md#checks). Run the full backend suite only when the user explicitly requests it.
