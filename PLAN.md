# Build plan — v2 (vertical slice first)

> This file replaces the 14-step plan that lived in a Copilot chat and was lost.
> **The plan lives in the repo from now on.** Any agent (Claude Code, Antigravity,
> Copilot) reads `AGENTS.md` → this file → picks the lowest unchecked step.

## What this project is (repositioned)

A **multi-tenant agent runtime (control plane)** with a built-in telemetry console.
It owns run lifecycle, per-tenant isolation, budget enforcement, leases, checkpoints,
deterministic replay and sandboxed tool execution — and it **exports OpenTelemetry
GenAI spans**, so it plugs into Jaeger / Langfuse / Phoenix instead of competing with them.

Non-goal: being another LLM tracing UI. That market is saturated (Langfuse MIT,
Phoenix ELv2, Opik Apache-2.0). The defensible value here is the *execution* side:
tenancy, fencing, budgets, halt semantics, replay, sandbox.

## Where we are (verified 2026-11-25)

| Area | State |
| --- | --- |
| Monorepo (uv workspace, 5 packages) | done |
| `packages/contracts` (Pydantic v2 + JSON Schema export) | done |
| `docker-compose` (redis 8, api, worker, web, jaeger) — digest-pinned, non-root | done |
| `apps/api` | `GET /healthz` only |
| `apps/worker` | pings Redis, logs one line, sleeps forever |
| `apps/worker/src/worker/llm/` | done — `LLMClient`, `ScriptedLLM`, `AnthropicLLM`, `OpenAILLM` (with tests) |
| `apps/sandbox` | `def main(): return` |
| `apps/web` | one `<h1>Agent Console</h1>` |
| CI | done — `.github/workflows/ci.yml` (ruff, mypy, pytest, schema check, web build, compose smoke) |
| OTel | **none** — Jaeger runs, nothing emits to it |
| Auth / tenancy / run CRUD / SSE / agent loop / quotas | **none** |

Nothing can execute a run yet. Priority is one honest end-to-end slice, then depth.

## Definition of done (every step, no exceptions)

1. Acceptance criteria restated in the PR body, tests written **first**.
2. `uv run pytest -q` green. Never weaken or delete an existing test.
3. `uv run ruff check . && uv run ruff format --check .` clean.
4. `uv run mypy packages apps --ignore-missing-imports` clean.
5. `docker compose up -d --build` → all services healthy.
6. CI green on the branch.
7. No new dependency without one line in `CONTRIBUTING.md` saying why.
8. Branch per step: `step-NN-slug`. Squash-merge to `main`.

---

## Day 0 — stop the bleeding (2–3 h)

### S3 — CI, plan-in-repo, working test command
- [x] `.github/workflows/ci.yml`: ruff → mypy → pytest → `pnpm build` → `docker compose build` + healthz smoke. Public repo = free standard runners.
- [x] `PLAN.md` (this file) + `AGENTS.md` committed; `CLAUDE.md` and `.github/copilot-instructions.md` reduced to `@AGENTS.md` includes so all three agents share one context.
- [x] Fix `make test` — it currently runs only `apps/api/tests`, silently skipping contracts, worker and root hygiene tests. Add `make check` = ruff + mypy + pytest.
- [x] Add `tests/test_plan_steps.py`: asserts `PLAN.md` exists and every `## S` step has acceptance criteria. (Cheap, but it makes the plan a build artifact.)

**Accept:** green CI badge in `README.md`; `make check` runs everything.

---

## Day 1 — the spine: tenancy, run CRUD, event log

### S4 — Redis keyspace, in exactly one place
- [x] `packages/contracts/src/contracts/keys.py` (or `apps/api/.../keys.py` if contracts must stay dependency-free): the **only** module that builds Redis keys.
- [x] Keys: `t:{tenant}:run:{run_id}` (hash), `:events` (stream), `t:{tenant}:queue` (stream), `t:{tenant}:lease:{run_id}`, `t:{tenant}:quota:{window}`, `t:{tenant}:idem:{key}`.
- [x] Test: every public key function, over a generated set of tenant ids, starts with `t:{tenant_id}:`. Test: a `tenant_id` that could escape the prefix is rejected by `SafeId` (already enforced in `_types.py`).

