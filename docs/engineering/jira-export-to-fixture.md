# Jira Export-to-Fixture Transformer (`jira_export.py`)

This document specifies the expected raw input shapes, deterministic
transformations, and epistemic guarantees of
[`jira_export.py`](../../src/shadow_orbit/jira_export.py).

## Scope

- Pure offline transformation from exported Jira files or in-memory payloads into
  validated `shadow-jira-fixture-v1` documents.
- No HTTP calls, no OAuth/API tokens, no live pagination fetching, and no
  third-party runtime dependencies.

## Supported Input Formats

### 1. Jira Cloud REST Bulkfetch / Search JSON

Accepted by `export_jira_rest_to_fixture(source, config)` and
`export_jira_rest_with_report(source, config)`:

- `source` may be a `dict` (`{"issues": [...]}` or `{"values": [...]}`), a
  `list` of issue objects, a JSON string, or a `pathlib.Path` to a JSON file.
- Expected per-issue fields:
  - `id` -> `source_id`
  - `key` -> `key`
  - `fields.summary` -> `title`
  - `fields.issuetype.name` -> `item_type`
  - `fields.priority.name` -> `priority` (no silent fallback if missing)
  - `fields.status.name` & `fields.status.statusCategory.key` -> `status` and
    provider category observation for `status_mapping`
  - `fields.assignee.displayName` (or `null`) -> `assignee`
  - `fields.created`, `fields.updated` -> required ISO 8601 timestamps
  - `fields.resolutiondate`, `fields.duedate` -> optional ISO 8601 timestamps
  - `changelog`:
    - `startAt` (expected `0` for complete history)
    - `total`, `isLast`
    - `histories[]` (or `values[]`) with `id`, `created`, and `items[]`
      (`field`, `fromString`, `toString`)

### 2. Jira CSV Export

Accepted by `export_jira_csv_to_fixture(source, config)` and
`export_jira_csv_with_report(source, config)`:

- `source` may be a CSV string, a `pathlib.Path`, or a sequence of row dicts.
- Uses `csv.reader` so repeated header names commonly emitted by Jira's "all
  fields" CSV export (e.g., multiple `Labels` or `Comment` columns) do not crash
  or overwrite non-empty scalar fields.
- Expected column names (case/alias fallbacks supported):
  - `Issue id` / `Issue ID` / `Id`
  - `Issue key` / `Key`
  - `Summary`
  - `Issue Type`
  - `Priority`
  - `Status`
  - Optional `Status Category` (`To Do`, `In Progress`, `Done`)
  - `Assignee`
  - `Created`, `Updated`, `Resolved`, `Due date`

## Epistemic & Determinism Rules

1. **History Completeness (`history_complete`)**
   - REST issues set `history_complete=True` **only** when `changelog`
     contains a valid list, `startAt == 0`, all changelog entry timestamps are
     valid timezone-aware ISO 8601 strings, and either `len(histories) >= total`
     (with `isLast is not False`) or `isLast is True`.
   - Missing `changelog`, truncated pages (`total > len(histories)`), missing
     pagination bounds, or `len(changes)` heuristics never imply completeness
     -> `history_complete=False`.
   - CSV rows contain no transition timeline -> `history_complete=False` and
     `changes=[]` on every item.

2. **Point-in-Time Cutoff Filtering, Clamping, and Status Replay**
   - Valid timezone-aware timestamps (including non-UTC offsets such as `+0530`
     or `-0700`) are normalized to UTC (`...Z`).
   - Transitions with `changed_at > source_cutoff_at` are excluded from the
     exported `changes` array; backward status replay from post-cutoff
     transitions runs **only** when `history_complete=True` (when changelog is
     truncated or missing, `status` is left unrewritten and
     `history_complete=False` is preserved for fail-closed downstream handling).
   - If `created_at <= source_cutoff_at < updated_at`, `updated_at` is clamped
     to the latest in-cutoff change timestamp when it is `>= created_at`, or
     falls back to `created_at` (never fabricated to `source_cutoff_at` and
     never preceding `created_at`).
   - Valid `resolved_at` values are cleared (`None`) **only** when
     `resolved_at > source_cutoff_at`. Pre-cutoff resolutions (`resolved_at <=
     source_cutoff_at`) are preserved so reopened tickets continue to emit
     `STALE_RESOLUTION` and unmapped statuses fail closed downstream.

3. **Workflow Status Mapping (`status_mapping.py`)**
   - All observed `(status, statusCategory.key)` pairs are passed through
     `build_status_mapping(..., explicit_mapping=..., derive_indeterminate=...)`
     with `derive_indeterminate=False` by default.
   - `"new"` -> `"todo"` and `"done"` -> `"done"` may be derived with explicit
     `STATUS_MAPPING_DERIVED` provenance; `"indeterminate"` / `"undefined"`
     statuses remain unmapped unless explicitly configured so custom or
     non-English workflows never silently guess `"in_progress"` or `"blocked"`.

4. **Calendar-Date `duedate` & Quarantine Without Coercion**
   - Jira REST/CSV bare calendar dates matching strict `^\d{4}-\d{2}-\d{2}$` in
     `duedate` / `Due date` (for example `"2026-03-10"`) are interpreted as
     end-of-day (`23:59:59`) in the configured fixture `ZoneInfo(timezone)` and
     converted to UTC (`...Z`) so items due on calendar day `D` are not
     prematurely marked overdue during day `D`.
   - Unparseable values, invalid calendar dates (e.g. `"2020-02-30"`), and naive
     datetimes carrying a time component (`created_at`, `updated_at`,
     `changes[].changed_at`, `resolved_at`, `due_at` such as
     `"2026-03-10T12:00:00"`) are never coerced.
   - Raw values pass directly through to `validate_fixture()`, which routes
     invalid required fields/timestamps to `quarantined_records` and converts
     invalid optional timestamps to `None` with `INVALID_OPTIONAL_TIMESTAMP`.

5. **Moved Keys & Standard Priorities**
   - Configure `accepted_key_prefixes` on `JiraExportConfig` when issues moved
     into the target project retain a legacy key prefix, and `"Key"` changelog
     transitions are preserved verbatim in `changes`.
   - Opt-in `STANDARD_JIRA_PRIORITY_MAPPING` covers Jira's 5-tier default
     (`Highest`, `High`, `Medium`, `Low`, `Lowest`) alongside `Blocker`,
     `Critical`, `Major`, `Minor`, and `Trivial`.
