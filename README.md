# Agent Control Plane

Run LLM agents for multiple tenants on one Redis, with hard isolation, enforced budgets,
and a live console showing every step.

[![website](https://img.shields.io/badge/website-live-62dd8c)](https://raj-purohith-arjun.github.io/portfolio/agent-control-plane/)
[![ci](https://github.com/Raj-Purohith-Arjun/Agent-Control-Plane/actions/workflows/ci.yml/badge.svg)](https://github.com/Raj-Purohith-Arjun/Agent-Control-Plane/actions/workflows/ci.yml)
[![license](https://img.shields.io/github/license/Raj-Purohith-Arjun/Agent-Control-Plane)](LICENSE)
![python](https://img.shields.io/badge/python-3.12-blue)
[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/Raj-Purohith-Arjun/Agent-Control-Plane)

Most agent observability tools record what an agent did. This one runs it. The API owns
run lifecycle, tenant isolation and quotas; the worker owns the agent loop, leases and
checkpoints. A separate sandbox package runs untrusted code in containers; the worker does
not call it yet. Telemetry is emitted as OpenTelemetry GenAI spans, so traces land in
Jaeger, Langfuse or Phoenix rather than in a format only this project understands.

![The agent console after three runs: the run list, the run graph, step, token and time budgets, and the event feed](docs/img/console.png)

## Quickstart

No API keys and no Docker. The first install needs a network connection to download
packages; after that the demo runs offline. The default provider is a deterministic
scripted LLM, so a full multi-step run needs no model:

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

To call the API from your own backend, create an organization key. It works for every customer
of that organization, and each run it creates comes with a token that can read only that run:

```bash
export REDIS_URL=redis://localhost:6379/0
KEY=$(uv run python scripts/org_key.py create --org demo)   # printed once; list and revoke need --org too
curl -X POST localhost:8000/v1/customers/acme/runs -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"prompt": "hello"}'   # the response has run_token
curl localhost:8000/v1/run -H "Authorization: Bearer <run_token>"   # 409 once the run has ended
```

## How it works

```mermaid
flowchart LR
  Web["apps/web — Next.js console"] -->|REST + SSE| API["apps/api — FastAPI"]
  API -->|"Lua CAS + Streams"| Redis[("Redis 8")]
  Redis -->|"round-robin claim + lease fence"| Worker["apps/worker — AgentRunner"]
  Worker -->|"OTLP/HTTP :4318"| OTel["Jaeger / Langfuse / Phoenix"]
  Sandbox["apps/sandbox — Docker<br/>separate package, not called yet"]
```

| Package | Responsibility |
| --- | --- |
| `packages/contracts` | Pydantic v2 models (`extra="forbid"`), the only module that builds Redis keys, and JSON Schemas that generate the console's TypeScript types |
| `apps/api` | Console tokens, organization keys and run tokens, run CRUD, idempotency, hourly quotas, resumable SSE |
| `apps/worker` | Agent loop, leases, checkpoints, budget halts, tool execution, OTel spans |
| `apps/sandbox` | Throwaway containers for untrusted code. Separate package, not yet called by the worker |
| `apps/web` | Run list, live event feed, run graph, budget gauges |

## What it guarantees

**Tenant isolation.** An organization has customers (`tenant_id`), and customers have runs. Every
Redis key is built in one module as `acp:{<org_id>}:t:<tenant_id>:...`; a test greps the codebase
to keep it that way. Only an organization's API key records have no tenant. The organization always
comes from the credential, never from the request. Reading another tenant's or
organization's run returns 404, not 403, so existence does not leak. Three organizations using the
same three tenant names concurrently is a test, not a claim. The braces are a Redis Cluster hash
tag, which puts each organization on one shard —
[ADR 0006](docs/adr/0006-organization-level-and-hash-tagged-keyspace.md) covers that trade-off.

**Budgets that actually stop a run.** Steps, wall-clock, tokens and repeated-action loops
are each enforced, and each terminal state records which limit was hit. Every halt reason
has its own test.

**Safe concurrency.** Workers claim runs under a lease with a monotonic fencing token, and
every state write is a compare-and-set on the run's version. If another worker has since
claimed the run, a stalled worker that wakes up late cannot overwrite its run state or
checkpoints. The event log is not fenced, so a late worker can still append events.

**Automatic takeover.** A worker renews its lease while it works. If it dies, the lease expires
within 30 seconds, an idle worker puts the run back on its tenant's queue, and one worker
resumes it from the last checkpoint. That needs another worker, or a restarted one. A run is
taken over at most three times, then fails with `error`. A side-effecting tool is marked as
started before it runs, and a resumed step reuses the model's recorded answer, so a takeover
does not repeat a side effect. If a worker dies after starting one and before recording the
outcome, nobody can tell whether it happened, so the run fails rather than risk doing it twice.

**Replay without re-firing side effects.** Runs are reconstructed from their event log
against recorded responses. Side-effecting tools return their recorded result during
a replay instead of running again. In live runs their results, including failures, are cached for 24
hours under a SHA-256 of the run id, step, tool name and canonical JSON arguments, so a
retried step does not repeat them. The model chooses the tool and arguments, so a retry that
asks for something different gets a different key. The model's call id is not part of it.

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

A run that was taken over in the middle of a step has that step's start in its event log twice,
so replaying it returns 409. `write_file` writes to the worker's own disk
(`WORKER_WORKSPACE`), so files written before a takeover stay on the old worker unless the
workers share that directory.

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
control plane only. Codespaces can run the full Compose stack.

The hosted console does not hand out tokens. `/api/dev-tokens` answers only when
`ENABLE_DEV_TOKENS=1` and `NODE_ENV` is not `production`, and returns 404 otherwise; Compose
sets the flag for local development. Leave it unset on any deployment, and paste a token into
the console's token field instead. `scripts/dev_token.py` mints one when run with the
deployment's `JWT_SECRET`.

Compose publishes every port on `127.0.0.1` only, so nothing is reachable from your network.

## Development

```bash
make check      # ruff, mypy, pytest — the gate for every change
make demo       # end-to-end run with the scripted provider
make up         # full stack via docker compose
```

Contributions and conventions are in [CONTRIBUTING.md](CONTRIBUTING.md); the architecture
rules every change follows are in [AGENTS.md](AGENTS.md).
