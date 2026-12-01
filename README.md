# multi-tenant-agent-platform-telemetry-console

[![ci](https://github.com/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console/actions/workflows/ci.yml/badge.svg)](https://github.com/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console/actions/workflows/ci.yml)
[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console)

A multi-tenant agent **runtime and control plane** with a live Next.js telemetry console. It owns run lifecycle, tenant isolation (`t:{tenant_id}:`), hourly run/token quotas, fair round-robin scheduling, worker leases with fencing tokens, step checkpoints, idempotent tools, and throwaway Docker sandboxing — and exports OpenTelemetry GenAI spans to any OTLP backend.

## Why this exists

Most open-source agent tools are **passive LLM tracing UIs**: they log prompts after the fact, but leave tenancy, budgets, loop detection, fencing, and untrusted code execution to ad-hoc scripts. This project separates the **control plane** (`apps/api`, `apps/worker`, `apps/sandbox`, `packages/contracts`, `Redis 8`) from **telemetry storage** (Jaeger, Langfuse, or Arize Phoenix via OTLP/HTTP).

## Architecture

```mermaid
flowchart LR
  Web["apps/web (Next.js + @xyflow/react)"] -->|REST + SSE| API["apps/api (FastAPI, JWT, Quotas)"]
  API -->|t:{tenant_id}:* Lua CAS + Streams| Redis[("Redis 8")]
  Redis -->|Round-Robin Claim + Lease Fence| Worker["apps/worker (AgentRunner)"]
  Worker -->|Tool Calls, No Secrets| Sandbox["apps/sandbox (Docker runc/runsc)"]
  Worker -->|OTLP/HTTP :4318| OTel["Jaeger / Langfuse / Arize Phoenix"]
```

- `packages/contracts` — shared Pydantic v2 models (`extra="forbid"`), single-source Redis keys (`keys.py`), and JSON Schemas exported to `apps/web/lib/contracts.generated.ts`.
- `apps/api` — HS256 JWT tenant auth, `404` cross-tenant isolation, `Idempotency-Key`, atomic Lua hourly quotas (`429` + `Retry-After`), and `Last-Event-ID` SSE streaming.
- `apps/worker` — fenced leases, step checkpoints, loop/budget halts, idempotent tool execution, fair round-robin tenant scheduler, and OTel GenAI spans/metrics.
- `apps/sandbox` — hardened `--network none` throwaway containers with graceful `ToolResult(ok=False)` degradation when no Docker socket is mounted.

## 60-second quickstart

### Option A: Offline deterministic demo (`FakeProvider` / `ScriptedLLM`)

```bash
uv sync --all-packages --dev
uv run python scripts/demo.py
```

### Option B: Full local stack (`api` + `worker` + `redis` + `jaeger` + `web`)

```bash
cp .env.example .env
docker compose up -d --build
uv run python scripts/dev_token.py
```

Open `http://localhost:3000` for the telemetry console and `http://localhost:16686` for Jaeger.

## Hosted Demo (Free Tier)

For zero-cost hosted previews, the repo ships blueprints for **Vercel** ([`apps/web/vercel.json`](apps/web/vercel.json)) + **Render** ([`render.yaml`](render.yaml)) + **Upstash Redis**:

- **Single-process worker (`RUN_WORKER_IN_PROCESS=1`):** Render's free web tier has no background workers, so the API runs `RoundRobinScheduler` as an asyncio task inside FastAPI's lifespan, waking on an in-process `asyncio.Event` (zero Redis polling commands while idle to stay within Upstash's 500k commands/month).
- **Deterministic fake LLM & short TTL:** The hosted demo runs with `LLM_PROVIDER=fake`, `DEMO_RUN_TTL_S=3600`, and **no Docker socket** (sandbox tool calls degrade cleanly to `ToolResult(ok=False)`). It is a hosted demo of the control plane, not the full Docker-sandboxed stack.
- **Full stack in one click:** Use **Open in GitHub Codespaces** (`.devcontainer/devcontainer.json`) to launch the complete `docker compose` stack (`api`, `worker`, `redis`, `jaeger`, `web`).

## Live demo output ([`docs/demo.cast`](docs/demo.cast))

Recorded directly from `uv run python scripts/demo.py` (play with `asciinema play docs/demo.cast`):

```text
{"level": "info", "event": "run.started", "run_id": "demo_run_1", "tenant_id": "demo_tenant"}
{"level": "info", "event": "run.completed", "run_id": "demo_run_1", "tenant_id": "demo_tenant"}
demo finished: status=succeeded steps=3 tokens=80 events=['run.queued', 'run.started', 'step.started', 'llm.request', 'llm.response', 'tool.call', 'tool.result', 'tool.call', 'tool.error', 'checkpoint.saved', 'step.started', 'llm.request', 'llm.response', 'tool.call', 'tool.result', 'checkpoint.saved', 'step.started', 'llm.request', 'llm.response', 'checkpoint.saved', 'run.completed']
```

## OpenTelemetry GenAI Interoperability

The worker emits OTel GenAI spans (`invoke_agent`, `chat`, `execute_tool`) and metrics (`gen_ai.invoke_agent.duration`, `.inference_calls`, `.tool_calls`) from a single module ([`telemetry.py`](apps/worker/src/worker/telemetry.py)).

- **Pinned convention snapshot:** `open-telemetry/semantic-conventions-genai` (`semconv v1.42.0`, June 2026, **Development** status — no tagged stable release yet; `error.type` comes from core stable conventions). All attribute and metric names live in `telemetry.py` so one file absorbs upstream churn.
- **Backends:** `docker-compose.yml` points `OTEL_EXPORTER_OTLP_ENDPOINT` at Jaeger (`http://jaeger:4318`). To export to another OTLP/HTTP backend instead:
  - **Jaeger (local):** `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`
  - **Langfuse:** `OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel` (with `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic ..."`)
  - **Arize Phoenix:** `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006`

## Honest limits

- **`runc` vs `runsc`:** Default `SANDBOX_RUNTIME=runc` shares the host Linux kernel; genuinely untrusted multi-tenant code requires `SANDBOX_RUNTIME=runsc` (gVisor). See [THREAT_MODEL.md](THREAT_MODEL.md).
- **No Docker socket on free-tier hosts:** Sandbox tools degrade cleanly to `ToolResult(ok=False)` rather than crashing the run.
- **Replay does not run on Redis itself:** it executes against an in-memory Redis implementation (`fakeredis`), so divergence in Lua semantics is possible, though unverified.
- **Redis over Temporal / no ClickHouse:** Designed for operational simplicity on a single Redis 8 instance; long-term trace analytics belong in your OTel backend.
- **Architecture Decision Records:** [`0001-redis-over-temporal`](docs/adr/0001-redis-over-temporal.md) · [`0002-no-clickhouse`](docs/adr/0002-no-clickhouse.md) · [`0003-runc-default-with-runsc-option`](docs/adr/0003-runc-default-with-runsc-option.md) · [`0004-sse-over-websocket`](docs/adr/0004-sse-over-websocket.md) · [`0005-unkeyed-event-hash-chain`](docs/adr/0005-unkeyed-event-hash-chain.md)

## Dependency choices
- `fastapi`/`uvicorn`: async API server for `apps/api`.
- `redis`: async Redis client for API and worker health/readiness checks.
- `pydantic`: strict schema/config models (`extra="forbid"`).
- `pytest`, `pytest-asyncio`, `httpx`: async endpoint testing without a live Redis instance.
- `ruff`: lightweight formatter for `make fmt`.
- `anthropic`, `openai` (worker only): official LLM SDKs. They give typed responses (`Message`, `ChatCompletion`) and default retries, and accept an injected `http_client`, so tests run offline against `MockTransport`. The `openai` client also talks to Ollama through its OpenAI-compatible `base_url`.
- `pyjwt` (api only): HS256 JWT minting and verification; hand-rolled token parsing is where subtle bugs become security bugs.
- `fakeredis[lua]` (worker runtime, and tests): provides the isolated in-memory store that replay runs against, so re-execution never writes to the real Redis. The `lua` extra runs the CAS and stream scripts; tests also use it in place of a live Redis container.
- `httpx` (worker runtime): async REST transport for `GeminiProvider` (`generateContent` endpoint) without adding a heavy Google SDK dependency.
- `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http` (worker only): GenAI span tree and metrics exported over OTLP/HTTP (`4318`) without native `grpcio` bloat.
- `json-schema-to-typescript`, `vitest`, `@vitejs/plugin-react`, `@testing-library/react`, `jsdom` (web dev only): deterministic TypeScript contract generation from Python JSON Schemas and fast offline React/console tests in CI.
