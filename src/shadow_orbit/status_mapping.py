"""Configuration-layer status mapping assistant for Jira provider categories.

Assists teams onboarding Jira data by combining explicit workflow mappings with
conservative provider ``statusCategory.key`` derivations while enforcing canonical
ORBIT epistemic invariants:

- Explicit configuration always overrides derived defaults.
- ``"blocked"`` is NEVER inferred from any status name or provider category.
- ``new -> todo`` and ``done -> done`` may be derived deterministically.
- ``indeterminate`` and ``undefined`` remain UNMAPPED by default unless the
  caller opts into ``derive_indeterminate=True`` (which maps them to
  ``in_progress``).
- Every derived status emits an explicit ``STATUS_MAPPING_DERIVED``
  ``DataQualityCondition`` recording where the mapping came from, plus a
  human-review report listing every unmapped or derived status with issue
  counts and an explicit human decision note.
- No new canonical status categories are introduced.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Literal, Mapping

from shadow_orbit.types import DataQualityCondition


CANONICAL_STATUS_CATEGORIES: frozenset[str] = frozenset(
    {"todo", "in_progress", "blocked", "done", "unknown"}
)
_EXPLICIT_ALIASES: dict[str, str] = {"to_do": "todo"}

StatusProvenance = Literal["explicit", "derived_from_provider_category"]


@dataclass(frozen=True, slots=True)
class StatusMappingResult:
    """Deterministic configuration-layer status mapping output and review report."""

    status_mapping: dict[str, str]
    provenance: dict[str, StatusProvenance]
    unmapped_statuses: tuple[str, ...]
    data_quality_conditions: tuple[DataQualityCondition, ...]
    report: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_mapping": dict(self.status_mapping),
            "provenance": dict(self.provenance),
            "unmapped_statuses": list(self.unmapped_statuses),
            "data_quality_conditions": [
                {
                    "code": c.code,
                    "subject_key": c.subject_key,
                    "message": c.message,
                }
                for c in self.data_quality_conditions
            ],
            "report": [dict(row) for row in self.report],
        }


def _normalize_explicit_category(status_name: str, raw_category: Any) -> str:
    if not isinstance(raw_category, str) or not raw_category.strip():
        raise ValueError(
            f"Explicit mapping for status {status_name!r} must be a non-empty canonical category string."
        )
    norm = raw_category.strip().lower()
    norm = _EXPLICIT_ALIASES.get(norm, norm)
    if norm not in CANONICAL_STATUS_CATEGORIES:
        raise ValueError(
            f"Explicit mapping for status {status_name!r} uses non-canonical category {raw_category!r}. "
            f"Allowed canonical categories: {sorted(CANONICAL_STATUS_CATEGORIES)}."
        )
    return norm


def _unpack_observed_status(entry: Any) -> tuple[str, str | None, int]:
    if isinstance(entry, tuple) and len(entry) == 2:
        status_name, cat = entry
        count = 1
    elif isinstance(entry, dict):
        status_name = entry.get("status") or entry.get("name")
        cat = (
            entry.get("status_category_key")
            if "status_category_key" in entry
            else entry.get("statusCategory")
        )
        if isinstance(cat, dict):
            cat = cat.get("key")
        raw_count = entry.get("count", 1)
        if type(raw_count) is not int or raw_count < 0:
            raise ValueError(f"Invalid issue count {raw_count!r} for status {status_name!r}.")
        count = raw_count
    else:
        raise TypeError(
            "Each observed status entry must be a (status_name, provider_category) tuple or dict."
        )

    if not isinstance(status_name, str) or not status_name.strip():
        raise ValueError("Observed status name must be a non-empty string.")
    clean_status = status_name.strip()
    clean_cat = cat.strip().lower() if isinstance(cat, str) and cat.strip() else None
    return clean_status, clean_cat, count


def build_status_mapping(
    observed_statuses: Iterable[Any],
    *,
    explicit_mapping: Mapping[str, str] | None = None,
    derive_indeterminate: bool = False,
) -> StatusMappingResult:
    """Resolve explicit + provider-category-derived Jira status mappings cleanly."""
    if not isinstance(derive_indeterminate, bool):
        raise TypeError("derive_indeterminate must be a strict boolean.")

    explicit_clean: dict[str, str] = {}
    if explicit_mapping is not None:
        if not isinstance(explicit_mapping, Mapping):
            raise TypeError("explicit_mapping must be a mapping when provided.")
        for raw_status, raw_cat in explicit_mapping.items():
            if not isinstance(raw_status, str) or not raw_status.strip():
                raise ValueError("Explicit mapping status names must be non-empty strings.")
            clean_st = raw_status.strip()
            explicit_clean[clean_st] = _normalize_explicit_category(clean_st, raw_cat)

    issue_counts: dict[str, int] = defaultdict(int)
    observed_categories: dict[str, set[str]] = defaultdict(set)
    for entry in observed_statuses:
        clean_st, clean_cat, count = _unpack_observed_status(entry)
        issue_counts[clean_st] += count
        if clean_cat is not None:
            observed_categories[clean_st].add(clean_cat)

    all_statuses = sorted(set(issue_counts) | set(explicit_clean))

    status_mapping: dict[str, str] = {}
    provenance: dict[str, StatusProvenance] = {}
    unmapped_statuses: list[str] = []
    report_rows: list[dict[str, Any]] = []
    derived_pairs: list[tuple[str, str, str]] = []

    for status_name in all_statuses:
        cats = observed_categories.get(status_name, set())
        provider_cat: str | None = (
            next(iter(cats)) if len(cats) == 1 else (",".join(sorted(cats)) if cats else None)
        )
        issue_count = int(issue_counts.get(status_name, 0))

        if status_name in explicit_clean:
            status_mapping[status_name] = explicit_clean[status_name]
            provenance[status_name] = "explicit"
            continue

        derived_target: str | None = None
        if len(cats) == 1:
            sole_cat = next(iter(cats))
            if sole_cat == "new":
                derived_target = "todo"
            elif sole_cat == "done":
                derived_target = "done"
            elif sole_cat in {"indeterminate", "undefined"} and derive_indeterminate:
                derived_target = "in_progress"

        if derived_target is not None and provider_cat is not None:
            status_mapping[status_name] = derived_target
            provenance[status_name] = "derived_from_provider_category"
            derived_pairs.append((status_name, provider_cat, derived_target))
            report_rows.append(
                {
                    "status": status_name,
                    "decision_state": "derived_from_provider_category",
                    "mapped_category": derived_target,
                    "provider_status_category": provider_cat,
                    "issue_count": issue_count,
                    "decision_required": True,
                    "note": (
                        f"Status {status_name!r} ({issue_count} issue(s)) was derived as "
                        f"{derived_target!r} from provider statusCategory.key={provider_cat!r}; "
                        "a person must decide and confirm its canonical mapping."
                    ),
                }
            )
        else:
            unmapped_statuses.append(status_name)
            report_rows.append(
                {
                    "status": status_name,
                    "decision_state": "unmapped",
                    "mapped_category": None,
                    "provider_status_category": provider_cat,
                    "issue_count": issue_count,
                    "decision_required": True,
                    "note": (
                        f"Status {status_name!r} ({issue_count} issue(s), provider "
                        f"statusCategory.key={provider_cat!r}) is unmapped; a person must decide "
                        "its canonical mapping (including whether it represents 'blocked')."
                    ),
                }
            )

    conditions: list[DataQualityCondition] = []
    if derived_pairs:
        derived_summary = "; ".join(
            f"{st!r}->{target!r} (from provider statusCategory.key={pcat!r})"
            for st, pcat, target in derived_pairs
        )
        mode_note = (
            "derive_indeterminate=True enabled"
            if any(pcat in {"indeterminate", "undefined"} for _, pcat, _ in derived_pairs)
            else "default category derivation (new->todo, done->done)"
        )
        conditions.append(
            DataQualityCondition(
                code="STATUS_MAPPING_DERIVED",
                subject_key=None,
                message=(
                    f"Derived {len(derived_pairs)} status mapping(s) via {mode_note}: "
                    f"{derived_summary}."
                ),
            )
        )

    return StatusMappingResult(
        status_mapping=status_mapping,
        provenance=provenance,
        unmapped_statuses=tuple(unmapped_statuses),
        data_quality_conditions=tuple(conditions),
        report=tuple(report_rows),
    )
