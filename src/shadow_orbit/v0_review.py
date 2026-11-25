"""Project-agnostic V0 review projection over Track A and Track B engines.

Replaces synthetic fixture-specific assumptions in the frozen Milestone 1A/1B
modules with general, deterministic, data-driven projection and Markdown
rendering suitable for real V0 teams and offline evaluation harnesses.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Literal

from shadow_orbit.evaluation import (
    calculate_supporting_facts,
    evaluate_week_one_rules,
)
from shadow_orbit.evidence_assembly import validate_evidence_bundle
from shadow_orbit.evidence_evaluation import (
    EvidenceBundleEvaluationResult,
    evaluate_evidence_bundle,
    serialize_track_b_finding,
)
from shadow_orbit.evidence_types import (
    EvidenceBundle,
    QualityIssue,
    serialize_quality_issue,
)
from shadow_orbit.human_state import Commitment, PriorHumanState
from shadow_orbit.temporal import (
    blocked_since,
    completion_time,
    is_overdue,
    is_within_half_open_period,
    last_meaningful_status_change,
)
from shadow_orbit.types import (
    NormalizedFixture,
    RuleMatch,
    SuppressedEvaluation,
    ValidatedFixture,
    WorkItem,
)


SourceCoverageStatus = Literal[
    "OBSERVED",
    "EMPTY",
    "UNAVAILABLE",
    "PARTIAL",
    "NOT_REQUESTED",
]

VALID_SOURCE_COVERAGE_STATUSES: frozenset[str] = frozenset(
    {
        "OBSERVED",
        "EMPTY",
        "UNAVAILABLE",
        "PARTIAL",
        "NOT_REQUESTED",
    }
)

DEFAULT_OUT_OF_BAND_NOTE = (
    "Out-of-band channels (deployment telemetry, CI/CD logs, chat, and "
    "client email or verbal approvals) are not captured."
)

_RULE_PHRASES: dict[str, str] = {
    "BLOCKED_HIGH_PRIORITY": "blocked high-priority work",
    "OVERDUE_HIGH_PRIORITY": "overdue high-priority work",
    "STALLED_WORK": "stalled in-progress work",
}

_EVIDENCE_ROLE_ORDER: dict[str, int] = {
    "source_work_item": 0,
    "blocked_status_transition": 1,
    "last_meaningful_status_transition": 1,
    "priority_value": 2,
    "due_date": 3,
    "evaluation_cutoff": 4,
}


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_or_none(value: datetime | None) -> str | None:
    return _iso(value) if value is not None else None


def _display_date(value: datetime) -> str:
    return f"{value.day} {value.strftime('%B')}"


def _require_aware_datetime(value: datetime, field_name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be a timezone-aware datetime.")
    return value


@dataclass(frozen=True, slots=True)
class SourceCoverage:
    """Explicit per-source coverage disclosure for a V0 review projection."""

    jira_status: SourceCoverageStatus
    github_status: SourceCoverageStatus
    source_cutoff_at: datetime | None = None
    out_of_band_note: str = DEFAULT_OUT_OF_BAND_NOTE

    def __post_init__(self) -> None:
        if self.jira_status not in VALID_SOURCE_COVERAGE_STATUSES:
            raise ValueError(
                f"Invalid jira_status {self.jira_status!r}. "
                f"Expected one of {sorted(VALID_SOURCE_COVERAGE_STATUSES)}."
            )
        if self.github_status not in VALID_SOURCE_COVERAGE_STATUSES:
            raise ValueError(
                f"Invalid github_status {self.github_status!r}. "
                f"Expected one of {sorted(VALID_SOURCE_COVERAGE_STATUSES)}."
            )
        if self.source_cutoff_at is not None:
            _require_aware_datetime(self.source_cutoff_at, "source_cutoff_at")
        if not isinstance(self.out_of_band_note, str) or not self.out_of_band_note.strip():
            raise ValueError("out_of_band_note must be a non-empty string.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "jira_status": self.jira_status,
            "github_status": self.github_status,
            "source_cutoff_at": _iso_or_none(self.source_cutoff_at),
            "out_of_band_note": self.out_of_band_note,
        }


def _track_a_finding_id(
    review_label: str,
    subject_key: str,
    underlying_matches: list[dict[str, Any]],
) -> str:
    sorted_rules = sorted(m["rule_key"] for m in underlying_matches)
    rule_tag = (
        sorted_rules[0].lower()
        if len(sorted_rules) == 1
        else "_".join(rule.lower() for rule in sorted_rules)
    )
    canonical = json.dumps(
        {
            "track": "A",
            "review_label": review_label,
            "subject_key": subject_key,
            "rules": sorted_rules,
            "underlying_matches": underlying_matches,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"track_a_{rule_tag}_{digest}"


def _condition_summary(rule_keys: tuple[str, ...]) -> str:
    phrases = [_RULE_PHRASES.get(key, key.lower().replace("_", " ")) for key in rule_keys]
    if len(phrases) == 1:
        return f"Triggered attention condition: {phrases[0]}."
    if len(phrases) == 2:
        return f"Multiple attention conditions: {phrases[0]} and {phrases[1]}."
    joined = ", ".join(phrases[:-1]) + f", and {phrases[-1]}"
    return f"Multiple attention conditions: {joined}."


def _build_material_values(
    item: WorkItem,
    matches: list[RuleMatch],
    fixture: NormalizedFixture,
) -> dict[str, Any]:
    status_mapping = fixture.raw_document.get("configuration", {}).get("status_mapping", {})
    rule_keys = {m.rule_key for m in matches}
    values: dict[str, Any] = {
        "priority": item.source_priority,
        "priority_band": item.priority_band,
        "status": item.source_status,
        "status_category": item.status_category,
        "due_at": _iso_or_none(item.due_at),
        "source_cutoff_at": _iso(fixture.review_period.source_cutoff_at),
        "review_cutoff_at": _iso(fixture.review_period.review_cutoff_at),
    }
    if "BLOCKED_HIGH_PRIORITY" in rule_keys:
        began_at = blocked_since(item, status_mapping=status_mapping)
        values["blocked_since"] = _iso_or_none(began_at)
    if "STALLED_WORK" in rule_keys:
        last_change = last_meaningful_status_change(item)
        stalled_match = next(m for m in matches if m.rule_key == "STALLED_WORK")
        threshold = fixture.raw_document.get("configuration", {}).get(
            "stalled_threshold_complete_days"
        )
        values["last_meaningful_status_change_at"] = _iso_or_none(last_change)
        values["elapsed_complete_days"] = stalled_match.observed.get("elapsed_complete_days")
        if last_change is not None:
            values["elapsed_seconds"] = int(
                (fixture.review_period.review_cutoff_at - last_change).total_seconds()
            )
        values["stalled_threshold_complete_days"] = threshold
    return values


def _prior_disposition_for_subject(
    subject_key: str,
    subject_matches: list[RuleMatch],
    prior_human_state: PriorHumanState | None,
) -> dict[str, Any] | None:
    if prior_human_state is None:
        return None
    feedback_map = {fb.subject_key: fb for fb in prior_human_state.finding_feedback}
    feedback = feedback_map.get(subject_key)
    if feedback is None:
        return None
    current_rules = {m.rule_key for m in subject_matches}
    if not current_rules.intersection(feedback.related_rule_keys):
        return None

    result: dict[str, Any] = {
        "prior_review_label": prior_human_state.prior_review_label,
        "related_prior_rules": list(feedback.related_rule_keys),
        "product_disposition": feedback.product_disposition,
        "learning_classification": feedback.learning_classification,
        "reason": feedback.reason,
    }
    if feedback.reason is not None:
        display_disp = feedback.product_disposition.replace("_", " ")
        result["manager_message"] = (
            f"Prior review ({prior_human_state.prior_review_label}) disposition: "
            f"{display_disp} — '{feedback.reason}'. The condition remains present."
        )
    return result


def _build_track_a_findings(
    fixture: NormalizedFixture,
    matches: tuple[RuleMatch, ...],
    prior_human_state: PriorHumanState | None,
) -> list[dict[str, Any]]:
    grouped: dict[str, list[RuleMatch]] = defaultdict(list)
    for match in matches:
        grouped[match.subject_key].append(match)

    items_by_key = {item.key: item for item in fixture.work_items}
    findings: list[dict[str, Any]] = []

    for subject_key in sorted(grouped):
        subject_matches = sorted(grouped[subject_key], key=lambda m: m.rule_key)
        item = items_by_key[subject_key]
        sorted_rule_keys = tuple(m.rule_key for m in subject_matches)

        evidence: list[dict[str, str]] = []
        seen_refs: set[tuple[str, str]] = set()
        for match in subject_matches:
            for ref in match.evidence_references:
                ident = (ref["reference"], ref["role"])
                if ident not in seen_refs:
                    evidence.append(dict(ref))
                    seen_refs.add(ident)
        evidence.sort(
            key=lambda ref: (
                _EVIDENCE_ROLE_ORDER.get(ref["role"], 99),
                ref["reference"],
                ref["role"],
            )
        )

        underlying = [
            {
                "rule_key": m.rule_key,
                "rule_version": m.rule_version,
                "observed": m.observed,
                "threshold": m.threshold,
                "calculation": m.calculation,
                "deterministic_explanation": m.deterministic_explanation,
            }
            for m in subject_matches
        ]

        explanation = (
            subject_matches[0].deterministic_explanation
            if len(subject_matches) == 1
            else " ".join(m.deterministic_explanation for m in subject_matches)
        )

        finding_id = _track_a_finding_id(
            fixture.review_period.label,
            subject_key,
            underlying,
        )

        findings.append(
            {
                "finding_id": finding_id,
                "track": "A",
                "subject_key": subject_key,
                "title": item.title,
                "rule_keys": list(sorted_rule_keys),
                "condition_summary": _condition_summary(sorted_rule_keys),
                "deterministic_explanation": explanation,
                "material_values": _build_material_values(item, subject_matches, fixture),
                "underlying_matches": underlying,
                "evidence_references": evidence,
                "data_quality_state": (
                    "partial"
                    if any(m.data_quality_state != "complete" for m in subject_matches)
                    else "complete"
                ),
                "prior_disposition": _prior_disposition_for_subject(
                    subject_key,
                    subject_matches,
                    prior_human_state,
                ),
            }
        )

    return findings


def _known_incomplete(item: WorkItem) -> bool:
    return item.status_category in {"todo", "in_progress", "blocked"}


def _known_complete(item: WorkItem) -> bool:
    return item.status_category == "done"


def _status_transition(
    item: WorkItem,
    *,
    after: datetime,
    no_later_than: datetime,
    status_mapping: dict[str, str],
    from_category: str | None = None,
    to_category: str | None = None,
):
    matches = [
        change
        for change in item.changes
        if (
            change.field == "status"
            and change.changed_at > after
            and change.changed_at <= no_later_than
            and (
                from_category is None
                or status_mapping.get(change.from_value) == from_category
            )
            and (
                to_category is None
                or status_mapping.get(change.to_value) == to_category
            )
        )
    ]
    return max(matches, key=lambda c: c.changed_at, default=None)


def _compute_generic_work_item_deltas(
    prior: NormalizedFixture,
    current: NormalizedFixture,
) -> list[dict[str, Any]]:
    prior_items = {item.key: item for item in prior.work_items}
    current_items = {item.key: item for item in current.work_items}
    status_mapping = current.raw_document.get("configuration", {}).get("status_mapping", {})
    deltas: list[dict[str, Any]] = []

    for key in sorted(current_items):
        current_item = current_items[key]
        prior_item = prior_items.get(key)

        if prior_item is None:
            if is_within_half_open_period(current_item.created_at, current.review_period):
                deltas.append(
                    {
                        "delta_key": "newly_introduced",
                        "delta_version": "1",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "deterministic_explanation": (
                            f"{key} was created on "
                            f"{_display_date(current_item.created_at)} "
                            "during this review period."
                        ),
                        "previous_values": None,
                        "current_values": {
                            "created_at": _iso(current_item.created_at),
                            "status": current_item.source_status,
                            "status_category": current_item.status_category,
                            "priority": current_item.source_priority,
                        },
                        "evidence_references": [f"work_item:{key}"],
                    }
                )

            blocked_change = _status_transition(
                current_item,
                after=prior.review_period.source_cutoff_at,
                no_later_than=current.review_period.source_cutoff_at,
                status_mapping=status_mapping,
                to_category="blocked",
            )
            if current_item.status_category == "blocked" and blocked_change is not None:
                deltas.append(
                    {
                        "delta_key": "newly_blocked",
                        "delta_version": "1",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "deterministic_explanation": (
                            f"{key} transitioned from {blocked_change.from_value} to "
                            f"{current_item.source_status} on "
                            f"{_display_date(blocked_change.changed_at)} and remained blocked "
                            "at the current source snapshot."
                        ),
                        "previous_values": {"status": blocked_change.from_value},
                        "current_values": {
                            "status": current_item.source_status,
                            "status_category": "blocked",
                            "blocked_since": _iso(blocked_change.changed_at),
                        },
                        "evidence_references": [
                            f"work_item:{key}",
                            f"change:{key}:status:{_iso(blocked_change.changed_at)}",
                        ],
                    }
                )
            continue

        completed_at = completion_time(current_item, status_mapping=status_mapping)
        if (
            _known_incomplete(prior_item)
            and _known_complete(current_item)
            and completed_at is not None
            and is_within_half_open_period(completed_at, current.review_period)
        ):
            deltas.append(
                {
                    "delta_key": "became_completed",
                    "delta_version": "1",
                    "subject_type": "work_item",
                    "subject_key": key,
                    "deterministic_explanation": (
                        f"{key} moved from {prior_item.source_status} to "
                        f"{current_item.source_status} on {_display_date(completed_at)} "
                        "and became completed during this review period."
                    ),
                    "previous_values": {
                        "status": prior_item.source_status,
                        "status_category": prior_item.status_category,
                    },
                    "current_values": {
                        "status": current_item.source_status,
                        "status_category": current_item.status_category,
                        "resolved_at": _iso(completed_at),
                    },
                    "evidence_references": [
                        f"work_item:{key}",
                        f"change:{key}:status:{_iso(completed_at)}",
                    ],
                }
            )

        if prior_item.status_category != "blocked" and current_item.status_category == "blocked":
            blocked_change = _status_transition(
                current_item,
                after=prior.review_period.source_cutoff_at,
                no_later_than=current.review_period.source_cutoff_at,
                status_mapping=status_mapping,
                to_category="blocked",
            )
            if blocked_change is not None or prior_item.status_category in {
                "todo",
                "in_progress",
                "done",
            }:
                if blocked_change is not None:
                    explanation = (
                        f"{key} moved from {blocked_change.from_value} to "
                        f"{current_item.source_status} on "
                        f"{_display_date(blocked_change.changed_at)} and became blocked "
                        "in the current source snapshot."
                    )
                    ev_refs = [
                        f"work_item:{key}",
                        f"change:{key}:status:{_iso(blocked_change.changed_at)}",
                    ]
                    blocked_since_str = _iso(blocked_change.changed_at)
                else:
                    explanation = (
                        f"{key} moved from {prior_item.source_status} to "
                        f"{current_item.source_status} and became blocked in the "
                        "current source snapshot."
                    )
                    ev_refs = [f"work_item:{key}"]
                    blocked_since_str = None

                deltas.append(
                    {
                        "delta_key": "newly_blocked",
                        "delta_version": "1",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "deterministic_explanation": explanation,
                        "previous_values": {
                            "status": prior_item.source_status,
                            "status_category": prior_item.status_category,
                        },
                        "current_values": {
                            "status": current_item.source_status,
                            "status_category": "blocked",
                            "blocked_since": blocked_since_str,
                        },
                        "evidence_references": ev_refs,
                    }
                )

        unblocked_change = _status_transition(
            current_item,
            after=prior.review_period.source_cutoff_at,
            no_later_than=current.review_period.source_cutoff_at,
            status_mapping=status_mapping,
            from_category="blocked",
        )
        if (
            prior_item.status_category == "blocked"
            and current_item.status_category not in {"blocked", "unknown"}
            and unblocked_change is not None
        ):
            deltas.append(
                {
                    "delta_key": "newly_unblocked",
                    "delta_version": "1",
                    "subject_type": "work_item",
                    "subject_key": key,
                    "deterministic_explanation": (
                        f"{key} changed from {prior_item.source_status} to "
                        f"{current_item.source_status} on "
                        f"{_display_date(unblocked_change.changed_at)} and was no longer "
                        "blocked in the current source snapshot."
                    ),
                    "previous_values": {
                        "status": prior_item.source_status,
                        "status_category": prior_item.status_category,
                    },
                    "current_values": {
                        "status": current_item.source_status,
                        "status_category": current_item.status_category,
                    },
                    "evidence_references": [
                        f"work_item:{key}",
                        f"change:{key}:status:{_iso(unblocked_change.changed_at)}",
                    ],
                }
            )

        if prior_item.due_at != current_item.due_at:
            due_changes = [
                change
                for change in current_item.changes
                if (
                    change.field == "due_at"
                    and change.changed_at > prior.review_period.source_cutoff_at
                    and change.changed_at <= current.review_period.source_cutoff_at
                )
            ]
            if due_changes:
                due_change = max(due_changes, key=lambda c: c.changed_at)
                prior_text = _display_date(prior_item.due_at) if prior_item.due_at else None
                current_text = (
                    _display_date(current_item.due_at) if current_item.due_at else None
                )
                if prior_text and current_text:
                    due_explanation = (
                        f"{key}'s due date changed from {prior_text} to {current_text}."
                    )
                elif current_text:
                    due_explanation = f"{key} received a due date of {current_text}."
                else:
                    due_explanation = (
                        f"{key}'s previous due date of {prior_text} was removed."
                    )
                deltas.append(
                    {
                        "delta_key": "due_date_changed",
                        "delta_version": "1",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "deterministic_explanation": due_explanation,
                        "previous_values": {"due_at": _iso_or_none(prior_item.due_at)},
                        "current_values": {"due_at": _iso_or_none(current_item.due_at)},
                        "evidence_references": [
                            f"work_item:{key}",
                            f"change:{key}:due_at:{_iso(due_change.changed_at)}",
                        ],
                    }
                )

        prior_overdue = (
            prior_item.due_at is not None
            and _known_incomplete(prior_item)
            and is_overdue(prior_item.due_at, prior.review_period.review_cutoff_at)
        )
        current_overdue = (
            current_item.due_at is not None
            and _known_incomplete(current_item)
            and is_overdue(current_item.due_at, current.review_period.review_cutoff_at)
        )
        if not prior_overdue and current_overdue:
            assert current_item.due_at is not None
            deltas.append(
                {
                    "delta_key": "newly_overdue",
                    "delta_version": "1",
                    "subject_type": "work_item",
                    "subject_key": key,
                    "deterministic_explanation": (
                        f"{key} was not overdue at the {prior.review_period.label} cutoff. "
                        f"Its due date passed on {_display_date(current_item.due_at)}, and it "
                        f"remained {current_item.source_status} at the current source snapshot."
                    ),
                    "previous_values": {
                        "due_at": _iso_or_none(prior_item.due_at),
                        "was_overdue_at_prior_review_cutoff": False,
                    },
                    "current_values": {
                        "due_at": _iso(current_item.due_at),
                        "is_overdue_at_current_review_cutoff": True,
                        "status": current_item.source_status,
                    },
                    "evidence_references": [
                        f"work_item:{key}",
                        f"review:{prior.review_period.label}:review_cutoff_at",
                        f"review:{current.review_period.label}:review_cutoff_at",
                    ],
                }
            )

    order = {
        "became_completed": 0,
        "newly_unblocked": 1,
        "due_date_changed": 2,
        "newly_overdue": 3,
        "newly_introduced": 4,
        "newly_blocked": 5,
    }
    deltas.sort(key=lambda d: (order[d["delta_key"]], d["subject_key"]))
    return deltas


def _compute_generic_commitment_deltas(
    human_state: PriorHumanState | None,
    *,
    prior_prepared_commitment_keys: frozenset[str],
    prior_review_cutoff: datetime,
    current_review_cutoff: datetime,
    current_review_label: str,
) -> list[dict[str, Any]]:
    if human_state is None:
        return []

    deltas: list[dict[str, Any]] = []
    for c in sorted(human_state.commitments, key=lambda item: item.external_key):
        if c.external_key not in prior_prepared_commitment_keys:
            deltas.append(
                {
                    "delta_key": "commitment_created",
                    "delta_version": "1",
                    "subject_type": "commitment",
                    "subject_key": c.external_key,
                    "deterministic_explanation": (
                        f"{c.external_key} first appears in {current_review_label}. "
                        f"It originated during {c.origin_review_label} on "
                        f"{_display_date(c.created_at)}."
                    ),
                    "previous_values": None,
                    "current_values": {
                        "origin_review_label": c.origin_review_label,
                        "created_at": _iso(c.created_at),
                        "status": c.status_at_current_preparation,
                    },
                    "evidence_references": [
                        f"commitment:{c.external_key}",
                        f"review:{c.origin_review_label}",
                    ],
                }
            )

        if (
            c.status_at_current_preparation == "open"
            and prior_review_cutoff <= c.due_at < current_review_cutoff
        ):
            deltas.append(
                {
                    "delta_key": "commitment_newly_overdue",
                    "delta_version": "1",
                    "subject_type": "commitment",
                    "subject_key": c.external_key,
                    "deterministic_explanation": (
                        f"{c.external_key} was due on {_display_date(c.due_at)} and "
                        f"remained open at the {current_review_label} cutoff."
                    ),
                    "previous_values": {"was_overdue_at_prior_review_cutoff": False},
                    "current_values": {
                        "due_at": _iso(c.due_at),
                        "status": c.status_at_current_preparation,
                        "is_overdue_at_current_review_cutoff": True,
                    },
                    "evidence_references": [
                        f"commitment:{c.external_key}",
                        f"review:{current_review_label}:review_cutoff_at",
                    ],
                }
            )

        if c.status_at_current_preparation == "open":
            deltas.append(
                {
                    "delta_key": "commitment_still_open",
                    "delta_version": "1",
                    "subject_type": "commitment",
                    "subject_key": c.external_key,
                    "deterministic_explanation": (
                        f"{c.external_key} remained open when {current_review_label} "
                        "was prepared."
                    ),
                    "previous_values": {"status": c.status_at_prior_review_completion},
                    "current_values": {"status": c.status_at_current_preparation},
                    "evidence_references": [f"commitment:{c.external_key}"],
                }
            )
        elif (
            c.status_at_current_preparation in {"completed", "cancelled", "superseded"}
            and c.status_at_prior_review_completion != c.status_at_current_preparation
        ):
            deltas.append(
                {
                    "delta_key": f"commitment_{c.status_at_current_preparation}",
                    "delta_version": "1",
                    "subject_type": "commitment",
                    "subject_key": c.external_key,
                    "deterministic_explanation": (
                        f"{c.external_key} transitioned from "
                        f"{c.status_at_prior_review_completion} to "
                        f"{c.status_at_current_preparation} prior to {current_review_label}."
                    ),
                    "previous_values": {"status": c.status_at_prior_review_completion},
                    "current_values": {"status": c.status_at_current_preparation},
                    "evidence_references": [f"commitment:{c.external_key}"],
                }
            )

    order = {
        "commitment_created": 0,
        "commitment_newly_overdue": 1,
        "commitment_still_open": 2,
        "commitment_completed": 3,
        "commitment_cancelled": 4,
        "commitment_superseded": 5,
    }
    deltas.sort(key=lambda d: (order.get(d["delta_key"], 99), d["subject_key"]))
    return deltas


def _build_commitments_section(
    prior_human_state: PriorHumanState | None,
    current: NormalizedFixture,
) -> dict[str, Any]:
    if prior_human_state is None:
        return {
            "total_count": 0,
            "open_count": 0,
            "overdue_open_count": 0,
            "completed_count": 0,
            "cancelled_count": 0,
            "superseded_count": 0,
            "items": [],
            "carried_forward_items": [],
            "terminal_items": [],
        }

    cutoff = current.review_period.review_cutoff_at
    current_label = current.review_period.label

    all_items: list[dict[str, Any]] = []
    carried_forward: list[dict[str, Any]] = []
    terminal_items: list[dict[str, Any]] = []

    counts = {
        "open": 0,
        "completed": 0,
        "cancelled": 0,
        "superseded": 0,
    }
    overdue_open_count = 0

    for c in sorted(prior_human_state.commitments, key=lambda item: item.external_key):
        status = c.status_at_current_preparation
        counts[status] = counts.get(status, 0) + 1
        derived_overdue = status == "open" and c.due_at < cutoff
        if derived_overdue:
            overdue_open_count += 1

        ev_refs = [
            f"commitment:{c.external_key}",
            f"review:{c.origin_review_label}",
        ]
        if c.origin_decision_key is not None:
            ev_refs.append(f"decision:{c.origin_decision_key}")
        ev_refs.append(f"review:{current_label}:review_cutoff_at")

        if status == "open":
            if derived_overdue:
                explanation = (
                    f"Commitment {c.external_key} originated in {c.origin_review_label}, "
                    f"was due on {_display_date(c.due_at)}, and remained open past the "
                    f"{current_label} review cutoff."
                )
            else:
                explanation = (
                    f"Commitment {c.external_key} originated in {c.origin_review_label}, "
                    f"is due on {_display_date(c.due_at)}, and remains open in {current_label}."
                )
        else:
            explanation = (
                f"Commitment {c.external_key} originated in {c.origin_review_label} "
                f"and has terminal status '{status}' at {current_label} preparation."
            )

        entry = {
            "external_key": c.external_key,
            "origin_review_label": c.origin_review_label,
            "origin_decision_key": c.origin_decision_key,
            "summary": c.summary,
            "owner": c.owner,
            "due_at": _iso(c.due_at),
            "created_at": _iso(c.created_at),
            "normally_lives": c.normally_lives,
            "status_at_prior_review_completion": c.status_at_prior_review_completion,
            "status_at_preparation": status,
            "overdue": derived_overdue,
            "due_state_at_preparation": (
                "overdue" if derived_overdue else ("on_track" if status == "open" else status)
            ),
            "deterministic_explanation": explanation,
            "evidence_references": ev_refs,
        }
        all_items.append(entry)
        if status == "open":
            carried_forward.append(entry)
        else:
            terminal_items.append(entry)

    return {
        "total_count": len(all_items),
        "open_count": counts["open"],
        "overdue_open_count": overdue_open_count,
        "completed_count": counts["completed"],
        "cancelled_count": counts["cancelled"],
        "superseded_count": counts["superseded"],
        "items": all_items,
        "carried_forward_items": carried_forward,
        "terminal_items": terminal_items,
    }


def _build_limitations_section(
    validated_jira: ValidatedFixture,
    normalized_jira: NormalizedFixture,
    source_coverage: SourceCoverage,
    suppressed_track_a: tuple[SuppressedEvaluation, ...],
    track_b_result: EvidenceBundleEvaluationResult | None,
    bundle_quality_issues: tuple[QualityIssue, ...],
) -> dict[str, Any]:
    conditions: list[dict[str, Any]] = []

    unknown_status_items = sorted(
        (
            {"key": item.key, "source_status": item.source_status}
            for item in normalized_jira.work_items
            if item.status_category == "unknown"
        ),
        key=lambda row: row["key"],
    )
    for row in unknown_status_items:
        conditions.append(
            {
                "code": "UNKNOWN_STATUS",
                "subject_key": row["key"],
                "source_status": row["source_status"],
                "message": (
                    f"{row['key']} has unmapped status {row['source_status']!r}, so "
                    "completion-dependent determinations are marked indeterminate."
                ),
            }
        )

    incomplete_history_keys = sorted(
        item.key for item in normalized_jira.work_items if not item.history_complete
    )
    for key in incomplete_history_keys:
        conditions.append(
            {
                "code": "INCOMPLETE_HISTORY",
                "subject_key": key,
                "message": (
                    f"{key} has incomplete status history; duration-based stalled checks "
                    "are suppressed."
                ),
            }
        )

    missing_due_keys = sorted(
        item.key for item in normalized_jira.work_items if item.due_at is None
    )
    if missing_due_keys:
        conditions.append(
            {
                "code": "MISSING_DUE_DATES",
                "subject_key": None,
                "affected_keys": missing_due_keys,
                "count": len(missing_due_keys),
                "message": (
                    f"{len(missing_due_keys)} work item(s) have no due_at timestamp; "
                    "overdue evaluation is unavailable for those items."
                ),
            }
        )

    quarantined = [
        {
            "source_key": q.source_key,
            "source_id": q.source_id,
            "reason_code": q.reason_code,
            "reason": q.reason,
        }
        for q in validated_jira.quarantined_records
    ]

    data_quality_conditions = [
        {
            "code": c.code,
            "subject_key": c.subject_key,
            "message": c.message,
        }
        for c in normalized_jira.data_quality_conditions
    ]

    suppressed_a = [
        {
            "subject_key": s.subject_key,
            "rule_key": s.rule_key,
            "reason": s.reason,
        }
        for s in suppressed_track_a
    ]

    suppressed_b = (
        [serialize_track_b_finding(s) for s in track_b_result.suppressed_evaluations]
        if track_b_result is not None
        else []
    )

    serialized_bundle_issues = [serialize_quality_issue(q) for q in bundle_quality_issues]

    coverage_gaps: list[dict[str, Any]] = []
    if source_coverage.jira_status != "OBSERVED":
        coverage_gaps.append(
            {
                "source_kind": "jira",
                "status": source_coverage.jira_status,
                "message": (
                    f"Jira coverage is {source_coverage.jira_status}; findings reflect "
                    "only accepted in-scope records."
                ),
            }
        )
    if source_coverage.github_status != "OBSERVED":
        coverage_gaps.append(
            {
                "source_kind": "github",
                "status": source_coverage.github_status,
                "message": (
                    f"GitHub coverage is {source_coverage.github_status}; "
                    "cross-system findings must not be inferred from absent evidence."
                ),
            }
        )

    return {
        "condition_count": len(conditions),
        "conditions": conditions,
        "quarantined_record_count": len(quarantined),
        "quarantined_records": quarantined,
        "data_quality_condition_count": len(data_quality_conditions),
        "data_quality_conditions": data_quality_conditions,
        "missing_due_date_count": len(missing_due_keys),
        "missing_due_date_keys": missing_due_keys,
        "suppressed_track_a_count": len(suppressed_a),
        "suppressed_track_a_evaluations": suppressed_a,
        "suppressed_track_b_count": len(suppressed_b),
        "suppressed_track_b_evaluations": suppressed_b,
        "bundle_quality_issue_count": len(serialized_bundle_issues),
        "bundle_quality_issues": serialized_bundle_issues,
        "source_coverage_gaps": coverage_gaps,
        "out_of_band_note": source_coverage.out_of_band_note,
    }


def _work_item_index_rows(fixture: NormalizedFixture) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in sorted(fixture.work_items, key=lambda w: w.key):
        rows.append(
            {
                "key": item.key,
                "source_id": item.source_id,
                "title": item.title,
                "item_type": item.item_type,
                "source_status": item.source_status,
                "status_category": item.status_category,
                "source_priority": item.source_priority,
                "priority_band": item.priority_band,
                "assignee": item.assignee,
                "created_at": _iso(item.created_at),
                "updated_at": _iso(item.updated_at),
                "resolved_at": _iso_or_none(item.resolved_at),
                "due_at": _iso_or_none(item.due_at),
                "planned_at_period_start": item.planned_at_period_start,
                "history_complete": item.history_complete,
            }
        )
    return rows


def build_v0_review_projection(
    *,
    validated_jira: ValidatedFixture,
    normalized_jira: NormalizedFixture,
    source_coverage: SourceCoverage,
    evidence_bundle: EvidenceBundle | None = None,
    fixtures_by_id: dict[str, Any] | None = None,
    prior_normalized_jira: NormalizedFixture | None = None,
    prior_human_state: PriorHumanState | None = None,
    prior_prepared_commitment_keys: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Build a generic, deterministic V0 review projection over Track A + Track B."""
    raw_doc = normalized_jira.raw_document
    period = normalized_jira.review_period
    config = raw_doc.get("configuration", {})
    priority_mapping = config.get("priority_mapping", {})
    high_priority_source_values = sorted(
        src_val for src_val, band in priority_mapping.items() if band == "high"
    )

    matches, suppressed_track_a = evaluate_week_one_rules(normalized_jira)
    track_a_findings = _build_track_a_findings(
        normalized_jira,
        matches,
        prior_human_state,
    )

    bundle_quality_issues: tuple[QualityIssue, ...] = ()
    track_b_result: EvidenceBundleEvaluationResult | None = None
    track_b_findings: list[dict[str, Any]] = []
    track_b_summary: dict[str, Any] | None = None

    if evidence_bundle is not None:
        bundle_quality_issues = validate_evidence_bundle(
            evidence_bundle,
            fixtures_by_id=fixtures_by_id,
        )
        track_b_result = evaluate_evidence_bundle(
            evidence_bundle,
            review_period=period,
        )
        for tb_finding in track_b_result.findings:
            serialized = serialize_track_b_finding(tb_finding)
            serialized["track"] = "B"
            track_b_findings.append(serialized)
        track_b_summary = {
            "evaluation_id": track_b_result.evaluation_id,
            "bundle_id": track_b_result.bundle_id,
            "evaluated_at": track_b_result.evaluated_at,
            **track_b_result.summary,
        }

    if prior_normalized_jira is not None:
        work_deltas = _compute_generic_work_item_deltas(
            prior_normalized_jira,
            normalized_jira,
        )
        commitment_deltas = _compute_generic_commitment_deltas(
            prior_human_state,
            prior_prepared_commitment_keys=prior_prepared_commitment_keys,
            prior_review_cutoff=prior_normalized_jira.review_period.review_cutoff_at,
            current_review_cutoff=period.review_cutoff_at,
            current_review_label=period.label,
        )
        changes_since_prior: dict[str, Any] = {
            "available": True,
            "prior_review_label": prior_normalized_jira.review_period.label,
            "work_item_deltas": work_deltas,
            "commitment_deltas": commitment_deltas,
            "work_item_delta_count": len(work_deltas),
            "commitment_delta_count": len(commitment_deltas),
        }
    else:
        changes_since_prior = {
            "available": False,
            "prior_review_label": None,
            "message": "No prior review period is available for comparison.",
            "work_item_deltas": [],
            "commitment_deltas": [],
            "work_item_delta_count": 0,
            "commitment_delta_count": 0,
        }

    commitments_section = _build_commitments_section(
        prior_human_state,
        normalized_jira,
    )

    limitations_section = _build_limitations_section(
        validated_jira,
        normalized_jira,
        source_coverage,
        suppressed_track_a,
        track_b_result,
        bundle_quality_issues,
    )

    org = raw_doc.get("organization", {})
    team = raw_doc.get("team", {})
    project = raw_doc.get("project", {})

    return {
        "projection_version": "v0-review-projection-v1",
        "fixture_id": raw_doc.get("fixture_id"),
        "review": {
            "organization_key": org.get("external_key"),
            "organization_name": org.get("name"),
            "team_key": team.get("external_key"),
            "team_name": team.get("name"),
            "project_key": project.get("project_key"),
            "label": period.label,
            "starts_at": _iso(period.starts_at),
            "ends_at_exclusive": _iso(period.ends_at_exclusive),
            "review_cutoff_at": _iso(period.review_cutoff_at),
            "source_cutoff_at": _iso(period.source_cutoff_at),
            "comparison_available": prior_normalized_jira is not None,
            "prior_review_label": (
                prior_normalized_jira.review_period.label
                if prior_normalized_jira is not None
                else None
            ),
        },
        "configuration": {
            "planning_basis": config.get("planning_basis"),
            "stalled_threshold_complete_days": config.get(
                "stalled_threshold_complete_days"
            ),
            "high_priority_source_values": high_priority_source_values,
            "status_mapping": dict(
                sorted(config.get("status_mapping", {}).items())
            ),
        },
        "source_coverage": source_coverage.to_dict(),
        "supporting_facts": calculate_supporting_facts(normalized_jira),
        "work_items_index": _work_item_index_rows(normalized_jira),
        "track_a_findings": track_a_findings,
        "track_b_findings": track_b_findings,
        "track_b_summary": track_b_summary,
        "changes_since_prior_review": changes_since_prior,
        "commitments": commitments_section,
        "limitations": limitations_section,
    }


