# ADR 0005: Unkeyed Event-Log Hash Chain

- **Status:** Accepted
- **Date:** 2026-11-30

## Context

Replay verifies a SHA-256 chain over `(seq, type, canonical payload, prev_hash)` in each run's Redis event stream. The hash is unkeyed and the head hash is stored only in the stream, so anyone with Redis write access can rewrite the stream or truncate its tail and produce a valid chain.

## Decision

Keep the unkeyed, unanchored chain while Redis is **inside the trust boundary**. An attacker with Redis write access already controls `RunState`, leases and quotas, so authenticating the event log alone would not stop them from controlling runs.

The chain is a consistency check, not an authenticity proof.

## Consequences

- **Positive:** No key to provision, rotate or leak; any component that can read the stream can verify it.
- **Negative:** The log cannot serve as evidence against someone who can write to Redis. `ts`, `run_id` and `tenant_id` are outside the hash.

## Upgrade path

Revisit if Redis leaves the trust boundary (for example shared or third-party-operated Redis, or logs used for audit). Replace the hash with **HMAC-SHA-256 under a worker-held key** that is never stored in Redis. That change also has to settle:

- The API appends `run.queued` and `run.cancelled` and serves replay, so it needs the key or a signing and verification path through the worker.
- An HMAC chain still verifies after tail truncation. Detecting that needs a signed head or length anchored outside the stream, protected against rollback.
- Existing streams would need a version marker or a migration.
