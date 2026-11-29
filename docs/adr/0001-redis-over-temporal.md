# ADR 0001: Redis 8 Over Temporal for Run State, Leases, and Queues

- **Status:** Accepted
- **Date:** 2026-11-28

## Context

The control plane needs durable run state with optimistic concurrency, worker leases with fencing tokens, per-tenant run queues, hourly quota counters, idempotency records, and append-only event streams.

## Decision

Use **Redis 8** (with Lua scripts for atomic compare-and-set, lease fencing, idempotent run creation, and quota checks) instead of Temporal.

## Consequences

- **Positive:** Single lightweight stateful dependency (`redis:8-alpine` locally, Upstash free tier for hosted demos); sub-millisecond Lua CAS and `XADD`/`XREAD` streams; zero JVM/Cassandra/Postgres operational footprint.
- **Negative:** No built-in long-term workflow history UI or multi-year archival out of the box; workers must explicitly implement checkpointing, lease renewal, and fair round-robin queue polling (`apps/worker/src/worker/scheduler.py`).
- **Guardrail:** Every Redis key is constructed in `packages/contracts/src/contracts/keys.py` with a `t:{tenant_id}:` prefix validated by `SafeId`.