> Changed by RFC 001 (D1, D2): keys are now `acp:{<org_id>}:t:<tenant_id>:...`, because tenant names are unique only inside an organization. See ADR 0006.

**Accept:** `grep -rn '"t:' --include=*.py` matches only `keys.py` and its test.

### S5 — auth + tenant context
- [x] JWT HS256 (`JWT_SECRET` already in `.env.example`) → `TenantContext(tenant_id, scopes)` FastAPI dependency.
- [x] `scripts/dev_token.py` mints tokens for 3 demo tenants (needed by the console and the demo).
- [x] Tests: no token → 401; bad signature → 401; expired → 401; missing scope → 403.
- [x] **Cross-tenant read returns 404, not 403** — a 403 leaks existence. One test per route.

**Accept:** auth/scope tests pass and every route returns 404 on cross-tenant reads.

### S6 — run CRUD with optimistic concurrency
- [x] `POST /v1/runs` (honours `Idempotency-Key`; replaying a key returns the original run, never a second one), `GET /v1/runs/{id}`, `GET /v1/runs?cursor=`, `POST /v1/runs/{id}/cancel`.
- [x] Every `RunState` write is a compare-and-set on `version` (Lua script or `WATCH/MULTI`); a stale write fails loudly.
- [x] Tests: concurrent cancel + step write — exactly one wins, `version` increments once, no lost update.

**Accept:** CRUD, idempotency, and concurrent CAS tests pass with zero lost updates.

### S7 — event log + resumable SSE
- [x] `XADD` to `t:{t}:run:{id}:events`, monotonic `seq` per run (matches the existing `Event.seq`).
- [x] `GET /v1/runs/{id}/events?after_seq=` (paged) and `GET /v1/runs/{id}/stream` (SSE).
- [x] SSE sets `id:` to `seq` and honours `Last-Event-ID` → resumes from `XRANGE (seq+1`. Blocking `XREAD` with a long block, **never** a tight poll loop (Upstash free tier = 500k commands/month).
- [x] Tests: kill the stream after event 3, reconnect with `Last-Event-ID: 3`, receive 4..N with no gap and no duplicate.

**Accept (Day 1):** create a run → `run.queued` event → watch it over SSE → reconnect mid-stream losslessly.

---

## Day 2 — the agent loop and its budgets

### S8 — lease + fencing token
- [x] Worker claims a run with `SET lease NX PX`, and takes a **monotonically increasing fence token** (`INCR t:{t}:fence:{run_id}`).
- [x] Every state write carries the fence; the CAS script rejects any write whose fence is below the stored one (Chubby-style sequencer — a lease alone does not stop a stalled worker from writing).
- [x] Heartbeat renews the lease; expiry makes the run claimable again.
- [x] Tests: two workers race → one claims; the loser's writes are rejected even after its lease expires and it wakes up.

**Accept:** racing-worker and stale-fence rejection tests pass.

### S9 — provider abstraction (`GeminiProvider` alongside `ScriptedLLM`)
- [x] Add a `GeminiProvider` (Flash-Lite default) implementing the existing `LLMClient` protocol alongside `AnthropicLLM`/`OpenAILLM` behind `LLM_PROVIDER=`; `ScriptedLLM` already serves the role `PLAN.md` called `FakeProvider` — no rename needed. Keys live in the worker only — never in the sandbox.
- [x] Tests: provider contract suite runs against `ScriptedLLM`; Gemini tests are `@pytest.mark.skipif(no key)`.

**Accept:** `get_llm_client` selects `GeminiProvider` for `LLM_PROVIDER=gemini` and contract tests pass against `ScriptedLLM`.

### S10 — the loop and every halt reason
- [x] Step loop emitting all 13 existing `EventType` values: `run.started`, `step.started`, `llm.request`, `llm.response`, `tool.call`, `tool.result`, `tool.error`, `checkpoint.saved`, then one terminal event.
- [x] Implement every `HaltReason` already declared in `enums.py`: `max_steps`, `max_wall_clock`, `max_tokens`, `loop_detected` (sliding window of `loop_window`, trip at `loop_repeat_threshold` — both already in `RunConfig`), `cancelled`, `error`.
- [x] Checkpoint `RunState` + message history every step; resume from checkpoint after a simulated worker kill.
- [x] Tests: **one test per halt reason**, each asserting the terminal event and `halt_reason`. Test: SIGKILL the worker mid-run, a new worker resumes from the last checkpoint without repeating a side effect.

