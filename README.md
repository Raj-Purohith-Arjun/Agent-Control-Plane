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
