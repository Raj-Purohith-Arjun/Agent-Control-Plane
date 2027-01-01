# Contributing

Thank you for contributing to `multi-tenant-agent-platform-telemetry-console`.

## Read First

1. Read [AGENTS.md](AGENTS.md) — it is the single source of truth for architectural boundaries, hard rules (300-line file cap, `acp:{<org_id>}:t:<tenant_id>:` keyspace, `extra="forbid"` Pydantic models, `404` cross-tenant invariant), and dependency policy.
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
- Do not add a new dependency without adding a one-line justification under [Dependency choices](#dependency-choices) below.
- PRs are squash-merged into `main` once CI is green.

## Dependency choices

- `fastapi`/`uvicorn`: async API server for `apps/api`.
- `redis`: async client for the entire state store: run state, event streams, leases, quotas and queues.
- `pydantic`: strict schema/config models (`extra="forbid"`).
- `pytest`, `pytest-asyncio`, `httpx`: async endpoint testing without a live Redis instance.
- `ruff`: linter and formatter; the entry point is `make check`.
- `anthropic`, `openai` (worker only): official LLM SDKs. They give typed responses (`Message`, `ChatCompletion`) and default retries, and accept an injected `http_client`, so tests run offline against `MockTransport`. The `openai` client also talks to Ollama through its OpenAI-compatible `base_url`.
- `pyjwt` (api only): HS256 JWT minting and verification; hand-rolled token parsing is where subtle bugs become security bugs.
- `fakeredis[lua]` (worker runtime, and tests): provides the isolated in-memory store that replay runs against, so re-execution never writes to the real Redis. The `lua` extra runs the CAS and stream scripts; tests also use it in place of a live Redis container.
- `httpx` (worker runtime): async REST transport for `GeminiProvider` (`generateContent` endpoint) without adding a heavy Google SDK dependency.
- `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http` (worker only): GenAI span tree and metrics exported over OTLP/HTTP (`4318`) without native `grpcio` bloat.
- `json-schema-to-typescript`, `vitest`, `@vitejs/plugin-react`, `@testing-library/react`, `jsdom` (web dev only): deterministic TypeScript contract generation from Python JSON Schemas and fast offline React/console tests in CI.
