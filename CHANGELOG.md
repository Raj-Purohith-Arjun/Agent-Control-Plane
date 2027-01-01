# Changelog

## Unreleased

### Breaking

- **Flush development data when upgrading** (`docker compose exec redis redis-cli FLUSHDB`). Every Redis key is now `acp:{<org_id>}:t:<tenant_id>:...`, and `RunState` and `Lease` require `org_id`. There is no migration: runs stored by earlier versions are no longer found.
- Tokens need an `org_id` claim. One without it, or with an invalid one, gets 401, so mint new dev tokens. The demo tenants are in the organization `demo`.
- Console tokens need `aud: "acp-console"`. Tokens minted before this change get 401, so mint new ones.
- The API refuses to start, and `scripts/dev_token.py` exits with an error, when `JWT_SECRET` is shorter than 32 bytes (RFC 7518 section 3.2).
- `/api/dev-tokens` returns 404 unless `ENABLE_DEV_TOKENS=1` and `NODE_ENV` is not `production`. A hosted console no longer mints tokens; paste one into the token field.
- Compose publishes every port on `127.0.0.1` only, so the stack is no longer reachable from other machines.
- `docker-compose.yml` no longer supplies a default `JWT_SECRET`. Compose commands fail until it is set in `.env` or the environment.
- `max_wall_clock_s` is at most 86400 (one day), which also bounds how long a run token lives. A larger value gets 422, and a stored run with a larger value can no longer be read.

### Added

- Organization API keys, managed with `scripts/org_key.py create|list|revoke --org <id>`. A key works for every customer of its organization on the new `/v1/customers/{tenant_id}/runs` routes: create, list, read and cancel.
- Run tokens: a run created with an organization key comes with a `run_token`, returned once, that reads that run at `GET /v1/run` until the run ends or the token expires.
- Budget ledger in the worker: reserves and settles micro-dollars against organization, customer and run limits, with model prices from LiteLLM (ADR 0008). No model call uses it yet, so no budget is enforced.
- Organizations: a level above tenants, so two organizations can use the same tenant name. Runs, worker log lines, spans and metrics include `org_id`.
- Runs whose worker died are re-queued automatically once the lease expires, and another worker resumes from the last checkpoint. A run is taken over at most three times, then fails with `error`. Runs that were already stalled before upgrading are not picked up.

### Changed

- Compose passes the LLM provider, model and API keys from `.env` to the worker, keeps the console's packages in Docker volumes, and starts the API and worker once Redis is healthy.
- A side-effecting tool is marked as started before it runs. If a worker dies before recording the outcome, the run fails with `error` instead of repeating it. Failed side effects are recorded too.
- An `Idempotency-Key` is separate for console tokens and organization keys: the same value from both creates two runs.
- A resumed step reuses the model's recorded answer instead of asking again.

### Fixed

- A malformed key in Redis that matches a queue scan is skipped. It used to stop the worker for every tenant.
- A run gets exactly one final event, and nothing is logged after it. Cancelling a run that already finished returns 409 and changes nothing; cancelling twice returns the cancelled run.
- A cancel during a model call, or while a stalled run is being recovered, no longer stops the worker. If the API dies after saving a cancel, a worker adds the missing event once the run has been claimed.
- Workers renew their lease while a step is running, not only between steps, and each worker process has its own ID.
- A worker that loses a run, to another worker or to a cancel, moves on to the next run instead of exiting.
- With the scripted provider, every run gets the whole script. A worker used to share one script across all its runs, so every run after the first failed with `error`.
- The console's run graph no longer loses nodes and edges when events arrive quickly or you switch runs, and fit view shows the whole run. Each event rebuilt the nodes without a size, and React Flow hides a node until it is measured.

## v0.2.0 — 2026-11-30

### Breaking

- `run.cancelled` now requires `halt_reason`. Runs cancelled by a v0.1.0 API recorded an empty payload, so they fail replay verification with 409.
  - Cancelled runs recorded by v0.2.0 pass this payload check, but replaying a cancelled run still returns 409: replay does not re-issue the cancel, so the trajectory diverges.

### Added

- Deterministic replay: `POST /v1/runs/{id}/replay` verifies the event log, re-executes the run against recorded LLM responses and does not re-fire side-effecting tools.
- Event payload validation at the verification boundary: a payload that does not match its event type returns 409.
- Free-tier deploy, in-process worker and devcontainer (S17).
- ADR 0005 and a `THREAT_MODEL.md` section on what the event-log hash chain does and does not detect. The chain is unkeyed and unanchored.

### Changed

- The event hash has a single definition in `packages/contracts` (`compute_event_hash`, `GENESIS_HASH`), used by both the API and the worker.
- `StopReason` is defined in `contracts`; it is still importable from `worker.llm`.
- `fakeredis[lua]` is now a runtime dependency of the worker (and so of the API): replay runs against it.

### Fixed

- A tool raising an exception with an empty message now emits `tool.error` instead of crashing the run loop.
- Replay returns 409 instead of failing unhandled on malformed events, including a missing or invalid `ts`, invalid payload values and payloads nested too deeply to decode.
