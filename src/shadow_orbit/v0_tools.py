"""Governed 9-tool V0 assistant interface and JSON Schema catalog.

Exposes progressive, bounded, tenant-scoped read tools and human-confirmed
idempotent write tools over `LocalOrbitStore`.
"""

from __future__ import annotations

import copy
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from shadow_orbit.evidence_types import EntityRef, ProvenanceRef, SourceInstance
from shadow_orbit.normalization import canonicalize_status_category
from shadow_orbit.provenance_dereference import (
    dereference_locator,
    dereference_provenance_ref,
)
from shadow_orbit.v0_review import (
    DEFAULT_BOUNDED_LIST_CAP,
    POST_CUTOFF_EXCLUDED_NOTE,
    build_truncation_summary,
    truncate_list,
)
from shadow_orbit.v0_source_links import github_source_url, jira_browse_url
from shadow_orbit.v0_store import (
    VALID_FINDING_DISPOSITIONS,
    CommitmentNotFoundError,
    IdempotencyConflictError,
    ImmutableHistoryViolationError,
    LocalOrbitStore,
    OrbitStoreError,
    OrbitStoreIntegrityError,
    SnapshotNotFoundError,
    SnapshotReadMeta,
    TenantIsolationError,
    validate_tenant_identifier,
)
from shadow_orbit.validation import parse_aware_datetime


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _extract_snapshot_cutoff(snap: dict[str, Any]) -> str | None:
    proj = snap.get("projection")
    if not isinstance(proj, dict):
        return None
    cov = proj.get("source_coverage")
    if isinstance(cov, dict) and cov.get("source_cutoff_at"):
        return str(cov["source_cutoff_at"])
    rev = proj.get("review")
    if isinstance(rev, dict) and rev.get("source_cutoff_at"):
        return str(rev["source_cutoff_at"])
    return None


def _build_freshness_payload(
    snaps: Sequence[dict[str, Any]],
    metas: Sequence[SnapshotReadMeta],
    *,
    cutoff_override: str | None = None,
) -> dict[str, Any]:
    source_cutoff_at = cutoff_override
    if source_cutoff_at is None and snaps:
        source_cutoff_at = _extract_snapshot_cutoff(snaps[0])
    verified_at = min((m.verified_at for m in metas), default=_utc_now_iso())
    served_from_cache = bool(metas) and all(m.served_from_cache for m in metas)
    return {
        "source_cutoff_at": source_cutoff_at,
        "verified_at": verified_at,
        "served_from_cache": served_from_cache,
    }


def _ok(data: Any) -> dict[str, Any]:
    return {"ok": True, "data": data}


def _format_scope_warning(
    organization_key: str,
    project_key: str,
    siblings: list[str],
) -> str:
    """Explain single-project scoping and surface other sibling projects in the same org."""
    total_projects = 1 + len(siblings)
    sib_list = ", ".join(siblings)
    return (
        f"Results are scoped strictly to project '{project_key}' (1 of {total_projects} "
        f"projects in org '{organization_key}'). Other projects in this org ({sib_list}) "
        "were NOT included; call again with project_key='ALL' for organization-wide results."
    )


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


def _record_source_url(
    document: dict[str, Any], record: Any, ref: EntityRef | None = None,
) -> str | None:
    if not isinstance(record, dict) or not isinstance(record.get("source_url"), str):
        return None
    url = record["source_url"]
    if document.get("contract_version") == "shadow-jira-fixture-v1":
        project = document.get("project") or {}
        return (
            url
            if url
            == jira_browse_url(
                project.get("site_key"),
                record.get("key"),
                browse_base_url=project.get("browse_base_url"),
            )
            else None
        )
    if ref is None or ref.source_instance.source_kind != "github":
        return None
    repo = "/".join(ref.entity_id.split("/")[:2])
    pr_number = None
    if ref.entity_kind == "github_pull_request":
        identity = record.get("number")
    elif ref.entity_kind == "github_commit":
        identity = record.get("sha")
    elif ref.entity_kind == "github_review":
        identity = record.get("review_id")
        parts = ref.entity_id.split("/")
        if len(parts) == 4 and parts[2].isascii() and parts[2].isdecimal():
            pr_number = int(parts[2])
    else:
        return None
    return github_source_url(url, repo, ref.entity_kind, identity, pr_number=pr_number)


def _snapshot_source_urls(
    fixtures: dict[str, Any], jira_fixture_id: str | None,
) -> tuple[dict[str, str], dict[tuple[str, str, str, str], str]]:
    def rows(container: dict[str, Any], field: str):
        values = container.get(field)
        return (row for row in values if isinstance(row, dict)) if isinstance(values, list) else ()

    jira_urls: dict[str, str] = {}
    jira = fixtures.get(jira_fixture_id)
    if isinstance(jira, dict):
        for item in rows(jira, "work_items"):
            if url := _record_source_url(jira, item):
                jira_urls[item["key"]] = url

    github_urls: dict[tuple[str, str, str, str], str] = {}
    for document in fixtures.values():
        if not isinstance(document, dict) or document.get("contract_version") != "shadow-github-fixture-v1":
            continue
        source = document.get("source_instance")
        if not isinstance(source, dict) or source.get("source_kind") != "github":
            continue
        instance_id = source.get("instance_id")
        if not isinstance(instance_id, str):
            continue
        for repo in rows(document, "repositories"):
            repo_id = repo.get("repo_id")
            for pr in rows(repo, "pull_requests"):
                number = pr.get("number")
                if url := github_source_url(pr.get("source_url"), repo_id, "github_pull_request", number):
                    github_urls["github", instance_id, "github_pull_request", f"{repo_id}/{number}"] = url
                for review in rows(pr, "reviews"):
                    review_id = review.get("review_id")
                    url = github_source_url(review.get("source_url"), repo_id, "github_review",
                                            review_id, pr_number=number)
                    if url:
                        github_urls["github", instance_id, "github_review", f"{repo_id}/{number}/{review_id}"] = url
            for commit in rows(repo, "commits"):
                sha = commit.get("sha")
                if url := github_source_url(commit.get("source_url"), repo_id, "github_commit", sha):
                    github_urls["github", instance_id, "github_commit", f"{repo_id}/{sha}"] = url
    return jira_urls, github_urls


def _url_for_ref(
    ref_dict: dict[str, Any] | None,
    jira_urls: dict[str, str],
    github_urls: dict[tuple[str, str, str, str], str],
) -> str | None:
    if not isinstance(ref_dict, dict):
        return None
    src = ref_dict.get("source_instance")
    kind = src.get("source_kind") if isinstance(src, dict) else None
    eid = str(ref_dict.get("entity_id") or "")
    if kind == "jira" or ref_dict.get("entity_kind") == "work_item":
        return jira_urls.get(eid)
    if kind == "github":
        return github_urls.get(_entity_identity_tuple(ref_dict))
    return None


def _attach_finding_urls(
    row: dict[str, Any],
    *,
    track: str,
    jira_urls: dict[str, str],
    github_urls: dict[tuple[str, str, str, str], str],
    subject_key: str | None = None,
    subject_ref: dict[str, Any] | None = None,
    corroborating_refs: Sequence[dict[str, Any]] = (),
    parent_pull_request_ids: Sequence[str] = (),
) -> dict[str, Any]:
    primary_url = (
        jira_urls.get(subject_key or "")
        if track == "A"
        else _url_for_ref(subject_ref, jira_urls, github_urls)
    )
    if primary_url:
        row["source_url"] = primary_url
    seen_urls: set[str] = {primary_url} if primary_url else set()
    related: list[dict[str, str]] = []
    for cref in corroborating_refs:
        if not isinstance(cref, dict):
            continue
        url = _url_for_ref(cref, jira_urls, github_urls)
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        related.append({"label": str(cref.get("entity_id") or url), "url": url})
    for pr_id in parent_pull_request_ids:
        if not isinstance(pr_id, str) or not pr_id:
            continue
        url = next(
            (
                u
                for (_, _, k, eid), u in github_urls.items()
                if k == "github_pull_request" and eid == pr_id
            ),
            None,
        )
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        related.append({"label": pr_id, "url": url})
    if related:
        row["related_urls"] = related
    return row


_OBSERVATIONAL_RULES = frozenset({"ORBIT-XB-03"})


def _is_observational_finding_row(row: dict[str, Any]) -> bool:
    rule = row.get("rule")
    if isinstance(rule, str) and rule in _OBSERVATIONAL_RULES:
        return True
    rules = row.get("rules")
    return isinstance(rules, (list, tuple)) and bool(rules) and set(rules).issubset(_OBSERVATIONAL_RULES)


