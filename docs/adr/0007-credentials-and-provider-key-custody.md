# ADR 0007: Credentials and Provider Key Custody

- **Status:** Accepted. Decisions 1–4 are implemented; decision 5 is recorded for Phase 3
- **Date:** 2026-12-31
- **Source:** RFC 001, decisions D3 and D5

## Context

The API accepted one credential: a JWT naming an organization and a customer. It suits a person using the console. It does not suit an organization's backend, which acts for all its customers and should not hold `JWT_SECRET`, or an agent, which should reach only its own run.

## Decision

1. **Three credentials, each accepted by its own routes only.**

   | Credential | Held by | Reaches | Lifetime | Routes |
   | --- | --- | --- | --- | --- |
   | Organization API key, `acp_sk_<org_id>_<secret>` | The organization's backend | Every customer of the organization | Until revoked | `/v1/customers/{tenant_id}/runs...` |
   | Console token, JWT with `aud: "acp-console"` | A person using the console | One customer, limited by scopes | Its `exp` | `/v1/runs...` |
   | Run token, JWT with `aud: "acp-run"` | The agent of one run | That run | Creation + `max_wall_clock_s` + 300 s, or until the run ends | `/v1/run` |

2. **Organization keys are random, and only their hash is stored.** The secret is 32 random bytes, so a plain SHA-256 cannot be searched and a slow password hash would only add cost to every request. The record is at `acp:{<org_id>}:api_key:<sha256 of the full key>`. The organization comes from the key, never from the path. Keys are managed by `scripts/org_key.py`, not over HTTP, so no credential can create another.
3. **Audiences separate the two JWTs.** Both are signed with `JWT_SECRET`, so a signature alone does not say what a token is for. `aud` is required and must be exactly one string: a token listing both audiences is rejected. An organization key is not a JWT, and a JWT does not have the key format. Every mix-up returns 401.
4. **A run token is tied to its run record.** Its `jti` is stored in the run's hash when the run is created. A token whose run is missing or whose `jti` differs gets 401; once the run is terminal it gets 409. The `jti` is a separate hash field, not part of `RunState`, so no response contains it.
5. **Provider keys stay on the server (Phase 3, not implemented).** The platform holds the LLM provider keys, makes the calls and never gives a key to the agent, which holds only its run token. An organization may opt in to bring-your-own-key: the caller sends its provider key with the request, and the platform forwards it and never stores it.

## Consequences

- **Positive:** An agent that leaks its run token exposes one run for a limited time, not a customer or a provider account.
- **Positive:** Reading Redis does not reveal a usable organization key.
- **Negative:** The run token is returned once. A create request repeated with the same `Idempotency-Key` returns the run with `run_token: null`, so a caller that lost the first response must create a new run.
- **Negative:** The run token's lifetime starts at creation, so time in the queue uses it up. A run that waits longer than 300 s can outlive its token.
- **Negative:** Revoking an organization key does not stop its runs or their run tokens. Cancel the runs as well.
- **Negative:** Both JWTs share `JWT_SECRET`, so rotating it invalidates both at once.
- **Negative:** Tokens without `aud` stop working. Mint new console tokens when upgrading.

## Alternatives rejected

- **One JWT type with scopes.** A missing scope check would let a run token reach console routes. With audiences, a token of the wrong type fails before any route code runs.
- **Organization keys as long-lived JWTs.** Revoking one needs a lookup on every request anyway, and the organization would hold a token that cannot be told apart from ours by eye or by a secret scanner.
- **Storing provider keys for bring-your-own-key.** It would be easier for callers, but would make Redis a store of other companies' credentials.
