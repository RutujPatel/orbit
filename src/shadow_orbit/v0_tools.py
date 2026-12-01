"""Governed 6-tool V0 assistant interface and JSON Schema catalog.

Exposes progressive, bounded, tenant-scoped read tools and human-confirmed
idempotent write tools over `LocalOrbitStore`.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from shadow_orbit.evidence_types import EntityRef, ProvenanceRef, SourceInstance
from shadow_orbit.provenance_dereference import (
    dereference_locator,
    dereference_provenance_ref,
)
from shadow_orbit.v0_store import (
    IdempotencyConflictError,
    ImmutableHistoryViolationError,
    LocalOrbitStore,
    OrbitStoreError,
    SnapshotNotFoundError,
    TenantIsolationError,
)
from shadow_orbit.validation import parse_aware_datetime


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _err(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _parse_optional_cutoff(projection: dict[str, Any]) -> datetime | None:
    cutoff_str = (
        projection.get("source_coverage", {}).get("source_cutoff_at")
        or projection.get("review", {}).get("source_cutoff_at")
    )
    if not cutoff_str:
        return None
    try:
        return parse_aware_datetime(cutoff_str, "source_cutoff_at")
    except ValueError:
        return None


def _entity_ref_from_dict(data: dict[str, Any]) -> EntityRef:
    inst = data["source_instance"]
    return EntityRef(
        source_instance=SourceInstance(
            source_kind=inst["source_kind"],
            instance_id=inst["instance_id"],
        ),
        entity_kind=data["entity_kind"],
        entity_id=data["entity_id"],
    )


def _select_expected_entity_ref(
    prov_dict: dict[str, Any],
    candidate_refs: list[EntityRef],
) -> EntityRef | None:
    locator = prov_dict.get("record_locator") or ""
    inst = prov_dict.get("source_instance") or {}
    prov_kind = inst.get("source_kind")
    prov_id = inst.get("instance_id")

    same_instance = [
        ref
        for ref in candidate_refs
        if ref.source_instance.source_kind == prov_kind
        and ref.source_instance.instance_id == prov_id
    ]
    if not same_instance:
        return None

    target_kinds: tuple[str, ...] | None = None
    if locator.startswith("work_items["):
        same_work = [r for r in same_instance if r.entity_kind in {"jira_issue", "work_item"}]
        return same_work[0] if len(same_work) == 1 else None
    if ".reviews[" in locator:
        target_kinds = ("github_review",)
    elif ".pull_requests[" in locator:
        target_kinds = ("github_pull_request", "code_change")
    elif ".commits[" in locator:
        target_kinds = ("github_commit", "code_change")
    elif ".branches[" in locator:
        target_kinds = ("github_branch",)
    elif locator.startswith("repositories["):
        target_kinds = ("github_repository",)

    if target_kinds is not None:
        matched = [r for r in same_instance if r.entity_kind in target_kinds]
        if len(matched) == 1:
            return matched[0]
    return None


def _entity_identity_tuple(ref_dict: dict[str, Any]) -> tuple[str, str, str, str]:
    inst = ref_dict.get("source_instance") or {}
    return (
        str(inst.get("source_kind", "")),
        str(inst.get("instance_id", "")),
        str(ref_dict.get("entity_kind", "")),
        str(ref_dict.get("entity_id", "")),
    )


def _track_b_logical_key(
    finding: dict[str, Any],
) -> tuple[
    str,
    str,
    tuple[str, str, str, str],
    tuple[tuple[str, str, str, str], ...],
]:
    subj = _entity_identity_tuple(finding["subject_ref"])
    corr = tuple(
        sorted(_entity_identity_tuple(c) for c in finding.get("corroborating_refs", []))
    )
    return (
        "B",
        finding["rule_id"],
        subj,
        corr,
    )


def _track_a_logical_key(finding: dict[str, Any]) -> tuple[str, str, tuple[str, ...]]:
    return ("A", finding["subject_key"], tuple(sorted(finding.get("rule_keys", []))))


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "get_review_summary",
        "description": (
            "Return compact, progressive-retrieval review metadata, source coverage, "
            "supporting facts, finding summaries, commitment counts, and limitation counts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": {"type": "string"},
                "project_key": {"type": "string"},
                "review_label": {"type": "string"},
            },
            "required": ["organization_key", "project_key", "review_label"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_finding_evidence",
        "description": (
            "Return full deterministic explanation, calculations, observed values, "
            "provenance_refs, and live in-memory dereference status for a Track A or Track B finding."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": {"type": "string"},
                "project_key": {"type": "string"},
                "review_label": {"type": "string"},
                "finding_id": {"type": "string"},
            },
            "required": [
                "organization_key",
                "project_key",
                "review_label",
                "finding_id",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "compare_review_periods",
        "description": (
            "Compare two persisted review snapshots: work-item deltas (including pre-existing "
            "newly_blocked), newly appeared vs. resolved findings, and commitment progression."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": {"type": "string"},
                "project_key": {"type": "string"},
                "prior_review_label": {"type": "string"},
                "current_review_label": {"type": "string"},
            },
            "required": [
                "organization_key",
                "project_key",
                "prior_review_label",
                "current_review_label",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "investigate_delivery_question",
        "description": (
            "Bounded deterministic retrieval across snapshot work items, compact code_entities "
            "(pull requests, commits, branches, reviews), findings, cross-system relationships (omitting "
            "intra-system structural edges by default unless include_structural_links=true), "
            "unresolved references, and explicit evidence coverage boundaries."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": {"type": "string"},
                "project_key": {"type": "string"},
                "review_label": {"type": "string"},
                "entity_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
                "status_categories": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
                "text_query": {"type": ["string", "null"]},
                "code_entity_kinds": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
                "include_unconfirmed_mentions": {"type": "boolean", "default": True},
                "include_structural_links": {"type": "boolean", "default": False},
                "include_provenance": {"type": "boolean", "default": False},
            },
            "required": ["organization_key", "project_key", "review_label"],
            "additionalProperties": False,
        },
    },
    {
        "name": "record_review_decision",
        "description": (
            "Persist an immutable human review decision to the tenant-scoped ledger. "
            "Requires confirmed_by_human=true (S-005) and an idempotency_key (S-026)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": {"type": "string"},
                "project_key": {"type": "string"},
                "review_label": {"type": "string"},
                "decision_statement": {"type": "string"},
                "recorded_by": {"type": "string"},
                "confirmed_by_human": {"type": "boolean"},
                "idempotency_key": {"type": "string"},
                "linked_entity_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
            },
            "required": [
                "organization_key",
                "project_key",
                "review_label",
                "decision_statement",
                "recorded_by",
                "confirmed_by_human",
                "idempotency_key",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_commitment",
        "description": (
            "Persist a human-confirmed commitment record with idempotency_key (S-026). "
            "Requires confirmed_by_human=true (S-005), non-empty owner/summary, and aware ISO due_at."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": {"type": "string"},
                "project_key": {"type": "string"},
                "origin_review_label": {"type": "string"},
                "summary": {"type": "string"},
                "owner": {"type": "string"},
                "due_at": {"type": "string"},
                "recorded_by": {"type": "string"},
                "confirmed_by_human": {"type": "boolean"},
                "idempotency_key": {"type": "string"},
                "origin_decision_id": {"type": ["string", "null"]},
                "verification_criteria": {"type": ["string", "null"]},
            },
            "required": [
                "organization_key",
                "project_key",
                "origin_review_label",
                "summary",
                "owner",
                "due_at",
                "recorded_by",
                "confirmed_by_human",
                "idempotency_key",
            ],
            "additionalProperties": False,
        },
    },
]


_VALID_CODE_ENTITY_KINDS: frozenset[str] = frozenset(
    {"github_pull_request", "github_commit", "github_branch", "github_review", "code_change"}
)

_CANONICAL_REVIEW_STATES: tuple[str, ...] = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")


def _extract_pr_review_metadata(
    bundle_dict: dict[str, Any],
) -> tuple[dict[str, dict[str, int]], dict[str, str]]:
    """Aggregate deterministic review_state_counts per PR and review->PR mapping from evidence_bundle."""
    review_to_pr: dict[str, str] = {}
    for rel in bundle_dict.get("relationships", []):
        if not isinstance(rel, dict) or rel.get("kind") != "review_of":
            continue
        subj_id = str((rel.get("subject_ref") or {}).get("entity_id") or "")
        obj_id = str((rel.get("object_ref") or {}).get("entity_id") or "")
        if subj_id and obj_id:
            review_to_pr[subj_id] = obj_id

    raw_counts_by_pr: dict[str, dict[str, int]] = {}
    for obs in bundle_dict.get("observations", []):
        if not isinstance(obs, dict):
            continue
        ref = obs.get("entity_ref") or {}
        if ref.get("entity_kind") != "github_review":
            continue
        rev_eid = str(ref.get("entity_id") or "")
        pr_eid = review_to_pr.get(rev_eid)
        if not pr_eid and rev_eid.count("/") >= 2:
            pr_eid = rev_eid.rsplit("/", 1)[0]
            if rev_eid:
                review_to_pr[rev_eid] = pr_eid
        if not pr_eid:
            continue
        state_obj = obs.get("observed_state") or {}
        raw_state = str(state_obj.get("state") or "unknown").strip()
        upper_state = raw_state.upper()
        canon_state = (
            upper_state
            if upper_state in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"}
            else "unknown"
        )
        pr_bucket = raw_counts_by_pr.setdefault(pr_eid, {})
        pr_bucket[canon_state] = pr_bucket.get(canon_state, 0) + 1

    # Fallback: honor pre-aggregated review_state_counts or embedded reviews on PR state if no github_review obs exist
    for obs in bundle_dict.get("observations", []):
        if not isinstance(obs, dict):
            continue
        ref = obs.get("entity_ref") or {}
        if ref.get("entity_kind") not in {"github_pull_request", "code_change"}:
            continue
        pr_eid = str(ref.get("entity_id") or "")
        if not pr_eid or pr_eid in raw_counts_by_pr:
            continue
        state_obj = obs.get("observed_state") or {}
        embedded_counts = state_obj.get("review_state_counts")
        if isinstance(embedded_counts, dict):
            pr_bucket: dict[str, int] = {}
            for k, v in embedded_counts.items():
                if k == "total" or isinstance(v, bool) or not isinstance(v, int):
                    continue
                upper_k = str(k).strip().upper()
                norm_k = (
                    upper_k
                    if upper_k in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"}
                    else "unknown"
                )
                pr_bucket[norm_k] = pr_bucket.get(norm_k, 0) + v
            if pr_bucket or embedded_counts.get("total") == 0:
                raw_counts_by_pr[pr_eid] = pr_bucket
        elif isinstance(state_obj.get("reviews"), list) and state_obj.get("reviews"):
            pr_bucket = {}
            for rev in state_obj["reviews"]:
                if not isinstance(rev, dict):
                    continue
                upper_state = str(rev.get("state") or "unknown").strip().upper()
                norm_state = (
                    upper_state
                    if upper_state in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"}
                    else "unknown"
                )
                pr_bucket[norm_state] = pr_bucket.get(norm_state, 0) + 1
            if pr_bucket:
                raw_counts_by_pr[pr_eid] = pr_bucket

    formatted: dict[str, dict[str, int]] = {}
    for pr_eid, counts in raw_counts_by_pr.items():
        summary: dict[str, int] = {k: counts.get(k, 0) for k in _CANONICAL_REVIEW_STATES}
        for extra_key in sorted(k for k in counts if k not in _CANONICAL_REVIEW_STATES):
            if counts[extra_key] > 0:
                summary[extra_key] = counts[extra_key]
        summary["total"] = sum(counts.values())
        formatted[pr_eid] = summary
    return formatted, review_to_pr


class OrbitV0Toolkit:
    """Governed 6-tool V0 assistant interface backed by LocalOrbitStore."""

    def __init__(self, store: LocalOrbitStore) -> None:
        self._store = store

    def _map_store_error(
        self,
        exc: Exception,
        *,
        organization_key: str | None = None,
        project_key: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(exc, SnapshotNotFoundError):
            msg = str(exc)
            if organization_key and project_key:
                try:
                    labels = self._store.list_review_labels(
                        organization_key, project_key
                    )
                except Exception:
                    labels = []
                msg = (
                    f"{msg} Available review labels for "
                    f"{organization_key}/{project_key}: {labels}."
                )
            return _err("NOT_FOUND", msg)
        if isinstance(exc, (IdempotencyConflictError, ImmutableHistoryViolationError)):
            return _err("CONFLICT", str(exc))
        if isinstance(exc, (TenantIsolationError, OrbitStoreError, ValueError, TypeError)):
            return _err("INVALID_INPUT", str(exc))
        return _err("INTERNAL_ERROR", "An unexpected internal error occurred.")

    def get_review_summary(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
    ) -> dict[str, Any]:
        try:
            snap = self._store.load_review_snapshot(
                organization_key, project_key, review_label
            )
        except Exception as exc:
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )

        proj = snap["projection"]
        finding_summaries: list[dict[str, Any]] = []
        for f in proj.get("track_a_findings", []):
            finding_summaries.append(
                {
                    "finding_id": f["finding_id"],
                    "track": "A",
                    "rule": ", ".join(f["rule_keys"]),
                    "subject": f["subject_key"],
                    "sufficiency": (
                        "PROVEN"
                        if f.get("data_quality_state") == "complete"
                        else "PARTIAL"
                    ),
                    "one_line_summary": f["condition_summary"],
                }
            )
        for f in proj.get("track_b_findings", []):
            finding_summaries.append(
                {
                    "finding_id": f["finding_id"],
                    "track": "B",
                    "rule": f["rule_id"],
                    "subject": f["subject_ref"]["entity_id"],
                    "sufficiency": f["sufficiency"],
                    "one_line_summary": f["deterministic_explanation"],
                }
            )

        commitments = proj.get("commitments", {})
        limitations = proj.get("limitations", {})

        by_status: dict[str, int] = {}
        by_status_category: dict[str, int] = {}
        by_priority: dict[str, int] = {}
        by_priority_band: dict[str, int] = {}
        for row in proj.get("work_items_index", []):
            st = str(row.get("source_status") or "unknown")
            sc = str(row.get("status_category") or "unknown")
            pr = str(row.get("source_priority") or "unknown")
            pb = str(row.get("priority_band") or "unknown")
            by_status[st] = by_status.get(st, 0) + 1
            by_status_category[sc] = by_status_category.get(sc, 0) + 1
            by_priority[pr] = by_priority.get(pr, 0) + 1
            by_priority_band[pb] = by_priority_band.get(pb, 0) + 1

        work_item_breakdowns = {
            "by_status": {k: by_status[k] for k in sorted(by_status)},
            "by_status_category": {
                k: by_status_category[k] for k in sorted(by_status_category)
            },
            "by_priority": {k: by_priority[k] for k in sorted(by_priority)},
            "by_priority_band": {k: by_priority_band[k] for k in sorted(by_priority_band)},
        }

        suppressed_evals = list(limitations.get("suppressed_track_b_evaluations", []))
        suppressed_track_b_summaries: list[dict[str, Any]] = []
        covered_pairs: set[tuple[str, str]] = set()
        for f in suppressed_evals[:20]:
            subj_id = str((f.get("subject_ref") or {}).get("entity_id") or "")
            corr_ids = [
                str(c.get("entity_id"))
                for c in f.get("corroborating_refs", [])
                if c.get("entity_id")
            ]
            for cid in corr_ids:
                covered_pairs.add((subj_id, cid))
                covered_pairs.add((cid, subj_id))
            summary_text = str(f.get("deterministic_explanation") or "")
            suppressed_track_b_summaries.append(
                {
                    "finding_id": f.get("finding_id"),
                    "rule_id": f.get("rule_id"),
                    "subject": subj_id,
                    "corroborating": corr_ids,
                    "sufficiency": f.get("sufficiency"),
                    "summary": summary_text,
                }
            )

        bundle_dict = snap.get("evidence_bundle")
        code_entity_counts: dict[str, int] | None = None
        unresolved_reference_summary: list[dict[str, Any]] = []
        pull_request_summaries: list[dict[str, Any]] = []
        pull_requests_truncated = False
        if isinstance(bundle_dict, dict):
            review_counts_by_pr, _ = _extract_pr_review_metadata(bundle_dict)
            pr_total = 0
            pr_open = 0
            pr_merged = 0
            pr_closed_unmerged = 0
            commits_total = 0
            branches_total = 0
            raw_pr_rows: list[dict[str, Any]] = []
            for obs in bundle_dict.get("observations", []):
                ref = obs.get("entity_ref") or {}
                kind = ref.get("entity_kind")
                state = obs.get("observed_state") or {}
                if kind == "github_pull_request" or (
                    kind == "code_change" and state.get("change_type", "pull_request") == "pull_request"
                ):
                    pr_total += 1
                    pr_state = str(state.get("state") or "").lower()
                    if pr_state == "open":
                        pr_open += 1
                    elif pr_state == "merged":
                        pr_merged += 1
                    elif pr_state == "closed":
                        pr_closed_unmerged += 1
                    pr_entity_id = str(ref.get("entity_id") or "")
                    pr_row: dict[str, Any] = {
                        "number": state.get("number")
                        if state.get("number") is not None
                        else state.get("identifier"),
                        "state": state.get("state"),
                        "source_branch": state.get("source_branch"),
                        "target_branch": state.get("target_branch"),
                        "title": state.get("title"),
                    }
                    if pr_entity_id in review_counts_by_pr:
                        pr_row["review_state_counts"] = review_counts_by_pr[pr_entity_id]
                    raw_pr_rows.append(pr_row)
                elif kind == "github_commit" or (
                    kind == "code_change" and state.get("change_type") == "commit"
                ):
                    commits_total += 1
                elif kind == "github_branch":
                    branches_total += 1
            code_entity_counts = {
                "pull_requests_total": pr_total,
                "pull_requests_open": pr_open,
                "pull_requests_merged": pr_merged,
                "pull_requests_closed_unmerged": pr_closed_unmerged,
                "commits_total": commits_total,
                "branches_total": branches_total,
            }
            raw_pr_rows.sort(
                key=lambda r: (int(r["number"]) if str(r.get("number", "")).isdigit() else 0, str(r.get("number", "")))
            )
            pull_requests_truncated = len(raw_pr_rows) > 20
            pull_request_summaries = raw_pr_rows[:20]

            seen_unres: set[tuple[str, str, str, str]] = set()
            base_commit_sources: list[str] = []
            for unres in bundle_dict.get("unresolved_references", []):
                src_id = str((unres.get("source_ref") or {}).get("entity_id") or "")
                tgt_id = str(unres.get("target_identifier") or "")
                r_kind = str(unres.get("relationship_kind") or "")
                reason = str(unres.get("reason") or "")
                if (src_id, tgt_id) in covered_pairs:
                    continue
                if r_kind == "has_base_commit":
                    short_src = src_id.rsplit("/", 1)[-1] if "/" in src_id else src_id
                    if short_src not in base_commit_sources:
                        base_commit_sources.append(short_src)
                    continue
                dedup_key = (src_id, tgt_id, r_kind, reason)
                if dedup_key in seen_unres:
                    continue
                seen_unres.add(dedup_key)
                unresolved_reference_summary.append(
                    {
                        "source_id": src_id,
                        "target_identifier": tgt_id,
                        "relationship_kind": r_kind,
                        "reason": reason,
                    }
                )
            unresolved_reference_summary.sort(
                key=lambda u: (u["source_id"], u["target_identifier"], u["relationship_kind"])
            )
            if base_commit_sources:
                base_commit_sources.sort(key=lambda s: (int(s) if s.isdigit() else 0, s))
                unresolved_reference_summary.append(
                    {
                        "relationship_kind": "has_base_commit",
                        "count": len(base_commit_sources),
                        "sources": base_commit_sources,
                        "reason": "Base commit not observed in snapshot.",
                    }
                )
            unresolved_reference_summary = unresolved_reference_summary[:20]

        all_work_items = list(proj.get("work_items_index", []))
        work_item_digest_total = len(all_work_items)
        work_item_digest_truncated = work_item_digest_total > 25
        work_item_digest = [
            {
                "key": row.get("key"),
                "priority": row.get("source_priority"),
                "status": row.get("source_status"),
                "due_at": row.get("due_at"),
            }
            for row in all_work_items[:25]
        ]

        raw_supporting_facts = proj.get("supporting_facts") or {}
        compact_supporting_facts = {
            k: v
            for k, v in raw_supporting_facts.items()
            if not (isinstance(v, list) and k.endswith("_keys"))
        }

        return _ok(
            {
                "review": proj["review"],
                "source_coverage": proj["source_coverage"],
                "supporting_facts": compact_supporting_facts,
                "work_item_breakdowns": work_item_breakdowns,
                "work_item_digest": work_item_digest,
                "work_item_digest_total": work_item_digest_total,
                "work_item_digest_truncated": work_item_digest_truncated,
                "code_entity_counts": code_entity_counts,
                "pull_request_summaries": pull_request_summaries,
                "pull_requests_truncated": pull_requests_truncated,
                "unresolved_reference_summary": unresolved_reference_summary,
                "suppressed_track_b_summaries": suppressed_track_b_summaries,
                "finding_summaries": finding_summaries,
                "commitment_counts": {
                    "total_count": commitments.get("total_count", 0),
                    "open_count": commitments.get("open_count", 0),
                    "overdue_open_count": commitments.get("overdue_open_count", 0),
                    "completed_count": commitments.get("completed_count", 0),
                    "cancelled_count": commitments.get("cancelled_count", 0),
                    "superseded_count": commitments.get("superseded_count", 0),
                },
                "limitation_counts": {
                    "condition_count": limitations.get("condition_count", 0),
                    "quarantined_record_count": limitations.get(
                        "quarantined_record_count", 0
                    ),
                    "missing_due_date_count": limitations.get(
                        "missing_due_date_count", 0
                    ),
                    "suppressed_track_a_count": limitations.get(
                        "suppressed_track_a_count", 0
                    ),
                    "suppressed_track_b_count": limitations.get(
                        "suppressed_track_b_count", 0
                    ),
                    "bundle_quality_issue_count": limitations.get(
                        "bundle_quality_issue_count", 0
                    ),
                },
            }
        )

    def get_finding_evidence(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
        finding_id: str,
    ) -> dict[str, Any]:
        if not isinstance(finding_id, str) or not finding_id.strip():
            return _err("INVALID_INPUT", "finding_id must be a non-empty string.")
        try:
            snap = self._store.load_review_snapshot(
                organization_key, project_key, review_label
            )
        except Exception as exc:
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )

        proj = snap["projection"]
        fixtures_by_id = snap.get("fixtures_by_id") or {}
        cutoff = _parse_optional_cutoff(proj)

        for f in proj.get("track_a_findings", []):
            if f.get("finding_id") == finding_id:
                live_deref: list[dict[str, Any]] = []
                jira_fixture_id = proj.get("fixture_id")
                jira_doc = fixtures_by_id.get(jira_fixture_id) if jira_fixture_id else None
                if jira_doc is not None:
                    dres = dereference_locator(
                        f"work_items[{f['subject_key']}]",
                        jira_doc,
                        source_cutoff_at=cutoff,
                    )
                    live_deref.append(
                        {
                            "fixture_id": jira_fixture_id,
                            "record_locator": f"work_items[{f['subject_key']}]",
                            "status": dres.status,
                            "error_message": dres.error_message,
                            "record": dres.record,
                        }
                    )
                return _ok(
                    {
                        "track": "A",
                        "finding": f,
                        "live_dereference": live_deref,
                    }
                )

        candidate_track_b = list(proj.get("track_b_findings", [])) + list(
            proj.get("limitations", {}).get("suppressed_track_b_evaluations", [])
        )
        for f in candidate_track_b:
            if f.get("finding_id") == finding_id:
                candidate_refs = [_entity_ref_from_dict(f["subject_ref"])] + [
                    _entity_ref_from_dict(c) for c in f.get("corroborating_refs", [])
                ]
                live_deref = []
                for prov_dict in f.get("provenance_refs", []):
                    fix_id = prov_dict.get("fixture_id")
                    fix_doc = fixtures_by_id.get(fix_id) if fix_id else None
                    if fix_doc is None:
                        live_deref.append(
                            {
                                "fixture_id": fix_id,
                                "record_locator": prov_dict.get("record_locator"),
                                "source_field_path": prov_dict.get("source_field_path"),
                                "status": "UNAVAILABLE",
                                "error_message": (
                                    f"Raw fixture {fix_id!r} not attached to snapshot."
                                ),
                                "record": None,
                                "field_value": None,
                            }
                        )
                        continue

                    prov_obj = ProvenanceRef(
                        source_instance=SourceInstance(
                            source_kind=prov_dict["source_instance"]["source_kind"],
                            instance_id=prov_dict["source_instance"]["instance_id"],
                        ),
                        observation_id=prov_dict["observation_id"],
                        fixture_id=fix_id,
                        record_locator=prov_dict.get("record_locator"),
                        source_field_path=prov_dict.get("source_field_path"),
                    )
                    expected_ref = _select_expected_entity_ref(prov_dict, candidate_refs)
                    dres = dereference_provenance_ref(
                        prov_obj,
                        fix_doc,
                        expected_entity_ref=expected_ref,
                        source_cutoff_at=cutoff,
                    )
                    live_deref.append(
                        {
                            "fixture_id": fix_id,
                            "record_locator": prov_dict.get("record_locator"),
                            "source_field_path": prov_dict.get("source_field_path"),
                            "status": dres.status,
                            "error_message": dres.error_message,
                            "record": dres.record,
                            "field_value": dres.field_value,
                        }
                    )

                return _ok(
                    {
                        "track": "B",
                        "finding": f,
                        "live_dereference": live_deref,
                    }
                )

        return _err(
            "NOT_FOUND",
            f"Finding {finding_id!r} not found in snapshot {organization_key}/{project_key}/{review_label}.",
        )

    def compare_review_periods(
        self,
        organization_key: str,
        project_key: str,
        prior_review_label: str,
        current_review_label: str,
    ) -> dict[str, Any]:
        if prior_review_label == current_review_label:
            return _err(
                "INVALID_INPUT",
                "prior_review_label and current_review_label must differ.",
            )
        try:
            prior_snap = self._store.load_review_snapshot(
                organization_key, project_key, prior_review_label
            )
            current_snap = self._store.load_review_snapshot(
                organization_key, project_key, current_review_label
            )
        except Exception as exc:
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )

        prior_proj = prior_snap["projection"]
        current_proj = current_snap["projection"]

        changes = current_proj.get("changes_since_prior_review", {})
        if (
            changes.get("available")
            and changes.get("prior_review_label") == prior_review_label
        ):
            comparison_mode = "precomputed_adjacent"
            work_item_deltas = list(changes.get("work_item_deltas", []))
        else:
            comparison_mode = "snapshot_index_fallback"
            work_item_deltas = self._fallback_snapshot_work_item_deltas(
                prior_proj, current_proj
            )

        prior_a = {_track_a_logical_key(f): f for f in prior_proj.get("track_a_findings", [])}
        curr_a = {_track_a_logical_key(f): f for f in current_proj.get("track_a_findings", [])}
        prior_b = {_track_b_logical_key(f): f for f in prior_proj.get("track_b_findings", [])}
        curr_b = {_track_b_logical_key(f): f for f in current_proj.get("track_b_findings", [])}

        newly_appeared: list[dict[str, Any]] = []
        resolved: list[dict[str, Any]] = []
        persisting: list[dict[str, Any]] = []

        for key in sorted(set(prior_a) | set(curr_a)):
            if key in curr_a and key not in prior_a:
                newly_appeared.append(
                    {
                        "track": "A",
                        "finding_id": curr_a[key]["finding_id"],
                        "subject": curr_a[key]["subject_key"],
                        "rules": curr_a[key]["rule_keys"],
                    }
                )
            elif key in prior_a and key not in curr_a:
                resolved.append(
                    {
                        "track": "A",
                        "prior_finding_id": prior_a[key]["finding_id"],
                        "subject": prior_a[key]["subject_key"],
                        "rules": prior_a[key]["rule_keys"],
                    }
                )
            else:
                persisting.append(
                    {
                        "track": "A",
                        "prior_finding_id": prior_a[key]["finding_id"],
                        "current_finding_id": curr_a[key]["finding_id"],
                        "subject": curr_a[key]["subject_key"],
                        "rules": curr_a[key]["rule_keys"],
                    }
                )

        for key in sorted(set(prior_b) | set(curr_b)):
            if key in curr_b and key not in prior_b:
                newly_appeared.append(
                    {
                        "track": "B",
                        "finding_id": curr_b[key]["finding_id"],
                        "subject": curr_b[key]["subject_ref"]["entity_id"],
                        "subject_ref": curr_b[key]["subject_ref"],
                        "rules": [curr_b[key]["rule_id"]],
                    }
                )
            elif key in prior_b and key not in curr_b:
                resolved.append(
                    {
                        "track": "B",
                        "prior_finding_id": prior_b[key]["finding_id"],
                        "subject": prior_b[key]["subject_ref"]["entity_id"],
                        "subject_ref": prior_b[key]["subject_ref"],
                        "rules": [prior_b[key]["rule_id"]],
                    }
                )
            else:
                persisting.append(
                    {
                        "track": "B",
                        "prior_finding_id": prior_b[key]["finding_id"],
                        "current_finding_id": curr_b[key]["finding_id"],
                        "subject": curr_b[key]["subject_ref"]["entity_id"],
                        "subject_ref": curr_b[key]["subject_ref"],
                        "rules": [curr_b[key]["rule_id"]],
                    }
                )

        prior_c = {
            c["external_key"]: c
            for c in prior_proj.get("commitments", {}).get("items", [])
        }
        curr_c = {
            c["external_key"]: c
            for c in current_proj.get("commitments", {}).get("items", [])
        }
        commitment_progression: list[dict[str, Any]] = []
        for cid in sorted(set(prior_c) | set(curr_c)):
            p_entry = prior_c.get(cid)
            c_entry = curr_c.get(cid)
            commitment_progression.append(
                {
                    "external_key": cid,
                    "origin_review_label": (c_entry or p_entry)["origin_review_label"],  # type: ignore[index]
                    "summary": (c_entry or p_entry)["summary"],  # type: ignore[index]
                    "prior_status": (
                        p_entry["status_at_preparation"] if p_entry is not None else None
                    ),
                    "current_status": (
                        c_entry["status_at_preparation"] if c_entry is not None else None
                    ),
                    "overdue_in_current": (
                        c_entry.get("overdue", False) if c_entry is not None else False
                    ),
                }
            )

        return _ok(
            {
                "organization_key": organization_key,
                "project_key": project_key,
                "prior_review_label": prior_review_label,
                "current_review_label": current_review_label,
                "comparison_mode": comparison_mode,
                "work_item_deltas": work_item_deltas,
                "newly_appeared_findings": newly_appeared,
                "resolved_findings": resolved,
                "persisting_findings": persisting,
                "commitment_progression": commitment_progression,
            }
        )

    @staticmethod
    def _fallback_snapshot_work_item_deltas(
        prior_proj: dict[str, Any],
        current_proj: dict[str, Any],
    ) -> list[dict[str, Any]]:
        prior_by_key = {
            row["key"]: row for row in prior_proj.get("work_items_index", [])
        }
        curr_by_key = {
            row["key"]: row for row in current_proj.get("work_items_index", [])
        }

        prior_cutoff: datetime | None = None
        curr_cutoff: datetime | None = None
        prior_cutoff_raw = prior_proj.get("review", {}).get("review_cutoff_at")
        curr_cutoff_raw = current_proj.get("review", {}).get("review_cutoff_at")
        if prior_cutoff_raw:
            try:
                prior_cutoff = parse_aware_datetime(prior_cutoff_raw, "prior.review_cutoff_at")
            except ValueError:
                prior_cutoff = None
        if curr_cutoff_raw:
            try:
                curr_cutoff = parse_aware_datetime(curr_cutoff_raw, "current.review_cutoff_at")
            except ValueError:
                curr_cutoff = None

        incomplete_cats = {"todo", "in_progress", "blocked"}
        deltas: list[dict[str, Any]] = []
        for key in sorted(curr_by_key):
            c_item = curr_by_key[key]
            p_item = prior_by_key.get(key)
            if p_item is None:
                deltas.append(
                    {
                        "delta_key": "newly_introduced",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "deterministic_explanation": (
                            f"{key} appears in {current_proj['review']['label']} and was absent in "
                            f"{prior_proj['review']['label']}."
                        ),
                    }
                )
                if c_item["status_category"] == "blocked":
                    deltas.append(
                        {
                            "delta_key": "newly_blocked",
                            "subject_type": "work_item",
                            "subject_key": key,
                            "deterministic_explanation": (
                                f"{key} appeared in blocked state ({c_item['source_status']})."
                            ),
                        }
                    )
                continue

            if p_item["status_category"] != "done" and c_item["status_category"] == "done":
                deltas.append(
                    {
                        "delta_key": "became_completed",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "deterministic_explanation": (
                            f"{key} moved from {p_item['source_status']} to {c_item['source_status']}."
                        ),
                    }
                )
            if p_item["status_category"] != "blocked" and c_item["status_category"] == "blocked":
                deltas.append(
                    {
                        "delta_key": "newly_blocked",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "deterministic_explanation": (
                            f"{key} moved from {p_item['source_status']} to {c_item['source_status']}."
                        ),
                    }
                )
            if p_item["status_category"] == "blocked" and c_item["status_category"] not in {
                "blocked",
                "unknown",
            }:
                deltas.append(
                    {
                        "delta_key": "newly_unblocked",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "deterministic_explanation": (
                            f"{key} moved from {p_item['source_status']} to {c_item['source_status']}."
                        ),
                    }
                )
            if p_item.get("due_at") != c_item.get("due_at"):
                deltas.append(
                    {
                        "delta_key": "due_date_changed",
                        "subject_type": "work_item",
                        "subject_key": key,
                        "previous_values": {"due_at": p_item.get("due_at")},
                        "current_values": {"due_at": c_item.get("due_at")},
                        "deterministic_explanation": (
                            f"{key} due_at changed from {p_item.get('due_at')} to {c_item.get('due_at')}."
                        ),
                    }
                )
            if prior_cutoff is not None and curr_cutoff is not None:
                p_due_str = p_item.get("due_at")
                c_due_str = c_item.get("due_at")
                prior_overdue = False
                if p_due_str and p_item.get("status_category") in incomplete_cats:
                    try:
                        prior_overdue = (
                            parse_aware_datetime(p_due_str, "p.due_at") < prior_cutoff
                        )
                    except ValueError:
                        prior_overdue = False
                curr_overdue = False
                if c_due_str and c_item.get("status_category") in incomplete_cats:
                    try:
                        curr_overdue = (
                            parse_aware_datetime(c_due_str, "c.due_at") < curr_cutoff
                        )
                    except ValueError:
                        curr_overdue = False
                if not prior_overdue and curr_overdue:
                    deltas.append(
                        {
                            "delta_key": "newly_overdue",
                            "subject_type": "work_item",
                            "subject_key": key,
                            "previous_values": {
                                "due_at": p_due_str,
                                "was_overdue_at_prior_review_cutoff": False,
                            },
                            "current_values": {
                                "due_at": c_due_str,
                                "is_overdue_at_current_review_cutoff": True,
                                "status": c_item.get("source_status"),
                            },
                            "deterministic_explanation": (
                                f"{key} was not overdue at {prior_proj['review']['label']} and "
                                f"was past due_at ({c_due_str}) at {current_proj['review']['label']}."
                            ),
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
        deltas.sort(key=lambda d: (order.get(d["delta_key"], 99), d["subject_key"]))
        return deltas

    def investigate_delivery_question(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
        entity_ids: list[str] | tuple[str, ...] | None = None,
        status_categories: list[str] | tuple[str, ...] | None = None,
        text_query: str | None = None,
        code_entity_kinds: list[str] | tuple[str, ...] | None = None,
        limit: int = 20,
        include_unconfirmed_mentions: bool = True,
        include_structural_links: bool = False,
        include_provenance: bool = False,
    ) -> dict[str, Any]:
        if entity_ids is not None:
            if not isinstance(entity_ids, (list, tuple)) or not all(
                isinstance(x, str) for x in entity_ids
            ):
                return _err(
                    "INVALID_INPUT", "entity_ids must be a list of strings or null."
                )
        if status_categories is not None:
            if not isinstance(status_categories, (list, tuple)) or not all(
                isinstance(x, str) for x in status_categories
            ):
                return _err(
                    "INVALID_INPUT",
                    "status_categories must be a list of strings or null.",
                )
        if text_query is not None and not isinstance(text_query, str):
            return _err("INVALID_INPUT", "text_query must be a string or null.")
        if code_entity_kinds is not None:
            if not isinstance(code_entity_kinds, (list, tuple)) or not all(
                isinstance(x, str) for x in code_entity_kinds
            ):
                return _err(
                    "INVALID_INPUT",
                    "code_entity_kinds must be a list of strings or null.",
                )
            cleaned_kinds = [k.strip() for k in code_entity_kinds if k.strip()]
            invalid_kinds = sorted(set(cleaned_kinds) - _VALID_CODE_ENTITY_KINDS)
            if invalid_kinds:
                return _err(
                    "INVALID_INPUT",
                    (
                        f"Unsupported code_entity_kinds: {invalid_kinds}. "
                        f"Valid values: {sorted(_VALID_CODE_ENTITY_KINDS)}. "
                        "Jira issues are returned automatically in work_items."
                    ),
                )
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 100:
            return _err(
                "INVALID_INPUT", "limit must be an integer between 1 and 100."
            )
        if not isinstance(include_unconfirmed_mentions, bool):
            return _err(
                "INVALID_INPUT", "include_unconfirmed_mentions must be a boolean."
            )
        if not isinstance(include_structural_links, bool):
            return _err(
                "INVALID_INPUT", "include_structural_links must be a boolean."
            )
        if not isinstance(include_provenance, bool):
            return _err(
                "INVALID_INPUT", "include_provenance must be a boolean."
            )

        try:
            snap = self._store.load_review_snapshot(
                organization_key, project_key, review_label
            )
        except Exception as exc:
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )

        proj = snap["projection"]
        bundle_dict = snap.get("evidence_bundle") or {}

        entity_filter = {e.strip() for e in (entity_ids or ()) if e.strip()}
        status_filter = {s.strip() for s in (status_categories or ()) if s.strip()}
        query_lower = text_query.strip().lower() if text_query and text_query.strip() else None

        def _text_match(*fields_to_search: Any) -> bool:
            if query_lower is None:
                return True
            haystack = " ".join(str(x) for x in fields_to_search if x is not None).lower()
            return query_lower in haystack

        work_items: list[dict[str, Any]] = []
        for item in proj.get("work_items_index", []):
            if entity_filter and item["key"] not in entity_filter:
                continue
            if status_filter and item["status_category"] not in status_filter:
                continue
            if not _text_match(item["key"], item["title"], item["source_status"], item["assignee"]):
                continue
            work_items.append(item)

        work_items_status_by_key = {
            row["key"]: row["status_category"] for row in proj.get("work_items_index", [])
        }

        matched_track_a: list[dict[str, Any]] = []
        for f in proj.get("track_a_findings", []):
            if entity_filter and f["subject_key"] not in entity_filter:
                continue
            cat = f.get("material_values", {}).get("status_category") or work_items_status_by_key.get(
                f["subject_key"]
            )
            if status_filter and cat not in status_filter:
                continue
            if not _text_match(
                f["subject_key"],
                f["title"],
                f["condition_summary"],
                f["deterministic_explanation"],
                " ".join(f["rule_keys"]),
            ):
                continue
            matched_track_a.append(f)

        def _filter_track_b_list(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
            matched: list[dict[str, Any]] = []
            for f in entries:
                subj_id = f["subject_ref"]["entity_id"]
                corr_ids = {c["entity_id"] for c in f.get("corroborating_refs", [])}
                all_ids = {subj_id} | corr_ids
                if entity_filter and not (all_ids & entity_filter):
                    continue
                if status_filter:
                    item_cat = work_items_status_by_key.get(subj_id)
                    if item_cat is not None and item_cat not in status_filter:
                        continue
                    if item_cat is None:
                        continue
                if not _text_match(
                    f["rule_id"],
                    subj_id,
                    " ".join(sorted(corr_ids)),
                    f["deterministic_explanation"],
                    f.get("sufficiency", ""),
                ):
                    continue
                matched.append(f)
            return matched

        matched_track_b = _filter_track_b_list(proj.get("track_b_findings", []))
        matched_suppressed_track_b = _filter_track_b_list(
            proj.get("limitations", {}).get("suppressed_track_b_evaluations", [])
        )

        explicit_and_structural: list[dict[str, Any]] = []
        unconfirmed_mentions: list[dict[str, Any]] = []
        excluded_mentions_count = 0
        structural_links_omitted_count = 0

        for rel in bundle_dict.get("relationships", []):
            subj_id = rel["subject_ref"]["entity_id"]
            obj_id = rel["object_ref"]["entity_id"]
            if entity_filter and subj_id not in entity_filter and obj_id not in entity_filter:
                continue
            if not _text_match(subj_id, obj_id, rel["kind"], rel["basis"]):
                continue
            is_mention = rel.get("kind") == "mentions" or rel.get("basis") in {
                "lexical_match",
                "declared_mention",
            }
            if is_mention:
                if include_unconfirmed_mentions:
                    unconfirmed_mentions.append(rel)
                else:
                    excluded_mentions_count += 1
            elif rel.get("basis") in {"structural_association", "structural_containment"}:
                if include_structural_links:
                    explicit_and_structural.append(rel)
                else:
                    structural_links_omitted_count += 1
            else:
                explicit_and_structural.append(rel)

        review_counts_by_pr, review_to_pr = _extract_pr_review_metadata(bundle_dict)

        all_code_entity_kinds = {
            "github_pull_request",
            "github_commit",
            "github_branch",
            "github_review",
            "code_change",
        }
        if code_entity_kinds is not None:
            allowed_code_kinds = {k.strip() for k in code_entity_kinds if k.strip()}
        elif not entity_filter and query_lower is None:
            # Progressive retrieval: omit granular commits/branches/reviews from unfiltered scans
            allowed_code_kinds = {"github_pull_request", "code_change"}
        else:
            allowed_code_kinds = set(all_code_entity_kinds)

        code_entities: list[dict[str, Any]] = []
        code_entities_omitted_by_kind_filter_count = 0
        for obs in bundle_dict.get("observations", []):
            ref = obs.get("entity_ref") or {}
            kind = ref.get("entity_kind")
            if kind not in all_code_entity_kinds:
                continue
            if kind not in allowed_code_kinds:
                code_entities_omitted_by_kind_filter_count += 1
                continue
            entity_id = str(ref.get("entity_id") or "")
            src_inst = ref.get("source_instance") or {}
            state = obs.get("observed_state") or {}

            entry: dict[str, Any] = {
                "entity_kind": kind,
                "entity_id": entity_id,
                "source_kind": src_inst.get("source_kind"),
                "instance_id": src_inst.get("instance_id"),
            }
            match_ids: set[str] = {entity_id}

            if kind == "github_pull_request":
                num = state.get("number")
                if num is not None:
                    match_ids.add(str(num))
                for k in (
                    "number",
                    "title",
                    "state",
                    "source_branch",
                    "target_branch",
                    "created_at",
                    "merged_at",
                    "author_login",
                ):
                    entry[k] = state.get(k)
                if entity_id in review_counts_by_pr:
                    entry["review_state_counts"] = review_counts_by_pr[entity_id]
            elif kind == "github_commit":
                sha = state.get("sha")
                if sha:
                    match_ids.add(str(sha))
                for k in ("sha", "message", "committed_at", "author_login"):
                    entry[k] = state.get(k)
            elif kind == "github_branch":
                b_name = state.get("name")
                if b_name:
                    match_ids.add(str(b_name))
                for k in ("name", "head_commit_id"):
                    entry[k] = state.get(k)
            elif kind == "github_review":
                rev_id = state.get("review_id")
                if rev_id is not None:
                    match_ids.add(str(rev_id))
                pr_id = review_to_pr.get(entity_id) or (
                    entity_id.rsplit("/", 1)[0] if entity_id.count("/") >= 2 else None
                )
                if pr_id:
                    match_ids.add(pr_id)
                entry["review_id"] = rev_id
                entry["pull_request_id"] = pr_id
                entry["state"] = state.get("state")
                entry["reviewer_login"] = state.get("reviewer_login")
                entry["submitted_at"] = state.get("submitted_at")
            else:  # code_change
                ident = state.get("identifier")
                if ident:
                    match_ids.add(str(ident))
                for k in (
                    "identifier",
                    "change_type",
                    "title",
                    "state",
                    "source_branch",
                    "target_branch",
                    "created_at",
                    "merged_at",
                    "committed_at",
                ):
                    entry[k] = state.get(k)
                if entity_id in review_counts_by_pr:
                    entry["review_state_counts"] = review_counts_by_pr[entity_id]

            if entity_filter and not (match_ids & entity_filter):
                continue
            if not _text_match(
                entity_id,
                entry.get("title") or entry.get("message") or entry.get("name") or entry.get("review_id"),
                entry.get("pull_request_id"),
                entry.get("source_branch"),
                entry.get("target_branch"),
                entry.get("state"),
                entry.get("author_login") or entry.get("reviewer_login") or state.get("author"),
            ):
                continue
            code_entities.append(entry)

        code_entities.sort(key=lambda c: (c["entity_kind"], c["entity_id"]))

        unresolved_refs: list[dict[str, Any]] = []
        for unres in bundle_dict.get("unresolved_references", []):
            src_id = unres["source_ref"]["entity_id"]
            tgt_kind = unres.get("target_entity_kind")
            tgt_id = unres["target_identifier"]
            if entity_filter and src_id not in entity_filter and tgt_id not in entity_filter:
                continue
            if not entity_filter and query_lower is None and tgt_kind in all_code_entity_kinds and tgt_kind not in allowed_code_kinds:
                continue
            if not _text_match(src_id, tgt_id, unres["relationship_kind"], unres["reason"]):
                continue
            unresolved_refs.append(unres)

        cov = proj["source_coverage"]
        observed_channels = [
            name
            for name, status in (
                ("jira", cov["jira_status"]),
                ("github", cov["github_status"]),
            )
            if status == "OBSERVED"
        ]
        non_observed_channels = {
            name: status
            for name, status in (
                ("jira", cov["jira_status"]),
                ("github", cov["github_status"]),
            )
            if status != "OBSERVED"
        }

        finding_drop_keys = frozenset(
            {
                "provenance_refs",
                "observed_facts",
                "material_values",
                "quality_issues",
                "rule_version",
                "disposition",
            }
        )
        rel_drop_keys = frozenset(
            {
                "provenance_refs",
                "quality_issues",
                "subject_observation_id",
                "object_observation_id",
                "source_observation_id",
            }
        )
        compact_work_item_keys = (
            "key",
            "title",
            "source_status",
            "status_category",
            "source_priority",
            "priority_band",
            "due_at",
            "updated_at",
            "resolved_at",
            "history_complete",
        )

        def _compact_ref(ref: Any) -> Any:
            if not isinstance(ref, dict):
                return ref
            return {
                "entity_kind": ref.get("entity_kind"),
                "entity_id": ref.get("entity_id"),
            }

        def _compact_entry(entry: dict[str, Any], drop_keys: frozenset[str]) -> dict[str, Any]:
            if include_provenance:
                return entry
            out: dict[str, Any] = {}
            for k, v in entry.items():
                if k in drop_keys:
                    continue
                if k in {"subject_ref", "object_ref", "source_ref"}:
                    out[k] = _compact_ref(v)
                elif k == "corroborating_refs" and isinstance(v, list):
                    out[k] = [_compact_ref(c) for c in v]
                else:
                    out[k] = v
            return out

        def _compact_work_item(item: dict[str, Any]) -> dict[str, Any]:
            if include_provenance:
                return item
            row = {k: item.get(k) for k in compact_work_item_keys}
            if item.get("assignee") is not None:
                row["assignee"] = item["assignee"]
            return row

        compact_work_items_all = [_compact_work_item(w) for w in work_items]
        compact_track_a_all = [_compact_entry(f, finding_drop_keys) for f in matched_track_a]
        compact_track_b_all = [_compact_entry(f, finding_drop_keys) for f in matched_track_b]
        compact_sup_b_all = [
            _compact_entry(f, finding_drop_keys) for f in matched_suppressed_track_b
        ]
        compact_unresolved_all = [_compact_entry(u, rel_drop_keys) for u in unresolved_refs]

        totals = {
            "work_items": len(compact_work_items_all),
            "code_entities": len(code_entities),
            "unresolved_references": len(compact_unresolved_all),
            "suppressed_track_b_evaluations": len(compact_sup_b_all),
        }
        truncated = any(
            len(seq) > limit
            for seq in (
                compact_work_items_all,
                code_entities,
                compact_unresolved_all,
                compact_track_a_all,
                compact_track_b_all,
                compact_sup_b_all,
            )
        )

        return _ok(
            {
                "review_label": review_label,
                "filters_applied": {
                    "entity_ids": sorted(entity_filter),
                    "status_categories": sorted(status_filter),
                    "text_query": query_lower,
                    "code_entity_kinds": sorted(allowed_code_kinds),
                    "limit": limit,
                    "include_unconfirmed_mentions": include_unconfirmed_mentions,
                    "include_structural_links": include_structural_links,
                    "include_provenance": include_provenance,
                },
                "work_items": compact_work_items_all[:limit],
                "code_entities": code_entities[:limit],
                "code_entities_omitted_by_kind_filter_count": code_entities_omitted_by_kind_filter_count,
                "pagination": {
                    "limit": limit,
                    "totals": totals,
                    "truncated": truncated,
                },
                "track_a_findings": compact_track_a_all[:limit],
                "track_b_findings": compact_track_b_all[:limit],
                "suppressed_track_b_evaluations": compact_sup_b_all[:limit],
                "cross_system_relationships": {
                    "explicit_and_structural_links": [
                        _compact_entry(r, rel_drop_keys) for r in explicit_and_structural
                    ],
                    "structural_links_omitted_count": structural_links_omitted_count,
                    "unconfirmed_mentions": [
                        _compact_entry(r, rel_drop_keys) for r in unconfirmed_mentions
                    ],
                    "unconfirmed_mentions_excluded_count": excluded_mentions_count,
                },
                "unresolved_references": compact_unresolved_all[:limit],
                "evidence_boundaries": {
                    "jira_status": cov["jira_status"],
                    "github_status": cov["github_status"],
                    "source_cutoff_at": cov.get("source_cutoff_at"),
                    "observed_channels": observed_channels,
                    "non_observed_channels": non_observed_channels,
                    "out_of_band_note": cov["out_of_band_note"],
                    "reasoning_guardrails": (
                        "Abstain from claims depending on non-OBSERVED channels "
                        "(unavailable != empty). Never infer ticket completion or "
                        "causality from unconfirmed lexical mentions alone."
                    ),
                },
            }
        )

    def record_review_decision(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
        decision_statement: str,
        recorded_by: str,
        confirmed_by_human: bool,
        idempotency_key: str,
        linked_entity_ids: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        if confirmed_by_human is not True:
            return _err(
                "CONFIRMATION_REQUIRED",
                "Human confirmation (confirmed_by_human=True) is required before recording a review decision.",
            )
        if linked_entity_ids is not None:
            if not isinstance(linked_entity_ids, (list, tuple)) or not all(
                isinstance(x, str) for x in linked_entity_ids
            ):
                return _err(
                    "INVALID_INPUT",
                    "linked_entity_ids must be a list of strings or null.",
                )
        try:
            record = self._store.record_decision(
                organization_key=organization_key,
                project_key=project_key,
                review_label=review_label,
                decision_statement=decision_statement,
                recorded_by=recorded_by,
                idempotency_key=idempotency_key,
                linked_entity_ids=linked_entity_ids,
            )
        except Exception as exc:
            return self._map_store_error(exc)
        return _ok(record.to_dict())

    def create_commitment(
        self,
        organization_key: str,
        project_key: str,
        origin_review_label: str,
        summary: str,
        owner: str,
        due_at: str | datetime,
        recorded_by: str,
        confirmed_by_human: bool,
        idempotency_key: str,
        origin_decision_id: str | None = None,
        verification_criteria: str | None = None,
    ) -> dict[str, Any]:
        if confirmed_by_human is not True:
            return _err(
                "CONFIRMATION_REQUIRED",
                "Human confirmation (confirmed_by_human=True) is required before creating a commitment.",
            )
        try:
            record = self._store.create_commitment(
                organization_key=organization_key,
                project_key=project_key,
                origin_review_label=origin_review_label,
                summary=summary,
                owner=owner,
                due_at=due_at,
                recorded_by=recorded_by,
                idempotency_key=idempotency_key,
                origin_decision_id=origin_decision_id,
                verification_criteria=verification_criteria,
            )
        except Exception as exc:
            return self._map_store_error(exc)
        return _ok(record.to_dict())
