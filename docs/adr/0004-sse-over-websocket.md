# ADR 0004: Server-Sent Events (SSE) Over WebSocket for Live Run Telemetry

- **Status:** Accepted
- **Date:** 2026-11-28

## Context

The Next.js telemetry console needs a live feed of run events (`run.started`, `llm.response`, `tool.call`, `checkpoint.saved`, `run.halted`) with reliable reconnect after transient network drops.

## Decision

Use **Server-Sent Events (SSE)** on `GET /v1/runs/{id}/events?follow=1` backed by Redis Streams (`XREAD`) and standard `Last-Event-ID` resume semantics, rather than WebSockets.

## Consequences

- **Positive:** Native HTTP/1.1 & HTTP/2 compatibility through reverse proxies and free-tier PaaS hosts; built-in cursor resume via `Last-Event-ID` mapped directly to Redis Stream IDs; unidirectional server-to-client flow matches telemetry streaming.
- **Negative:** Client-to-server actions (run creation, cancellation) use separate `POST` endpoints rather than a single bidirectional socket.
