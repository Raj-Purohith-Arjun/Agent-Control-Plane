# ADR 0002: No ClickHouse in the Core Stack

- **Status:** Accepted
- **Date:** 2026-11-28

## Context

Many LLM observability platforms bundle ClickHouse (and Kafka) to store high-volume trace spans and metrics alongside operational run state.

## Decision

Do **not** embed ClickHouse in this platform. Store active run state, checkpoints, and event streams in Redis 8, and export OpenTelemetry GenAI spans and metrics over OTLP/HTTP (`4318`) to whatever telemetry backend the operator prefers (Jaeger locally, or Langfuse / Arize Phoenix in production).

## Consequences

- **Positive:** Eliminates multi-GB analytical storage and schema migrations from the control plane; keeps `docker compose up` fast on a laptop; avoids locking users into a proprietary trace store.
- **Negative:** Historical cross-run SQL analytics and long-term retention depend on the external OTel backend rather than built-in queries.
