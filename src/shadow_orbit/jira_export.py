"""Offline export-to-fixture transformer for Jira REST and CSV payloads.

Converts raw Jira Cloud REST issue payloads (bulkfetch / search JSON shape) or
Jira CSV exports into validated ``shadow-jira-fixture-v1`` documents without any
network I/O, HTTP calls, credentials, or external dependencies.

Invariants preserved:
- Pure file/dict/CSV-in -> ``shadow-jira-fixture-v1``-out (100% offline stdlib).
- Delegates status workflow mapping strictly to ``status_mapping.build_status_mapping``
  with ``derive_indeterminate=False`` by default (never infers ``"blocked"``).
- Sets ``history_complete`` strictly from pagination / changelog completeness
  evidence, never from ``len(changes)``. CSV exports always mark history unknown
  (``history_complete=False``).
- Reconstructs status at ``source_cutoff_at`` via reverse changelog replay when
  ``history_complete=True``, filters out post-cutoff transitions, and clears
  ``resolved_at`` when ``resolved_at > source_cutoff_at`` while preserving
  ``<= source_cutoff_at`` resolutions (so pre-cutoff reopened ``STALE_RESOLUTION``
  and unmapped-status fail-closed handling work downstream).
- Invalid or naive timestamps are preserved uncoerced so ``validate_fixture``
  quarantines or flags them deterministically.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from shadow_orbit.status_mapping import StatusMappingResult, build_status_mapping
from shadow_orbit.v0_source_links import jira_browse_url, validate_jira_browse_base_url
from shadow_orbit.validation import CONTRACT_VERSION

STANDARD_JIRA_PRIORITY_MAPPING: dict[str, str] = {
    "Blocker": "high",
    "Critical": "high",
    "Highest": "high",
    "High": "high",
    "Medium": "ordinary",
    "Major": "ordinary",
    "Low": "ordinary",
    "Lowest": "ordinary",
    "Minor": "ordinary",
    "Trivial": "ordinary",
}

_CALENDAR_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_CSV_STATUS_CATEGORY_ALIASES: dict[str, str] = {
    "to do": "new",
    "todo": "new",
    "to_do": "new",
    "new": "new",
    "in progress": "indeterminate",
    "in_progress": "indeterminate",
    "indeterminate": "indeterminate",
    "done": "done",
    "undefined": "undefined",
}


@dataclass(frozen=True, slots=True)
class JiraExportConfig:
    """Explicit configuration required to export Jira payloads to a fixture."""

    organization_key: str
    organization_name: str
    team_key: str
    team_name: str
    site_key: str
    project_key: str
    project_name: str
    review_label: str
    starts_at: str
    ends_at_exclusive: str
    review_cutoff_at: str
    source_cutoff_at: str | None = None
    timezone: str = "UTC"
    fixture_id: str | None = None
    stalled_threshold_complete_days: int = 5
    explicit_status_mapping: Mapping[str, str] | None = None
    derive_indeterminate: bool = False
    priority_mapping: Mapping[str, str] = field(default_factory=dict)
    accepted_key_prefixes: Sequence[str] | None = None
    planning_basis: Mapping[str, Any] | str | None = None
    scope_complete: bool = True
    jira_cloud: bool = False
    jira_browse_base_url: str | None = None


@dataclass(frozen=True, slots=True)
class JiraExportBundle:
    """Exported ``shadow-jira-fixture-v1`` document alongside mapping metadata."""

    fixture: dict[str, Any]
    status_mapping_result: StatusMappingResult
    reconciliation: dict[str, int]


def _parse_aware_timestamp(value: Any) -> tuple[datetime | None, str | None]:
    """Parse an aware ISO 8601 timestamp to UTC without coercing invalid values.

    Returns ``(utc_dt, normalized_or_raw_str)``:
    - ``None`` / blank string -> ``(None, None)``
    - Valid timezone-aware ISO 8601 (including ``+0530`` / ``-0700`` / ``Z``)
      -> ``(utc_dt, "YYYY-MM-DDTHH:MM:SS[ffffff]Z")``
    - Unparseable or naive value -> ``(None, raw_str_value)`` so downstream
      ``validate_fixture`` handles quarantine / conditions without coercion.
    """
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, str(value)
    cleaned = value.strip()
    if not cleaned:
        return None, None

    candidate = cleaned.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None, cleaned

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None, cleaned

    utc_dt = parsed.astimezone(UTC)
    return utc_dt, utc_dt.isoformat().replace("+00:00", "Z")


def _parse_due_date_value(value: Any, tz_info: ZoneInfo) -> tuple[datetime | None, str | None]:
    """Parse Jira duedate/Due date allowing strict YYYY-MM-DD calendar dates.

    - Timezone-aware ISO 8601 timestamps normalize directly to UTC.
    - Valid bare calendar dates matching ``YYYY-MM-DD`` normalize to end-of-day
      (``23:59:59``) in the configured fixture timezone and convert to UTC ``...Z``
      so issues due on calendar day D are not marked overdue during day D.
    - Invalid dates (e.g. ``2020-02-30``) and naive datetimes carrying a time
      component (e.g. ``2026-03-10T12:00:00``) remain uncoerced so downstream
      ``validate_fixture`` flags ``INVALID_OPTIONAL_TIMESTAMP``.
    """
    utc_dt, normalized_or_raw = _parse_aware_timestamp(value)
    if utc_dt is not None:
        return utc_dt, normalized_or_raw

    if isinstance(value, str):
        cleaned = value.strip()
        if _CALENDAR_DATE_RE.fullmatch(cleaned):
            try:
                cal_date = date.fromisoformat(cleaned)
            except ValueError:
                return None, cleaned
            local_eod = datetime.combine(cal_date, time(23, 59, 59), tzinfo=tz_info)
            due_utc = local_eod.astimezone(UTC)
            return due_utc, due_utc.isoformat().replace("+00:00", "Z")

    return None, normalized_or_raw


def _require_non_empty(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string.")
    return value.strip()


def _validate_export_config(
    config: JiraExportConfig,
) -> tuple[dict[str, str], datetime, tuple[str, ...], ZoneInfo]:
    """Validate explicit export settings and normalize period timestamps to UTC."""
    org_key = _require_non_empty(config.organization_key, "organization_key")
    _require_non_empty(config.organization_name, "organization_name")
    _require_non_empty(config.team_key, "team_key")
    _require_non_empty(config.team_name, "team_name")
    _require_non_empty(config.site_key, "site_key")
    project_key = _require_non_empty(config.project_key, "project_key")
    _require_non_empty(config.project_name, "project_name")
    _require_non_empty(config.review_label, "review_label")

    tz_name = _require_non_empty(config.timezone, "timezone")
    try:
        tz_info = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ValueError(f"Unsupported timezone: {tz_name!r}") from exc

    if (
        isinstance(config.stalled_threshold_complete_days, bool)
        or not isinstance(config.stalled_threshold_complete_days, int)
        or config.stalled_threshold_complete_days < 0
    ):
        raise ValueError("stalled_threshold_complete_days must be a non-negative integer.")
    if not isinstance(config.derive_indeterminate, bool):
        raise ValueError("derive_indeterminate must be a boolean.")  # noqa: TRY004
    if not isinstance(config.scope_complete, bool):
        raise ValueError("scope_complete must be a boolean.")  # noqa: TRY004
    if not isinstance(config.jira_cloud, bool):
        raise ValueError("jira_cloud must be a boolean.")  # noqa: TRY004
    if config.jira_browse_base_url is not None:
        validate_jira_browse_base_url(config.jira_browse_base_url)

    starts_dt, starts_utc = _parse_aware_timestamp(config.starts_at)
    ends_dt, ends_utc = _parse_aware_timestamp(config.ends_at_exclusive)
    review_dt, review_utc = _parse_aware_timestamp(config.review_cutoff_at)
    raw_source_cutoff = config.source_cutoff_at if config.source_cutoff_at is not None else config.review_cutoff_at
    source_dt, source_utc = _parse_aware_timestamp(raw_source_cutoff)

    if starts_dt is None or starts_utc is None:
        raise ValueError("starts_at must be a timezone-aware ISO 8601 timestamp.")
    if ends_dt is None or ends_utc is None:
        raise ValueError("ends_at_exclusive must be a timezone-aware ISO 8601 timestamp.")
    if review_dt is None or review_utc is None:
        raise ValueError("review_cutoff_at must be a timezone-aware ISO 8601 timestamp.")
    if source_dt is None or source_utc is None:
        raise ValueError("source_cutoff_at must be a timezone-aware ISO 8601 timestamp.")
    if starts_dt >= ends_dt:
        raise ValueError("starts_at must precede ends_at_exclusive.")
    if source_dt > review_dt:
        raise ValueError("source_cutoff_at must not be later than review_cutoff_at.")

    cleaned_prefixes: list[str] = [project_key]
    if config.accepted_key_prefixes is not None:
        for idx, pfx in enumerate(config.accepted_key_prefixes):
            if not isinstance(pfx, str) or not pfx.strip() or pfx.strip() != pfx or pfx.endswith("-"):
                raise ValueError(
                    f"accepted_key_prefixes[{idx}] must be a valid non-empty key prefix without trailing '-'."
                )
            if pfx not in cleaned_prefixes:
                cleaned_prefixes.append(pfx)

    period_utc = {
        "label": config.review_label.strip(),
        "starts_at": starts_utc,
        "ends_at_exclusive": ends_utc,
        "review_cutoff_at": review_utc,
        "source_cutoff_at": source_utc,
    }
    _ = org_key  # validated above
    return period_utc, source_dt, tuple(cleaned_prefixes), tz_info


def _coerce_rest_issues(
    source: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | Path,
) -> tuple[list[Mapping[str, Any]], Mapping[str, Any]]:
    """Load raw Jira REST issues and retain the response metadata."""
    loaded: Any
    if isinstance(source, Path):
        loaded = json.loads(source.read_text(encoding="utf-8"))
    elif isinstance(source, str):
        stripped = source.lstrip()
        if stripped.startswith(("{", "[")):
            loaded = json.loads(source)
        else:
            loaded = json.loads(Path(source).read_text(encoding="utf-8"))
    else:
        loaded = source

    if isinstance(loaded, Mapping):
        raw_list = loaded.get("issues") if "issues" in loaded else loaded.get("values")
        if not isinstance(raw_list, list):
            raise ValueError("Jira REST payload object must contain an 'issues' (or 'values') list.")  # noqa: TRY004
        items = raw_list
    elif isinstance(loaded, (list, tuple)):
        items = list(loaded)
    else:
        raise TypeError("Jira REST source must be a dict, list of issue dicts, JSON string, or file Path.")

    out: list[Mapping[str, Any]] = []
    for idx, entry in enumerate(items):
        if not isinstance(entry, Mapping):
            raise ValueError(f"Jira REST issue at index {idx} must be a JSON object.")  # noqa: TRY004
        out.append(entry)
    return out, loaded if isinstance(loaded, Mapping) else {}


def _coerce_csv_rows(
    source: str | Path | Sequence[Mapping[str, Any]],
) -> list[dict[str, str]]:
    """Load Jira CSV rows while safely handling Jira's duplicate header names."""
    if not isinstance(source, (str, Path)):
        if isinstance(source, Sequence):
            rows_out: list[dict[str, str]] = []
            for idx, row in enumerate(source):
                if not isinstance(row, Mapping):
                    raise ValueError(f"CSV row at index {idx} must be a mapping.")  # noqa: TRY004
                rows_out.append({str(k): "" if v is None else str(v) for k, v in row.items()})
            return rows_out
        raise TypeError("Jira CSV source must be a CSV string, file Path, or sequence of row mappings.")

    if isinstance(source, Path):
        csv_text = source.read_text(encoding="utf-8-sig")
    else:
        maybe_path = Path(source)
        if "\n" not in source and "\r" not in source and maybe_path.is_file():
            csv_text = maybe_path.read_text(encoding="utf-8-sig")
        else:
            csv_text = source.lstrip("\ufeff")

    reader = csv.reader(io.StringIO(csv_text))
    try:
        headers = next(reader)
    except StopIteration as exc:
        raise ValueError("Jira CSV input is empty and has no header row.") from exc

    clean_headers = [h.strip() for h in headers]
    parsed_rows: list[dict[str, str]] = []
    for raw_cells in reader:
        if not any(cell.strip() for cell in raw_cells):
            continue
        row_map: dict[str, str] = {}
        for idx, header in enumerate(clean_headers):
            if not header:
                continue
            val = raw_cells[idx] if idx < len(raw_cells) else ""
            # Keep the first non-empty scalar value when Jira repeats header names.
            if header not in row_map or (not row_map[header].strip() and val.strip()):
                row_map[header] = val
        parsed_rows.append(row_map)
    return parsed_rows


