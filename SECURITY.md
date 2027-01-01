# Security Policy

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately via GitHub Security Advisories (or by opening a private report to the repository maintainers) rather than filing a public issue. Include:

- Affected component (`apps/api`, `apps/worker`, `apps/sandbox`, `apps/web`, or `packages/contracts`).
- Steps to reproduce or a minimal proof-of-concept.
- Potential tenant-isolation or secret-exposure impact.

## Core Security Invariants

- **Tenant isolation (`404`, never `403`):** Cross-tenant reads on `/v1/runs/{id}` and `/v1/runs/{id}/events` MUST return `404 Not Found` so existence is never leaked.
- **Single-source Redis keys:** Every Redis key is built in `packages/contracts/src/contracts/keys.py` as `acp:{<org_id>}:t:<tenant_id>:...`, with both ids validated by `SafeId`. An organization's API key records, `acp:{<org_id>}:api_key...`, are the only ones without a tenant.
- **Organization isolation:** `org_id` comes only from a required JWT claim or from an organization API key. A credential without a valid one is rejected with `401`, and another organization's run returns `404`.
- **JWT signing (`JWT_SECRET`):** Production deployments must set a strong random `JWT_SECRET` (>= 32 bytes for HS256). Only `apps/api` and dev-token helpers hold `JWT_SECRET`; `apps/worker` and `apps/sandbox` do not.
- **Credential types:** Console tokens (`aud: "acp-console"`), run tokens (`aud: "acp-run"`) and organization API keys each work only on their own routes; any other use returns `401`. Only the SHA-256 of an organization key is stored. See [ADR 0007](docs/adr/0007-credentials-and-provider-key-custody.md).
- **Sandbox runtime (`runc` vs `runsc`):** `SANDBOX_RUNTIME=runc` shares the host Linux kernel and is only a minimum floor for local dev/CI. Production deployments executing untrusted code MUST use `SANDBOX_RUNTIME=runsc` (gVisor) and keep zero secrets mounted in sandbox containers. See [THREAT_MODEL.md](THREAT_MODEL.md) for full details.
