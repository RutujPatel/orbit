## Agent skills

### Issue tracker

Issues and specs live as local markdown files under `.scratch/`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context layout using `docs/GLOSSARY.md` and `docs/adr/`. See `docs/agents/domain.md`.

## Guardrails

Never modify frozen Track A files (`src/shadow_orbit/evaluation.py`, `src/shadow_orbit/temporal.py`, `src/shadow_orbit/normalization.py`, `src/shadow_orbit/types.py`), `fixtures/`, tag `benchmark-v4-frozen`, or the isolated benchmark worktrees.
