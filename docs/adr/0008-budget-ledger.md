# ADR 0008: Budget Ledger

- **Status:** Accepted. The ledger is implemented; no model call uses it yet
- **Date:** 2027-01-01
- **Source:** RFC 001, Phase 2a

## Context

Hourly quotas count runs and tokens for one customer. They cannot cap money, and they record usage after it happens, so concurrent calls can all pass the check and then overspend together. A limit has to hold at three levels at once: organization, customer and run.

## Decision

1. **Reserve before the call, settle after it.** A reservation holds the most a call can cost. Settling replaces it with the real cost. A call is allowed only if `spent + reserved + amount <= limit` at every level that has a limit.
2. **Money is an integer of micro-dollars** (1 USD = 1,000,000). No float reaches Redis. Conversions use `Decimal` and round up.
3. **Keys**, all built in `keys.py` and all under the organization's hash tag:

   | Key | Type | Content |
   | --- | --- | --- |
   | `acp:{<org_id>}:budget:<yyyy-mm>` | hash | `limit`, `spent`, `reserved` of the organization |
   | `acp:{<org_id>}:t:<tenant_id>:budget:<yyyy-mm>` | hash | the same for the customer |
   | `acp:{<org_id>}:t:<tenant_id>:run:<run_id>:budget` | hash | the same for the run |
   | `acp:{<org_id>}:res:<res_id>` | hash | `amount`, the three budget keys, `expires_at_ms` |
   | `acp:{<org_id>}:res-expiry` | sorted set | `res_id`, scored by `expires_at_ms` |

   A level with no `limit` field is unlimited. Months are UTC. A reservation records its month's keys, so one made before midnight on the 1st settles into the month it was made in.
4. **`reserve` is one Lua script over those five keys.** An existing `res_id` returns its original answer. Otherwise the script checks organization, customer, then run, and returns the first level that refuses without changing anything. If none refuses, it adds the amount to `reserved` at all three levels and writes the reservation and its expiry entry.
5. **`settle` is one Lua script over the same keys.** It moves the amount out of `reserved`, adds the actual cost to `spent`, and deletes the reservation. A missing reservation returns `gone` and changes nothing. The actual cost may exceed the reservation, so `spent` can pass the limit by that one call's difference.
6. **An expired reservation counts until it is swept.** `sweep_expired` settles it at its full amount: the worker died without reporting what it spent, so the ledger assumes the most.
7. **The sweep is a separate Python step, not part of the `reserve` script.** A script must declare every key it touches. The expired reservations, and the budgets of their customers, runs and months, are known only after reading the expiry set, so a sweep inside `reserve` would touch undeclared keys. They share the organization's slot, so Cluster might accept it today, but Redis does not guarantee that. It would also add unbounded work to every model call.
8. **Prices fail closed.** They come from LiteLLM's public list at a pinned commit, stored as integers. A model without a price raises `UnknownModelPriceError`. `ACP_PRICE_OVERRIDES` names a JSON file that adds or replaces models.

## Consequences

- **Positive:** Concurrent calls cannot overspend a limit together, at any level.
- **Positive:** A crashed worker can make a budget look more spent than it is, never less.
- **Negative — a new month starts without limits.** The limit is a field of the month's key, so a month is unlimited until something writes it. Whatever sets limits must do so before the month starts.
- **Negative — a `res_id` must name one call, and must not be reused.** A second call with the same id gets the first call's answer and reserves nothing. After settling, the id is forgotten, so a late retry of `reserve` holds money again until it is settled or swept.
- **Negative:** A call that outlives its reservation is settled at the reserved amount. If it cost more, the difference is not recorded, so the time limit must exceed the longest call.
- **Negative:** If nothing runs the sweep, expired reservations hold their money forever. Nothing schedules it yet.
- **Negative:** Budget hashes do not expire. One is kept per month for each organization and customer, and one per run.
- **Negative:** A price is one input and one output rate per token. Long-context tiers, cache reads and writes, audio and per-request fees are not modelled, so calls that use them are priced wrongly.

Ledger writes do not touch `RunState`, so they carry no version or fence token. The `res_id` makes them safe to repeat while the reservation exists.

## Alternatives rejected

- **Check, call, then add the cost.** Concurrent calls all pass the check before any of them records its cost.
- **Give the reservation a Redis TTL.** It would vanish without releasing `reserved`, and the amount would be lost.
- **Release expired reservations at zero.** A worker that crashes after each call would spend without limit.
- **Floats, or `INCRBYFLOAT`.** Rounding errors add up, and the limit check would depend on them.