def _split_observational_rows(
    rows: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    active: list[dict[str, Any]] = []
    observational: list[dict[str, Any]] = []
    for row in rows:
        if _is_observational_finding_row(row):
            observational.append(row)
        else:
            active.append(row)
    return active, observational


def _build_observational_summary(
    obs_rows: Sequence[dict[str, Any]],
    *,
    omitted_by_default: bool,
) -> dict[str, Any] | None:
    if not obs_rows:
        return None
    counts: dict[str, int] = {}
    samples: list[dict[str, Any]] = []
    for row in obs_rows:
        rule_val = row.get("rule")
        if not isinstance(rule_val, str) or not rule_val:
            rules = row.get("rules") or ()
            rule_val = str(rules[0]) if rules else "ORBIT-XB-03"
        counts[rule_val] = counts.get(rule_val, 0) + 1
        if omitted_by_default and len(samples) < 3:
            sample: dict[str, Any] = {
                "finding_id": row.get("finding_id")
                or row.get("current_finding_id")
                or row.get("prior_finding_id"),
                "rule": rule_val,
                "subject": row.get("subject"),
            }
            if row.get("project_key"):
                sample["project_key"] = row["project_key"]
            samples.append(sample)
    summary: dict[str, Any] = {
        "counts_by_rule": counts,
        "total_omitted": len(obs_rows) if omitted_by_default else 0,
        "omitted_by_default": omitted_by_default,
    }
    if samples:
        summary["sample_items"] = samples
    return summary


def _deduplicate_live_dereference(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse duplicate `(fixture_id, record_locator, status, source_url)` deref rows."""
    deduped: list[dict[str, Any]] = []
    index_by_key: dict[tuple[Any, Any, Any, Any], int] = {}
    for row in rows:
        key = (
            row.get("fixture_id"),
            row.get("record_locator"),
            row.get("status"),
            row.get("source_url"),
        )
        field_path = row.get("source_field_path")
        field_val = row.get("field_value")
        existing_idx = index_by_key.get(key)
        if existing_idx is None:
            merged = dict(row)
            if field_path:
                merged["source_field_paths"] = [field_path]
            index_by_key[key] = len(deduped)
            deduped.append(merged)
            continue
        merged = deduped[existing_idx]
        fvals = dict(merged.get("field_values") or {})
        if not fvals:
            first_key = str(merged.get("source_field_path") or "record")
            if "field_value" in merged:
                fvals[first_key] = merged["field_value"]
        cur_key = str(field_path or "record")
        fvals[cur_key] = field_val
        merged["field_values"] = fvals
        paths: list[str] = list(merged.get("source_field_paths") or [])
        if field_path and field_path not in paths:
            paths.append(field_path)
            merged["source_field_paths"] = paths
        if merged.get("source_field_path") is None and field_path is not None:
            merged["source_field_path"] = field_path
    return deduped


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


_ORG_KEY_PROPERTY: dict[str, Any] = {
    "type": ["string", "null"],
    "description": (
        "Tenant organization key. Optional when the store contains a single "
        "organization or a server default is configured; required when multiple "
        "organizations exist."
    ),
}


def _bound_str(value: Any, max_len: int) -> Any:
    if isinstance(value, str) and len(value) > max_len:
        return value[: max_len - 3] + "..."
    return value


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "list_accessible_projects",
        "title": "List Accessible Projects",
        "annotations": {
            "title": "List Accessible Projects",
            "readOnlyHint": True,
            "openWorldHint": False,
        },
        "description": (
            "List projects accessible to the caller within their tenant organization, including "
            "snapshot count, latest dated review label/cutoff, and any unreadable snapshot count. "
            "Lightweight metadata lookup (does not hash full snapshot monoliths)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_review_summary",
        "title": "Get Review Summary",
        "annotations": {
            "title": "Get Review Summary",
            "readOnlyHint": True,
            "openWorldHint": False,
        },
        "description": (
            "Start here for a review's prepared findings (clickable source_url and related_urls already included), "
            "source coverage, and decisions and commitments at or recorded since preparation. Includes latest finding "
            "dispositions, compact review metadata, and supporting facts. Do not loop get_finding_evidence after this "
            "for a brief; call compare_review_periods directly instead when comparing two already-known review labels. "
            "Defaults to project_key='ALL' (omitting heavy item/PR digests) and rolls up ORBIT-XB-03 notes in observational_summary."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
                "project_key": {
                    "type": "string",
                    "default": "ALL",
                    "description": "Single project key or '*'/'ALL' (default) for full single-tenant portfolio summary.",
                },
                "review_label": {"type": ["string", "null"],
                                 "description": "Defaults to the latest verified review cutoff."},
                "include_observational": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include post-resolution ORBIT-XB-03 observational notes in finding_summaries (otherwise rolled up in observational_summary).",
                },
                "include_digests": {
                    "type": "boolean",
                    "default": False,
                    "description": "In portfolio mode (project_key='ALL'), include item/PR digests and unlinked key lists; omitted by default to save tokens.",
                },
                "fresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, bypass snapshot cache and re-verify SHA-256 on disk.",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_finding_evidence",
        "title": "Get Finding Evidence",
        "annotations": {
            "title": "Get Finding Evidence",
            "readOnlyHint": True,
            "openWorldHint": False,
        },
        "description": (
            "Targeted single-finding drill-down for ONE finding_id when raw provenance records, ADR-004 live "
            "verification status, elapsed_complete_days, or source links are explicitly requested. Only call for a "
            "specific finding—never loop across all findings when preparing a brief or diff."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
                "project_key": {"type": "string"},
                "review_label": {"type": "string"},
                "finding_id": {"type": "string"},
                "fresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, bypass snapshot cache and re-verify SHA-256 on disk.",
                },
            },
            "required": [
                "project_key",
                "review_label",
                "finding_id",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "compare_review_periods",
        "title": "Compare Review Periods",
        "annotations": {
            "title": "Compare Review Periods",
            "readOnlyHint": True,
            "openWorldHint": False,
        },
        "description": (
            "Call directly in 1 step (without pre-fetching get_review_summary) to answer what changed between two "
            "known reviews. Reports work-item deltas, clickable source_url/related_urls, newly appeared, resolved, "
            "persisting, and unable to reassess findings, commitment progression, and missing projects. "
            "Defaults to project_key='ALL' for single-tenant portfolio comparison."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
                "project_key": {
                    "type": "string",
                    "default": "ALL",
                    "description": "Single project key or '*'/'ALL' (default) for single-tenant portfolio comparison.",
                },
                "prior_review_label": {"type": "string"},
                "current_review_label": {"type": "string"},
                "include_observational": {
                    "type": "boolean",
                    "default": False,
                    "description": "Include post-resolution ORBIT-XB-03 observational notes in finding transition lists (otherwise rolled up in observational_summary).",
                },
                "fresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, bypass snapshot cache and re-verify SHA-256 on disk.",
                },
            },
            "required": [
                "prior_review_label",
                "current_review_label",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "investigate_delivery_question",
        "title": "Investigate Delivery Question",
        "annotations": {
            "title": "Investigate Delivery Question",
            "readOnlyHint": True,
            "openWorldHint": False,
        },
        "description": (
            "Investigate a targeted delivery question in a review. Start with get_review_summary for "
            "review history or compare_review_periods for what changed across periods. "
            "Retrieves snapshot work items, compact code_entities "
            "(pull requests, commits, branches, reviews), findings, cross-system relationships (omitting "
            "intra-system structural edges by default unless include_structural_links=true), "
            "unresolved references, and explicit evidence coverage boundaries. Supports project_key='*'/'ALL' "
            "and targeted filters for linkage_filter, had_reopen_cycle, and PR review governance."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
                "project_key": {
                    "type": "string",
                    "default": "ALL",
                    "description": "Single project key or '*'/'ALL' (default) for organization-wide retrieval.",
                },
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
                "linkage_filter": {
                    "type": ["string", "null"],
                    "description": "Optional filter: 'all', 'linked', 'unlinked', or 'cross_repo'.",
                },
                "had_reopen_cycle": {
                    "type": ["boolean", "null"],
                    "description": "Optional boolean filter for work items with Done -> Non-Done/Reopened cycles.",
                },
                "pr_state": {
                    "type": ["string", "null"],
                    "description": "Optional PR state filter: 'open', 'merged', or 'closed_unmerged'.",
                },
                "has_approved_review": {
                    "type": ["boolean", "null"],
                    "description": "Optional filter for PRs with observed reviews having APPROVED > 0 (true) or APPROVED == 0 (false).",
                },
                "has_changes_requested": {
                    "type": ["boolean", "null"],
                    "description": "Optional filter for PRs with observed reviews having CHANGES_REQUESTED > 0 (true) or 0 (false).",
                },
                "limit": {"type": "integer", "default": 20, "minimum": 1, "maximum": 100},
                "offset": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                    "description": "Zero-based item offset for deterministic pagination.",
                },
                "include_unconfirmed_mentions": {"type": "boolean", "default": True},
                "include_structural_links": {"type": "boolean", "default": False},
                "include_provenance": {"type": "boolean", "default": False},
                "fresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "When true, bypass snapshot cache and re-verify SHA-256 on disk.",
                },
            },
            "required": ["review_label"],
            "additionalProperties": False,
        },
    },
    {
        "name": "record_review_decision",
        "title": "Record Review Decision",
        "annotations": {
            "title": "Record Review Decision",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "description": (
            "Persist an immutable human review decision to the tenant-scoped ledger. "
            "Requires confirmed_by_human=true (S-005) and an idempotency_key (S-026)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
                "project_key": {"type": "string"},
                "review_label": {"type": "string"},
                "decision_statement": {"type": "string"},
                "recorded_by": {"type": "string"},
                "confirmed_by_human": {"type": "boolean"},
                "idempotency_key": {"type": ["string", "null"]},
                "linked_entity_ids": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
            },
            "required": [
                "project_key",
                "review_label",
                "decision_statement",
                "recorded_by",
                "confirmed_by_human",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_commitment",
        "title": "Create Commitment",
        "annotations": {
            "title": "Create Commitment",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "description": (
            "Persist a human-confirmed commitment with a supplied or derived idempotency key (S-026). "
            "Requires confirmed_by_human=true (S-005), non-empty owner/summary, and aware ISO due_at."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
                "project_key": {"type": "string"},
                "origin_review_label": {"type": "string"},
                "summary": {"type": "string"},
                "owner": {"type": "string"},
                "due_at": {"type": "string"},
                "recorded_by": {"type": "string"},
                "confirmed_by_human": {"type": "boolean"},
                "idempotency_key": {"type": ["string", "null"]},
                "origin_decision_id": {"type": ["string", "null"]},
                "verification_criteria": {"type": ["string", "null"]},
            },
            "required": [
                "project_key",
                "origin_review_label",
                "summary",
                "owner",
                "due_at",
                "recorded_by",
                "confirmed_by_human",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "update_commitment_status",
        "title": "Update Commitment Status",
        "annotations": {
            "title": "Update Commitment Status",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "description": (
            "Transition an open commitment to COMPLETED, CANCELLED, or SUPERSEDED via "
            "append-only ledger entry. Requires confirmed_by_human=true (S-005)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
                "project_key": {"type": "string"},
                "commitment_id": {"type": "string"},
                "new_status": {
                    "type": "string",
                    "enum": ["COMPLETED", "CANCELLED", "SUPERSEDED"],
                },
                "confirmed_by_human": {"type": "boolean"},
                "review_label": {"type": ["string", "null"]},
                "note": {"type": ["string", "null"]},
                "superseded_by_commitment_id": {"type": ["string", "null"]},
                "recorded_by": {"type": ["string", "null"]},
                "idempotency_key": {"type": ["string", "null"]},
            },
            "required": [
                "project_key",
                "commitment_id",
                "new_status",
                "confirmed_by_human",
            ],
            "additionalProperties": False,
        },
    },
    {
        "name": "record_finding_disposition",
        "title": "Record Finding Disposition",
        "annotations": {
            "title": "Record Finding Disposition",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "description": (
            "Record an append-only human disposition (ACKNOWLEDGED, DISCUSSED, DEFERRED, or RESOLVED) "
            "for a Track A or Track B finding in a persisted review snapshot. "
            "Requires confirmed_by_human=true (S-005)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "organization_key": dict(_ORG_KEY_PROPERTY),
                "project_key": {"type": "string"},
                "review_label": {"type": "string"},
                "finding_id": {"type": "string"},
                "disposition": {
                    "type": "string",
                    "enum": ["ACKNOWLEDGED", "DISCUSSED", "DEFERRED", "RESOLVED"],
                },
                "confirmed_by_human": {"type": "boolean"},
                "rationale": {"type": ["string", "null"]},
                "recorded_by": {"type": ["string", "null"]},
                "idempotency_key": {"type": ["string", "null"]},
            },
            "required": [
                "project_key",
                "review_label",
                "finding_id",
                "disposition",
                "confirmed_by_human",
            ],
            "additionalProperties": False,
        },
    },
]

_VALID_COMMITMENT_TRANSITION_INPUTS: frozenset[str] = frozenset(
    {"COMPLETED", "CANCELLED", "SUPERSEDED"}
)


_VALID_CODE_ENTITY_KINDS: frozenset[str] = frozenset(
    {"github_pull_request", "github_commit", "github_branch", "github_review", "code_change"}
)

_CANONICAL_REVIEW_STATES: tuple[str, ...] = ("APPROVED", "CHANGES_REQUESTED", "COMMENTED")


def _repo_id_from_entity_id(entity_id: str | None) -> str | None:
    """Extract canonical 'owner/repo' identifier from a GitHub entity ID when present."""
    if not entity_id or "/" not in entity_id:
        return None
    parts = [p for p in str(entity_id).split("/") if p]
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return None


def _normalize_status_transitions(raw_entries: Any) -> list[dict[str, Any]]:
    """Convert fixture changes / status_transitions rows into compact chronological transitions."""
    if not isinstance(raw_entries, list):
        return []
    out: list[dict[str, Any]] = []
    for ch in raw_entries:
        if not isinstance(ch, dict):
            continue
        field = ch.get("field")
        if field is not None and str(field) != "status":
            continue
        at = ch.get("changed_at") or ch.get("at")
        to_val = ch.get("to") if "to" in ch else ch.get("to_value")
        from_val = ch.get("from") if "from" in ch else ch.get("from_value")
        if at is None and to_val is None and from_val is None:
            continue
        out.append({"at": at, "from": from_val, "to": to_val})
    out.sort(key=lambda t: (str(t.get("at") or ""), str(t.get("from") or ""), str(t.get("to") or "")))
    return out


def _extract_work_item_lifecycle_maps(
    bundle_dict: dict[str, Any],
    fixtures_by_id: dict[str, Any],
    proj_fixture_id: str | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Build per-key fallback metadata from bundle observations and raw fixture status transitions."""
    obs_meta: dict[str, dict[str, Any]] = {}
    transitions_by_key: dict[str, list[dict[str, Any]]] = {}

    for obs in bundle_dict.get("observations", []):
        if not isinstance(obs, dict):
            continue
        ref = obs.get("entity_ref") or {}
        if ref.get("entity_kind") not in {"jira_issue", "work_item"}:
            continue
        state = obs.get("observed_state") or {}
        key = str(state.get("key") or state.get("identifier") or ref.get("entity_id") or "")
        if not key:
            continue
        extra = state.get("extra_properties") if isinstance(state.get("extra_properties"), dict) else {}
        obs_meta[key] = {
            "title": state.get("title") or extra.get("title") or extra.get("summary"),
            "created_at": state.get("created_at"),
            "updated_at": state.get("updated_at"),
            "resolved_at": state.get("resolved_at"),
            "due_at": state.get("due_at"),
            "source_status": state.get("source_status"),
            "status_category": state.get("status_category"),
            "source_priority": state.get("source_priority"),
            "priority_band": state.get("priority_band"),
            "assignee": state.get("assignee"),
        }
        raw_tr = (
            state.get("status_transitions")
            or state.get("status_history")
            or extra.get("status_transitions")
            or extra.get("status_history")
        )
        norm_tr = _normalize_status_transitions(raw_tr)
        if norm_tr:
            transitions_by_key[key] = norm_tr

    candidate_fixtures: list[dict[str, Any]] = []
    if proj_fixture_id and isinstance(fixtures_by_id.get(proj_fixture_id), dict):
        candidate_fixtures.append(fixtures_by_id[proj_fixture_id])
    for fid, fdoc in fixtures_by_id.items():
        if fid != proj_fixture_id and isinstance(fdoc, dict):
            candidate_fixtures.append(fdoc)

    for fdoc in candidate_fixtures:
        raw_items = fdoc.get("work_items")
        if not isinstance(raw_items, list):
            continue
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            key = str(raw.get("key") or "")
            if not key:
                continue
            if key not in obs_meta:
                obs_meta[key] = {
                    "title": raw.get("title") or raw.get("summary"),
                    "created_at": raw.get("created_at"),
                    "updated_at": raw.get("updated_at"),
                    "resolved_at": raw.get("resolved_at"),
                    "due_at": raw.get("due_at"),
                }
            elif not obs_meta[key].get("title") and (raw.get("title") or raw.get("summary")):
                obs_meta[key]["title"] = raw.get("title") or raw.get("summary")
            if key not in transitions_by_key:
                raw_tr = raw.get("status_transitions") or raw.get("status_history") or raw.get("changes")
                norm_tr = _normalize_status_transitions(raw_tr)
                if norm_tr:
                    transitions_by_key[key] = norm_tr

    return obs_meta, transitions_by_key


_VALID_LINKAGE_FILTERS: frozenset[str] = frozenset(
    {"all", "linked", "unlinked", "cross_repo"}
)
_VALID_PR_STATE_FILTERS: frozenset[str] = frozenset(
    {"open", "merged", "closed_unmerged"}
)
_PORTFOLIO_PROJECT_KEYS: frozenset[str] = frozenset({"*", "ALL"})


def _is_portfolio_project_key(project_key: Any) -> bool:
    return isinstance(project_key, str) and project_key.strip() in _PORTFOLIO_PROJECT_KEYS


def _extract_pr_review_metadata(
    bundle_dict: dict[str, Any],
    fixtures_by_id: dict[str, Any] | None = None,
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

    # Fallback 1: honor pre-aggregated review_state_counts or embedded reviews on PR state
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
                if k == "total" or type(v) is not int or v <= 0:
                    continue
                upper_k = str(k).strip().upper()
                norm_k = (
                    upper_k
                    if upper_k in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"}
                    else "unknown"
                )
                pr_bucket[norm_k] = pr_bucket.get(norm_k, 0) + v
            if pr_bucket:
                raw_counts_by_pr[pr_eid] = pr_bucket
        elif isinstance(state_obj.get("reviews"), list):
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
            if pr_bucket or not state_obj["reviews"]:
                raw_counts_by_pr[pr_eid] = pr_bucket

    # Fallback 2: check raw GitHub fixture in fixtures_by_id for explicitly empty `reviews: []`
    # (never conflate omitted reviews field with observed 0 reviews)
    if isinstance(fixtures_by_id, dict):
        for fdoc in fixtures_by_id.values():
            if not isinstance(fdoc, dict):
                continue
            for repo_obj in fdoc.get("repositories", []):
                if not isinstance(repo_obj, dict):
                    continue
                repo_id = repo_obj.get("repo_id")
                if not repo_id:
                    continue
                for raw_pr in repo_obj.get("pull_requests", []):
                    if not isinstance(raw_pr, dict) or raw_pr.get("number") is None:
                        continue
                    pr_eid = f"{repo_id}/{raw_pr['number']}"
                    if pr_eid not in raw_counts_by_pr and raw_pr.get("reviews") == []:
                        raw_counts_by_pr[pr_eid] = {}

    formatted: dict[str, dict[str, int]] = {}
    for pr_eid, counts in raw_counts_by_pr.items():
        summary: dict[str, int] = {k: counts.get(k, 0) for k in _CANONICAL_REVIEW_STATES}
        for extra_key in sorted(k for k in counts if k not in _CANONICAL_REVIEW_STATES):
            if counts[extra_key] > 0:
                summary[extra_key] = counts[extra_key]
        summary["total"] = sum(counts.values())
        formatted[pr_eid] = summary
    return formatted, review_to_pr


def _extract_pr_to_work_maps(
    proj: dict[str, Any],
    bundle_dict: dict[str, Any],
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Return sorted work_item_keys per PR entity_id and PR entity_ids per work_item_key."""
    pr_to_work: dict[str, set[str]] = {}
    work_to_pr: dict[str, set[str]] = {}

    for row in proj.get("work_items_index", []):
        wk = str(row.get("key") or "")
        if not wk:
            continue
        for pr_id in row.get("linked_pr_ids", []):
            pid = str(pr_id)
            if pid:
                pr_to_work.setdefault(pid, set()).add(wk)
                work_to_pr.setdefault(wk, set()).add(pid)

    work_keys = {str(r.get("key")) for r in proj.get("work_items_index", []) if r.get("key")}
    if isinstance(bundle_dict, dict):
        pr_ids_in_bundle = {
            str((obs.get("entity_ref") or {}).get("entity_id") or "")
            for obs in bundle_dict.get("observations", [])
            if isinstance(obs, dict)
            and (obs.get("entity_ref") or {}).get("entity_kind") in {"github_pull_request", "code_change"}
        }
        for rel in bundle_dict.get("relationships", []):
            if not isinstance(rel, dict):
                continue
            s_id = str((rel.get("subject_ref") or {}).get("entity_id") or "")
            o_id = str((rel.get("object_ref") or {}).get("entity_id") or "")
            if s_id in pr_ids_in_bundle and o_id in work_keys:
                pr_to_work.setdefault(s_id, set()).add(o_id)
                work_to_pr.setdefault(o_id, set()).add(s_id)
            elif o_id in pr_ids_in_bundle and s_id in work_keys:
                pr_to_work.setdefault(o_id, set()).add(s_id)
                work_to_pr.setdefault(s_id, set()).add(o_id)
        for al in bundle_dict.get("cross_system_alignments", []):
            if not isinstance(al, dict):
                continue
            w_id = str((al.get("subject_ref") or {}).get("entity_id") or "")
            p_id = str((al.get("corroborating_ref") or {}).get("entity_id") or "")
            if w_id in work_keys and p_id in pr_ids_in_bundle:
                pr_to_work.setdefault(p_id, set()).add(w_id)
                work_to_pr.setdefault(w_id, set()).add(p_id)

    return (
        {k: sorted(v) for k, v in pr_to_work.items()},
        {k: sorted(v) for k, v in work_to_pr.items()},
    )


class OrbitV0Toolkit:
    """Governed 9-tool V0 assistant interface backed by LocalOrbitStore."""

    def __init__(
        self,
        store: LocalOrbitStore,
        *,
        default_organization_key: str | None = None,
        authenticated_principal: str | None = None,
    ) -> None:
        if authenticated_principal is not None and (
            not isinstance(authenticated_principal, str) or not authenticated_principal.strip()
        ):
            raise ValueError("authenticated_principal must be a non-empty string or None.")
        self._authenticated_principal = authenticated_principal
        self._store = store
        self._default_organization_key: str | None = (
            validate_tenant_identifier(default_organization_key, "organization_key")
            if default_organization_key is not None
            else None
        )

    def _resolve_organization_key(
        self, organization_key: str | None
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Resolve optional organization_key strictly within S-033 multi-tenant bounds."""
        if organization_key is not None:
            try:
                return validate_tenant_identifier(organization_key, "organization_key"), None
            except (TenantIsolationError, OrbitStoreError, ValueError, TypeError) as exc:
                return None, _err("INVALID_INPUT", str(exc))

        if self._default_organization_key is not None:
            return self._default_organization_key, None

        try:
            orgs = self._store.list_organizations()
        except (TenantIsolationError, OrbitStoreError, ValueError, TypeError) as exc:
            return None, _err("INVALID_INPUT", str(exc))
        if len(orgs) == 1:
            return orgs[0], None
        if len(orgs) == 0:
            return None, _err(
                "SNAPSHOT_NOT_FOUND",
                "No organizations exist in this store; pass organization_key explicitly.",
            )
        return None, _err(
            "INVALID_INPUT",
            "organization_key is required when multiple organizations exist in the store.",
        )

    def _map_store_error(
        self,
        exc: Exception,
        *,
        organization_key: str | None = None,
        project_key: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(exc, OrbitStoreIntegrityError):
            return _err("INTEGRITY_ERROR", f"Review history could not be verified. {exc}")
        if isinstance(exc, SnapshotNotFoundError):
            msg = str(exc)
            if organization_key and project_key:
                try:
                    labels = self._store.list_review_labels(
                        organization_key, project_key
                    )
                except OrbitStoreIntegrityError as integrity_error:
                    return self._map_store_error(integrity_error)
                except (OSError, OrbitStoreError):
                    labels = []
                msg = (
                    f"{msg} Available review labels for "
                    f"{organization_key}/{project_key}: {labels}."
                )
            return _err("NOT_FOUND", msg)
        if isinstance(exc, CommitmentNotFoundError):
            return _err("NOT_FOUND", str(exc))
        if isinstance(exc, (IdempotencyConflictError, ImmutableHistoryViolationError)):
            return _err("CONFLICT", str(exc))
        if isinstance(exc, (TenantIsolationError, OrbitStoreError, ValueError, TypeError)):
            return _err("INVALID_INPUT", str(exc))
        return _err("INTERNAL_ERROR", "An unexpected internal error occurred.")

    def _list_available_labels_in_org(self, organization_key: str) -> list[str]:
        labels: set[str] = set()
        for pk in self._store.list_projects(organization_key):
            labels.update(self._store.list_review_labels(organization_key, pk))
        return sorted(labels)

    def _load_snapshot_with_meta(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
        *,
        fresh: bool = False,
        copy_envelope: bool = True,
    ) -> tuple[dict[str, Any], SnapshotReadMeta]:
        if hasattr(self._store, "load_review_snapshot_with_meta"):
            try:
                return self._store.load_review_snapshot_with_meta(
                    organization_key,
                    project_key,
                    review_label,
                    bypass_cache=fresh,
                    copy_envelope=copy_envelope,
                )
            except TypeError:
                return self._store.load_review_snapshot_with_meta(
                    organization_key,
                    project_key,
                    review_label,
                    bypass_cache=fresh,
                )
        snap = self._store.load_review_snapshot(organization_key, project_key, review_label)
        return snap, SnapshotReadMeta(verified_at=_utc_now_iso(), served_from_cache=False)

    def _load_portfolio_snapshots_with_meta(
        self,
        organization_key: str,
        review_label: str,
        *,
        fresh: bool = False,
        copy_envelope: bool = True,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, SnapshotReadMeta]]:
        """Load snapshots strictly within a single `organization_key` for `review_label` (S-033)."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        label = validate_tenant_identifier(review_label, "review_label")
        snaps: dict[str, dict[str, Any]] = {}
        metas: dict[str, SnapshotReadMeta] = {}
        for pk in self._store.list_projects(org):
            try:
                snaps[pk], metas[pk] = self._load_snapshot_with_meta(
                    org, pk, label, fresh=fresh, copy_envelope=copy_envelope,
                )
            except SnapshotNotFoundError:
                continue
        if not snaps:
            avail = self._list_available_labels_in_org(org)
            raise SnapshotNotFoundError(
                f"No snapshots found for {org}/*/{label}. Available review labels in {org}: {avail}."
            )
        return snaps, metas

    def _load_portfolio_snapshots(
        self,
        organization_key: str,
        review_label: str,
        *,
        fresh: bool = False,
    ) -> dict[str, dict[str, Any]]:
        snaps, _ = self._load_portfolio_snapshots_with_meta(
            organization_key, review_label, fresh=fresh,
        )
        return snaps

    def _latest_finding_dispositions(
        self,
        organization_key: str,
        project_key: str,
        *,
        review_label: str | None = None,
    ) -> dict[str, Any]:
        """Return latest FindingDispositionRecord per finding_id for `(org, project, review_label)`."""
        if not organization_key or not project_key or not review_label:
            return {}
        records = self._store.list_finding_dispositions(
            organization_key, project_key, review_label=review_label
        )
        latest: dict[str, Any] = {}
        for rec in records:
            latest[rec.finding_id] = rec
        return latest

    def _review_history(self, snap: dict[str, Any]) -> dict[str, Any]:
        """Read the frozen preparation state and the ledger for the selected review."""
        projection = snap["projection"]
        org, project, label = (snap[key] for key in ("organization_key", "project_key", "review_label"))
        prepared = projection.get("commitments") or {}
        prepared_items = {item["external_key"]: item for item in prepared.get("items", [])}
        prepared_decisions = {
            item["decision_id"]: item for item in snap.get("prepared_decisions", [])
        }
        prepared_decisions.update({
            item["decision_id"]: item for item in projection.get("decisions", [])
        })
        decisions = dict(prepared_decisions)
        decisions.update({
            record.decision_id: record.to_dict()
            for record in self._store.list_decisions(org, project, review_label=label)
        })
        self._store.list_finding_dispositions(org, project, review_label=label)
        raw_cutoff = (projection.get("review") or {}).get("review_cutoff_at")
        cutoffs_cache: dict[str, datetime | None] | None = None

        def _get_cutoffs() -> dict[str, datetime | None]:
            nonlocal cutoffs_cache
            if cutoffs_cache is None:
                cutoffs_cache = self._store._snapshot_review_cutoffs(org, project)
            return cutoffs_cache

        if raw_cutoff is not None:
            try:
                cutoff: datetime | None = parse_aware_datetime(
                    raw_cutoff, "review_cutoff_at",
                ).astimezone(UTC)
            except ValueError as exc:
                raise OrbitStoreIntegrityError(
                    f"Invalid review cutoff in snapshot {label}."
                ) from exc
        else:
            cutoff = _get_cutoffs().get(label)

        def within_review(event_label: str, event_at: str) -> bool:
            if event_label == label:
                return True
            if cutoff is None:
                return False
            event_cutoff = _get_cutoffs().get(event_label)
            if event_cutoff is not None:
                return (event_cutoff, event_label) <= (cutoff, label)
            return parse_aware_datetime(event_at, "ledger timestamp") <= cutoff

        transitions = {
            transition.commitment_id: transition
            for transition in self._store._load_commitment_transitions(org, project)
            if within_review(transition.review_label, transition.recorded_at)
        }
        items = {key: dict(item, status=item["status_at_preparation"])
                 for key, item in prepared_items.items()}
        for record in self._store.list_commitments(org, project):
            key = record.commitment_id
            if key in items:
                if record.approved_by is not None:
                    items[key]["approved_by"] = record.approved_by
                continue
            if not within_review(record.origin_review_label, record.created_at):
                continue
            item = record.to_dict()
            item.pop("idempotency_key")
            items[key] = dict(item, external_key=key, status="open", status_at_preparation=None)

        counts = dict.fromkeys(
            ("total_count", "open_count", "completed_count", "cancelled_count",
             "superseded_count", "overdue_open_count"), 0,
        )
        updated = []
        for key, item in sorted(items.items()):
            transition = transitions.get(key)
            if transition is not None:
                item["status"] = transition.to_status
                event = transition.to_dict()
                event.pop("idempotency_key")
                item["latest_transition"] = event
            due_at = item.get("due_at")
            item["overdue"] = item["status"] == "open" and (
                parse_aware_datetime(due_at, "commitment due_at") < cutoff
                if due_at is not None and cutoff is not None else bool(item.get("overdue"))
            )
            counts["total_count"] += 1
            counts[f'{item["status"]}_count'] += 1
            counts["overdue_open_count"] += int(item["overdue"])
            if item["status"] != item["status_at_preparation"]:
                updated.append(item)
        return {
            "commitment_counts": counts,
            "commitments": list(items.values()),
            "decisions": list(decisions.values()),
            "at_preparation": {
                "commitment_counts": {key: prepared.get(key, 0) for key in counts},
                "decision_count": len(prepared_decisions),
            },
            "recorded_since_preparation": {
                "commitments": updated,
                "decisions": [row for key, row in decisions.items() if key not in prepared_decisions],
            },
        }

    @staticmethod
    def _combine_review_history(
        histories: list[dict[str, Any]],
        *,
        portfolio: bool,
        limit: int,
        offset: int = 0,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        metadata: dict[str, Any] = {}

        def aggregate(section: str, rows: list[dict[str, Any]], collection: str) -> list[dict[str, Any]]:
            items = [item for row in rows for item in row[section]]
            if portfolio:
                # Keep a stable order even when different project ledgers contain equal timestamps.
                items.sort(key=lambda item: (item.get("project_key") or "", item.get("external_key")
                                             or item.get("decision_id") or ""))
            page, metadata[collection] = truncate_list(items, limit, offset=offset)
            return page

        prepared = [row["at_preparation"] for row in histories]
        recorded = [row["recorded_since_preparation"] for row in histories]
        count_keys = ("total_count", "open_count", "completed_count", "cancelled_count",
                      "superseded_count", "overdue_open_count")
        return {
            "commitment_counts": {
                key: sum(row["commitment_counts"][key] for row in histories) for key in count_keys
            },
            "commitments": aggregate("commitments", histories, "commitments"),
            "decisions": aggregate("decisions", histories, "decisions"),
            "at_preparation": {
                "commitment_counts": {
                    key: sum(row["commitment_counts"][key] for row in prepared) for key in count_keys
                },
                "decision_count": sum(row["decision_count"] for row in prepared),
            },
            "recorded_since_preparation": {
                "commitments": aggregate("commitments", recorded, "commitments_since_preparation"),
                "decisions": aggregate("decisions", recorded, "decisions_since_preparation"),
            },
        }, metadata

    def _summarize_single_snapshot(
        self,
        snap: dict[str, Any],
        *,
        include_project_key_tag: bool = False,
        sibling_projects: list[str] | None = None,
        apply_caps: bool = True,
        include_observational: bool = False,
    ) -> dict[str, Any]:
        proj = snap["projection"]
        review_meta = proj.get("review") or {}
        organization_key = str(snap.get("organization_key") or review_meta.get("organization_key") or "")
        project_key = str(review_meta.get("project_key") or snap.get("project_key") or "")
        review_label = str(review_meta.get("label") or snap.get("review_label") or "")
        latest_disps = self._latest_finding_dispositions(
            organization_key, project_key, review_label=review_label
        )
        bundle_dict = snap.get("evidence_bundle")
        fixtures_by_id = snap.get("fixtures_by_id") if isinstance(snap.get("fixtures_by_id"), dict) else None
        jira_urls, github_urls = _snapshot_source_urls(fixtures_by_id or {}, proj.get("fixture_id"))

        finding_summaries: list[dict[str, Any]] = []
        for f in proj.get("track_a_findings", []):
            row_a: dict[str, Any] = {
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
            _attach_finding_urls(
                row_a,
                track="A",
                jira_urls=jira_urls,
                github_urls=github_urls,
                subject_key=f["subject_key"],
            )
            disp = latest_disps.get(f["finding_id"])
            if disp is not None:
                row_a["disposition"] = disp.disposition
                if disp.approved_by is not None:
                    row_a["approved_by"] = disp.approved_by
            if include_project_key_tag and project_key:
                row_a["project_key"] = project_key
            finding_summaries.append(row_a)
        for f in proj.get("track_b_findings", []):
            row_b: dict[str, Any] = {
                "finding_id": f["finding_id"],
                "track": "B",
                "rule": f["rule_id"],
                "subject": f["subject_ref"]["entity_id"],
                "sufficiency": f["sufficiency"],
                "one_line_summary": f["deterministic_explanation"],
            }
            parent_prs = (f.get("observed_facts") or {}).get("parent_pull_request_ids")
            if isinstance(parent_prs, list) and parent_prs:
                row_b["parent_pull_request_ids"] = list(parent_prs)
            _attach_finding_urls(
                row_b,
                track="B",
                jira_urls=jira_urls,
                github_urls=github_urls,
                subject_ref=f.get("subject_ref"),
                corroborating_refs=f.get("corroborating_refs") or (),
                parent_pull_request_ids=parent_prs if isinstance(parent_prs, list) else (),
            )
            disp = latest_disps.get(f["finding_id"])
            if disp is not None:
                row_b["disposition"] = disp.disposition
                if disp.approved_by is not None:
                    row_b["approved_by"] = disp.approved_by
            if include_project_key_tag and project_key:
                row_b["project_key"] = project_key
            finding_summaries.append(row_b)

        history = self._review_history(snap)
        if apply_caps:
            history, history_meta = self._combine_review_history(
                [history], portfolio=False, limit=DEFAULT_BOUNDED_LIST_CAP,
            )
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
        suppressed_track_b_summaries_all: list[dict[str, Any]] = []
        covered_pairs: set[tuple[str, str]] = set()
        for f in suppressed_evals:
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
            if " (Mentioned Jira key " in summary_text and summary_text.endswith("was not observed.)."):
                summary_text = summary_text.split(" (Mentioned Jira key ", 1)[0] + "."
            sup_row: dict[str, Any] = {
                "finding_id": f.get("finding_id"),
                "rule_id": f.get("rule_id"),
                "subject": subj_id,
                "corroborating": corr_ids,
                "sufficiency": f.get("sufficiency"),
                "summary": summary_text,
            }
            parent_prs = (f.get("observed_facts") or {}).get("parent_pull_request_ids")
            if isinstance(parent_prs, list) and parent_prs:
                sup_row["parent_pull_request_ids"] = list(parent_prs)
            if include_project_key_tag and project_key:
                sup_row["project_key"] = project_key
            suppressed_track_b_summaries_all.append(sup_row)

        pr_to_work, _ = _extract_pr_to_work_maps(proj, bundle_dict if isinstance(bundle_dict, dict) else {})
        code_entity_counts: dict[str, int] | None = None
        unresolved_reference_summary_all: list[dict[str, Any]] = []
        raw_pr_rows: list[dict[str, Any]] = []
        if isinstance(bundle_dict, dict):
            review_counts_by_pr, _ = _extract_pr_review_metadata(bundle_dict, fixtures_by_id=fixtures_by_id)
            pr_total = 0
            pr_open = 0
            pr_merged = 0
            pr_closed_unmerged = 0
            commits_total = 0
            branches_total = 0
            seen_pr_repos: set[str] = set()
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
                    pr_repo = _repo_id_from_entity_id(pr_entity_id)
                    if pr_repo:
                        seen_pr_repos.add(pr_repo)
                    pr_row: dict[str, Any] = {
                        "number": state.get("number")
                        if state.get("number") is not None
                        else state.get("identifier"),
                        "state": state.get("state"),
                        "title": _bound_str(state.get("title"), 140),
                    }
                    if url := github_urls.get(_entity_identity_tuple(ref)):
                        pr_row["source_url"] = url
                    if state.get("source_branch") is not None:
                        pr_row["source_branch"] = state.get("source_branch")
                    if state.get("target_branch") is not None:
                        pr_row["target_branch"] = state.get("target_branch")
                    if pr_entity_id in review_counts_by_pr:
                        rc = {
                            rk: rv
                            for rk, rv in review_counts_by_pr[pr_entity_id].items()
                            if rv != 0 or rk == "total"
                        }
                        if rc:
                            pr_row["review_state_counts"] = rc
                    linked_wks = pr_to_work.get(pr_entity_id, [])
                    if linked_wks:
                        pr_row["linked_work_item_keys"] = linked_wks
                    if include_project_key_tag and pr_repo:
                        pr_row["repo_id"] = pr_repo
                    raw_pr_rows.append(pr_row)
                elif kind == "github_commit" or (
                    kind == "code_change" and state.get("change_type") == "commit"
                ):
                    commits_total += 1
                elif kind == "github_branch":
                    branches_total += 1
            if len(seen_pr_repos) > 1 and not include_project_key_tag:
                for pr_row, obs_eid in zip(
                    raw_pr_rows,
                    [
                        str((o.get("entity_ref") or {}).get("entity_id") or "")
                        for o in bundle_dict.get("observations", [])
                        if (o.get("entity_ref") or {}).get("entity_kind") == "github_pull_request"
                        or (
                            (o.get("entity_ref") or {}).get("entity_kind") == "code_change"
                            and (o.get("observed_state") or {}).get("change_type", "pull_request") == "pull_request"
                        )
                    ],
                ):
                    r_id = _repo_id_from_entity_id(obs_eid)
                    if r_id:
                        pr_row["repo_id"] = r_id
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

            seen_unres: set[tuple[str, str, str, str]] = set()
            base_commit_sources: list[str] = []
            head_commit_sources: list[str] = []
            base_branch_sources: list[str] = []
            head_branch_sources: list[str] = []
            for unres in bundle_dict.get("unresolved_references", []):
                src_id = str((unres.get("source_ref") or {}).get("entity_id") or "")
                tgt_id = str(unres.get("target_identifier") or "")
                r_kind = str(unres.get("relationship_kind") or "")
                reason = str(unres.get("reason") or "")
                if (src_id, tgt_id) in covered_pairs:
                    continue
                if r_kind in {"has_base_commit", "has_head_commit", "has_base_branch", "has_head_branch"}:
                    short_src = src_id.rsplit("/", 1)[-1] if "/" in src_id else src_id
                    if r_kind == "has_base_commit":
                        if short_src not in base_commit_sources:
                            base_commit_sources.append(short_src)
                    elif r_kind == "has_head_commit":
                        if short_src not in head_commit_sources:
                            head_commit_sources.append(short_src)
                    elif r_kind == "has_base_branch":
                        if short_src not in base_branch_sources:
                            base_branch_sources.append(short_src)
                    else:
                        if short_src not in head_branch_sources:
                            head_branch_sources.append(short_src)
                    continue
                if reason.startswith("Mentioned Jira key ") and reason.endswith(" was not observed."):
                    reason = "Unobserved in snapshot."
                dedup_key = (src_id, tgt_id, r_kind, reason)
                if dedup_key in seen_unres:
                    continue
                seen_unres.add(dedup_key)
                unresolved_reference_summary_all.append(
                    {
                        "source_id": src_id,
                        "target_identifier": tgt_id,
                        "relationship_kind": r_kind,
                        "reason": reason,
                    }
                )
            unresolved_reference_summary_all.sort(
                key=lambda u: (u["source_id"], u["target_identifier"], u["relationship_kind"])
            )
            for rk, srcs, msg in (
                ("has_base_commit", base_commit_sources, "Base commit not observed in snapshot."),
                ("has_head_commit", head_commit_sources, "Head commit not observed in snapshot."),
                ("has_base_branch", base_branch_sources, "Base branch not observed in snapshot."),
                ("has_head_branch", head_branch_sources, "Head branch not observed in snapshot."),
            ):
                if srcs:
                    srcs.sort(key=lambda s: (int(s) if s.isdigit() else 0, s))
                    unresolved_reference_summary_all.append(
                        {
                            "relationship_kind": rk,
                            "count": len(srcs),
                            "sources": srcs,
                            "reason": msg,
                        }
                    )

        all_work_items = list(proj.get("work_items_index", []))
        work_item_digest_total = len(all_work_items)
        work_item_digest_all: list[dict[str, Any]] = []
        linked_item_keys: list[str] = []
        unlinked_item_keys: list[str] = []
        cross_repo_and_alias_links_all: list[dict[str, Any]] = []
        reopened_work_item_keys_all: list[str] = []

        for row in all_work_items:
            wk = str(row.get("key") or "")
            l_cnt = int(row.get("linked_pr_count") or 0)
            if l_cnt > 0:
                linked_item_keys.append(wk)
            else:
                unlinked_item_keys.append(wk)
            for cr in row.get("cross_repo_or_alias_links", []):
                entry_cr = dict(cr)
                if include_project_key_tag and project_key:
                    entry_cr["project_key"] = project_key
                cross_repo_and_alias_links_all.append(entry_cr)
            if int(row.get("reopen_count") or 0) > 0:
                reopened_work_item_keys_all.append(wk)

            digest_entry: dict[str, Any] = {
                "key": row.get("key"),
                "priority": row.get("source_priority"),
                "status": row.get("source_status"),
            }
            if url := jira_urls.get(wk):
                digest_entry["source_url"] = url
            if row.get("due_at") is not None:
                digest_entry["due_at"] = row["due_at"]
            if row.get("resolved_at") is not None:
                digest_entry["resolved_at"] = row["resolved_at"]
            if l_cnt > 0:
                digest_entry["linked_pr_count"] = l_cnt
                l_repos = row.get("linked_repos") or []
                if l_repos:
                    digest_entry["linked_repos"] = list(l_repos)
            r_cnt = int(row.get("reopen_count") or 0)
            if r_cnt > 0:
                digest_entry["reopen_count"] = r_cnt
            if include_project_key_tag and project_key and not str(wk).startswith(f"{project_key}-"):
                digest_entry["project_key"] = project_key
            work_item_digest_all.append(digest_entry)

        raw_supporting_facts = proj.get("supporting_facts") or {}
        compact_supporting_facts = {
            k: v
            for k, v in raw_supporting_facts.items()
            if not (isinstance(v, list) and k.endswith("_keys"))
        }

        src_cov = dict(proj.get("source_coverage") or {})
        post_cutoff_count = int(
            src_cov.get("post_cutoff_excluded_count")
            or limitations.get("post_cutoff_excluded_count")
            or 0
        )
        post_cutoff_keys_all = sorted(
            str(k)
            for k in (
                src_cov.get("post_cutoff_excluded_keys")
                or limitations.get("post_cutoff_excluded_keys")
                or []
            )
        )
        accepted_in_window = int(
            compact_supporting_facts.get("accepted_in_window_work_item_count")
            if compact_supporting_facts.get("accepted_in_window_work_item_count") is not None
            else compact_supporting_facts.get("accepted_work_item_count", len(all_work_items))
        )
        missing_due_in_window = int(
            compact_supporting_facts.get("missing_due_date_in_window_count")
            if compact_supporting_facts.get("missing_due_date_in_window_count") is not None
            else limitations.get("missing_due_date_count", compact_supporting_facts.get("missing_due_date_count", 0))
        )
        if all_work_items:
            populated_due_entries_all = [
                {"key": str(row.get("key")), "due_at": str(row.get("due_at"))}
                for row in sorted(all_work_items, key=lambda r: str(r.get("key") or ""))
                if row.get("due_at") is not None
            ]
        else:
            populated_due_entries_all = [
                dict(x) if isinstance(x, dict) else x
                for x in (limitations.get("populated_due_date_work_item_keys") or [])
            ]
        populated_due_true_total = max(
            len(populated_due_entries_all),
            int(limitations.get("populated_due_date_count") or 0),
        )
        populated_due_in_window = int(
            compact_supporting_facts.get("populated_due_date_in_window_count")
            if compact_supporting_facts.get("populated_due_date_in_window_count") is not None
            else max(0, accepted_in_window - missing_due_in_window)
        )
        compact_supporting_facts["accepted_in_window_work_item_count"] = accepted_in_window
        compact_supporting_facts["missing_due_date_in_window_count"] = missing_due_in_window
        compact_supporting_facts["populated_due_date_in_window_count"] = populated_due_in_window

        sorted_unlinked_all = sorted(unlinked_item_keys)
        sorted_reopened_all = sorted(reopened_work_item_keys_all)

        obs_summary: dict[str, Any] | None = None
        if apply_caps:
            active_findings, obs_findings = _split_observational_rows(finding_summaries)
            obs_summary = _build_observational_summary(
                obs_findings, omitted_by_default=not include_observational,
            )
            effective_findings = finding_summaries if include_observational else active_findings
            work_item_digest, digest_meta = truncate_list(work_item_digest_all, 25)
            pull_request_summaries, pr_meta = truncate_list(raw_pr_rows, 20)
            unresolved_reference_summary, unres_meta = truncate_list(unresolved_reference_summary_all, 20)
            suppressed_track_b_summaries, sup_b_meta = truncate_list(suppressed_track_b_summaries_all, 20)
            unlinked_keys_out, unlinked_meta = truncate_list(sorted_unlinked_all, 50)
            populated_due_entries, pop_due_meta = truncate_list(
                populated_due_entries_all, 50, true_total=populated_due_true_total
            )
            finding_summaries_out, finding_meta = truncate_list(effective_findings, DEFAULT_BOUNDED_LIST_CAP)
            cross_links_out, cross_meta = truncate_list(cross_repo_and_alias_links_all, DEFAULT_BOUNDED_LIST_CAP)
            reopened_keys_out, reopened_meta = truncate_list(sorted_reopened_all, DEFAULT_BOUNDED_LIST_CAP)
            post_cutoff_keys_out, post_cutoff_meta = truncate_list(
                post_cutoff_keys_all, DEFAULT_BOUNDED_LIST_CAP, true_total=post_cutoff_count
            )
            truncation = build_truncation_summary(
                {
                    **history_meta,
                    "work_item_digest": digest_meta,
                    "pull_request_summaries": pr_meta,
                    "unresolved_reference_summary": unres_meta,
                    "suppressed_track_b_summaries": sup_b_meta,
                    "unlinked_work_item_keys": unlinked_meta,
                    "populated_due_date_work_item_keys": pop_due_meta,
                    "finding_summaries": finding_meta,
                    "cross_repo_and_alias_links": cross_meta,
                    "reopened_work_item_keys": reopened_meta,
                    "post_cutoff_excluded_keys": post_cutoff_meta,
                }
            )
        else:
            work_item_digest = work_item_digest_all
            pull_request_summaries = raw_pr_rows
            unresolved_reference_summary = unresolved_reference_summary_all
            suppressed_track_b_summaries = suppressed_track_b_summaries_all
            unlinked_keys_out = sorted_unlinked_all
            populated_due_entries = populated_due_entries_all
            finding_summaries_out = finding_summaries
            cross_links_out = cross_repo_and_alias_links_all
            reopened_keys_out = sorted_reopened_all
            post_cutoff_keys_out = post_cutoff_keys_all
            digest_meta = {"truncated": False}
            pr_meta = {"truncated": False}
            truncation = {}

        payload: dict[str, Any] = {
            "review": dict(proj["review"]),
            "source_coverage": src_cov,
            "supporting_facts": compact_supporting_facts,
            "work_item_breakdowns": work_item_breakdowns,
            "work_item_digest": work_item_digest,
            "work_item_digest_total": work_item_digest_total,
            "work_item_digest_truncated": bool(digest_meta["truncated"]),
            "linkage_overview": {
                "linked_work_item_count": len(linked_item_keys),
                "unlinked_work_item_count": len(unlinked_item_keys),
                "unlinked_work_item_keys": unlinked_keys_out,
                "cross_repo_and_alias_links": cross_links_out,
            },
            "populated_due_date_work_item_keys": populated_due_entries,
            "reopened_work_item_keys": reopened_keys_out,
            "post_cutoff_excluded_count": post_cutoff_count,
            "post_cutoff_excluded_keys": post_cutoff_keys_out,
            "code_entity_counts": code_entity_counts,
            "pull_request_summaries": pull_request_summaries,
            "pull_requests_truncated": bool(pr_meta["truncated"]),
            "unresolved_reference_summary": unresolved_reference_summary,
            "suppressed_track_b_summaries": suppressed_track_b_summaries,
            "finding_summaries": finding_summaries_out,
            **history,
            "limitation_counts": {
                "condition_count": limitations.get("condition_count", 0),
                "quarantined_record_count": limitations.get("quarantined_record_count", 0),
                "missing_due_date_count": limitations.get("missing_due_date_count", 0),
                "suppressed_track_a_count": limitations.get("suppressed_track_a_count", 0),
                "suppressed_track_b_count": limitations.get("suppressed_track_b_count", 0),
                "bundle_quality_issue_count": limitations.get("bundle_quality_issue_count", 0),
                "post_cutoff_excluded_count": post_cutoff_count,
            },
        }
        if obs_summary is not None:
            payload["observational_summary"] = obs_summary
        if apply_caps:
            payload["truncation"] = truncation
            src_cov["post_cutoff_excluded_keys"] = post_cutoff_keys_out
        else:
            payload["_populated_due_total"] = populated_due_true_total
        if post_cutoff_count > 0 or post_cutoff_keys_all:
            raw_note = limitations.get("post_cutoff_excluded_note")
            note = (
                POST_CUTOFF_EXCLUDED_NOTE
                if not raw_note or "source_cutoff_at" in str(raw_note)
                else str(raw_note)
            )
            src_cov["post_cutoff_excluded_note"] = note
            payload["post_cutoff_excluded_note"] = note
        if sibling_projects:
            payload["sibling_projects_in_org"] = sibling_projects
            payload["scope_warning"] = _format_scope_warning(
                str(snap.get("organization_key") or (proj.get("review") or {}).get("organization_key") or ""),
                project_key,
                sibling_projects,
            )
        return payload

    def list_accessible_projects(
        self,
        organization_key: str | None = None,
    ) -> dict[str, Any]:
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org
        try:
            access_scope, project_keys = self._store.accessible_project_scope(organization_key)
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(exc, organization_key=organization_key)

        rows: list[dict[str, Any]] = []
        for pk in project_keys:
            try:
                meta = self._store.project_snapshot_metadata(organization_key, pk)
            except Exception as exc:  # noqa: BLE001
                return self._map_store_error(exc, organization_key=organization_key, project_key=pk)
            rows.append({
                "project_key": pk,
                "snapshot_count": meta["snapshot_count"],
                "latest_review_label": meta["latest_review_label"],
                "latest_review_cutoff_at": meta["latest_review_cutoff_at"],
                "unreadable_snapshot_count": meta["unreadable_snapshot_count"],
            })

        rows_out, rows_meta = truncate_list(rows, DEFAULT_BOUNDED_LIST_CAP)
        return _ok({
            "organization_key": organization_key,
            "access_scope": access_scope,
            "project_count": len(project_keys),
            "projects": rows_out,
            "truncation": build_truncation_summary({"projects": rows_meta}),
        })

    def get_review_summary(
        self,
        organization_key: str | None = None,
        project_key: str = "ALL",
        review_label: str | None = None,
        include_observational: bool = False,
        include_digests: bool = False,
        fresh: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(include_observational, bool):
            return _err("INVALID_INPUT", "include_observational must be a boolean.")
        if not isinstance(include_digests, bool):
            return _err("INVALID_INPUT", "include_digests must be a boolean.")
        if not isinstance(fresh, bool):
            return _err("INVALID_INPUT", "fresh must be a boolean.")
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org
        if project_key is None or not str(project_key).strip():
            project_key = "ALL"
        resolved_label_from_cache = True
        if review_label is None:
            try:
                if _is_portfolio_project_key(project_key):
                    dated: list[tuple[datetime, str]] = []
                    for pk in self._store.list_projects(organization_key):
                        if hasattr(self._store, "_snapshot_review_cutoffs_with_meta"):
                            cutoffs, cached_ok = self._store._snapshot_review_cutoffs_with_meta(
                                organization_key, pk, bypass_cache=fresh,
                            )
                        else:
                            cutoffs = self._store._snapshot_review_cutoffs(organization_key, pk)
                            cached_ok = False
                        if not cached_ok:
                            resolved_label_from_cache = False
                        for label, cutoff in cutoffs.items():
                            if cutoff is not None:
                                dated.append((cutoff, label))
                    review_label = max(dated)[1] if dated else None
                elif hasattr(self._store, "latest_review_label_with_meta"):
                    review_label, resolved_label_from_cache = self._store.latest_review_label_with_meta(
                        organization_key, project_key, bypass_cache=fresh,
                    )
                else:
                    review_label = self._store.latest_review_label(organization_key, project_key)
                    resolved_label_from_cache = False
            except Exception as exc:  # noqa: BLE001
                return self._map_store_error(exc)
            if review_label is None:
                return _err("NOT_FOUND", "No dated review snapshot is available.")
        if not isinstance(review_label, str) or not review_label.strip():
            return _err("INVALID_INPUT", "review_label must be a non-empty string.")
        if _is_portfolio_project_key(project_key):
            try:
                snaps, snap_metas = self._load_portfolio_snapshots_with_meta(
                    organization_key, review_label, fresh=fresh, copy_envelope=False,
                )
            except Exception as exc:  # noqa: BLE001
                return self._map_store_error(exc, organization_key=organization_key)

            per_project: dict[str, Any] = {}
            all_findings: list[dict[str, Any]] = []
            all_sup_b: list[dict[str, Any]] = []
            all_unres: list[dict[str, Any]] = []
            all_prs: list[dict[str, Any]] = []
            all_digest: list[dict[str, Any]] = []
            all_unlinked_keys: list[str] = []
            all_cross_links: list[dict[str, Any]] = []
            all_reopened_keys: list[str] = []
            all_post_cutoff_keys: list[str] = []
            all_populated_due_keys: list[dict[str, Any]] = []
            populated_due_true_total = 0

            merged_status: dict[str, int] = {}
            merged_cat: dict[str, int] = {}
            merged_prio: dict[str, int] = {}
            merged_pb: dict[str, int] = {}
            merged_facts: dict[str, Any] = {}
            histories: list[dict[str, Any]] = []
            merged_limits: dict[str, int] = {}
            merged_code_counts: dict[str, int] = {
                "pull_requests_total": 0,
                "pull_requests_open": 0,
                "pull_requests_merged": 0,
                "pull_requests_closed_unmerged": 0,
                "commits_total": 0,
                "branches_total": 0,
            }
            has_any_code_counts = False
            linked_item_total = 0
            unlinked_item_total = 0
            total_items_count = 0

            first_review: dict[str, Any] | None = None
            first_cov: dict[str, Any] | None = None
            for pk in sorted(snaps):
                try:
                    part = self._summarize_single_snapshot(
                        snaps[pk], include_project_key_tag=True, apply_caps=False
                    )
                except OrbitStoreError as exc:
                    return self._map_store_error(exc)
                histories.append(part)
                if first_review is None:
                    first_review = dict(part["review"])
                    first_cov = dict(part["source_coverage"])
                part_findings = part["finding_summaries"]
                if not include_observational:
                    part_active, _ = _split_observational_rows(part_findings)
                    part_finding_count = len(part_active)
                else:
                    part_finding_count = len(part_findings)
                per_project[pk] = {
                    "accepted_work_item_count": part["supporting_facts"].get("accepted_work_item_count", 0),
                    "completed_during_period_count": part["supporting_facts"].get("completed_during_period_count", 0),
                    "missing_due_date_count": part["limitation_counts"].get("missing_due_date_count", 0),
                    "finding_count": part_finding_count,
                    "by_status": part["work_item_breakdowns"]["by_status"],
                    "code_entity_counts": part["code_entity_counts"],
                }
                for bmap, src in (
                    (merged_status, part["work_item_breakdowns"]["by_status"]),
                    (merged_cat, part["work_item_breakdowns"]["by_status_category"]),
                    (merged_prio, part["work_item_breakdowns"]["by_priority"]),
                    (merged_pb, part["work_item_breakdowns"]["by_priority_band"]),
                    (merged_limits, part["limitation_counts"]),
                ):
                    for k, v in src.items():
                        bmap[k] = bmap.get(k, 0) + int(v)
                for k, v in part["supporting_facts"].items():
                    if isinstance(v, int) and not isinstance(v, bool):
                        merged_facts[k] = int(merged_facts.get(k, 0)) + v
                if part["code_entity_counts"] is not None:
                    has_any_code_counts = True
                    for k, v in part["code_entity_counts"].items():
                        merged_code_counts[k] = merged_code_counts.get(k, 0) + int(v)

                all_findings.extend(part["finding_summaries"])
                all_sup_b.extend(part["suppressed_track_b_summaries"])
                all_unres.extend(part["unresolved_reference_summary"])
                all_prs.extend(part["pull_request_summaries"])
                all_digest.extend(part["work_item_digest"])
                total_items_count += part["work_item_digest_total"]
                lo = part["linkage_overview"]
                linked_item_total += lo["linked_work_item_count"]
                unlinked_item_total += lo["unlinked_work_item_count"]
                all_unlinked_keys.extend(lo["unlinked_work_item_keys"])
                all_cross_links.extend(lo["cross_repo_and_alias_links"])
                all_reopened_keys.extend(part["reopened_work_item_keys"])
                all_post_cutoff_keys.extend(part["post_cutoff_excluded_keys"])
                all_populated_due_keys.extend(part.get("populated_due_date_work_item_keys", []))
                populated_due_true_total += int(part.get("_populated_due_total", 0))

            assert first_review is not None and first_cov is not None
            first_review["project_key"] = project_key.strip()
            first_review["team_key"] = None
            first_review["team_name"] = f"{organization_key} Portfolio ({len(snaps)} projects)"
            all_digest.sort(key=lambda r: str(r.get("key") or ""))
            all_prs.sort(
                key=lambda r: (
                    int(r["number"]) if str(r.get("number", "")).isdigit() else 0,
                    str(r.get("number", "")),
                    str(r.get("repo_id", "")),
                )
            )
            all_cross_links.sort(key=lambda x: (str(x.get("work_item_key")), str(x.get("pr_id"))))
            all_populated_due_keys.sort(key=lambda x: str(x.get("key") or ""))
            all_unlinked_sorted = sorted(set(all_unlinked_keys))
            all_reopened_sorted = sorted(set(all_reopened_keys))
            post_keys_sorted = sorted(set(all_post_cutoff_keys))
            post_cnt_total = max(merged_limits.get("post_cutoff_excluded_count", 0), len(post_keys_sorted))
            first_cov["post_cutoff_excluded_count"] = post_cnt_total

            if include_digests:
                digest_out, digest_meta = truncate_list(all_digest, 60, true_total=total_items_count)
                prs_out, pr_meta = truncate_list(all_prs, 40)
                unlinked_out, unlinked_meta = truncate_list(
                    all_unlinked_sorted, 50, true_total=max(unlinked_item_total, len(all_unlinked_sorted))
                )
            else:
                digest_out = []
                prs_out = []
                unlinked_out = []
                digest_meta = {"total_count": total_items_count, "returned_count": 0, "omitted_count": 0, "truncated": False}
                pr_meta = {"total_count": len(all_prs), "returned_count": 0, "omitted_count": 0, "truncated": False}
                unlinked_meta = {"total_count": unlinked_item_total, "returned_count": 0, "omitted_count": 0, "truncated": False}

            active_port_findings, obs_port_findings = _split_observational_rows(all_findings)
            obs_port_summary = _build_observational_summary(
                obs_port_findings, omitted_by_default=not include_observational,
            )
            effective_port_findings = all_findings if include_observational else active_port_findings

            unres_out, unres_meta = truncate_list(all_unres, 30)
            sup_b_out, sup_b_meta = truncate_list(all_sup_b, 30)
            pop_due_out, pop_due_meta = truncate_list(
                all_populated_due_keys, 50, true_total=populated_due_true_total
            )
            findings_out, findings_meta = truncate_list(effective_port_findings, DEFAULT_BOUNDED_LIST_CAP)
            cross_out, cross_meta = truncate_list(all_cross_links, DEFAULT_BOUNDED_LIST_CAP)
            reopened_out, reopened_meta = truncate_list(all_reopened_sorted, DEFAULT_BOUNDED_LIST_CAP)
            post_out, post_meta = truncate_list(
                post_keys_sorted, DEFAULT_BOUNDED_LIST_CAP, true_total=post_cnt_total
            )
            first_cov["post_cutoff_excluded_keys"] = post_out
            per_proj_items, per_proj_meta = truncate_list(
                sorted(per_project.items(), key=lambda kv: kv[0]),
                DEFAULT_BOUNDED_LIST_CAP,
            )

            history, history_meta = self._combine_review_history(
                histories, portfolio=True, limit=DEFAULT_BOUNDED_LIST_CAP,
            )
            trunc_map: dict[str, dict[str, Any]] = {
                **history_meta,
                "unresolved_reference_summary": unres_meta,
                "suppressed_track_b_summaries": sup_b_meta,
                "populated_due_date_work_item_keys": pop_due_meta,
                "finding_summaries": findings_meta,
                "cross_repo_and_alias_links": cross_meta,
                "reopened_work_item_keys": reopened_meta,
                "post_cutoff_excluded_keys": post_meta,
                "per_project": per_proj_meta,
            }
            if include_digests:
                trunc_map["work_item_digest"] = digest_meta
                trunc_map["pull_request_summaries"] = pr_meta
                trunc_map["unlinked_work_item_keys"] = unlinked_meta
            portfolio_truncation = build_truncation_summary(trunc_map)

            portfolio_data: dict[str, Any] = {
                "review": first_review,
                "projects_included": sorted(snaps),
                "per_project": dict(per_proj_items),
                "source_coverage": first_cov,
                "supporting_facts": merged_facts,
                "work_item_breakdowns": {
                    "by_status": {k: merged_status[k] for k in sorted(merged_status)},
                    "by_status_category": {k: merged_cat[k] for k in sorted(merged_cat)},
                    "by_priority": {k: merged_prio[k] for k in sorted(merged_prio)},
                    "by_priority_band": {k: merged_pb[k] for k in sorted(merged_pb)},
                },
                "work_item_digest": digest_out,
                "work_item_digest_total": total_items_count,
                "work_item_digest_truncated": bool(digest_meta["truncated"]),
                "digests_omitted_by_default": not include_digests,
                "linkage_overview": {
                    "linked_work_item_count": linked_item_total,
                    "unlinked_work_item_count": unlinked_item_total,
                    "unlinked_work_item_keys": unlinked_out,
                    "cross_repo_and_alias_links": cross_out,
                },
                "populated_due_date_work_item_keys": pop_due_out,
                "reopened_work_item_keys": reopened_out,
                "post_cutoff_excluded_count": post_cnt_total,
                "post_cutoff_excluded_keys": post_out,
                "code_entity_counts": merged_code_counts if has_any_code_counts else None,
                "pull_request_summaries": prs_out,
                "pull_requests_truncated": bool(pr_meta["truncated"]),
                "unresolved_reference_summary": unres_out,
                "suppressed_track_b_summaries": sup_b_out,
                "finding_summaries": findings_out,
                **history,
                "limitation_counts": merged_limits,
                "truncation": portfolio_truncation,
            }
            if obs_port_summary is not None:
                portfolio_data["observational_summary"] = obs_port_summary
            if post_cnt_total > 0 or post_keys_sorted:
                first_cov["post_cutoff_excluded_note"] = POST_CUTOFF_EXCLUDED_NOTE
                portfolio_data["post_cutoff_excluded_note"] = POST_CUTOFF_EXCLUDED_NOTE
            freshness = _build_freshness_payload(
                [snaps[pk] for pk in sorted(snaps)],
                [snap_metas[pk] for pk in sorted(snaps)],
                cutoff_override=first_cov.get("source_cutoff_at") or first_review.get("source_cutoff_at"),
            )
            if not resolved_label_from_cache:
                freshness["served_from_cache"] = False
            portfolio_data["freshness"] = freshness
            return _ok(portfolio_data)

        try:
            snap, snap_meta = self._load_snapshot_with_meta(
                organization_key, project_key, review_label, fresh=fresh, copy_envelope=False,
            )
            siblings = [
                p
                for p in self._store.list_projects(organization_key)
                if p != project_key
                and review_label in self._store.list_review_labels(organization_key, p)
            ]
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )
        try:
            single_data = self._summarize_single_snapshot(
                snap,
                sibling_projects=siblings or None,
                include_observational=include_observational,
            )
            freshness = _build_freshness_payload([snap], [snap_meta])
            if not resolved_label_from_cache:
                freshness["served_from_cache"] = False
            single_data["freshness"] = freshness
            return _ok(single_data)
        except OrbitStoreError as exc:
            return self._map_store_error(exc)

    def get_finding_evidence(
        self,
        organization_key: str | None = None,
        project_key: str = "",
        review_label: str = "",
        finding_id: str = "",
        fresh: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(fresh, bool):
            return _err("INVALID_INPUT", "fresh must be a boolean.")
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org
        if not isinstance(finding_id, str) or not finding_id.strip():
            return _err("INVALID_INPUT", "finding_id must be a non-empty string.")
        try:
            snap, snap_meta = self._load_snapshot_with_meta(
                organization_key,
                project_key,
                review_label,
                fresh=fresh,
                copy_envelope=False,
            )
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )

        freshness = _build_freshness_payload([snap], [snap_meta])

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
                    deref = {
                        "fixture_id": jira_fixture_id,
                        "record_locator": f"work_items[{f['subject_key']}]",
                        "status": dres.status,
                        "error_message": dres.error_message,
                        "record": copy.deepcopy(dres.record),
                    }
                    if dres.status == "RESOLVED" and (url := _record_source_url(jira_doc, dres.record)):
                        deref["source_url"] = url
                    live_deref.append(deref)
                return _ok(
                    {
                        "track": "A",
                        "finding": copy.deepcopy(f),
                        "live_dereference": live_deref,
                        "freshness": freshness,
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
                    deref = {
                        "fixture_id": fix_id,
                        "record_locator": prov_dict.get("record_locator"),
                        "source_field_path": prov_dict.get("source_field_path"),
                        "status": dres.status,
                        "error_message": dres.error_message,
                        "record": copy.deepcopy(dres.record),
                        "field_value": copy.deepcopy(dres.field_value),
                    }
                    if dres.status == "RESOLVED" and (url := _record_source_url(fix_doc, dres.record, expected_ref)):
                        deref["source_url"] = url
                    live_deref.append(deref)

                return _ok(
                    {
                        "track": "B",
                        "finding": copy.deepcopy(f),
                        "live_dereference": _deduplicate_live_dereference(live_deref),
                        "freshness": freshness,
                    }
                )

        return _err(
            "NOT_FOUND",
            f"Finding {finding_id!r} not found in snapshot {organization_key}/{project_key}/{review_label}.",
        )

    def _compare_single_project_snaps(
        self,
        *,
        prior_snap: dict[str, Any],
        current_snap: dict[str, Any],
        organization_key: str,
        project_key: str,
        prior_review_label: str,
        current_review_label: str,
        include_project_key_tag: bool = False,
        sibling_projects: list[str] | None = None,
        apply_caps: bool = True,
        include_observational: bool = False,
    ) -> dict[str, Any]:
        prior_proj = prior_snap["projection"]
        current_proj = current_snap["projection"]
        prior_jira_urls, prior_github_urls = _snapshot_source_urls(
            prior_snap.get("fixtures_by_id") or {}, prior_proj.get("fixture_id"),
        )
        curr_jira_urls, curr_github_urls = _snapshot_source_urls(
            current_snap.get("fixtures_by_id") or {}, current_proj.get("fixture_id"),
        )
        merged_jira_urls = {**prior_jira_urls, **curr_jira_urls}
        merged_github_urls = {**prior_github_urls, **curr_github_urls}

        changes = current_proj.get("changes_since_prior_review", {})
        if (
            changes.get("available")
            and changes.get("prior_review_label") == prior_review_label
        ):
            comparison_mode = "precomputed_adjacent"
            raw_work_item_deltas = list(changes.get("work_item_deltas", []))
        else:
            comparison_mode = "snapshot_index_fallback"
            raw_work_item_deltas = self._fallback_snapshot_work_item_deltas(
                prior_proj, current_proj
            )

        prior_idx_by_key = {
            row["key"]: row for row in prior_proj.get("work_items_index", []) if row.get("key")
        }
        curr_idx_by_key = {
            row["key"]: row for row in current_proj.get("work_items_index", []) if row.get("key")
        }
        work_item_deltas: list[dict[str, Any]] = []
        _drop_delta_keys = frozenset(
            {"subject_type", "delta_version", "previous_values", "current_values", "evidence_references"}
        )
        for raw_delta in raw_work_item_deltas:
            enriched = {
                k: v for k, v in raw_delta.items() if k not in _drop_delta_keys and v is not None
            }
            dkey = enriched.get("subject_key")
            p_item = prior_idx_by_key.get(dkey) if dkey else None
            c_item = curr_idx_by_key.get(dkey) if dkey else None
            ref_item = c_item or p_item
            if ref_item is not None:
                if "title" not in enriched and ref_item.get("title") is not None:
                    enriched["title"] = _bound_str(ref_item.get("title"), 140)
                if "created_at" not in enriched and ref_item.get("created_at") is not None:
                    enriched["created_at"] = ref_item.get("created_at")
            elif enriched.get("title") is not None:
                enriched["title"] = _bound_str(enriched["title"], 140)
            p_stat = enriched.get("prior_status")
            if p_stat is None and p_item is not None:
                p_stat = p_item.get("source_status")
            if p_stat is not None:
                enriched["prior_status"] = p_stat
            c_stat = enriched.get("current_status")
            if c_stat is None and c_item is not None:
                c_stat = c_item.get("source_status")
            if c_stat is not None:
                enriched["current_status"] = c_stat
            res_at = enriched.get("resolved_at")
            if res_at is None and c_item is not None:
                res_at = c_item.get("resolved_at")
            if res_at is not None:
                enriched["resolved_at"] = res_at
            if include_project_key_tag:
                enriched["project_key"] = project_key
            work_item_deltas.append(enriched)

        still_open_items: list[dict[str, Any]] = []
        unchanged_in_progress_count = 0
        for key in sorted(set(prior_idx_by_key) & set(curr_idx_by_key)):
            p_item = prior_idx_by_key[key]
            c_item = curr_idx_by_key[key]
            if c_item.get("status_category") in {"todo", "in_progress", "blocked"}:
                open_row: dict[str, Any] = {
                    "key": key,
                    "title": _bound_str(c_item.get("title"), 140),
                    "source_status": c_item.get("source_status"),
                    "status_category": c_item.get("status_category"),
                    "created_at": c_item.get("created_at"),
                    "updated_at": c_item.get("updated_at"),
                }
                if url := curr_jira_urls.get(key):
                    open_row["source_url"] = url
                if c_item.get("due_at") is not None:
                    open_row["due_at"] = c_item["due_at"]
                if include_project_key_tag:
                    open_row["project_key"] = project_key
                still_open_items.append(open_row)
                if (
                    p_item.get("status_category") == c_item.get("status_category") == "in_progress"
                    and p_item.get("source_status") == c_item.get("source_status")
                ):
                    unchanged_in_progress_count += 1

        prior_a = {_track_a_logical_key(f): f for f in prior_proj.get("track_a_findings", [])}
        curr_a = {_track_a_logical_key(f): f for f in current_proj.get("track_a_findings", [])}
        prior_b = {_track_b_logical_key(f): f for f in prior_proj.get("track_b_findings", [])}
        curr_b = {_track_b_logical_key(f): f for f in current_proj.get("track_b_findings", [])}

        prior_disps = self._latest_finding_dispositions(
            organization_key, project_key, review_label=prior_review_label
        )
        curr_disps = self._latest_finding_dispositions(
            organization_key, project_key, review_label=current_review_label
        )

        newly_appeared: list[dict[str, Any]] = []
        resolved: list[dict[str, Any]] = []
        unable_to_reassess: list[dict[str, Any]] = []
        persisting: list[dict[str, Any]] = []

        def _tag_proj(d: dict[str, Any]) -> dict[str, Any]:
            if include_project_key_tag:
                d["project_key"] = project_key
            return d

        def _attach_new_disp(row: dict[str, Any], fid: str) -> dict[str, Any]:
            c_disp = curr_disps.get(fid)
            if c_disp is not None:
                row["disposition"] = c_disp.disposition
                if c_disp.approved_by is not None:
                    row["approved_by"] = c_disp.approved_by
            return _tag_proj(row)

        def _attach_resolved_disp(row: dict[str, Any], pfid: str) -> dict[str, Any]:
            p_disp = prior_disps.get(pfid)
            if p_disp is not None:
                row["disposition"] = p_disp.disposition
                if p_disp.approved_by is not None:
                    row["approved_by"] = p_disp.approved_by
                row["prior_disposition"] = p_disp.disposition
            return _tag_proj(row)

        def _attach_persisting_disp(
            row: dict[str, Any], pfid: str, cfid: str
        ) -> dict[str, Any]:
            p_disp = prior_disps.get(pfid)
            c_disp = curr_disps.get(cfid)
            if c_disp is not None:
                row["disposition"] = c_disp.disposition
                if c_disp.approved_by is not None:
                    row["approved_by"] = c_disp.approved_by
            elif p_disp is not None:
                row["disposition"] = p_disp.disposition
                if p_disp.approved_by is not None:
                    row["approved_by"] = p_disp.approved_by
            if p_disp is not None:
                row["prior_disposition"] = p_disp.disposition
            return _tag_proj(row)

        coverage = current_proj.get("source_coverage") or {}
        limitations = current_proj.get("limitations") or {}
        suppressed_a = {
            (entry["subject_key"], entry["rule_key"])
            for entry in limitations.get("suppressed_track_a_evaluations", [])
        }
        suppressed_b = {
            _track_b_logical_key(entry)
            for entry in limitations.get("suppressed_track_b_evaluations", [])
        }
        bundle = current_snap.get("evidence_bundle") or {}
        current_observations = {
            _entity_identity_tuple(obs["entity_ref"]): obs.get("observed_state") or {}
            for obs in bundle.get("observations", [])
        }
        current_pairs = {
            frozenset((_entity_identity_tuple(entry["subject_ref"]),
                       _entity_identity_tuple(entry["corroborating_ref"])))
            for entry in bundle.get("cross_system_alignments", [])
        }
        for rel in bundle.get("relationships", []):
            if (
                rel.get("kind") in {"mentions", "explicit_link"}
                or rel.get("basis") in {"declared_mention", "explicit_metadata"}
            ):
                current_pairs.add(frozenset((
                    _entity_identity_tuple(rel["subject_ref"]),
                    _entity_identity_tuple(rel["object_ref"]),
                )))

        def _record_absent_finding(row: dict[str, Any], key: tuple) -> None:
            row = _attach_resolved_disp(row, row["prior_finding_id"])
            sources = ("jira",) if key[0] == "A" else ("jira", "github")
            for source in sources:
                status = coverage.get(f"{source}_status") or "UNKNOWN"
                if status != "OBSERVED":
                    row["reason"] = f"source_coverage_unavailable:{source}:{status}"
                    break
            else:
                subject = curr_idx_by_key.get(row["subject"])
                if key[0] == "A":
                    if any((row["subject"], rule) in suppressed_a for rule in row["rules"]):
                        row["reason"] = "evaluation_suppressed"
                    elif subject is None:
                        row["reason"] = "subject_not_observed"
                    elif subject.get("status_category") not in {"todo", "in_progress", "blocked", "done"} or subject["status_category"] != "done" and (
                        (set(row["rules"]) & {"BLOCKED_HIGH_PRIORITY", "OVERDUE_HIGH_PRIORITY"}
                         and subject.get("priority_band") in {None, "unknown"})
                        or ("OVERDUE_HIGH_PRIORITY" in row["rules"] and subject.get("due_at") is None)
                    ):
                        row["reason"] = "subject_not_evaluable"
                elif key in suppressed_b:
                    row["reason"] = "evaluation_suppressed"
                elif key[2] not in current_observations:
                    row["reason"] = "subject_not_observed"
                elif current_observations[key[2]].get("status_category") not in {
                    "todo", "in_progress", "blocked", "done"
                }:
                    row["reason"] = "subject_not_evaluable"
                elif any(ref not in current_observations for ref in key[3]):
                    row["reason"] = "corroborating_evidence_not_observed"
                elif any(frozenset((key[2], ref)) not in current_pairs for ref in key[3]):
                    row["reason"] = "relationship_not_observed"
                elif any(
                    ref[2] in {"github_pull_request", "code_change"}
                    and current_observations[ref].get("state") in {None, "unknown"}
                    for ref in key[3]
                ):
                    row["reason"] = "corroborating_evidence_not_evaluable"

            if "reason" in row:
                unable_to_reassess.append(row)
            else:
                resolved.append(row)

        for key in sorted(set(prior_a) | set(curr_a)):
            if key in curr_a and key not in prior_a:
                row_new = _attach_new_disp({
                    "track": "A",
                    "finding_id": curr_a[key]["finding_id"],
                    "subject": curr_a[key]["subject_key"],
                    "rules": list(curr_a[key]["rule_keys"]),
                }, curr_a[key]["finding_id"])
                _attach_finding_urls(
                    row_new, track="A", jira_urls=curr_jira_urls, github_urls=curr_github_urls,
                    subject_key=curr_a[key]["subject_key"],
                )
                newly_appeared.append(row_new)
            elif key in prior_a and key not in curr_a:
                row_abs = {
                    "track": "A",
                    "prior_finding_id": prior_a[key]["finding_id"],
                    "subject": prior_a[key]["subject_key"],
                    "rules": list(prior_a[key]["rule_keys"]),
                }
                _attach_finding_urls(
                    row_abs, track="A", jira_urls=merged_jira_urls, github_urls=merged_github_urls,
                    subject_key=prior_a[key]["subject_key"],
                )
                _record_absent_finding(row_abs, key)
            else:
                row_per = _attach_persisting_disp({
                    "track": "A",
                    "prior_finding_id": prior_a[key]["finding_id"],
                    "current_finding_id": curr_a[key]["finding_id"],
                    "subject": curr_a[key]["subject_key"],
                    "rules": list(curr_a[key]["rule_keys"]),
                }, prior_a[key]["finding_id"], curr_a[key]["finding_id"])
                _attach_finding_urls(
                    row_per, track="A", jira_urls=curr_jira_urls, github_urls=curr_github_urls,
                    subject_key=curr_a[key]["subject_key"],
                )
                persisting.append(row_per)

        for key in sorted(set(prior_b) | set(curr_b)):
            if key in curr_b and key not in prior_b:
                fb = curr_b[key]
                row_new_b = _attach_new_disp({
                    "track": "B",
                    "finding_id": fb["finding_id"],
                    "subject": fb["subject_ref"]["entity_id"],
                    "subject_ref": copy.deepcopy(fb["subject_ref"]),
                    "rules": [fb["rule_id"]],
                }, fb["finding_id"])
                _attach_finding_urls(
                    row_new_b, track="B", jira_urls=curr_jira_urls, github_urls=curr_github_urls,
                    subject_ref=fb.get("subject_ref"),
                    corroborating_refs=fb.get("corroborating_refs") or (),
                    parent_pull_request_ids=(fb.get("observed_facts") or {}).get("parent_pull_request_ids") or (),
                )
                newly_appeared.append(row_new_b)
            elif key in prior_b and key not in curr_b:
                fb = prior_b[key]
                row_abs_b = {
                    "track": "B",
                    "prior_finding_id": fb["finding_id"],
                    "subject": fb["subject_ref"]["entity_id"],
                    "subject_ref": copy.deepcopy(fb["subject_ref"]),
                    "rules": [fb["rule_id"]],
                }
                _attach_finding_urls(
                    row_abs_b, track="B", jira_urls=merged_jira_urls, github_urls=merged_github_urls,
                    subject_ref=fb.get("subject_ref"),
                    corroborating_refs=fb.get("corroborating_refs") or (),
                    parent_pull_request_ids=(fb.get("observed_facts") or {}).get("parent_pull_request_ids") or (),
                )
                _record_absent_finding(row_abs_b, key)
            else:
                fb = curr_b[key]
                row_per_b = _attach_persisting_disp({
                    "track": "B",
                    "prior_finding_id": prior_b[key]["finding_id"],
                    "current_finding_id": fb["finding_id"],
                    "subject": fb["subject_ref"]["entity_id"],
                    "subject_ref": copy.deepcopy(fb["subject_ref"]),
                    "rules": [fb["rule_id"]],
                }, prior_b[key]["finding_id"], fb["finding_id"])
                _attach_finding_urls(
                    row_per_b, track="B", jira_urls=curr_jira_urls, github_urls=curr_github_urls,
                    subject_ref=fb.get("subject_ref"),
                    corroborating_refs=fb.get("corroborating_refs") or (),
                    parent_pull_request_ids=(fb.get("observed_facts") or {}).get("parent_pull_request_ids") or (),
                )
                persisting.append(row_per_b)

        prior_live_c = self._review_history(prior_snap)
        curr_live_c = self._review_history(current_snap)
        prior_c = {
            c["external_key"]: c
            for c in prior_live_c["commitments"]
        }
        curr_c = {
            c["external_key"]: c
            for c in curr_live_c["commitments"]
        }
        commitment_progression: list[dict[str, Any]] = []
        for cid in sorted(set(prior_c) | set(curr_c)):
            p_entry = prior_c.get(cid)
            c_entry = curr_c.get(cid)
            commitment_progression.append(
                _tag_proj({
                    "external_key": cid,
                    "origin_review_label": (c_entry or p_entry)["origin_review_label"],  # type: ignore[index]
                    "summary": (c_entry or p_entry)["summary"],  # type: ignore[index]
                    "prior_status": (
                        p_entry["status"] if p_entry is not None else None
                    ),
                    "current_status": (
                        c_entry["status"] if c_entry is not None else None
                    ),
                    "overdue_in_current": (
                        c_entry.get("overdue", False) if c_entry is not None else False
                    ),
                })
            )

        cmp_obs_summary: dict[str, Any] | None = None
        if apply_caps:
            new_act, new_obs = _split_observational_rows(newly_appeared)
            res_act, res_obs = _split_observational_rows(resolved)
            per_act, per_obs = _split_observational_rows(persisting)
            unable_act, unable_obs = _split_observational_rows(unable_to_reassess)
            cmp_obs_rows = [*new_obs, *res_obs, *per_obs, *unable_obs]
            cmp_obs_summary = _build_observational_summary(
                cmp_obs_rows, omitted_by_default=not include_observational,
            )
            deltas_out, deltas_meta = truncate_list(work_item_deltas, DEFAULT_BOUNDED_LIST_CAP)
            open_out, open_meta = truncate_list(still_open_items, 25)
            new_f_out, new_f_meta = truncate_list(
                newly_appeared if include_observational else new_act, DEFAULT_BOUNDED_LIST_CAP,
            )
            res_f_out, res_f_meta = truncate_list(
                resolved if include_observational else res_act, DEFAULT_BOUNDED_LIST_CAP,
            )
            unable_out, unable_meta = truncate_list(
                unable_to_reassess if include_observational else unable_act, DEFAULT_BOUNDED_LIST_CAP,
            )
            per_f_out, per_f_meta = truncate_list(
                persisting if include_observational else per_act, DEFAULT_BOUNDED_LIST_CAP,
            )
            commit_out, commit_meta = truncate_list(commitment_progression, DEFAULT_BOUNDED_LIST_CAP)
            cmp_truncation = build_truncation_summary(
                {
                    "work_item_deltas": deltas_meta,
                    "still_open_items": open_meta,
                    "newly_appeared_findings": new_f_meta,
                    "resolved_findings": res_f_meta,
                    "unable_to_reassess_findings": unable_meta,
                    "persisting_findings": per_f_meta,
                    "commitment_progression": commit_meta,
                }
            )
        else:
            deltas_out = work_item_deltas
            open_out = still_open_items
            new_f_out = newly_appeared
            res_f_out = resolved
            unable_out = unable_to_reassess
            per_f_out = persisting
            commit_out = commitment_progression
            cmp_truncation = {}

        out_payload: dict[str, Any] = {
            "organization_key": organization_key,
            "project_key": project_key,
            "prior_review_label": prior_review_label,
            "current_review_label": current_review_label,
            "comparison_mode": comparison_mode,
            "work_item_deltas": deltas_out,
            "still_open_items": open_out,
            "unchanged_in_progress_count": unchanged_in_progress_count,
            "newly_appeared_findings": new_f_out,
            "resolved_findings": res_f_out,
            "unable_to_reassess_findings": unable_out,
            "persisting_findings": per_f_out,
            "commitment_progression": commit_out,
        }
        if cmp_obs_summary is not None:
            out_payload["observational_summary"] = cmp_obs_summary
        if apply_caps:
            out_payload["truncation"] = cmp_truncation
        if sibling_projects:
            out_payload["sibling_projects_in_org"] = sibling_projects
            out_payload["scope_warning"] = _format_scope_warning(
                organization_key, project_key, sibling_projects
            )
        return out_payload

    def compare_review_periods(
        self,
        organization_key: str | None = None,
        project_key: str = "ALL",
        prior_review_label: str = "",
        current_review_label: str = "",
        include_observational: bool = False,
        fresh: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(include_observational, bool):
            return _err("INVALID_INPUT", "include_observational must be a boolean.")
        if not isinstance(fresh, bool):
            return _err("INVALID_INPUT", "fresh must be a boolean.")
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org
        if not isinstance(prior_review_label, str) or not prior_review_label.strip():
            return _err("INVALID_INPUT", "prior_review_label must be a non-empty string.")
        if not isinstance(current_review_label, str) or not current_review_label.strip():
            return _err("INVALID_INPUT", "current_review_label must be a non-empty string.")
        if project_key is None or not str(project_key).strip():
            project_key = "ALL"
        if prior_review_label == current_review_label:
            return _err(
                "INVALID_INPUT",
                "prior_review_label and current_review_label must differ.",
            )

        if _is_portfolio_project_key(project_key):
            try:
                prior_snaps, prior_metas = self._load_portfolio_snapshots_with_meta(
                    organization_key, prior_review_label, fresh=fresh, copy_envelope=False,
                )
                curr_snaps, curr_metas = self._load_portfolio_snapshots_with_meta(
                    organization_key, current_review_label, fresh=fresh, copy_envelope=False,
                )
            except Exception as exc:  # noqa: BLE001
                return self._map_store_error(exc, organization_key=organization_key)

            all_pks = sorted(set(prior_snaps) & set(curr_snaps))
            omitted_projects = [
                {"project_key": pk, "reason": "only_in_prior" if pk in prior_snaps else "only_in_current"}
                for pk in sorted(set(prior_snaps) ^ set(curr_snaps))
            ]

            all_deltas: list[dict[str, Any]] = []
            all_open: list[dict[str, Any]] = []
            all_new_f: list[dict[str, Any]] = []
            all_res_f: list[dict[str, Any]] = []
            all_unable_f: list[dict[str, Any]] = []
            all_per_f: list[dict[str, Any]] = []
            all_commits: list[dict[str, Any]] = []
            unchanged_tot = 0
            modes: set[str] = set()
            per_project: dict[str, Any] = {}

            for pk in all_pks:
                try:
                    sub = self._compare_single_project_snaps(
                        prior_snap=prior_snaps[pk],
                        current_snap=curr_snaps[pk],
                        organization_key=organization_key,
                        project_key=pk,
                        prior_review_label=prior_review_label,
                        current_review_label=current_review_label,
                        include_project_key_tag=True,
                        apply_caps=False,
                    )
                except OrbitStoreError as exc:
                    return self._map_store_error(exc)
                modes.add(sub["comparison_mode"])
                all_deltas.extend(sub["work_item_deltas"])
                all_open.extend(sub["still_open_items"])
                all_new_f.extend(sub["newly_appeared_findings"])
                all_res_f.extend(sub["resolved_findings"])
                all_unable_f.extend(sub["unable_to_reassess_findings"])
                all_per_f.extend(sub["persisting_findings"])
                all_commits.extend(sub["commitment_progression"])
                unchanged_tot += sub["unchanged_in_progress_count"]
                per_project[pk] = {
                    "comparison_mode": sub["comparison_mode"],
                    "work_item_delta_count": len(sub["work_item_deltas"]),
                    "still_open_count": len(sub["still_open_items"]),
                    "unchanged_in_progress_count": sub["unchanged_in_progress_count"],
                }

            all_new_act, all_new_obs = _split_observational_rows(all_new_f)
            all_res_act, all_res_obs = _split_observational_rows(all_res_f)
            all_per_act, all_per_obs = _split_observational_rows(all_per_f)
            all_unable_act, all_unable_obs = _split_observational_rows(all_unable_f)
            port_cmp_obs = _build_observational_summary(
                [*all_new_obs, *all_res_obs, *all_per_obs, *all_unable_obs],
                omitted_by_default=not include_observational,
            )

            all_open.sort(key=lambda r: (str(r.get("key") or ""), str(r.get("project_key") or "")))
            deltas_out, deltas_meta = truncate_list(all_deltas, DEFAULT_BOUNDED_LIST_CAP)
            open_out, open_meta = truncate_list(all_open, 50)
            new_f_out, new_f_meta = truncate_list(
                all_new_f if include_observational else all_new_act, DEFAULT_BOUNDED_LIST_CAP,
            )
            res_f_out, res_f_meta = truncate_list(
                all_res_f if include_observational else all_res_act, DEFAULT_BOUNDED_LIST_CAP,
            )
            unable_out, unable_meta = truncate_list(
                all_unable_f if include_observational else all_unable_act, DEFAULT_BOUNDED_LIST_CAP,
            )
            omitted_out, omitted_meta = truncate_list(omitted_projects, DEFAULT_BOUNDED_LIST_CAP)
            per_f_out, per_f_meta = truncate_list(
                all_per_f if include_observational else all_per_act, DEFAULT_BOUNDED_LIST_CAP,
            )
            commit_out, commit_meta = truncate_list(all_commits, DEFAULT_BOUNDED_LIST_CAP)
            per_proj_items, per_proj_meta = truncate_list(
                sorted(per_project.items(), key=lambda kv: kv[0]),
                DEFAULT_BOUNDED_LIST_CAP,
            )
            port_truncation = build_truncation_summary(
                {
                    "work_item_deltas": deltas_meta,
                    "still_open_items": open_meta,
                    "newly_appeared_findings": new_f_meta,
                    "resolved_findings": res_f_meta,
                    "unable_to_reassess_findings": unable_meta,
                    "omitted_projects": omitted_meta,
                    "persisting_findings": per_f_meta,
                    "commitment_progression": commit_meta,
                    "per_project": per_proj_meta,
                }
            )
            curr_cutoffs = [
                c for c in (_extract_snapshot_cutoff(curr_snaps[pk]) for pk in sorted(curr_snaps)) if c
            ]
            port_cmp_payload: dict[str, Any] = {
                "organization_key": organization_key,
                "project_key": project_key.strip(),
                "projects_included": all_pks,
                "omitted_projects": omitted_out,
                "per_project": dict(per_proj_items),
                "prior_review_label": prior_review_label,
                "current_review_label": current_review_label,
                "comparison_mode": next(iter(modes)) if len(modes) == 1 else ("mixed" if modes else "unavailable"),
                "work_item_deltas": deltas_out,
                "still_open_items": open_out,
                "unchanged_in_progress_count": unchanged_tot,
                "newly_appeared_findings": new_f_out,
                "resolved_findings": res_f_out,
                "unable_to_reassess_findings": unable_out,
                "persisting_findings": per_f_out,
                "commitment_progression": commit_out,
                "truncation": port_truncation,
                "freshness": _build_freshness_payload(
                    [curr_snaps[pk] for pk in sorted(curr_snaps)],
                    list(prior_metas.values()) + list(curr_metas.values()),
                    cutoff_override=curr_cutoffs[0] if curr_cutoffs else None,
                ),
            }
            if port_cmp_obs is not None:
                port_cmp_payload["observational_summary"] = port_cmp_obs
            return _ok(port_cmp_payload)

        try:
            prior_snap, prior_meta = self._load_snapshot_with_meta(
                organization_key, project_key, prior_review_label, fresh=fresh, copy_envelope=False,
            )
            current_snap, curr_meta = self._load_snapshot_with_meta(
                organization_key, project_key, current_review_label, fresh=fresh, copy_envelope=False,
            )
            siblings = [
                p
                for p in self._store.list_projects(organization_key)
                if p != project_key
                and current_review_label in self._store.list_review_labels(organization_key, p)
            ]
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )

        try:
            cmp_data = self._compare_single_project_snaps(
                prior_snap=prior_snap,
                current_snap=current_snap,
                organization_key=organization_key,
                project_key=project_key,
                prior_review_label=prior_review_label,
                current_review_label=current_review_label,
                sibling_projects=siblings or None,
                include_observational=include_observational,
            )
            cmp_data["freshness"] = _build_freshness_payload(
                [current_snap],
                [prior_meta, curr_meta],
                cutoff_override=_extract_snapshot_cutoff(current_snap),
            )
            return _ok(cmp_data)
        except OrbitStoreError as exc:
            return self._map_store_error(exc)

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

    def _investigate_single_snapshot(
        self,
        *,
        snap: dict[str, Any],
        review_label: str,
        entity_filter: set[str],
        status_filter: set[str],
        query_lower: str | None,
        code_entity_kinds: list[str] | tuple[str, ...] | None,
        linkage_filter_norm: str | None,
        had_reopen_cycle: bool | None,
        pr_state_norm: str | None,
        has_approved_review: bool | None,
        has_changes_requested: bool | None,
        include_unconfirmed_mentions: bool,
        include_structural_links: bool,
        include_provenance: bool,
        include_project_key_tag: bool = False,
    ) -> dict[str, Any]:
        proj = snap["projection"]
        snap_project_key = str((proj.get("review") or {}).get("project_key") or snap.get("project_key") or "")
        bundle_dict = snap.get("evidence_bundle") or {}
        fixtures_by_id = snap.get("fixtures_by_id") or {}
        jira_urls, github_urls = _snapshot_source_urls(fixtures_by_id, proj.get("fixture_id"))
        obs_lifecycle_meta, transitions_by_key = _extract_work_item_lifecycle_maps(
            bundle_dict,
            fixtures_by_id,
            proj.get("fixture_id"),
        )
        pr_to_work, work_to_pr = _extract_pr_to_work_maps(proj, bundle_dict)
        review_counts_by_pr, review_to_pr = _extract_pr_review_metadata(
            bundle_dict, fixtures_by_id=fixtures_by_id
        )

        def _text_match(*fields_to_search: Any) -> bool:
            if query_lower is None:
                return True
            haystack = " ".join(str(x) for x in fields_to_search if x is not None).lower()
            return query_lower in haystack

        work_items: list[dict[str, Any]] = []
        for item in proj.get("work_items_index", []):
            wk = str(item.get("key") or "")
            if entity_filter and wk not in entity_filter:
                continue
            if status_filter and item["status_category"] not in status_filter:
                continue
            if not _text_match(item["key"], item["title"], item["source_status"], item["assignee"]):
                continue
            l_cnt = int(item.get("linked_pr_count") if "linked_pr_count" in item else len(work_to_pr.get(wk, [])))
            if linkage_filter_norm == "linked" and l_cnt <= 0:
                continue
            if linkage_filter_norm == "unlinked" and l_cnt != 0:
                continue
            if linkage_filter_norm == "cross_repo" and not item.get("cross_repo_or_alias_links"):
                continue
            if had_reopen_cycle is not None:
                r_cnt = int(item.get("reopen_count") or 0)
                if bool(r_cnt > 0) != had_reopen_cycle:
                    continue
            work_items.append(item)

        has_pr_gov_filter = any(
            x is not None for x in (pr_state_norm, has_approved_review, has_changes_requested)
        )
        work_filter_active = (
            linkage_filter_norm in {"linked", "unlinked", "cross_repo"}
            or had_reopen_cycle is not None
        )
        matched_work_keys = {str(w.get("key") or "") for w in work_items}
        focused_cross_pr_ids: set[str] = set()
        if linkage_filter_norm == "cross_repo":
            for w in work_items:
                for cr in w.get("cross_repo_or_alias_links", []):
                    if cr.get("pr_id"):
                        focused_cross_pr_ids.add(str(cr["pr_id"]))
        elif work_filter_active:
            for w in work_items:
                wk = str(w.get("key") or "")
                for pid in (w.get("linked_pr_ids") or work_to_pr.get(wk, [])):
                    focused_cross_pr_ids.add(str(pid))

        work_items_status_by_key = {
            row["key"]: row["status_category"] for row in proj.get("work_items_index", [])
        }

        explicit_and_structural: list[dict[str, Any]] = []
        unconfirmed_mentions: list[dict[str, Any]] = []
        excluded_mentions_count = 0
        structural_links_omitted_count = 0

        alignment_meta_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
        repo_redirect_by_id: dict[str, dict[str, Any]] = {}
        for rrel in bundle_dict.get("repository_relationships", []):
            if not isinstance(rrel, dict):
                continue
            src_r = str((rrel.get("source_repository") or {}).get("entity_id") or "")
            tgt_r = str((rrel.get("target_repository") or {}).get("entity_id") or "")
            fpayload = rrel.get("family_payload") if isinstance(rrel.get("family_payload"), dict) else {}
            rstatus = rrel.get("redirect_status") or fpayload.get("redirect_status") or rrel.get("relationship_type")
            if src_r:
                repo_redirect_by_id[src_r] = {
                    "redirect_status": rstatus,
                    "target_repo_id": tgt_r or None,
                    "relationship_family": rrel.get("relationship_family"),
                }

        for al in bundle_dict.get("cross_system_alignments", []):
            if not isinstance(al, dict):
                continue
            s_id = str((al.get("subject_ref") or {}).get("entity_id") or "")
            c_id = str((al.get("corroborating_ref") or {}).get("entity_id") or "")
            if not s_id or not c_id:
                continue
            rkind = str(al.get("relationship_kind") or "")
            rationale = str(al.get("rationale") or "")
            meta: dict[str, Any] = {
                "relationship_kind": rkind,
                "state_comparison": al.get("state_comparison"),
                "temporal_comparison": al.get("temporal_comparison"),
                "rationale": rationale,
            }
            if al.get("basis"):
                meta["basis"] = al["basis"]
            elif "basis=description_pr_url" in rationale or rkind == "description_pr_url":
                meta["basis"] = "description_pr_url"
            if al.get("redirect_status"):
                meta["redirect_status"] = al["redirect_status"]
            elif "redirect_status=REDIRECTED" in rationale:
                meta["redirect_status"] = "REDIRECTED"
            elif "redirect_status=DIRECT" in rationale:
                meta["redirect_status"] = "DIRECT"
            alignment_meta_by_pair[(s_id, c_id)] = meta
            alignment_meta_by_pair[(c_id, s_id)] = meta

        all_code_entity_kinds = {
            "github_pull_request",
            "github_commit",
            "github_branch",
            "github_review",
            "code_change",
        }

        if code_entity_kinds is not None:
            allowed_code_kinds = {k.strip() for k in code_entity_kinds if k.strip()}
        elif (not entity_filter and query_lower is None) or has_pr_gov_filter or work_filter_active:
            # Progressive retrieval: omit granular commits/branches/reviews from unfiltered or focused PR/linkage scans
            allowed_code_kinds = {"github_pull_request", "code_change"}
        else:
            allowed_code_kinds = set(all_code_entity_kinds)

        # Build code_entities first when PR governance filters are active so matched PR IDs can scope work items
        prelim_linked_code_ids: set[str] = set()
        raw_rel_entries = list(bundle_dict.get("relationships", [])) + [
            r for r in bundle_dict.get("relationship_edges", []) if isinstance(r, dict)
        ]
        if entity_filter:
            for rel in raw_rel_entries:
                subj_ref = rel.get("subject_ref") if isinstance(rel.get("subject_ref"), dict) else {}
                obj_ref = rel.get("object_ref") if isinstance(rel.get("object_ref"), dict) else {}
                s_id = str(subj_ref.get("entity_id") or rel.get("source_id") or "")
                o_id = str(obj_ref.get("entity_id") or rel.get("target_id") or "")
                repo_id = rel.get("repo_id") or _repo_id_from_entity_id(s_id) or _repo_id_from_entity_id(o_id)
                if {x for x in (s_id, o_id, repo_id) if x} & entity_filter:
                    if str(subj_ref.get("entity_kind") or "") in all_code_entity_kinds and s_id:
                        prelim_linked_code_ids.add(s_id)
                    if str(obj_ref.get("entity_kind") or "") in all_code_entity_kinds and o_id:
                        prelim_linked_code_ids.add(o_id)
            for al in bundle_dict.get("cross_system_alignments", []):
                if not isinstance(al, dict):
                    continue
                s_ref = al.get("subject_ref") or {}
                c_ref = al.get("corroborating_ref") or {}
                s_id = str(s_ref.get("entity_id") or "")
                c_id = str(c_ref.get("entity_id") or "")
                repo_id = al.get("repo_id") or _repo_id_from_entity_id(c_id) or _repo_id_from_entity_id(s_id)
                if {x for x in (s_id, c_id, repo_id) if x} & entity_filter:
                    if str(c_ref.get("entity_kind") or "") in all_code_entity_kinds and c_id:
                        prelim_linked_code_ids.add(c_id)
                    if str(s_ref.get("entity_kind") or "") in all_code_entity_kinds and s_id:
                        prelim_linked_code_ids.add(s_id)

        if linkage_filter_norm == "unlinked" and not entity_filter and not has_pr_gov_filter:
            effective_code_entity_filter: set[str] | None = set()  # empty set matches zero PRs cleanly
        elif work_filter_active and not entity_filter:
            effective_code_entity_filter = set(focused_cross_pr_ids)
        else:
            comb = entity_filter | prelim_linked_code_ids | focused_cross_pr_ids
            effective_code_entity_filter = comb if comb else None

        code_entities: list[dict[str, Any]] = []
        code_entities_omitted_by_kind_filter_count = 0
        matched_pr_entity_ids: set[str] = set()
        matched_pr_linked_work_keys: set[str] = set()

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
            if url := github_urls.get(_entity_identity_tuple(ref)):
                entry["source_url"] = url
            if include_project_key_tag and snap_project_key:
                entry["project_key"] = snap_project_key
            match_ids: set[str] = {entity_id}

            is_pr_entry = kind == "github_pull_request" or (
                kind == "code_change" and state.get("change_type", "pull_request") == "pull_request"
            )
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
                pr_repo_id = _repo_id_from_entity_id(entity_id)
                if pr_repo_id:
                    entry["repo_id"] = pr_repo_id
                if entity_id in review_counts_by_pr:
                    entry["review_state_counts"] = review_counts_by_pr[entity_id]
                entry["linked_work_item_keys"] = pr_to_work.get(entity_id, [])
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
                if is_pr_entry:
                    pr_repo_id = _repo_id_from_entity_id(entity_id)
                    if pr_repo_id:
                        entry["repo_id"] = pr_repo_id
                    entry["linked_work_item_keys"] = pr_to_work.get(entity_id, [])
                if entity_id in review_counts_by_pr:
                    entry["review_state_counts"] = review_counts_by_pr[entity_id]

            if effective_code_entity_filter is not None and not (match_ids & effective_code_entity_filter):
                continue

            if has_pr_gov_filter:
                if not is_pr_entry:
                    continue
                pr_s = str(state.get("state") or "").lower()
                merged_at = state.get("merged_at")
                if pr_state_norm == "open" and pr_s != "open":
                    continue
                if pr_state_norm == "merged" and not (pr_s == "merged" or merged_at is not None):
                    continue
                if pr_state_norm == "closed_unmerged" and not (pr_s == "closed" and merged_at is None):
                    continue
                if has_approved_review is not None:
                    if entity_id not in review_counts_by_pr:
                        continue
                    approved_cnt = int(review_counts_by_pr[entity_id].get("APPROVED", 0))
                    if bool(approved_cnt > 0) != has_approved_review:
                        continue
                if has_changes_requested is not None:
                    if entity_id not in review_counts_by_pr:
                        continue
                    cr_cnt = int(review_counts_by_pr[entity_id].get("CHANGES_REQUESTED", 0))
                    if bool(cr_cnt > 0) != has_changes_requested:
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
            if is_pr_entry:
                matched_pr_entity_ids.add(entity_id)
                matched_pr_linked_work_keys.update(pr_to_work.get(entity_id, []))

        code_entities.sort(key=lambda c: (c["entity_kind"], c["entity_id"]))

        if has_pr_gov_filter and not entity_filter:
            work_items = [w for w in work_items if str(w.get("key") or "") in matched_pr_linked_work_keys]
            matched_work_keys = {str(w.get("key") or "") for w in work_items}

        # Filter cross-system relationships and findings strictly consistently
        if entity_filter:
            rel_filter_ids: set[str] | None = set(entity_filter)
        elif has_pr_gov_filter:
            rel_filter_ids = matched_pr_entity_ids | matched_work_keys
        elif work_filter_active:
            rel_filter_ids = matched_work_keys | focused_cross_pr_ids
        else:
            rel_filter_ids = None

        seen_rel_pairs: set[tuple[str, str, str, str]] = set()
        for rel in raw_rel_entries:
            subj_ref = rel.get("subject_ref") if isinstance(rel.get("subject_ref"), dict) else {}
            obj_ref = rel.get("object_ref") if isinstance(rel.get("object_ref"), dict) else {}
            subj_id = str(subj_ref.get("entity_id") or rel.get("source_id") or "")
            obj_id = str(obj_ref.get("entity_id") or rel.get("target_id") or "")
            repo_id = (
                rel.get("repo_id")
                or _repo_id_from_entity_id(subj_id)
                or _repo_id_from_entity_id(obj_id)
            )
            match_rel_ids = {x for x in (subj_id, obj_id, repo_id) if x}
            if rel_filter_ids is not None and not (match_rel_ids & rel_filter_ids):
                continue

            al_meta = alignment_meta_by_pair.get((subj_id, obj_id), {})
            eff_basis = str(al_meta.get("basis") or rel.get("basis") or "")
            eff_kind = str(rel.get("kind") or "mentions")
            eff_redirect = (
                rel.get("redirect_status")
                or al_meta.get("redirect_status")
                or (repo_redirect_by_id.get(repo_id or "", {}).get("redirect_status") if repo_id else None)
            )
            if not _text_match(subj_id, obj_id, repo_id, eff_kind, eff_basis, eff_redirect, al_meta.get("rationale")):
                continue

            dedup_rel_key = (subj_id, obj_id, eff_kind, eff_basis)
            if dedup_rel_key in seen_rel_pairs:
                continue
            seen_rel_pairs.add(dedup_rel_key)

            is_explicit_or_url = eff_kind == "explicit_link" or eff_basis in {"explicit_metadata", "description_pr_url"}
            enriched_rel = dict(rel)
            if "subject_ref" not in enriched_rel and subj_id:
                enriched_rel["subject_ref"] = {"entity_kind": rel.get("source_kind") or "github_pull_request", "entity_id": subj_id}
            if "object_ref" not in enriched_rel and obj_id:
                enriched_rel["object_ref"] = {"entity_kind": rel.get("target_kind") or "jira_issue", "entity_id": obj_id}
            enriched_rel["basis"] = eff_basis
            if is_explicit_or_url or entity_filter or work_filter_active or eff_redirect is not None:
                enriched_rel["source_id"] = subj_id
                enriched_rel["target_id"] = obj_id
                if repo_id:
                    enriched_rel["repo_id"] = repo_id
                if eff_redirect is not None:
                    enriched_rel["redirect_status"] = eff_redirect
            if al_meta.get("state_comparison") and eff_basis in {"explicit_metadata", "description_pr_url"}:
                enriched_rel["state_comparison"] = al_meta["state_comparison"]
            if include_project_key_tag and snap_project_key:
                enriched_rel["project_key"] = snap_project_key

            is_mention = not is_explicit_or_url and (
                eff_kind == "mentions" or eff_basis in {"lexical_match", "declared_mention"}
            )
            if is_mention:
                if include_unconfirmed_mentions:
                    unconfirmed_mentions.append(enriched_rel)
                else:
                    excluded_mentions_count += 1
            elif eff_basis in {"structural_association", "structural_containment"}:
                if include_structural_links:
                    explicit_and_structural.append(enriched_rel)
                else:
                    structural_links_omitted_count += 1
            else:
                explicit_and_structural.append(enriched_rel)

        for al in bundle_dict.get("cross_system_alignments", []):
            if not isinstance(al, dict):
                continue
            s_ref = al.get("subject_ref") or {}
            c_ref = al.get("corroborating_ref") or {}
            s_id = str(s_ref.get("entity_id") or "")
            c_id = str(c_ref.get("entity_id") or "")
            if not s_id or not c_id:
                continue
            al_meta = alignment_meta_by_pair.get((s_id, c_id), {})
            eff_basis = str(al_meta.get("basis") or al.get("relationship_kind") or "")
            if eff_basis not in {"explicit_metadata", "description_pr_url", "EXPLICIT_LINK"} and not al_meta.get("redirect_status"):
                continue
            if any(
                {r.get("source_id"), r.get("target_id")} == {s_id, c_id}
                for r in explicit_and_structural
            ):
                continue
            repo_id = al.get("repo_id") or _repo_id_from_entity_id(c_id) or _repo_id_from_entity_id(s_id)
            match_al_ids = {x for x in (s_id, c_id, repo_id) if x}
            if rel_filter_ids is not None and not (match_al_ids & rel_filter_ids):
                continue
            if not _text_match(s_id, c_id, repo_id, eff_basis, al_meta.get("redirect_status"), al.get("rationale")):
                continue
            entry_al: dict[str, Any] = {
                "subject_ref": c_ref,
                "object_ref": s_ref,
                "source_id": c_id,
                "target_id": s_id,
                "kind": "explicit_link",
                "basis": eff_basis,
                "state_comparison": al.get("state_comparison"),
                "temporal_comparison": al.get("temporal_comparison"),
            }
            if repo_id:
                entry_al["repo_id"] = repo_id
            if al_meta.get("redirect_status"):
                entry_al["redirect_status"] = al_meta["redirect_status"]
            if include_project_key_tag and snap_project_key:
                entry_al["project_key"] = snap_project_key
            explicit_and_structural.append(entry_al)

        matched_track_a: list[dict[str, Any]] = []
        for f in proj.get("track_a_findings", []):
            if entity_filter and f["subject_key"] not in entity_filter:
                continue
            if (work_filter_active or has_pr_gov_filter) and f["subject_key"] not in matched_work_keys:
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
            fc = dict(f)
            _attach_finding_urls(
                fc, track="A", jira_urls=jira_urls, github_urls=github_urls,
                subject_key=f["subject_key"],
            )
            if include_project_key_tag and snap_project_key:
                fc["project_key"] = snap_project_key
            matched_track_a.append(fc)

        def _filter_track_b_list(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
            matched: list[dict[str, Any]] = []
            for f in entries:
                subj_id = f["subject_ref"]["entity_id"]
                corr_ids = {c["entity_id"] for c in f.get("corroborating_refs", [])}
                all_ids = {subj_id} | corr_ids
                if entity_filter and not (all_ids & entity_filter):
                    continue
                if rel_filter_ids is not None and not (all_ids & rel_filter_ids):
                    continue
                if status_filter:
                    item_cat = work_items_status_by_key.get(subj_id)
                    if item_cat is None or item_cat not in status_filter:
                        continue
                if not _text_match(
                    f["rule_id"],
                    subj_id,
                    " ".join(sorted(corr_ids)),
                    f["deterministic_explanation"],
                    f.get("sufficiency", ""),
                ):
                    continue
                fc = dict(f)
                _attach_finding_urls(
                    fc, track="B", jira_urls=jira_urls, github_urls=github_urls,
                    subject_ref=f.get("subject_ref"),
                    corroborating_refs=f.get("corroborating_refs") or (),
                    parent_pull_request_ids=(f.get("observed_facts") or {}).get("parent_pull_request_ids") or (),
                )
                if include_project_key_tag and snap_project_key:
                    fc["project_key"] = snap_project_key
                matched.append(fc)
            return matched

        matched_track_b = _filter_track_b_list(proj.get("track_b_findings", []))
        matched_suppressed_track_b = _filter_track_b_list(
            proj.get("limitations", {}).get("suppressed_track_b_evaluations", [])
        )

        unresolved_refs: list[dict[str, Any]] = []
        for unres in bundle_dict.get("unresolved_references", []):
            src_id = unres["source_ref"]["entity_id"]
            tgt_kind = unres.get("target_entity_kind")
            tgt_id = unres["target_identifier"]
            if entity_filter and src_id not in entity_filter and tgt_id not in entity_filter:
                continue
            if rel_filter_ids is not None and src_id not in rel_filter_ids and tgt_id not in rel_filter_ids:
                continue
            if not entity_filter and query_lower is None and tgt_kind in all_code_entity_kinds and tgt_kind not in allowed_code_kinds:
                continue
            if not _text_match(src_id, tgt_id, unres["relationship_kind"], unres["reason"]):
                continue
            ur = dict(unres)
            if include_project_key_tag and snap_project_key:
                ur["project_key"] = snap_project_key
            unresolved_refs.append(ur)

        finding_drop_keys = frozenset(
            {
                "provenance_refs",
                "observed_facts",
                "material_values",
                "quality_issues",
                "rule_version",
                "disposition",
                "underlying_matches",
                "evidence_references",
                "triggering_reasons",
                "data_quality_notes",
                "supporting_facts",
                "condition_summary",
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
            "due_at",
            "created_at",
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
                return copy.deepcopy(entry)
            out: dict[str, Any] = {}
            for k, v in entry.items():
                if k in drop_keys:
                    continue
                if v is None or v == [] or v == {}:
                    continue
                if k in {"subject_ref", "object_ref", "source_ref"}:
                    out[k] = _compact_ref(v)
                elif k == "corroborating_refs" and isinstance(v, list):
                    out[k] = [_compact_ref(c) for c in v]
                elif k == "reason" and isinstance(v, str) and v.startswith("Mentioned Jira key ") and v.endswith(" was not observed."):
                    out[k] = "Unobserved in snapshot."
                elif k == "deterministic_explanation" and isinstance(v, str) and " (Mentioned Jira key " in v and v.endswith("was not observed.)."):
                    out[k] = v.split(" (Mentioned Jira key ", 1)[0] + "."
                elif isinstance(v, (dict, list)):
                    out[k] = copy.deepcopy(v)
                else:
                    out[k] = v
            if "observed_facts" in drop_keys:
                parent_prs = (entry.get("observed_facts") or {}).get("parent_pull_request_ids")
                if isinstance(parent_prs, list) and parent_prs:
                    out["parent_pull_request_ids"] = list(parent_prs)
            return out

        def _compact_code_entity(ce: dict[str, Any]) -> dict[str, Any]:
            if include_provenance:
                return copy.deepcopy(ce)
            out: dict[str, Any] = {}
            for k, v in ce.items():
                if v is None or (k == "linked_work_item_keys" and v == []):
                    continue
                if k == "review_state_counts" and isinstance(v, dict):
                    rc = {rk: rv for rk, rv in v.items() if rv != 0 or rk == "total"}
                    if rc:
                        out[k] = rc
                elif k == "title":
                    out[k] = _bound_str(v, 160)
                elif k == "message":
                    out[k] = _bound_str(v, 200)
                elif isinstance(v, (dict, list)):
                    out[k] = copy.deepcopy(v)
                else:
                    out[k] = v
            return out

        def _compact_work_item(item: dict[str, Any]) -> dict[str, Any]:
            key = str(item.get("key") or "")
            meta = obs_lifecycle_meta.get(key, {})
            transitions = transitions_by_key.get(key)
            if include_provenance:
                row = copy.deepcopy(item)
            else:
                row = {}
                for k in compact_work_item_keys:
                    val = item.get(k) if item.get(k) is not None else meta.get(k)
                    if val is None:
                        continue
                    if k == "history_complete" and val is True:
                        continue
                    row[k] = _bound_str(val, 160) if k == "title" else val
                assignee_val = item.get("assignee")
                if assignee_val is not None and not str(assignee_val).startswith("<<|"):
                    row["assignee"] = assignee_val
                if int(item.get("reopen_count") or 0) > 0 or had_reopen_cycle is True:
                    row["reopen_count"] = int(item.get("reopen_count") or 0)
                    row["reopen_events"] = [dict(ev) if isinstance(ev, dict) else ev for ev in (item.get("reopen_events") or [])]
                if entity_filter or work_filter_active or has_pr_gov_filter:
                    if "linked_pr_count" in item:
                        row["linked_pr_count"] = item["linked_pr_count"]
                    if item.get("linked_pr_ids"):
                        row["linked_pr_ids"] = list(item["linked_pr_ids"])
                    if item.get("linked_repos"):
                        row["linked_repos"] = list(item["linked_repos"])
                    if item.get("cross_repo_or_alias_links"):
                        row["cross_repo_or_alias_links"] = [dict(cr) if isinstance(cr, dict) else cr for cr in item["cross_repo_or_alias_links"]]
            if include_project_key_tag and snap_project_key:
                row["project_key"] = snap_project_key
            if url := jira_urls.get(key):
                row["source_url"] = url
            if (entity_filter or had_reopen_cycle is True) and transitions:
                row["status_transitions"] = transitions[-10:]
                if len(transitions) > 10:
                    row["status_transitions_total"] = len(transitions)
                    row["status_transitions_truncated"] = True
            return row

        return {
            "proj": proj,
            "allowed_code_kinds": allowed_code_kinds,
            "code_entities_omitted_by_kind_filter_count": code_entities_omitted_by_kind_filter_count,
            "work_items": [_compact_work_item(w) for w in work_items],
            "code_entities": [_compact_code_entity(c) for c in code_entities],
            "track_a_findings": [_compact_entry(f, finding_drop_keys) for f in matched_track_a],
            "track_b_findings": [_compact_entry(f, finding_drop_keys) for f in matched_track_b],
            "suppressed_track_b_evaluations": [_compact_entry(f, finding_drop_keys) for f in matched_suppressed_track_b],
            "explicit_and_structural_links": [_compact_entry(r, rel_drop_keys) for r in explicit_and_structural],
            "structural_links_omitted_count": structural_links_omitted_count,
            "unconfirmed_mentions": [_compact_entry(r, rel_drop_keys) for r in unconfirmed_mentions],
            "unconfirmed_mentions_excluded_count": excluded_mentions_count,
            "unresolved_references": [_compact_entry(u, rel_drop_keys) for u in unresolved_refs],
        }

    def investigate_delivery_question(
        self,
        organization_key: str | None = None,
        project_key: str = "ALL",
        review_label: str = "",
        entity_ids: list[str] | tuple[str, ...] | None = None,
        status_categories: list[str] | tuple[str, ...] | None = None,
        text_query: str | None = None,
        code_entity_kinds: list[str] | tuple[str, ...] | None = None,
        limit: int = 20,
        offset: int = 0,
        include_unconfirmed_mentions: bool = True,
        include_structural_links: bool = False,
        include_provenance: bool = False,
        linkage_filter: str | None = None,
        had_reopen_cycle: bool | None = None,
        pr_state: str | None = None,
        has_approved_review: bool | None = None,
        has_changes_requested: bool | None = None,
        fresh: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(fresh, bool):
            return _err("INVALID_INPUT", "fresh must be a boolean.")
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org
        if not isinstance(review_label, str) or not review_label.strip():
            return _err("INVALID_INPUT", "review_label must be a non-empty string.")
        if project_key is None or not str(project_key).strip():
            project_key = "ALL"
        if entity_ids is not None and (
            not isinstance(entity_ids, (list, tuple))
            or not all(isinstance(x, str) for x in entity_ids)
        ):
            return _err(
                "INVALID_INPUT", "entity_ids must be a list of strings or null."
            )
        if status_categories is not None and (
            not isinstance(status_categories, (list, tuple))
            or not all(isinstance(x, str) for x in status_categories)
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
        linkage_filter_norm: str | None = None
        if linkage_filter is not None:
            if not isinstance(linkage_filter, str) or linkage_filter.strip().lower() not in _VALID_LINKAGE_FILTERS:
                return _err(
                    "INVALID_INPUT",
                    f"linkage_filter must be one of {sorted(_VALID_LINKAGE_FILTERS)} or null.",
                )
            linkage_filter_norm = linkage_filter.strip().lower()
        if had_reopen_cycle is not None and not isinstance(had_reopen_cycle, bool):
            return _err("INVALID_INPUT", "had_reopen_cycle must be a boolean or null.")
        pr_state_norm: str | None = None
        if pr_state is not None:
            if not isinstance(pr_state, str) or pr_state.strip().lower() not in _VALID_PR_STATE_FILTERS:
                return _err(
                    "INVALID_INPUT",
                    f"pr_state must be one of {sorted(_VALID_PR_STATE_FILTERS)} or null.",
                )
            pr_state_norm = pr_state.strip().lower()
        if has_approved_review is not None and not isinstance(has_approved_review, bool):
            return _err("INVALID_INPUT", "has_approved_review must be a boolean or null.")
        if has_changes_requested is not None and not isinstance(has_changes_requested, bool):
            return _err("INVALID_INPUT", "has_changes_requested must be a boolean or null.")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1 or limit > 100:
            return _err(
                "INVALID_INPUT", "limit must be an integer between 1 and 100."
            )
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            return _err(
                "INVALID_INPUT", "offset must be a non-negative integer."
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

        entity_filter = {e.strip() for e in (entity_ids or ()) if e.strip()}
        status_filter: set[str] = set()
        for s in (status_categories or ()):
            if s.strip():
                canon_s, ok_s = canonicalize_status_category(s)
                status_filter.add(canon_s if ok_s else s.strip())
        query_lower = text_query.strip().lower() if text_query and text_query.strip() else None

        is_portfolio = _is_portfolio_project_key(project_key)
        siblings: list[str] = []
        try:
            if is_portfolio:
                snaps_map, snap_metas_map = self._load_portfolio_snapshots_with_meta(
                    organization_key, review_label, fresh=fresh, copy_envelope=False,
                )
                ordered_pks = sorted(snaps_map)
                snaps_ordered = [snaps_map[pk] for pk in ordered_pks]
                snap_metas_ordered = [snap_metas_map[pk] for pk in ordered_pks]
            else:
                single_snap, single_meta = self._load_snapshot_with_meta(
                    organization_key, project_key, review_label, fresh=fresh, copy_envelope=False,
                )
                snaps_ordered = [single_snap]
                snap_metas_ordered = [single_meta]
                siblings = [
                    p
                    for p in self._store.list_projects(organization_key)
                    if p != project_key
                    and review_label in self._store.list_review_labels(organization_key, p)
                ]
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(
                exc,
                organization_key=organization_key,
                project_key=None if is_portfolio else project_key,
            )

        compact_work_items_all: list[dict[str, Any]] = []
        code_entities: list[dict[str, Any]] = []
        compact_track_a_all: list[dict[str, Any]] = []
        compact_track_b_all: list[dict[str, Any]] = []
        compact_sup_b_all: list[dict[str, Any]] = []
        compact_unresolved_all: list[dict[str, Any]] = []
        explicit_and_structural_all: list[dict[str, Any]] = []
        unconfirmed_mentions_all: list[dict[str, Any]] = []
        allowed_code_kinds_union: set[str] = set()
        code_entities_omitted_total = 0
        structural_omitted_total = 0
        excluded_mentions_total = 0
        seen_ce_ids: set[tuple[Any, Any, str, str]] = set()

        for snap in snaps_ordered:
            part = self._investigate_single_snapshot(
                snap=snap,
                review_label=review_label,
                entity_filter=entity_filter,
                status_filter=status_filter,
                query_lower=query_lower,
                code_entity_kinds=code_entity_kinds,
                linkage_filter_norm=linkage_filter_norm,
                had_reopen_cycle=had_reopen_cycle,
                pr_state_norm=pr_state_norm,
                has_approved_review=has_approved_review,
                has_changes_requested=has_changes_requested,
                include_unconfirmed_mentions=include_unconfirmed_mentions,
                include_structural_links=include_structural_links,
                include_provenance=include_provenance,
                include_project_key_tag=is_portfolio,
            )
            allowed_code_kinds_union.update(part["allowed_code_kinds"])
            code_entities_omitted_total += part["code_entities_omitted_by_kind_filter_count"]
            structural_omitted_total += part["structural_links_omitted_count"]
            excluded_mentions_total += part["unconfirmed_mentions_excluded_count"]
            compact_work_items_all.extend(part["work_items"])
            for ce in part["code_entities"]:
                ce_key = (
                    ce.get("source_kind"), ce.get("instance_id"),
                    ce["entity_kind"], ce["entity_id"],
                )
                if ce_key not in seen_ce_ids:
                    seen_ce_ids.add(ce_key)
                    code_entities.append(ce)
            try:
                dispositions = self._latest_finding_dispositions(
                    organization_key, snap["project_key"], review_label=review_label,
                )
            except OrbitStoreError as exc:
                return self._map_store_error(exc)
            for finding in (*part["track_a_findings"], *part["track_b_findings"]):
                disposition = dispositions.get(finding["finding_id"])
                if disposition is not None:
                    finding["review_disposition"] = disposition.disposition
                    if disposition.approved_by is not None:
                        finding["approved_by"] = disposition.approved_by
            compact_track_a_all.extend(part["track_a_findings"])
            compact_track_b_all.extend(part["track_b_findings"])
            compact_sup_b_all.extend(part["suppressed_track_b_evaluations"])
            explicit_and_structural_all.extend(part["explicit_and_structural_links"])
            unconfirmed_mentions_all.extend(part["unconfirmed_mentions"])
            compact_unresolved_all.extend(part["unresolved_references"])

        compact_work_items_all.sort(
            key=lambda w: (str(w.get("key") or ""), str(w.get("project_key") or ""))
        )
        if not include_provenance:
            identity_counts = Counter(
                (entity["entity_kind"], entity["entity_id"]) for entity in code_entities
            )
            for entity in code_entities:
                if identity_counts[entity["entity_kind"], entity["entity_id"]] == 1:
                    entity.pop("source_kind", None)
                    entity.pop("instance_id", None)
        code_entities.sort(
            key=lambda c: (c["entity_kind"], c["entity_id"], str(c.get("project_key") or ""))
        )
        compact_track_a_all.sort(
            key=lambda f: (str(f.get("subject_key") or ""), str(f.get("finding_id") or ""), str(f.get("project_key") or ""))
        )
        compact_track_b_all.sort(
            key=lambda f: (
                str(f.get("rule_id") or ""),
                str((f.get("subject_ref") or {}).get("entity_id") or ""),
                str(f.get("finding_id") or ""),
                str(f.get("project_key") or ""),
            )
        )
        compact_sup_b_all.sort(
            key=lambda f: (
                str(f.get("rule_id") or ""),
                str((f.get("subject_ref") or {}).get("entity_id") or ""),
                str(f.get("finding_id") or ""),
                str(f.get("project_key") or ""),
            )
        )
        explicit_and_structural_all.sort(
            key=lambda r: (
                str(r.get("kind") or ""),
                str((r.get("subject_ref") or {}).get("entity_id") or r.get("source_id") or ""),
                str((r.get("object_ref") or {}).get("entity_id") or r.get("target_id") or ""),
                str(r.get("project_key") or ""),
            )
        )
        unconfirmed_mentions_all.sort(
            key=lambda r: (
                str(r.get("kind") or ""),
                str((r.get("subject_ref") or {}).get("entity_id") or r.get("source_id") or ""),
                str((r.get("object_ref") or {}).get("entity_id") or r.get("target_id") or ""),
                str(r.get("project_key") or ""),
            )
        )
        compact_unresolved_all.sort(
            key=lambda u: (
                str(u.get("relationship_kind") or ""),
                str((u.get("source_ref") or {}).get("entity_id") or ""),
                str(u.get("target_identifier") or ""),
                str(u.get("project_key") or ""),
            )
        )

        first_proj = snaps_ordered[0]["projection"]
        cov = first_proj["source_coverage"]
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

        try:
            histories = [self._review_history(snap) for snap in snaps_ordered]
        except OrbitStoreError as exc:
            return self._map_store_error(exc)
        history, history_meta = self._combine_review_history(
            histories, portfolio=is_portfolio, limit=limit, offset=offset,
        )

        work_items_page, work_items_meta = truncate_list(compact_work_items_all, limit, offset=offset)
        code_entities_page, code_entities_meta = truncate_list(code_entities, limit, offset=offset)
        track_a_page, track_a_meta = truncate_list(compact_track_a_all, limit, offset=offset)
        track_b_page, track_b_meta = truncate_list(compact_track_b_all, limit, offset=offset)
        sup_b_page, sup_b_meta = truncate_list(compact_sup_b_all, limit, offset=offset)
        exp_links_page, exp_links_meta = truncate_list(explicit_and_structural_all, limit, offset=offset)
        mentions_page, mentions_meta = truncate_list(unconfirmed_mentions_all, limit, offset=offset)
        unresolved_page, unresolved_meta = truncate_list(compact_unresolved_all, limit, offset=offset)

        raw_collections = {
            **history_meta,
            "work_items": work_items_meta,
            "code_entities": code_entities_meta,
            "track_a_findings": track_a_meta,
            "track_b_findings": track_b_meta,
            "suppressed_track_b_evaluations": sup_b_meta,
            "explicit_and_structural_links": exp_links_meta,
            "unconfirmed_mentions": mentions_meta,
            "unresolved_references": unresolved_meta,
        }
        pagination_collections: dict[str, Any] = {}
        any_has_more = False
        for cname, cmeta in raw_collections.items():
            total_c = int(cmeta["total_count"])
            ret_c = int(cmeta["returned_count"])
            col_has_more = (offset + ret_c) < total_c
            if col_has_more:
                any_has_more = True
            pagination_collections[cname] = {
                **cmeta,
                "has_more": col_has_more,
                "next_offset": (offset + ret_c) if col_has_more else None,
            }

        totals = {
            "work_items": len(compact_work_items_all),
            "code_entities": len(code_entities),
            "unresolved_references": len(compact_unresolved_all),
            "suppressed_track_b_evaluations": len(compact_sup_b_all),
            "track_a_findings": len(compact_track_a_all),
            "track_b_findings": len(compact_track_b_all),
            "explicit_and_structural_links": len(explicit_and_structural_all),
            "unconfirmed_mentions": len(unconfirmed_mentions_all),
        }
        truncation = build_truncation_summary(raw_collections)
        truncated = bool(truncation["any_truncated"])

        filters_applied: dict[str, Any] = {
            "entity_ids": sorted(entity_filter),
            "status_categories": sorted(status_filter),
            "text_query": query_lower,
            "code_entity_kinds": sorted(allowed_code_kinds_union),
            "limit": limit,
            "offset": offset,
            "include_unconfirmed_mentions": include_unconfirmed_mentions,
            "include_structural_links": include_structural_links,
            "include_provenance": include_provenance,
        }
        if linkage_filter_norm is not None:
            filters_applied["linkage_filter"] = linkage_filter_norm
        if had_reopen_cycle is not None:
            filters_applied["had_reopen_cycle"] = had_reopen_cycle
        if pr_state_norm is not None:
            filters_applied["pr_state"] = pr_state_norm
        if has_approved_review is not None:
            filters_applied["has_approved_review"] = has_approved_review
        if has_changes_requested is not None:
            filters_applied["has_changes_requested"] = has_changes_requested

        data_out: dict[str, Any] = {
            "review_label": review_label,
            "filters_applied": filters_applied,
            "work_items": work_items_page,
            "code_entities": code_entities_page,
            "code_entities_omitted_by_kind_filter_count": code_entities_omitted_total,
            "pagination": {
                "offset": offset,
                "limit": limit,
                "totals": totals,
                "collections": pagination_collections,
                "truncated": truncated,
                "has_more": any_has_more,
                "next_offset": (offset + limit) if any_has_more else None,
            },
            "truncation": truncation,
            "track_a_findings": track_a_page,
            "track_b_findings": track_b_page,
            "suppressed_track_b_evaluations": sup_b_page,
            "cross_system_relationships": {
                "explicit_and_structural_links": exp_links_page,
                "structural_links_omitted_count": structural_omitted_total,
                "unconfirmed_mentions": mentions_page,
                "unconfirmed_mentions_excluded_count": excluded_mentions_total,
            },
            "unresolved_references": unresolved_page,
            **history,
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
        if is_portfolio:
            data_out["projects_included"] = sorted(
                {str((s["projection"].get("review") or {}).get("project_key") or s.get("project_key") or "") for s in snaps_ordered}
            )
        elif siblings:
            data_out["sibling_projects_in_org"] = siblings
            data_out["scope_warning"] = _format_scope_warning(
                organization_key, project_key, siblings
            )
        data_out["freshness"] = _build_freshness_payload(
            snaps_ordered,
            snap_metas_ordered,
            cutoff_override=cov.get("source_cutoff_at"),
        )
        return _ok(data_out)

    def record_review_decision(
        self,
        organization_key: str | None = None,
        project_key: str = "",
        review_label: str = "",
        decision_statement: str = "",
        recorded_by: str = "",
        confirmed_by_human: bool = False,
        idempotency_key: str | None = None,
        linked_entity_ids: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        if confirmed_by_human is not True:
            return _err(
                "CONFIRMATION_REQUIRED",
                "Human confirmation (confirmed_by_human=True) is required before recording a review decision.",
            )
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org
        if linked_entity_ids is not None and (
            not isinstance(linked_entity_ids, (list, tuple))
            or not all(isinstance(x, str) for x in linked_entity_ids)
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
                approved_by=self._authenticated_principal,
                linked_entity_ids=linked_entity_ids,
            )
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(exc)
        return _ok(record.to_dict())

    def create_commitment(
        self,
        organization_key: str | None = None,
        project_key: str = "",
        origin_review_label: str = "",
        summary: str = "",
        owner: str = "",
        due_at: str | datetime = "",
        recorded_by: str = "",
        confirmed_by_human: bool = False,
        idempotency_key: str | None = None,
        origin_decision_id: str | None = None,
        verification_criteria: str | None = None,
    ) -> dict[str, Any]:
        if confirmed_by_human is not True:
            return _err(
                "CONFIRMATION_REQUIRED",
                "Human confirmation (confirmed_by_human=True) is required before creating a commitment.",
            )
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org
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
                approved_by=self._authenticated_principal,
                origin_decision_id=origin_decision_id,
                verification_criteria=verification_criteria,
            )
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(exc)
        return _ok(record.to_dict())

    def update_commitment_status(
        self,
        project_key: str = "",
        commitment_id: str = "",
        new_status: str = "",
        confirmed_by_human: bool = False,
        organization_key: str | None = None,
        review_label: str | None = None,
        note: str | None = None,
        superseded_by_commitment_id: str | None = None,
        recorded_by: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if confirmed_by_human is not True:
            return _err(
                "CONFIRMATION_REQUIRED",
                "Human confirmation (confirmed_by_human=True) is required before updating commitment status.",
            )
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org

        if not isinstance(new_status, str) or new_status not in _VALID_COMMITMENT_TRANSITION_INPUTS:
            return _err(
                "INVALID_INPUT",
                "new_status must be one of ('COMPLETED', 'CANCELLED', 'SUPERSEDED').",
            )
        if not isinstance(project_key, str) or not project_key.strip():
            return _err("INVALID_INPUT", "project_key must be a non-empty string.")
        if not isinstance(commitment_id, str) or not commitment_id.strip():
            return _err("INVALID_INPUT", "commitment_id must be a non-empty string.")
        if note is not None and not isinstance(note, str):
            return _err("INVALID_INPUT", "note must be a string or null.")
        if superseded_by_commitment_id is not None and (
            not isinstance(superseded_by_commitment_id, str)
            or not superseded_by_commitment_id.strip()
        ):
            return _err(
                "INVALID_INPUT",
                "superseded_by_commitment_id must be a non-empty string or null.",
            )

        effective_recorded_by = "human_reviewer" if recorded_by is None else recorded_by
        if not isinstance(effective_recorded_by, str) or not effective_recorded_by.strip():
            return _err("INVALID_INPUT", "recorded_by must be a non-empty string or null.")

        try:
            proj = validate_tenant_identifier(project_key, "project_key")
            target_status: Any = new_status.lower()
            updated = self._store.transition_commitment_status(
                organization_key=organization_key,
                project_key=proj,
                commitment_id=commitment_id,
                review_label=review_label,
                to_status=target_status,
                recorded_by=effective_recorded_by,
                idempotency_key=idempotency_key,
                approved_by=self._authenticated_principal,
                reason=note,
                superseded_by_commitment_id=superseded_by_commitment_id,
            )
            transition = next(
                row for row in self._store._load_commitment_transitions(organization_key, proj)
                if row.commitment_id == updated.commitment_id
            )
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )

        payload = updated.to_dict()
        payload["review_label"] = transition.review_label
        if transition.approved_by is not None:
            payload["approved_by"] = transition.approved_by
        if note is not None:
            payload["note"] = note
        if superseded_by_commitment_id is not None:
            payload["superseded_by_commitment_id"] = superseded_by_commitment_id
        return _ok(payload)

    def record_finding_disposition(
        self,
        project_key: str = "",
        review_label: str = "",
        finding_id: str = "",
        disposition: str = "",
        confirmed_by_human: bool = False,
        organization_key: str | None = None,
        rationale: str | None = None,
        recorded_by: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        if confirmed_by_human is not True:
            return _err(
                "CONFIRMATION_REQUIRED",
                "Human confirmation (confirmed_by_human=True) is required before recording a finding disposition.",
            )
        resolved_org, org_err = self._resolve_organization_key(organization_key)
        if org_err is not None:
            return org_err
        assert resolved_org is not None
        organization_key = resolved_org

        if not isinstance(disposition, str) or disposition not in VALID_FINDING_DISPOSITIONS:
            return _err(
                "INVALID_INPUT",
                "disposition must be one of ('ACKNOWLEDGED', 'DISCUSSED', 'DEFERRED', 'RESOLVED').",
            )
        if not isinstance(finding_id, str) or not finding_id.strip():
            return _err("INVALID_INPUT", "finding_id must be a non-empty string.")
        if rationale is not None and not isinstance(rationale, str):
            return _err("INVALID_INPUT", "rationale must be a string or null.")

        effective_recorded_by = "human_reviewer" if recorded_by is None else recorded_by
        if not isinstance(effective_recorded_by, str) or not effective_recorded_by.strip():
            return _err("INVALID_INPUT", "recorded_by must be a non-empty string or null.")

        try:
            snap = self._store.load_review_snapshot(
                organization_key, project_key, review_label
            )
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )

        proj = snap["projection"]
        known_finding_ids = {
            f.get("finding_id")
            for f in proj.get("track_a_findings", [])
        } | {
            f.get("finding_id")
            for f in proj.get("track_b_findings", [])
        }
        if finding_id not in known_finding_ids:
            return _err(
                "FINDING_NOT_FOUND",
                f"Finding {finding_id!r} not found in snapshot {organization_key}/{project_key}/{review_label}.",
            )

        try:
            disp_literal: Any = disposition
            record = self._store.record_finding_disposition(
                organization_key=organization_key,
                project_key=project_key,
                review_label=review_label,
                finding_id=finding_id,
                disposition=disp_literal,
                recorded_by=effective_recorded_by,
                idempotency_key=idempotency_key,
                approved_by=self._authenticated_principal,
                rationale=rationale,
            )
        except Exception as exc:  # noqa: BLE001
            return self._map_store_error(
                exc, organization_key=organization_key, project_key=project_key
            )
        return _ok(record.to_dict())