**Accept:** all 6 halt-reason tests and mid-run SIGKILL checkpoint-resume test pass.

### S11 — tools, with idempotency on the side-effecting ones
- [x] 3 tools implementing the existing `Tool` protocol: `calculator` (pure), `http_get` (pure-ish, host allowlist, no SSRF to link-local/metadata ranges), `write_file` (side-effecting, sandboxed).
- [x] Idempotency key for side-effecting tools derived from `(run_id, step, tool_name, sha256(args))` — **never** from anything the model generated. `Tool.side_effecting` already exists in the protocol; honour it.
  - Note: `idempotency_key()` takes a sha256 hexdigest — compute it in the tool layer, see its docstring.
- [x] Tests: replaying a step does not repeat the side effect; `extra="forbid"` rejects a hallucinated argument.

**Accept (Day 2):** `make demo` runs a real multi-step run with FakeProvider, exercises all 13 event types, and every halt reason is reachable by a test.

---

## Day 3 — sandbox and OpenTelemetry

### S12 — sandbox runner, honestly scoped
- [x] `docker run --rm --network none --read-only --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges --pids-limit 64 --memory 256m --cpus 0.5 --tmpfs /tmp:size=16m,noexec` + wall-clock timeout + output byte cap.
- [x] `SANDBOX_RUNTIME=runc|runsc` — gVisor (`runsc`) documented as the stronger boundary for genuinely untrusted code; plain `runc` is the floor, not a strong boundary.
- [x] Graceful degrade: no Docker socket → sandbox tools return a typed `ToolResult(ok=False)`, the run still completes. The hosted demo has no Docker socket.
- [x] `THREAT_MODEL.md`: what the boundary stops, what it does not (shared kernel on `runc`), why no secrets are mounted, egress policy.
- [x] Tests: network denied; root filesystem write denied; fork bomb killed by `--pids-limit`; infinite loop killed by timeout; output truncated.

**Accept:** all 5 sandbox isolation tests pass and no-Docker-socket degrades to `ToolResult(ok=False)`.

### S13 — OTel GenAI span tree
- [x] One `telemetry.py`. Span tree per run: `invoke_agent {agent}` (root) → `chat {model}` per LLM call → `execute_tool {name}` per tool call.
- [x] `gen_ai.*` attributes + `tenant_id`, `run_id`, and `error.type` (the one Stable attribute in play — it lives in the core conventions, not the GenAI ones).
- [x] Metrics: `gen_ai.invoke_agent.duration`, `.inference_calls`, `.tool_calls`.
- [x] **Pin the convention snapshot and say so in the README.** As of Nov 2026 the GenAI conventions moved to `open-telemetry/semantic-conventions-genai` (June 2026, semconv v1.42.0), still carry Development status, and have no tagged release — so attribute names are a moving target. Keep every name in `telemetry.py` so one file absorbs the churn.
- [x] OTLP → the Jaeger already in compose; README shows pointing `OTEL_EXPORTER_OTLP_ENDPOINT` at Langfuse or Phoenix instead.
- [x] Tests: `InMemorySpanExporter` asserts span names, nesting and required attributes for one full run.

**Accept:** `InMemorySpanExporter` test passes and spans export to Jaeger via OTLP.

---

## Day 4 — the console

### S14 — Next.js telemetry console
- [x] Types generated from the exported JSON Schemas (`packages/contracts/schemas/*.json` → `json-schema-to-typescript`), wired into CI so **web types can never drift from the Python contracts**. This is the detail that makes the monorepo worth having.
- [x] Tenant switcher (dev tokens from S5), run list, run detail.
- [x] Live event feed over SSE with reconnect (reuses `Last-Event-ID`).
- [x] `@xyflow/react` graph of the run: nodes = steps / LLM calls / tool calls, edges = causality, colour = status. Already a declared dependency — use it.
- [x] Budget gauges: steps / tokens / wall-clock against `RunConfig`; halt-reason banner; deep link to the Jaeger trace.
- [x] Tests: Playwright (or a route-level test) — create a run, watch the graph grow, see the halt.

