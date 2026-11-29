# Contributing

Thank you for contributing to `multi-tenant-agent-platform-telemetry-console`.

## Read First

1. Read [AGENTS.md](AGENTS.md) — it is the single source of truth for architectural boundaries, hard rules (300-line file cap, `t:{tenant_id}:` keyspace, `extra="forbid"` Pydantic models, `404` cross-tenant invariant), and dependency policy.
2. Read [PLAN.md](PLAN.md) to see the current roadmap and step scope.

## Local Setup

```bash
uv sync --all-packages --dev
pnpm --dir apps/web install
```

## Verification Gates

Before opening a PR, run the full Python and web checks:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy packages apps --ignore-missing-imports
uv run pytest -q

pnpm --dir apps/web gen:types
pnpm --dir apps/web lint
pnpm --dir apps/web test
pnpm --dir apps/web build
```

## Branch & PR Workflow

- Work on one step/feature per branch from an up-to-date `main` (e.g. `step-NN-slug`).
- Keep files under 300 lines and ship pytest/vitest coverage for every new behaviour.
- Do not add a new dependency without adding a one-line justification under `## Dependency choices` in [README.md](README.md).
- PRs are squash-merged into `main` once CI is green.
