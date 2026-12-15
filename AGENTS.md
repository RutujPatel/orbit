## Agent skills

### Issue tracker

Issues and specs live as local markdown files under `.scratch/`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context layout using `docs/GLOSSARY.md` and `docs/adr/`. See `docs/agents/domain.md`.
- Provenance dereference statuses: treat `docs/adr/ADR-004_PROVENANCE_DEREFERENCING.md` (mirrored by `ProvenanceResolutionStatus` in `src/shadow_orbit/provenance_dereference.py`) as authoritative over older `README.md`/`docs/README.md` summaries.
- V0 MCP surface & demo facts: treat `TOOL_SCHEMAS` in `src/shadow_orbit/v0_tools.py` and `scripts/seed_demo_store.py` as authoritative.

### Feature workflow

Every new feature in this repo follows the Matt Pocock skills pipeline: `/grill-me` -> `/to-spec` -> `/to-tickets` -> `/implement` -> `/code-review` -> `/retro`. Trivial typo or docs-only edits may skip the full pipeline.

### Local checks & CLI

- Run `ruff check` and `pytest` before merging (`pytest` adds `src/` via `pyproject.toml`; prefix standalone `python3` commands with `PYTHONPATH=src`).
- Check local CLI `--help` (e.g., `codex plugin --help`) before searching externally for installed host tool syntax.

## Guardrails

Never modify frozen Track A files (`src/shadow_orbit/evaluation.py`, `src/shadow_orbit/temporal.py`, `src/shadow_orbit/normalization.py`, `src/shadow_orbit/types.py`), `fixtures/`, tag `benchmark-v4-frozen`, or the isolated benchmark worktrees.