def _first_present_str(mapping: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        if key in mapping:
            val = mapping[key]
            if isinstance(val, str):
                stripped = val.strip()
                if stripped:
                    return stripped
            elif val is not None and not isinstance(val, (dict, list, bool)):
                return str(val).strip()
    return None


def _extract_nested_name(obj: Any) -> str | None:
    if isinstance(obj, Mapping):
        name = obj.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    elif isinstance(obj, str) and obj.strip():
        return obj.strip()
    return None


def _pagination_complete(metadata: Mapping[str, Any], received: int) -> bool:
    start = metadata.get("startAt", 0)
    is_last = metadata.get("isLast")
    if type(start) is not int or start != 0 or is_last is False:
        return False
    if any(metadata.get(key) for key in (
        "error", "errors", "errorMessages", "issueErrors", "nextPage", "nextPageToken",
    )):
        return False
    if "total" in metadata:
        total = metadata["total"]
        return type(total) is int and 0 <= total <= received and (is_last is None or is_last is True)
    return is_last is True


def _extract_rest_changelog(
    issue: Mapping[str, Any],
) -> tuple[bool, list[dict[str, Any]], list[datetime | None]]:
    """Parse Jira REST changelog and assess pagination completeness strictly."""
    raw_cl = issue.get("changelog")
    if not isinstance(raw_cl, Mapping):
        return False, [], []

    raw_entries: Any = None
    if isinstance(raw_cl.get("histories"), list):
        raw_entries = raw_cl["histories"]
    elif isinstance(raw_cl.get("values"), list):
        raw_entries = raw_cl["values"]
    if raw_entries is None:
        return False, [], []

    pagination_complete = _pagination_complete(raw_cl, len(raw_entries))
    parsed_changes: list[tuple[dict[str, Any], datetime | None]] = []
    malformed = False

    for entry in raw_entries:
        if not isinstance(entry, Mapping):
            malformed = True
            continue
        changed_dt, changed_str = _parse_aware_timestamp(entry.get("created"))
        items = entry.get("items")
        if changed_dt is None or not isinstance(items, list):
            malformed = True
        if not isinstance(items, list):
            continue
        for cl_item in items:
            if not isinstance(cl_item, Mapping):
                malformed = True
                continue
            field_name = cl_item.get("field")
            if not isinstance(field_name, str) or not field_name.strip():
                malformed = True
                continue
            from_val = cl_item.get("fromString", cl_item.get("from"))
            to_val = cl_item.get("toString", cl_item.get("to"))
            change = {
                "field": field_name,
                "from": str(from_val) if from_val is not None else None,
                "to": str(to_val) if to_val is not None else None,
                "changed_at": changed_str,
            }
            for side, value in (("from", from_val), ("to", to_val)):
                display_key = f"{side}String"
                if (
                    (display_key not in cl_item and side not in cl_item)
                    or (value is not None and not isinstance(value, str))
                    or (
                        field_name.strip().lower() in {"priority", "status"}
                        and display_key not in cl_item
                        and isinstance(value, str)
                        and value.strip().isdecimal()
                    )
                ):
                    change[f"_unknown_{side}"] = True
            parsed_changes.append((change, changed_dt))

    # Python's stable sort preserves source order for equal instants.
    parsed_changes.sort(key=lambda row: (row[1] is None, row[1]))
    changes_out = [row[0] for row in parsed_changes]
    change_dts = [row[1] for row in parsed_changes]
    history_complete = pagination_complete and not malformed
    return history_complete, changes_out, change_dts


def _replay_fields_and_filter_changes(
    *,
    current_fields: dict[str, str | None],
    changes: list[dict[str, Any]],
    change_dts: list[datetime | None],
    history_complete: bool,
    created_dt: datetime | None,
    created_str: str | None,
    updated_dt: datetime | None,
    updated_str: str | None,
    cutoff_dt: datetime,
    tz_info: ZoneInfo,
) -> tuple[dict[str, str | None], list[dict[str, Any]], str | None]:
    """Rewind rule inputs only where the available changelog supports their values."""
    paired = list(zip(changes, change_dts, strict=True))
    in_cutoff_pairs = [(chg, dt) for chg, dt in paired if dt is not None and dt <= cutoff_dt]
    in_cutoff = [
        {key: change[key] for key in ("field", "from", "to", "changed_at")}
        for change, dt in paired
        if dt is None or dt <= cutoff_dt
    ]

    replayed = dict(current_fields)
    uncertain: set[str] = set()
    for change, changed_at in reversed(paired):
        field = change["field"].strip().lower()
        if field == "due date":
            field = "duedate"
        if field not in replayed or field in uncertain:
            continue
        if changed_at is not None and changed_at <= cutoff_dt:
            continue
        if field == "status" and not history_complete:
            continue
        before, after = change["from"], change["to"]
        if field == "duedate":
            before_dt, before = _parse_due_date_value(before, tz_info)
            after_dt, after = _parse_due_date_value(after, tz_info)
            valid = (before is None or before_dt is not None) and (after is None or after_dt is not None)
        else:
            before = before.strip() if before is not None else None
            after = after.strip() if after is not None else None
            valid = bool(before) and bool(after)
        if (
            not history_complete
            or changed_at is None
            or change.get("_unknown_from")
            or change.get("_unknown_to")
            or not valid
            or after != replayed[field]
        ):
            replayed[field] = None
            uncertain.add(field)
        else:
            replayed[field] = before

    effective_updated = updated_str
    if (
        changes
        and all(dt is not None for dt in change_dts)
        and created_dt is not None
        and created_dt <= cutoff_dt
        and updated_dt is not None
        and updated_dt > cutoff_dt
    ):
        if in_cutoff_pairs and in_cutoff_pairs[-1][1] >= created_dt:
            effective_updated = in_cutoff_pairs[-1][0]["changed_at"]
        elif created_str is not None:
            effective_updated = created_str

    return replayed, in_cutoff, effective_updated


def _finalize_work_items_with_status_mapping(
    *,
    pending_items: list[dict[str, Any]],
    status_category_by_name: Mapping[str, set[str]],
    cutoff_dt: datetime,
    config: JiraExportConfig,
) -> tuple[list[dict[str, Any]], StatusMappingResult]:
    """Resolve workflow mapping via Phase 1 assistant and clear non-done resolved_at."""
    status_counts: Counter[str] = Counter()
    for entry in pending_items:
        st = entry["work_item"].get("status")
        if isinstance(st, str) and st.strip():
            status_counts[st.strip()] += 1

    observed_statuses: list[dict[str, Any]] = []
    for st_name in sorted(status_counts):
        cats = status_category_by_name.get(st_name, set())
        cat_key: str | None = next(iter(cats)) if len(cats) == 1 else None
        observed_statuses.append(
            {
                "status": st_name,
                "status_category_key": cat_key,
                "count": status_counts[st_name],
            }
        )

    mapping_result = build_status_mapping(
        observed_statuses,
        explicit_mapping=config.explicit_status_mapping,
        derive_indeterminate=config.derive_indeterminate,
    )

    final_items: list[dict[str, Any]] = []
    for entry in pending_items:
        item = dict(entry["work_item"])
        resolved_dt: datetime | None = entry["resolved_dt"]

        # Clear valid resolved_at only when resolved after source_cutoff_at to prevent
        # future-period leakage while preserving <= cutoff_dt resolutions for reopened
        # STALE_RESOLUTION detection and unmapped-status fail-closed evaluation.
        # Leave invalid/unparseable resolved_at untouched so validate_fixture flags it.
        if resolved_dt is not None and resolved_dt > cutoff_dt:
            item["resolved_at"] = None

        final_items.append(item)

    final_items.sort(key=lambda w: (str(w.get("key") or ""), str(w.get("source_id") or "")))
    return final_items, mapping_result


def _assemble_fixture_document(
    *,
    config: JiraExportConfig,
    period_utc: dict[str, str],
    accepted_key_prefixes: tuple[str, ...],
    work_items: list[dict[str, Any]],
    mapping_result: StatusMappingResult,
    input_format: str,
    input_record_count: int,
    source_total_count: int | None = None,
    scope_complete: bool | None = None,
) -> JiraExportBundle:
    """Build the canonical ``shadow-jira-fixture-v1`` payload and export report."""
    fixture_id = (
        config.fixture_id.strip()
        if isinstance(config.fixture_id, str) and config.fixture_id.strip()
        else (
            f"export-{config.organization_key.strip().lower()}-"
            f"{config.project_key.strip().lower()}-{config.review_label.strip().lower()}"
        )
    )

    planning_basis: Any
    if config.planning_basis is not None:
        planning_basis = (
            dict(config.planning_basis)
            if isinstance(config.planning_basis, Mapping)
            else str(config.planning_basis).strip()
        )
    else:
        planning_basis = {
            "key": "not_established",
            "description": (
                f"Exported from {input_format}; source payload does not establish "
                "sprint-start commitment baseline."
            ),
        }

    project_block: dict[str, Any] = {
        "provider": "jira",
        "site_key": config.site_key.strip(),
        "project_key": config.project_key.strip(),
        "name": config.project_name.strip(),
    }
    if config.jira_browse_base_url is not None:
        project_block["browse_base_url"] = validate_jira_browse_base_url(
            config.jira_browse_base_url
        )
    if len(accepted_key_prefixes) > 1:
        project_block["accepted_key_prefixes"] = list(accepted_key_prefixes)

    history_complete_count = sum(1 for item in work_items if item.get("history_complete") is True)
    history_incomplete_count = len(work_items) - history_complete_count
    total_changes_count = sum(len(item.get("changes") or []) for item in work_items)
    history_complete_default = bool(work_items) and history_incomplete_count == 0

    reconciliation = {
        "source_record_count": input_record_count,
        "exported_work_item_count": len(work_items),
        "exported_change_count": total_changes_count,
        "history_complete_item_count": history_complete_count,
        "history_incomplete_item_count": history_incomplete_count,
    }

    if source_total_count is not None:
        reconciliation["source_total_count"] = source_total_count

    source_completeness: dict[str, Any] = {
        "input_format": input_format,
        "scope_complete": config.scope_complete if scope_complete is None else scope_complete,
        "history_complete_by_default": history_complete_default,
        "status_mapping_provenance": dict(mapping_result.provenance),
        "unmapped_statuses": list(mapping_result.unmapped_statuses),
        "status_mapping_conditions": [
            {
                "code": c.code,
                "subject_key": c.subject_key,
                "message": c.message,
            }
            for c in mapping_result.data_quality_conditions
        ],
        "reconciliation": reconciliation,
        "notes": (
            f"Exported {len(work_items)} work item(s) from {input_format} as of "
            f"source_cutoff_at={period_utc['source_cutoff_at']}; "
            f"{history_complete_count}/{len(work_items)} item(s) have complete history."
        ),
    }

    fixture: dict[str, Any] = {
        "contract_version": CONTRACT_VERSION,
        "fixture_id": fixture_id,
        "organization": {
            "external_key": config.organization_key.strip(),
            "name": config.organization_name.strip(),
        },
        "team": {
            "external_key": config.team_key.strip(),
            "name": config.team_name.strip(),
        },
        "project": project_block,
        "timezone": config.timezone.strip(),
        "review_period": period_utc,
        "configuration": {
            "planning_basis": planning_basis,
            "stalled_threshold_complete_days": config.stalled_threshold_complete_days,
            "status_mapping": dict(mapping_result.status_mapping),
            "priority_mapping": dict(config.priority_mapping),
        },
        "source_completeness": source_completeness,
        "work_items": work_items,
    }

    return JiraExportBundle(
        fixture=fixture,
        status_mapping_result=mapping_result,
        reconciliation=reconciliation,
    )


def export_jira_rest_with_report(
    source: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | Path,
    config: JiraExportConfig,
) -> JiraExportBundle:
    """Transform Jira Cloud REST issue JSON (bulkfetch/search shape) into a fixture."""
    period_utc, cutoff_dt, accepted_prefixes, tz_info = _validate_export_config(config)
    raw_issues, metadata = _coerce_rest_issues(source)
    total = metadata.get("total")
    source_total = total if type(total) is int and total >= 0 else None

    status_category_by_name: dict[str, set[str]] = defaultdict(set)
    pending_items: list[dict[str, Any]] = []

    for raw in raw_issues:
        fields = raw.get("fields") if isinstance(raw.get("fields"), Mapping) else {}
        issue_id = _first_present_str(raw, "id", "source_id")
        key = _first_present_str(raw, "key")
        summary = _first_present_str(fields, "summary")
        if summary is None:
            summary = _first_present_str(raw, "summary", "title")
        item_type = _extract_nested_name(fields.get("issuetype")) or _first_present_str(raw, "item_type")
        priority = _extract_nested_name(fields.get("priority")) or _first_present_str(raw, "priority")

        raw_status_obj = fields.get("status")
        status_name = _extract_nested_name(raw_status_obj) or _first_present_str(raw, "status")
        status_cat_key: str | None = None
        if isinstance(raw_status_obj, Mapping):
            sc = raw_status_obj.get("statusCategory")
            if isinstance(sc, Mapping) and isinstance(sc.get("key"), str) and sc["key"].strip():
                status_cat_key = sc["key"].strip().lower()
        if status_name and status_cat_key:
            status_category_by_name[status_name].add(status_cat_key)

        assignee_obj = fields.get("assignee")
        assignee: str | None = None
        if isinstance(assignee_obj, Mapping):
            assignee = _first_present_str(assignee_obj, "displayName", "name", "accountId")
        elif isinstance(assignee_obj, str) and assignee_obj.strip():
            assignee = assignee_obj.strip()

        raw_created = fields.get("created") if "created" in fields else raw.get("created_at")
        raw_updated = fields.get("updated") if "updated" in fields else raw.get("updated_at")
        raw_resolved = fields.get("resolutiondate") if "resolutiondate" in fields else raw.get("resolved_at")
        raw_due = fields.get("duedate") if "duedate" in fields else raw.get("due_at")

        created_dt, created_str = _parse_aware_timestamp(raw_created)
        updated_dt, updated_str = _parse_aware_timestamp(raw_updated)
        resolved_dt, resolved_str = _parse_aware_timestamp(raw_resolved)
        _, due_str = _parse_due_date_value(raw_due, tz_info)

        history_complete, parsed_changes, change_dts = _extract_rest_changelog(raw)
        cutoff_fields, cutoff_changes, effective_updated = _replay_fields_and_filter_changes(
            current_fields={"status": status_name, "priority": priority, "duedate": due_str},
            changes=parsed_changes,
            change_dts=change_dts,
            history_complete=history_complete,
            created_dt=created_dt,
            created_str=created_str,
            updated_dt=updated_dt,
            updated_str=updated_str,
            cutoff_dt=cutoff_dt,
            tz_info=tz_info,
        )

        work_item: dict[str, Any] = {
            "source_id": issue_id,
            "key": key,
            "title": summary,
            "item_type": item_type,
            "priority": cutoff_fields["priority"],
            "status": cutoff_fields["status"],
            "assignee": assignee,
            "created_at": created_str,
            "updated_at": effective_updated,
            "resolved_at": resolved_str,
            "due_at": cutoff_fields["duedate"],
            "planned_at_period_start": None,
            "history_complete": history_complete,
            "changes": cutoff_changes,
        }
        browse_url = jira_browse_url(
            config.site_key,
            key,
            browse_base_url=config.jira_browse_base_url,
        )
        if browse_url is not None:
            origin = browse_url.partition("/browse/")[0]
            self_urls = {browse_url}
            for path_version in (2, 3):
                self_urls.add(f"{origin}/rest/api/{path_version}/issue/{key}")
                if issue_id and issue_id.isascii() and issue_id.isdecimal():
                    self_urls.add(f"{origin}/rest/api/{path_version}/issue/{issue_id}")
            issue_self = raw.get("self")
            if config.jira_cloud or isinstance(issue_self, str) and issue_self in self_urls:
                work_item["source_url"] = browse_url
        pending_items.append({"work_item": work_item, "resolved_dt": resolved_dt})

    final_items, mapping_result = _finalize_work_items_with_status_mapping(
        pending_items=pending_items,
        status_category_by_name=status_category_by_name,
        cutoff_dt=cutoff_dt,
        config=config,
    )
    return _assemble_fixture_document(
        config=config,
        period_utc=period_utc,
        accepted_key_prefixes=accepted_prefixes,
        work_items=final_items,
        mapping_result=mapping_result,
        input_format="jira_rest_json",
        input_record_count=len(raw_issues),
        source_total_count=source_total,
        scope_complete=config.scope_complete and _pagination_complete(metadata, len(raw_issues)),
    )


def export_jira_rest_to_fixture(
    source: Mapping[str, Any] | Sequence[Mapping[str, Any]] | str | Path,
    config: JiraExportConfig,
) -> dict[str, Any]:
    """Return a validated-contract ``shadow-jira-fixture-v1`` dict from Jira REST JSON."""
    return export_jira_rest_with_report(source, config).fixture


def export_jira_csv_with_report(
    source: str | Path | Sequence[Mapping[str, Any]],
    config: JiraExportConfig,
) -> JiraExportBundle:
    """Transform a Jira CSV export into a ``shadow-jira-fixture-v1`` fixture.

    CSV exports do not contain transition histories, so every work item is marked
    ``history_complete=False`` with ``changes=[]``.
    """
    period_utc, cutoff_dt, accepted_prefixes, tz_info = _validate_export_config(config)
    rows = _coerce_csv_rows(source)

    status_category_by_name: dict[str, set[str]] = defaultdict(set)
    pending_items: list[dict[str, Any]] = []

    for row in rows:
        issue_id = _first_present_str(row, "Issue id", "Issue ID", "Id", "ID", "id", "source_id")
        key = _first_present_str(row, "Issue key", "Key", "key")
        summary = _first_present_str(row, "Summary", "Title", "summary", "title")
        item_type = _first_present_str(row, "Issue Type", "Type", "item_type")
        priority = _first_present_str(row, "Priority", "priority")
        status_name = _first_present_str(row, "Status", "status")
        raw_cat = _first_present_str(row, "Status Category", "Status category", "status_category")
        if status_name and raw_cat:
            norm_cat = _CSV_STATUS_CATEGORY_ALIASES.get(raw_cat.strip().lower(), raw_cat.strip().lower())
            status_category_by_name[status_name].add(norm_cat)

        assignee = _first_present_str(row, "Assignee", "assignee")
        _, created_str = _parse_aware_timestamp(_first_present_str(row, "Created", "created_at", "created"))
        _, updated_str = _parse_aware_timestamp(_first_present_str(row, "Updated", "updated_at", "updated"))
        resolved_dt, resolved_str = _parse_aware_timestamp(
            _first_present_str(row, "Resolved", "resolved_at", "resolutiondate")
        )
        _, due_str = _parse_due_date_value(
            _first_present_str(row, "Due date", "Due Date", "due_at", "duedate"), tz_info
        )

        work_item: dict[str, Any] = {
            "source_id": issue_id,
            "key": key,
            "title": summary,
            "item_type": item_type,
            "priority": priority,
            "status": status_name,
            "assignee": assignee,
            "created_at": created_str,
            "updated_at": updated_str,
            "resolved_at": resolved_str,
            "due_at": due_str,
            "planned_at_period_start": None,
            "history_complete": False,
            "changes": [],
        }
        pending_items.append({"work_item": work_item, "resolved_dt": resolved_dt})

    final_items, mapping_result = _finalize_work_items_with_status_mapping(
        pending_items=pending_items,
        status_category_by_name=status_category_by_name,
        cutoff_dt=cutoff_dt,
        config=config,
    )
    return _assemble_fixture_document(
        config=config,
        period_utc=period_utc,
        accepted_key_prefixes=accepted_prefixes,
        work_items=final_items,
        mapping_result=mapping_result,
        input_format="jira_csv",
        input_record_count=len(rows),
    )


def export_jira_csv_to_fixture(
    source: str | Path | Sequence[Mapping[str, Any]],
    config: JiraExportConfig,
) -> dict[str, Any]:
    """Return a validated-contract ``shadow-jira-fixture-v1`` dict from Jira CSV."""
    return export_jira_csv_with_report(source, config).fixture
