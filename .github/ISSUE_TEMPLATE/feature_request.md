---
name: Feature request
about: Propose an enhancement or post-v0.1 improvement
title: "[feat] "
labels: enhancement
---

## Summary
What problem does this solve, and which layer (`contracts`, `api`, `worker`, `sandbox`, `web`) does it affect?

## Proposed design
Outline the API/contract/telemetry changes and any new dependencies (if any).

## Acceptance criteria
- [ ] Unit / integration tests
- [ ] No weakening of tenant isolation (`acp:{<org_id>}:t:<tenant_id>:`, `404` cross-tenant and cross-organization)