**Accept:** generated types match contracts in CI, `pnpm build` passes, and console E2E test passes.

---

## Day 5 — quotas, isolation proof, docs, deploy

### S15 — per-tenant quotas and fairness
- [x] Token + runs-per-hour counters per tenant; `429` with `Retry-After` when over.
- [x] Per-tenant queues with round-robin claim so one noisy tenant cannot starve another.
- [x] **Headline test:** 3 tenants × N concurrent runs; assert zero cross-tenant event leakage, quota enforced per tenant, fair scheduling.

**Accept:** 3-tenant concurrency test passes with zero leakage, `429` + `Retry-After` enforced, and fair scheduling.

### S16 — docs and the demo
- [x] `README.md` rewrite: what/why, architecture diagram, 60-second quickstart, asciinema or GIF of a live run, OTel interop section, honest limits section.
- [x] `docs/adr/`: Redis over Temporal; no ClickHouse; `runc` default with `runsc` option; SSE over WebSocket.
- [x] `SECURITY.md`, `CONTRIBUTING.md`, issue/PR templates, `v0.1.0` release.

**Accept:** README, ADRs, security/contributing docs, and templates are committed and `v0.1.0` is tagged.

### S17 — free-tier deploy
- [x] Web → Vercel free.
- [x] API → Render free web service (512 MB, sleeps after 15 min idle). Render's free tier has **no background workers**, so ship `RUN_WORKER_IN_PROCESS=1` to run the worker as an asyncio task inside the API process for the hosted demo only.
- [x] Redis → Upstash free (256 MB, 500k commands/month). Budget commands: blocking `XREAD`, no polling, short retention on demo runs.
- [x] Demo runs with `LLM_PROVIDER=fake` and no Docker socket; README says so plainly rather than pretending the hosted demo is the full stack.
- [x] `.devcontainer/` + "open in Codespaces" badge so a reviewer gets the real `docker compose` stack in one click.

**Accept:** hosted Vercel + Render + Upstash demo executes a live run and `.devcontainer/` opens the compose stack.

---

## Day 6–7 — buffer, then the differentiator

Use the buffer first. If Days 0–5 landed clean, build **deterministic replay**:

### S18 — replay
- [x] `POST /v1/runs/{id}/replay`: rebuild a run from its event log against a recorded-response provider; assert an identical trajectory (same tool calls, same order, same halt).
- [x] Side-effecting tools are **not** re-fired on replay; the operation log is consulted instead (a rollback that replays an already-fired effect is its own failure class).
- [x] Test: replay of a recorded run is byte-identical in trajectory; a tampered event log fails the replay check.

**Accept:** replay produces a byte-identical trajectory without re-firing side effects, and tampered logs fail.

This is the feature no competing OSS console has, and it falls out almost free once S7 + S10 + S11 exist.

**Follow-up (not scheduled):** export the event payload models in `contracts/payloads.py` to JSON Schema. S14 generates the console's TypeScript from those schemas, so it currently has no typed knowledge of event payloads.

---

## Cut list — explicitly not in this sprint

Multi-region, Postgres/ClickHouse persistence, RBAC beyond tenant scoping, prompt
management, LLM-as-judge evals, a billing system, Kubernetes manifests, Temporal.
Each gets a GitHub issue labelled `post-v0.1`, not a half-implementation.

## Risks and the mitigation that is already in the plan

| Risk | Mitigation |
| --- | --- |
| Scope — 14 steps in a week | vertical slice by Day 2; cut list above is binding |
| Gemini free tier ≈ 20 req/day on Flash | `FakeProvider` is the default, not an afterthought (S9) |
| Upstash free = 500k commands/month | blocking `XREAD`, no polling (S7) |
| Render free: no background worker, sleeps | in-process worker flag for the demo only (S17) |
| No Docker socket on free hosts | sandbox degrades to a typed failure (S12) |
| OTel GenAI conventions unstable (0 stable, no tagged release) | all names in one module, snapshot pinned in README (S13) |
| Agent writes fight each other | one branch per step, one agent per branch |
