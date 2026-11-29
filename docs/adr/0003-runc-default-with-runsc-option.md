# ADR 0003: `runc` Default With `runsc` (gVisor) Option for Sandboxed Tools

- **Status:** Accepted
- **Date:** 2026-11-28

## Context

`apps/sandbox` executes untrusted Python code requested by agent tool calls. Strong kernel isolation requires gVisor (`runsc`) or microVMs, but `runsc` is not installed by default on developer laptops or standard GitHub Actions runners.

## Decision

Default `SANDBOX_RUNTIME` to `runc` with strict container hardening (`--network none`, `--read-only`, `--user 65534:65534`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit 64`, `--memory 256m`, `--cpus 0.5`, `--tmpfs /tmp:size=16m,noexec`, wall-clock timeout, and output byte cap), and support `SANDBOX_RUNTIME=runsc` via configuration. When no Docker socket is present, degrade gracefully to a typed `ToolResult(ok=False)`.

## Consequences

- **Positive:** Sandbox tests run out of the box in local Docker and CI while documenting and supporting `runsc` for production multi-tenant workloads.
- **Negative:** Plain `runc` shares the host Linux kernel and is explicitly documented in `THREAT_MODEL.md` as a minimum floor rather than a strong untrusted-code boundary.
