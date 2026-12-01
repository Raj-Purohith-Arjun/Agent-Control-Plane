# Agent Control Plane

Run LLM agents for multiple tenants on one Redis, with hard isolation, enforced budgets,
and a live console showing every step.

[![ci](https://github.com/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console/actions/workflows/ci.yml/badge.svg)](https://github.com/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console/actions/workflows/ci.yml)
[![license](https://img.shields.io/github/license/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console)](LICENSE)
![python](https://img.shields.io/badge/python-3.12-blue)
[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console)

Most agent observability tools record what an agent did. This one runs it. The API owns
run lifecycle, tenant isolation and quotas; the worker owns the agent loop, leases and
checkpoints; the sandbox owns untrusted code. Telemetry is emitted as OpenTelemetry GenAI
spans, so traces land in Jaeger, Langfuse or Phoenix rather than in a format only this
project understands.

<!-- TODO: replace with a real screenshot of the console at localhost:3000 showing a
     run graph mid-execution. See "Adding the screenshot" at the bottom of this file.
![The telemetry console showing a run graph, event feed and budget gauges](docs/img/console.png)
-->

## Quickstart

No API keys, no Docker, no network. The default provider is a deterministic scripted LLM,
so a full multi-step run works offline:

```bash
uv sync --frozen --all-packages
uv run python scripts/demo.py
```

```text
demo finished: status=succeeded steps=3 tokens=80 events=['run.queued', 'run.started',
'step.started', 'llm.request', 'llm.response', 'tool.call', 'tool.result', 'tool.call',
'tool.error', 'checkpoint.saved', ... 'run.completed']
```

For the full stack — API, worker, Redis, Jaeger and the console:

```bash
cp .env.example .env
# Edit .env and set JWT_SECRET (it ships empty). .env.example shows how to generate one;
# Compose will not run without it, and the API refuses to start with fewer than 32 bytes.
docker compose up -d --build
uv run --env-file .env python scripts/dev_token.py   # mints tokens for three demo tenants
```

The same commands work in PowerShell.

Console at `localhost:3000`, traces at `localhost:16686`. Or open the repo in Codespaces
with the badge above to skip installing tools locally; set `JWT_SECRET` in `.env` there too.

## How it works

```mermaid
flowchart LR
  Web["apps/web — Next.js console"] -->|REST + SSE| API["apps/api — FastAPI"]
  API -->|"Lua CAS + Streams"| Redis[("Redis 8")]
  Redis -->|"round-robin claim + lease fence"| Worker["apps/worker — AgentRunner"]
  Worker -->|"no secrets"| Sandbox["apps/sandbox — Docker"]
  Worker -->|"OTLP/HTTP :4318"| OTel["Jaeger / Langfuse / Phoenix"]
```

| Package | Responsibility |
| --- | --- |
| `packages/contracts` | Pydantic v2 models (`extra="forbid"`), the only module that builds Redis keys, and JSON Schemas that generate the console's TypeScript types |
| `apps/api` | JWT tenant auth, run CRUD, idempotency, hourly quotas, resumable SSE |
| `apps/worker` | Agent loop, leases, checkpoints, budget halts, tool execution, OTel spans |
| `apps/sandbox` | Throwaway containers for untrusted code |
| `apps/web` | Run list, live event feed, run graph, budget gauges |

## What it guarantees

**Tenant isolation.** Every Redis key is built in one module and prefixed `t:{tenant_id}:`;
a test greps the codebase to keep it that way. Reading another tenant's run returns 404,
not 403, so existence does not leak. Three tenants running concurrently is a test, not a
claim.

**Budgets that actually stop a run.** Steps, wall-clock, tokens and repeated-action loops
are each enforced, and each terminal state records which limit was hit. Every halt reason
has its own test.

**Safe concurrency.** Workers claim runs under a lease with a monotonic fencing token, and
every state write is a compare-and-set on the run's version. A stalled worker that wakes up
late cannot overwrite the worker that replaced it.

**Replay without re-firing side effects.** Runs are reconstructed from their event log
against recorded responses. Side-effecting tools carry idempotency keys derived from
durable state — never from model output — so a replay does not resend what already went out.

**Interoperable traces.** One module emits the GenAI span tree (`invoke_agent` → `chat` →
`execute_tool`) and its metrics. Point `OTEL_EXPORTER_OTLP_ENDPOINT` anywhere that speaks
OTLP/HTTP:

```bash
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318                          # Jaeger
OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel     # Langfuse
OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006                          # Phoenix
```

## Limitations

The GenAI semantic conventions are still at Development status upstream — nothing in them
is stable, and they moved to their own repository at semconv v1.42.0 in June 2026 with no
tagged release. Every attribute name is confined to `telemetry.py` so one file absorbs the
churn.

The sandbox defaults to `runc`, which shares the host kernel. Genuinely untrusted
multi-tenant code needs `SANDBOX_RUNTIME=runsc` (gVisor). Where no Docker socket is
available, sandboxed tools return a failed `ToolResult` instead of crashing the run.

The event log's hash chain detects corruption and edits that don't recompute hashes. It is
unkeyed and its head is not anchored outside the stream, so it is not proof of authenticity
against an attacker who can already write to Redis — [ADR 0005](docs/adr/0005-unkeyed-event-hash-chain.md)
records why that trade is acceptable while Redis sits inside the trust boundary, and
[THREAT_MODEL.md](THREAT_MODEL.md) has the full picture.

Replay re-executes against an in-memory Redis implementation (`fakeredis`) rather than Redis
itself, so a divergence in Lua semantics between the two would go unnoticed. Unverified, and
tracked.

State lives in a single Redis 8 instance. That is a deliberate trade for operational
simplicity over durability guarantees a workflow engine would give you —
[ADR 0001](docs/adr/0001-redis-over-temporal.md) explains why, and
[0002](docs/adr/0002-no-clickhouse.md), [0003](docs/adr/0003-runc-default-with-runsc-option.md)
and [0004](docs/adr/0004-sse-over-websocket.md) cover the other structural calls.

## Hosted demo

`render.yaml` and `apps/web/vercel.json` deploy the console and API on free tiers with
Upstash Redis. Two accommodations are worth knowing about: Render's free tier has no
background workers, so `RUN_WORKER_IN_PROCESS=1` runs the scheduler as an asyncio task
inside the API and wakes on an in-process event rather than polling Redis (Upstash allows
500k commands a month). And there is no Docker socket, so the hosted demo exercises the
control plane, not the sandbox. Codespaces gets you the real thing.

## Development

```bash
make check      # ruff, mypy, pytest — the gate for every change
make demo       # end-to-end run with the scripted provider
make up         # full stack via docker compose
```

Contributions and conventions are in [CONTRIBUTING.md](CONTRIBUTING.md); the architecture
rules every change follows are in [AGENTS.md](AGENTS.md).

---

### Adding the screenshot

Delete this section once done.

1. `docker compose up -d --build`, then
   `uv run --env-file .env python scripts/dev_token.py`.
2. Open `localhost:3000`, start a run, and capture it mid-execution so the graph has both
   completed and in-flight nodes.
3. Save as `docs/img/console.png` (a GIF of a live run is better if you can manage it),
   then move the image line out of the comment near the top.
