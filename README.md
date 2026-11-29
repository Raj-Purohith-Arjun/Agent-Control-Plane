# multi-tenant-_agent_platform_telemetry_console

[![ci](https://github.com/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console/actions/workflows/ci.yml/badge.svg)](https://github.com/Raj-Purohith-Arjun/multi-tenant-_agent_platform_telemetry_console/actions/workflows/ci.yml)

## Dependency choices
- `fastapi`/`uvicorn`: async API server for `apps/api`.
- `redis`: async Redis client for API and worker health/readiness checks.
- `pydantic`: strict schema/config models (`extra="forbid"`).
- `pytest`, `pytest-asyncio`, `httpx`: async endpoint testing without a live Redis instance.
- `ruff`: lightweight formatter for `make fmt`.
- `anthropic`, `openai` (worker only): official LLM SDKs. They give typed responses (`Message`, `ChatCompletion`) and default retries, and accept an injected `http_client`, so tests run offline against `MockTransport`. The `openai` client also talks to Ollama through its OpenAI-compatible `base_url`.
- `pyjwt` (api only): HS256 JWT minting and verification; hand-rolled token parsing is where subtle bugs become security bugs.
- `fakeredis[lua]` (dev only): in-memory async Redis with Lua scripting so CAS and stream tests run in CI without a live Redis container.
- `httpx` (worker runtime): async REST transport for `GeminiProvider` (`generateContent` endpoint) without adding a heavy Google SDK dependency.
- `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http` (worker only): GenAI span tree and metrics exported over OTLP/HTTP (`4318`) without native `grpcio` bloat.
- `json-schema-to-typescript`, `vitest`, `@vitejs/plugin-react`, `@testing-library/react`, `jsdom` (web dev only): deterministic TypeScript contract generation from Python JSON Schemas and fast offline React/console tests in CI.

## OpenTelemetry GenAI Interoperability

The worker emits OTel GenAI spans (`invoke_agent`, `chat`, `execute_tool`) and metrics (`gen_ai.invoke_agent.duration`, `.inference_calls`, `.tool_calls`) from a single module ([`telemetry.py`](apps/worker/src/worker/telemetry.py)).

- **Pinned convention snapshot:** `open-telemetry/semantic-conventions-genai` (`semconv v1.42.0`, June 2026, **Development** status — no tagged stable release yet; `error.type` comes from core stable conventions). All attribute and metric names live in `telemetry.py` so one file absorbs upstream churn.
- **Backends:** `docker-compose.yml` points `OTEL_EXPORTER_OTLP_ENDPOINT` at Jaeger (`http://jaeger:4318`). To export to another OTLP/HTTP backend instead:
  - **Jaeger (local):** `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318`
  - **Langfuse:** `OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel` (with `OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic ..."`)
  - **Arize Phoenix:** `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006`
