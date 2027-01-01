# ADR 0006: Organization Level and Hash-Tagged Keyspace

- **Status:** Accepted
- **Date:** 2026-12-31
- **Source:** RFC 001, decisions D1 and D2

## Context

The platform had two levels, tenant and run. An organization that serves several customers had no representation, so two organizations could not both have a customer called `acme`.

Keys started with `t:{tenant_id}:` and had no Redis Cluster hash tag. Claiming, fencing, run creation and re-queueing are Lua scripts that touch several keys at once. Redis Cluster rejects such a script with `CROSSSLOT` unless all its keys hash to one slot.

## Decision

1. **Three levels: organization → customer → run.** `tenant_id` stays the isolation unit and means the end customer. `org_id` is a new `SafeId`. A tenant name is unique only inside its organization.
2. **Every key is `acp:{<org_id>}:t:<tenant_id>:...`**, built only in `keys.py`. The braces are literal: they are the hash tag, so Redis Cluster hashes only the `org_id`. Scan patterns are `acp:{*}:t:*:...`.
3. **`org_id` comes only from a required JWT claim.** A token without a valid one gets the same 401 as a bad signature. No request body, path or query parameter can set it.
4. **`RunState` and `Lease` require `org_id`.** Stored data from v0.2 cannot be read and there is no migration; development data must be flushed.

`SafeId` allows neither braces nor colons, so an `org_id` cannot close the tag early or add a key segment.

## Consequences

- **Positive:** All of an organization's keys share one slot, so any script over them is legal on Redis Cluster, including one that spans its customers.
- **Positive:** Reading the same tenant and run name from another organization addresses a different key, so it returns 404 without a separate check.
- **Negative — one shard per organization:** An organization cannot be spread over several shards. Its memory and throughput are capped by one shard, a large one can crowd the others on that shard, and losing the shard takes its organizations down whole. Adding shards helps only when there are many organizations.
- **Not done here:** The clients still connect to a single Redis. Running on Cluster also needs a cluster client and a queue scan that visits every primary, and has not been tested.

## Alternatives rejected

- **Per-tenant tags** (`{<org_id>:<tenant_id>}`). These spread a large organization over many shards, and every script today touches one tenant only, so they would work now. But nothing could then act atomically across an organization's customers, such as an organization-wide limit, and changing the tag later means rewriting every key.
- **No Cluster support** (an `org_id` prefix without a tag). Simpler keys, but every multi-key script would fail on Cluster, and adding the tag later is the same rewrite. The tag costs two bytes per key now.

## Upgrade path

If one organization outgrows a shard, give it a dedicated Redis, or move to per-tenant tags and replace any organization-wide script with a reservation per tenant. Either one needs a key migration.
