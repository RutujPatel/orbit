## Agent skills

### Issue tracker

Issues and specs live as local markdown files under `.scratch/`. See `docs/agents/issue-tracker.md`.

### Domain docs

Single-context layout using `docs/GLOSSARY.md` and `docs/adr/`. See `docs/agents/domain.md`.
- Provenance dereference statuses: treat `docs/adr/ADR-004_PROVENANCE_DEREFERENCING.md` (mirrored by `ProvenanceResolutionStatus` in `src/shadow_orbit/provenance_dereference.py`) as authoritative over older `README.md`/`docs/README.md` summaries.
- V0 MCP surface & demo facts: treat `TOOL_SCHEMAS` and per-tool response payloads in `src/shadow_orbit/v0_tools.py` and `scripts/seed_demo_store.py` as authoritative (verify exact input names—`additionalProperties: False`—and returned keys across both single-project and `"ALL"` portfolio payloads before referencing them in specs, skills, or UI renderers).
- Hosted HTTP telemetry: `src/shadow_orbit/v0_telemetry.py` silently clamps unknown `endpoint` and `error_code` values outside `_ENUMS`; update `_ENUMS` whenever adding routes or HTTP error codes.

### Feature workflow

Every new feature in this repo follows the Matt Pocock skills pipeline: `/grill-me` -> `/to-spec` -> `/to-tickets` -> `/implement` -> `/code-review` -> `/retro`. Trivial typo or docs-only edits may skip the full pipeline.

### Local checks & CLI

- Run `ruff check` and `ruff check --isolated` on `<changed-py-files>` and `pytest` before merging (full-repo `ruff check` carries a pre-existing legacy backlog; `pytest` adds `src/` via `pyproject.toml`; prefix standalone `python3` commands with `PYTHONPATH=src`).
- Test UI/frontend renderers against live `OrbitV0Toolkit` JSON and authoritative enums from the start (e.g., via `node` when available); split `src/shadow_orbit/v0_ui.py` (~2,163 lines) before adding further UI surfaces.
- Check local CLI `--help` (e.g., `codex plugin --help`) and `~/.codex/plugins/cache/` before searching externally (`codex plugin list` fetches remote marketplaces and can stall).
- When editing `orbit-plugin/skills/` or `TOOL_SCHEMAS` descriptions, check both `tests/unit/test_orbit_plugin_contract.py` and `tests/unit/test_v0_plugin_polish.py` (both assert exact wording) and sync `~/.codex/plugins/cache/` before live Codex checks.
- Any internal optimization using `load_review_snapshot_with_meta(..., copy_envelope=False)` must be audited to return isolated copies of nested dicts/lists so callers cannot mutate cached snapshots.

## Guardrails

Never modify frozen Track A files (`src/shadow_orbit/evaluation.py`, `src/shadow_orbit/temporal.py`, `src/shadow_orbit/normalization.py`, `src/shadow_orbit/types.py`), `fixtures/`, tag `benchmark-v4-frozen`, or the isolated benchmark worktrees.
In `LocalOrbitStore`, `LocalAuthStore`, and future durable stores (including `LocalOAuthStore`), run auth/tenant-ID validation before filesystem probes, reject symlinks on every ancestor path component, and open file and directory fds with `O_NOFOLLOW | O_NONBLOCK`.
