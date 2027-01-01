# AGENTS.md — single source of context for every coding agent

`CLAUDE.md`, `.github/copilot-instructions.md` and any Antigravity rules file all
include this file. Edit this one; do not fork the rules.

## Read order, every session

1. This file.
2. `PLAN.md` — pick the **lowest unchecked step**. Do one step per branch.
3. The step's acceptance criteria. Restate them before writing code.

## What this project is

A multi-tenant agent **runtime / control plane** with a telemetry console. It owns run
lifecycle, tenant isolation, budgets, leases, checkpoints, replay and sandboxed tools,
and exports OpenTelemetry GenAI spans to any backend (Jaeger, Langfuse, Phoenix).
It is **not** another LLM tracing UI.

## Architecture (do not deviate)

- `apps/api` — FastAPI gateway: auth, tenancy, run CRUD, SSE. Python 3.12, uv, Pydantic v2.
- `apps/worker` — the agent loop ("harness"). Holds LLM keys. **Never** executes untrusted code in-process.
- `apps/sandbox` — runs untrusted code in throwaway Docker containers.
- `apps/web` — Next.js App Router, TypeScript strict, Tailwind, `@xyflow/react`.
- `packages/contracts` — shared Pydantic models. Single source of truth for schemas; exports JSON Schema, from which the web types are generated.
- Redis 8 — checkpoints, leases, event streams, quotas, queues.

## Hard rules

- Three levels: organization → customer → run. `tenant_id` is the customer and the isolation unit; `org_id` comes only from a verified JWT or organization API key, never from a request body or path.
- Every Redis key is built in `keys.py` as `acp:{<org_id>}:t:<tenant_id>:...`, where the braces are a literal Redis Cluster hash tag. The only keys without a tenant belong to the organization: its API keys, `acp:{<org_id>}:api_key...`, its budgets, `acp:{<org_id>}:budget:<yyyy-mm>`, and budget reservations, `acp:{<org_id>}:res:<res_id>` and `acp:{<org_id>}:res-expiry`. No other exceptions, no inline key strings.
- Each route accepts one type of credential (console token, organization key or run token) and returns 401 for the others. Credentials never appear in logs, errors or spans. See ADR 0007.
- Every state write is a compare-and-set on `RunState.version` and carries the worker's fence token.
- All tool inputs/outputs are Pydantic models with `model_config = ConfigDict(extra="forbid")`.
- Side-effecting tools take an idempotency key that is the SHA-256 of canonical JSON `{run_id, step, tool, args}`. The model chooses the tool and args, so they are part of the key; its call id and text never are.
- Async everywhere in Python (`redis.asyncio`, `httpx.AsyncClient`).
- No secrets in the sandbox. Sandbox containers: `--network none`, read-only, non-root, resource-limited.
- Cross-tenant and cross-organization reads return **404**, never 403 — a 403 leaks existence.
- Every new behaviour ships with pytest tests. **Never delete or weaken an existing test to make it pass.**
- Structured JSON logging with `run_id` and `tenant_id` on every line.
- Files under 300 lines. No new dependency without a line in `CONTRIBUTING.md` saying why.
- Never `git push` or `git commit` unless asked.

## Commands

```bash
make check                      # ruff + mypy + pytest, the gate for every step
uv run pytest -q                # all Python tests
uv run pytest packages/contracts -q
uv run ruff check . && uv run ruff format --check .
uv run mypy packages apps --ignore-missing-imports
docker compose up -d --build    # full stack
docker compose logs -f worker
make demo                       # end-to-end run with the deterministic FakeProvider
```

## Definition of done

Tests green · ruff clean · mypy clean · `docker compose up` healthy · CI green ·
no unjustified dependency (see `CONTRIBUTING.md`) · branch named `step-NN-slug`.

## Working agreement with humans

- One agent per branch. Never two agents editing the same files at once.
- If a step's acceptance criteria are ambiguous, write the test you *think* is right,
  say so in the PR body, and do not silently redefine the step.
- If you discover the plan is wrong, update `PLAN.md` in the same PR with a one-line
  reason. The plan is a repo artifact, not a chat message.