def serialize_v0_projection(projection: dict[str, Any]) -> str:
    """Serialize a V0 review projection to canonical deterministic JSON."""
    return (
        json.dumps(
            projection,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )


def render_v0_review_markdown(projection: dict[str, Any]) -> str:
    """Render a compact, traceable Markdown manager brief from a V0 projection."""
    review = projection["review"]
    cov = projection["source_coverage"]
    facts = projection["supporting_facts"]
    track_a = projection.get("track_a_findings", [])
    track_b = projection.get("track_b_findings", [])
    changes = projection["changes_since_prior_review"]
    commitments = projection["commitments"]
    limitations = projection["limitations"]

    project_label = review.get("project_key") or "UNKNOWN_PROJECT"
    review_label = review.get("label") or "UNKNOWN_PERIOD"

    lines: list[str] = [
        f"# ORBIT Review Brief — {project_label} ({review_label})",
        "",
        "## Period & Freshness",
        f"- **Window:** `{review.get('starts_at')}` to `{review.get('ends_at_exclusive')}` (exclusive)",
        f"- **Review Cutoff:** `{review.get('review_cutoff_at')}`",
        f"- **Source Cutoff:** `{review.get('source_cutoff_at')}`",
        (
            f"- **Source Coverage:** Jira `{cov.get('jira_status')}`, "
            f"GitHub `{cov.get('github_status')}`"
        ),
        (
            f"- **Work Items:** {facts.get('accepted_work_item_count', 0)} accepted | "
            f"{facts.get('completed_during_period_count', 0)} completed | "
            f"{facts.get('blocked_at_source_cutoff_count', 0)} blocked | "
            f"{facts.get('indeterminate_at_period_end_count', 0)} indeterminate"
        ),
        f"- **Out-of-Band Note:** {cov.get('out_of_band_note')}",
        "",
        "## Attention Items",
        f"### Track A ({len(track_a)} item(s))",
    ]

    if not track_a:
        lines.append("- None triggered.")
    else:
        for finding in track_a:
            rules = ", ".join(finding["rule_keys"])
            lines.append(
                f"- **{finding['subject_key']}** — {finding['title']} "
                f"(`{rules}`, id `{finding['finding_id']}`)"
            )
            lines.append(f"  - {finding['deterministic_explanation']}")
            if finding.get("prior_disposition"):
                disp = finding["prior_disposition"]
                lines.append(
                    f"  - Prior disposition ({disp['prior_review_label']}): "
                    f"`{disp['product_disposition']}`"
                )

    lines.append("")
    lines.append(f"### Track B ({len(track_b)} finding(s))")
    if not track_b:
        lines.append("- None triggered.")
    else:
        for finding in track_b:
            subj = finding["subject_ref"]["entity_id"]
            lines.append(
                f"- **{finding['rule_id']}** on `{subj}` "
                f"(`{finding['sufficiency']}`, id `{finding['finding_id']}`)"
            )
            lines.append(f"  - {finding['deterministic_explanation']}")

    lines.extend(["", "## Changes Since Last Review"])
    if not changes.get("available"):
        lines.append(f"- {changes.get('message', 'No prior comparison available.')}")
    else:
        lines.append(f"- **Prior Review:** `{changes.get('prior_review_label')}`")
        work_deltas = changes.get("work_item_deltas", [])
        if not work_deltas:
            lines.append("- No work-item deltas detected.")
        else:
            for delta in work_deltas:
                lines.append(
                    f"- `{delta['delta_key']}` ({delta['subject_key']}): "
                    f"{delta['deterministic_explanation']}"
                )
        commit_deltas = changes.get("commitment_deltas", [])
        for delta in commit_deltas:
            lines.append(
                f"- `{delta['delta_key']}` ({delta['subject_key']}): "
                f"{delta['deterministic_explanation']}"
            )

    lines.extend(["", "## Open & Carried Commitments"])
    carried = commitments.get("carried_forward_items", [])
    terminal = commitments.get("terminal_items", [])
    lines.append(
        f"- **Counts:** {commitments.get('open_count', 0)} open "
        f"({commitments.get('overdue_open_count', 0)} overdue), "
        f"{commitments.get('completed_count', 0)} completed, "
        f"{commitments.get('cancelled_count', 0)} cancelled, "
        f"{commitments.get('superseded_count', 0)} superseded"
    )
    for c in carried:
        due_tag = "OVERDUE" if c.get("overdue") else "open"
        lines.append(
            f"- **{c['external_key']}** ({c['owner']}, due `{c['due_at']}`, `{due_tag}`): "
            f"{c['summary']}"
        )
    for c in terminal:
        lines.append(
            f"- **{c['external_key']}** (`{c['status_at_preparation']}`, "
            f"origin `{c['origin_review_label']}`): {c['summary']}"
        )

    lines.extend(["", "## Limitations & Uncertainty"])
    if limitations.get("conditions"):
        for cond in limitations["conditions"]:
            lines.append(f"- `{cond['code']}`: {cond['message']}")
    for dqc in limitations.get("data_quality_conditions", []):
        if dqc["code"] in {"UNKNOWN_STATUS", "INCOMPLETE_HISTORY", "PARTIAL_HISTORY"}:
            continue
        subj_suffix = f" ({dqc['subject_key']})" if dqc.get("subject_key") else ""
        lines.append(f"- `{dqc['code']}`{subj_suffix}: {dqc['message']}")
    if limitations.get("quarantined_records"):
        lines.append(
            f"- Quarantined Jira records: {limitations['quarantined_record_count']}"
        )
    if limitations.get("suppressed_track_a_evaluations"):
        lines.append(
            f"- Suppressed Track A evaluations: {limitations['suppressed_track_a_count']}"
        )
    if limitations.get("suppressed_track_b_evaluations"):
        lines.append(
            "- Suppressed / unresolved Track B evaluations: "
            f"{limitations['suppressed_track_b_count']}"
        )
    if limitations.get("bundle_quality_issues"):
        lines.append(
            f"- Evidence bundle quality issues: {limitations['bundle_quality_issue_count']}"
        )
    for gap in limitations.get("source_coverage_gaps", []):
        lines.append(f"- Source gap (`{gap['source_kind']}`={gap['status']}): {gap['message']}")
    lines.append(f"- {limitations.get('out_of_band_note')}")

    return "\n".join(lines).rstrip() + "\n"
