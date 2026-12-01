## Summary
Describe what this PR changes and which step/issue it addresses.

## Acceptance Criteria
- [ ] Restate the step's acceptance criteria or issue requirements.

## Definition of Done (`AGENTS.md`)
- [ ] `uv run ruff check . && uv run ruff format --check .` clean
- [ ] `uv run mypy packages apps --ignore-missing-imports` clean
- [ ] `uv run pytest -q` green (no existing tests deleted or weakened)
- [ ] `pnpm --dir apps/web gen:types && pnpm --dir apps/web lint && pnpm --dir apps/web test && pnpm --dir apps/web build` green (when touching contracts or web)
- [ ] Every modified/added file is < 300 lines
- [ ] Any new dependency is justified under `## Dependency choices` in `CONTRIBUTING.md`
