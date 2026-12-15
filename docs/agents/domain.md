# Domain Docs

How the engineering skills should consume this repo's domain documentation when exploring the codebase.

## Before exploring, read these

- **`docs/GLOSSARY.md`** (single-context glossary for this repo), or
- **`GLOSSARY-MAP.md`** at the repo root if it exists (multi-context index).
- **`docs/adr/`**: read ADRs that touch the area you're about to work in (`ADR-004_PROVENANCE_DEREFERENCING.md` through `ADR-006_TRACK_B_EVIDENCE_BUNDLE_EVALUATION.md`, plus the repository evolution ADRs).

If `docs/GLOSSARY.md` doesn't exist yet, **proceed silently**. Don't flag its absence; don't suggest creating it upfront. The `/domain-modeling` skill (reached via `/grill-with-docs` and `/improve-codebase-architecture`) creates or updates `docs/GLOSSARY.md` lazily when terms or decisions actually get resolved.

## File structure

Single-context repo (`docs/GLOSSARY.md` + `docs/adr/`):

```text
/
├── docs/
│   ├── GLOSSARY.md
│   └── adr/
│       ├── ADR-004_PROVENANCE_DEREFERENCING.md
│       ├── ADR-005_CROSS_SYSTEM_EVIDENCE_FUSION.md
│       ├── ADR-006_TRACK_B_EVIDENCE_BUNDLE_EVALUATION.md
│       ├── ADR-REPOSITORY-EVOLUTION-SCHEMA.md
│       └── ADR-REPOSITORY-IDENTITY-EVOLUTION.md
└── src/
```

## Use the glossary's vocabulary

When your output names a domain concept (in an issue title, a refactor proposal, a hypothesis, a test name), use the term as defined in `docs/GLOSSARY.md`. Don't drift to synonyms the glossary explicitly avoids.

If the concept you need isn't in the glossary yet, that's a signal: either you're inventing language the project doesn't use (reconsider) or there's a real gap (note it for `/domain-modeling`).

## Flag ADR conflicts

If your output contradicts an existing ADR, surface it explicitly rather than silently overriding:

> _Contradicts ADR-005 (cross-system evidence fusion), but worth reopening because…_
