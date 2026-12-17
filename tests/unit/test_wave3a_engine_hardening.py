"""Unit and MCP subprocess tests for Wave 3A Engine Hardening (6 blind spot fixes).

Tests domain-pure capabilities across arbitrary organizations/projects/repos:
1. Linkage visibility (`linked_pr_count`, `linked_repos`, `linkage_overview`, `linkage_filter`).
2. Reopen-cycle visibility (`reopen_count`, `reopen_events`, `reopened_work_item_keys`, `had_reopen_cycle`).
3. PR review-governance & state filtering (`pr_state`, `has_approved_review`, `has_changes_requested`, `linked_work_item_keys`) preserving unobserved != 0 honesty.
4. Native single-tenant portfolio (`"*"` / `"ALL"`) aggregation, `sibling_projects_in_org`, and `S-033` cross-org isolation.
5. Cross-year `_display_date` disambiguation + single deduplicated `out_of_band_note` in Markdown.
6. Canonical `status_category` alias normalization (`"to_do"` -> `"todo"`, non-canonical fail-closed) + explicit `post_cutoff_excluded_count`/`_keys` accounting.
7. Live stdio MCP subprocess smoke test verifying new schemas and filter parameters end-to-end.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from shadow_orbit.cross_system_fusion import correlate_cross_system_evidence
from shadow_orbit.deltas import evaluate_work_item_deltas
from shadow_orbit.evaluation import evaluate_stalled_work
from shadow_orbit.evidence_assembly import assemble_evidence_bundle
from shadow_orbit.evidence_evaluation import evaluate_evidence_bundle
from shadow_orbit.evidence_types import (
    CrossSystemStateAlignment,
    EntityRef,
    ProvenanceRef,
    SourceInstance,
    serialize_evidence_bundle,
)
from shadow_orbit.github_mentions import MentionLexicalPolicy
from shadow_orbit.github_normalization import normalize_github_fixture
from shadow_orbit.github_relationships import resolve_github_relationships
from shadow_orbit.github_validation import validate_github_fixture
from shadow_orbit.jira_evidence_adapter import adapt_jira_evidence
from shadow_orbit.normalization import normalize_fixture
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_review import (
    SourceCoverage,
    build_v0_review_projection,
    render_v0_review_markdown,
)
from shadow_orbit.v0_store import LocalOrbitStore, TenantIsolationError
from shadow_orbit.v0_tools import OrbitV0Toolkit
from shadow_orbit.validation import parse_aware_datetime, validate_fixture


REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_jira_doc(
    *,
    org_key: str = "acme",
    project_key: str = "CORE",
    label: str = "2026-W06",
    starts_at: str = "2026-02-02T00:00:00Z",
    ends_at_exclusive: str = "2026-02-09T00:00:00Z",
    review_cutoff_at: str = "2026-02-08T23:59:59Z",
    source_cutoff_at: str | None = None,
    work_items: list[dict[str, Any]],
    extra_status_mapping: dict[str, str] | None = None,
) -> dict[str, Any]:
    status_mapping = {
        "Open": "todo",
        "To Do": "todo",
        "In Progress": "in_progress",
        "Reopened": "in_progress",
        "Blocked": "blocked",
        "Done": "done",
        "Resolved": "done",
        "Closed": "done",
    }
    if extra_status_mapping:
        status_mapping.update(extra_status_mapping)
    return {
        "contract_version": "shadow-jira-fixture-v1",
        "fixture_id": f"jira-{org_key}-{project_key}-{label}",
        "organization": {"external_key": org_key, "name": f"{org_key.title()} Corp"},
        "team": {"external_key": f"{project_key.lower()}-team", "name": f"{project_key} Team"},
        "project": {
            "provider": "jira",
            "site_key": f"{org_key}.atlassian.net",
            "project_key": project_key,
            "name": f"{project_key} Project",
        },
        "timezone": "UTC",
        "review_period": {
            "label": label,
            "starts_at": starts_at,
            "ends_at_exclusive": ends_at_exclusive,
            "review_cutoff_at": review_cutoff_at,
            "source_cutoff_at": source_cutoff_at or review_cutoff_at,
        },
        "configuration": {
            "planning_basis": "due_date",
            "stalled_threshold_complete_days": 5,
            "status_mapping": status_mapping,
            "priority_mapping": {
                "Critical": "high",
                "High": "high",
                "Medium": "medium",
                "Low": "low",
            },
        },
        "source_completeness": {"is_complete": True, "omitted_items_count": 0},
        "work_items": work_items,
    }


def _make_gh_doc(
    *,
    fixture_id: str,
    cutoff: str,
    repositories: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "contract_version": "shadow-github-fixture-v1",
        "fixture_id": fixture_id,
        "source_instance": {"source_kind": "github", "instance_id": "github.com"},
        "observation_context": {"observation_id": f"obs-{fixture_id}", "source_cutoff_at": cutoff},
        "repositories": repositories,
    }


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


class TestWave3AEngineHardening:
    def test_fix1_unscoped_linkage_cross_repo_and_zero_links(self, tmp_path: Path) -> None:
        jira_doc = _make_jira_doc(
            org_key="acme",
            project_key="CORE",
            label="2026-W06",
            work_items=[
                {
                    "source_id": "1",
                    "key": "CORE-1",
                    "title": "Primary merged work",
                    "item_type": "Story",
                    "priority": "High",
                    "status": "Open",
                    "created_at": "2026-02-01T10:00:00Z",
                    "updated_at": "2026-02-05T10:00:00Z",
                    "planned_at_period_start": True,
                    "history_complete": True,
                    "changes": [],
                },
                {
                    "source_id": "2",
                    "key": "CORE-2",
                    "title": "External dependency patch",
                    "item_type": "Bug",
                    "priority": "Medium",
                    "status": "Done",
                    "created_at": "2026-02-01T10:00:00Z",
                    "updated_at": "2026-02-06T10:00:00Z",
                    "resolved_at": "2026-02-06T10:00:00Z",
                    "planned_at_period_start": True,
                    "history_complete": True,
                    "changes": [],
                },
                {
                    "source_id": "3",
                    "key": "CORE-3",
                    "title": "Redirected legacy alias PR",
                    "item_type": "Task",
                    "priority": "Low",
                    "status": "Closed",
                    "created_at": "2026-02-01T10:00:00Z",
                    "updated_at": "2026-02-06T12:00:00Z",
                    "resolved_at": "2026-02-06T12:00:00Z",
                    "planned_at_period_start": True,
                    "history_complete": True,
                    "changes": [],
                },
                {
                    "source_id": "4",
                    "key": "CORE-4",
                    "title": "Unlinked standalone ticket",
                    "item_type": "Task",
                    "priority": "Low",
                    "status": "Open",
                    "created_at": "2026-02-03T10:00:00Z",
                    "updated_at": "2026-02-03T10:00:00Z",
                    "planned_at_period_start": False,
                    "history_complete": True,
                    "changes": [],
                },
            ],
        )
        gh_doc = _make_gh_doc(
            fixture_id="gh-acme-core-w06",
            cutoff="2026-02-08T23:59:59Z",
            repositories=[
                {
                    "repo_id": "acme/core",
                    "owner": "acme",
                    "name": "core",
                    "default_branch": "main",
                    "branches": [{"name": "main"}],
                    "pull_requests": [
                        {
                            "number": 11,
                            "title": "CORE-1: Core implementation",
                            "state": "merged",
                            "source_branch": "feat/core-1",
                            "target_branch": "main",
                            "created_at": "2026-02-04T09:00:00Z",
                            "merged_at": "2026-02-05T10:00:00Z",
                        }
                    ],
                },
                {
                    "repo_id": "partner-org/upstream-lib",
                    "owner": "partner-org",
                    "name": "upstream-lib",
                    "default_branch": "main",
                    "branches": [{"name": "main"}],
                    "pull_requests": [
                        {
                            "number": 77,
                            "title": "CORE-2: Upstream dependency fix",
                            "state": "merged",
                            "source_branch": "fix/upstream",
                            "target_branch": "main",
                            "created_at": "2026-02-04T09:00:00Z",
                            "merged_at": "2026-02-06T09:00:00Z",
                        }
                    ],
                },
                {
                    "repo_id": "legacy-org/old-core",
                    "owner": "legacy-org",
                    "name": "old-core",
                    "default_branch": "main",
                    "branches": [{"name": "main"}],
                    "pull_requests": [
                        {
                            "number": 5,
                            "title": "CORE-3: Historical repo patch",
                            "state": "merged",
                            "source_branch": "feat/hist",
                            "target_branch": "main",
                            "created_at": "2026-02-04T09:00:00Z",
                            "merged_at": "2026-02-06T11:00:00Z",
                        }
                    ],
                },
            ],
        )

        val_j = validate_fixture(jira_doc)
        norm_j = normalize_fixture(val_j)
        norm_g = normalize_github_fixture(validate_github_fixture(gh_doc))
        j_ctx, j_obs, j_qi = adapt_jira_evidence(
            norm_j,
            source_instance=SourceInstance("jira", "acme.atlassian.net"),
            observation_id="obs-j",
            fixture_id=jira_doc["fixture_id"],
            source_cutoff_at=norm_j.review_period.source_cutoff_at,
        )
        g_rels, g_unres = resolve_github_relationships(norm_g)
        fusion = correlate_cross_system_evidence(
            j_obs, norm_g, MentionLexicalPolicy(project_key_prefixes=frozenset({"CORE"}))
        )
        gh_inst = SourceInstance("github", "github.com")
        jira_inst = SourceInstance("jira", "acme.atlassian.net")
        redirect_alignment = CrossSystemStateAlignment(
            subject_ref=EntityRef(jira_inst, "jira_issue", "CORE-3"),
            corroborating_ref=EntityRef(gh_inst, "github_pull_request", "legacy-org/old-core/5"),
            relationship_kind="description_pr_url",
            state_comparison="consistent",
            temporal_comparison="coherent",
            rationale="basis=description_pr_url; repo=legacy-org/old-core; redirect_status=REDIRECTED",
            provenance_refs=(ProvenanceRef(jira_inst, "obs-j"),),
        )
        bundle = assemble_evidence_bundle(
            bundle_id="b-core-w06",
            bundle_version="1.0.0",
            jira_context=j_ctx,
            jira_observations=j_obs,
            jira_quality_issues=j_qi,
            github_fixture=norm_g,
            github_structural_relationships=g_rels,
            github_structural_unresolved=g_unres,
            github_mention_relationships=fusion.declared_mentions,
            github_mention_unresolved=fusion.unresolved_references,
            cross_system_alignments=tuple(fusion.state_alignments) + (redirect_alignment,),
        )
        fixtures_by_id = {jira_doc["fixture_id"]: jira_doc, gh_doc["fixture_id"]: gh_doc}
        proj = build_v0_review_projection(
            validated_jira=val_j,
            normalized_jira=norm_j,
            source_coverage=SourceCoverage("OBSERVED", "OBSERVED", norm_j.review_period.source_cutoff_at),
            evidence_bundle=bundle,
            fixtures_by_id=fixtures_by_id,
        )
        store = LocalOrbitStore(tmp_path / "store")
        store.save_review_snapshot(
            "acme", "CORE", "2026-W06", proj,
            evidence_bundle_dict=serialize_evidence_bundle(bundle),
            fixtures_by_id=fixtures_by_id,
        )
        toolkit = OrbitV0Toolkit(store)

        # Unscoped summary reveals linkage counts + unlinked CORE-4 + cross_repo CORE-2/CORE-3
        summ = toolkit.get_review_summary("acme", "CORE", "2026-W06")["data"]
        dig = {r["key"]: r for r in summ["work_item_digest"]}
        assert dig["CORE-1"]["linked_pr_count"] == 1
        assert dig["CORE-1"]["linked_repos"] == ["acme/core"]
        assert "linked_pr_count" not in dig["CORE-4"]

        lo = summ["linkage_overview"]
        assert lo["linked_work_item_count"] == 3
        assert lo["unlinked_work_item_count"] == 1
        assert lo["unlinked_work_item_keys"] == ["CORE-4"]
        cr_pairs = {(c["work_item_key"], c["repo_id"]) for c in lo["cross_repo_and_alias_links"]}
        assert cr_pairs == {
            ("CORE-2", "partner-org/upstream-lib"),
            ("CORE-3", "legacy-org/old-core"),
        }

        # Single-call linkage_filter="unlinked" returns strictly CORE-4 and 0 PRs
        unlinked_res = toolkit.investigate_delivery_question(
            "acme", "CORE", "2026-W06", linkage_filter="unlinked"
        )["data"]
        assert [w["key"] for w in unlinked_res["work_items"]] == ["CORE-4"]
        assert unlinked_res["code_entities"] == []

        # Single-call linkage_filter="cross_repo" without entity_ids returns CORE-2/CORE-3 + PRs + links
        cross_res = toolkit.investigate_delivery_question(
            "acme", "CORE", "2026-W06", linkage_filter="cross_repo"
        )["data"]
        assert [w["key"] for w in cross_res["work_items"]] == ["CORE-2", "CORE-3"]
        assert {ce["entity_id"] for ce in cross_res["code_entities"]} == {
            "partner-org/upstream-lib/77",
            "legacy-org/old-core/5",
        }
        assert len(cross_res["cross_system_relationships"]["unconfirmed_mentions"]) == 2

        bad_flt = toolkit.investigate_delivery_question("acme", "CORE", "2026-W06", linkage_filter="bogus")
        assert bad_flt["error"]["code"] == "INVALID_INPUT"

    def test_fix2_reopen_cycle_detection_and_one_call_filter(self, tmp_path: Path) -> None:
        jira_doc = _make_jira_doc(
            org_key="acme",
            project_key="PAY",
            label="2026-W06",
            work_items=[
                {
                    "source_id": "10",
                    "key": "PAY-1",
                    "title": "Bounced after QA",
                    "item_type": "Bug",
                    "priority": "High",
                    "status": "Resolved",
                    "created_at": "2026-01-05T10:00:00Z",
                    "updated_at": "2026-01-20T10:00:00Z",
                    "resolved_at": "2026-01-20T10:00:00Z",
                    "planned_at_period_start": True,
                    "history_complete": True,
                    "changes": [
                        {"field": "status", "from": "Open", "to": "Resolved", "changed_at": "2026-01-10T10:00:00Z"},
                        {"field": "status", "from": "Resolved", "to": "Reopened", "changed_at": "2026-01-12T10:00:00Z"},
                        {"field": "status", "from": "Reopened", "to": "Resolved", "changed_at": "2026-01-20T10:00:00Z"},
                    ],
                },
                {
                    "source_id": "11",
                    "key": "PAY-2",
                    "title": "Clean linear resolution",
                    "item_type": "Task",
                    "priority": "Medium",
                    "status": "Done",
                    "created_at": "2026-02-02T10:00:00Z",
                    "updated_at": "2026-02-05T10:00:00Z",
                    "resolved_at": "2026-02-05T10:00:00Z",
                    "planned_at_period_start": True,
                    "history_complete": True,
                    "changes": [
                        {"field": "status", "from": "Open", "to": "Done", "changed_at": "2026-02-05T10:00:00Z"},
                    ],
                },
            ],
        )
        j_path = _write_json(tmp_path / "pay.json", jira_doc)
        store = LocalOrbitStore(tmp_path / "store")
        ingest_v0_snapshot(store=store, jira_fixture_path=j_path)
        toolkit = OrbitV0Toolkit(store)

        summ = toolkit.get_review_summary("acme", "PAY", "2026-W06")["data"]
        assert summ["reopened_work_item_keys"] == ["PAY-1"]
        assert summ["supporting_facts"]["reopened_work_item_count"] == 1
        assert not any(k.endswith("_keys") for k in summ["supporting_facts"])
        dig = {r["key"]: r for r in summ["work_item_digest"]}
        assert dig["PAY-1"]["reopen_count"] == 1
        assert "reopen_count" not in dig["PAY-2"]

        reopen_inv = toolkit.investigate_delivery_question(
            "acme", "PAY", "2026-W06", had_reopen_cycle=True
        )["data"]
        assert [w["key"] for w in reopen_inv["work_items"]] == ["PAY-1"]
        assert reopen_inv["work_items"][0]["reopen_count"] == 1
        assert reopen_inv["work_items"][0]["reopen_events"] == [
            {"at": "2026-01-12T10:00:00Z", "from_status": "Resolved", "to_status": "Reopened"}
        ]
        assert len(reopen_inv["work_items"][0]["status_transitions"]) == 3

        assert toolkit.investigate_delivery_question("acme", "PAY", "2026-W06", had_reopen_cycle="yes")["error"]["code"] == "INVALID_INPUT"  # type: ignore[arg-type]

    def test_fix3_pr_review_governance_filters_and_honesty_boundary(self, tmp_path: Path) -> None:
        jira_doc = _make_jira_doc(
            org_key="acme",
            project_key="REV",
            label="2026-W06",
            work_items=[
                {
                    "source_id": "1", "key": "REV-1", "title": "Merged without approval",
                    "item_type": "Story", "priority": "High", "status": "Done",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-05T10:00:00Z",
                    "resolved_at": "2026-02-05T10:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": [],
                },
                {
                    "source_id": "2", "key": "REV-2", "title": "Merged with approval",
                    "item_type": "Story", "priority": "High", "status": "Done",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-06T10:00:00Z",
                    "resolved_at": "2026-02-06T10:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": [],
                },
                {
                    "source_id": "3", "key": "REV-3", "title": "Closed unmerged changes requested",
                    "item_type": "Bug", "priority": "Medium", "status": "Open",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-06T12:00:00Z",
                    "planned_at_period_start": True, "history_complete": True, "changes": [],
                },
                {
                    "source_id": "4", "key": "REV-4", "title": "Merged with unobserved review field",
                    "item_type": "Task", "priority": "Low", "status": "Done",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-06T13:00:00Z",
                    "resolved_at": "2026-02-06T13:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": [],
                },
            ],
        )
        gh_doc = _make_gh_doc(
            fixture_id="gh-acme-rev-w06",
            cutoff="2026-02-08T23:59:59Z",
            repositories=[
                {
                    "repo_id": "acme/rev",
                    "owner": "acme",
                    "name": "rev",
                    "default_branch": "main",
                    "branches": [{"name": "main"}],
                    "pull_requests": [
                        {
                            "number": 10, "title": "REV-1 patch", "state": "merged",
                            "source_branch": "b1", "target_branch": "main",
                            "created_at": "2026-02-02T10:00:00Z", "merged_at": "2026-02-04T10:00:00Z",
                            "reviews": [{"review_id": "r1", "state": "COMMENTED", "reviewer_login": "alice", "submitted_at": "2026-02-03T10:00:00Z"}],
                        },
                        {
                            "number": 20, "title": "REV-2 patch", "state": "merged",
                            "source_branch": "b2", "target_branch": "main",
                            "created_at": "2026-02-02T10:00:00Z", "merged_at": "2026-02-05T10:00:00Z",
                            "reviews": [{"review_id": "r2", "state": "APPROVED", "reviewer_login": "bob", "submitted_at": "2026-02-04T10:00:00Z"}],
                        },
                        {
                            "number": 30, "title": "REV-3 patch", "state": "closed",
                            "source_branch": "b3", "target_branch": "main",
                            "created_at": "2026-02-02T10:00:00Z", "merged_at": None,
                            "reviews": [{"review_id": "r3", "state": "CHANGES_REQUESTED", "reviewer_login": "carol", "submitted_at": "2026-02-05T10:00:00Z"}],
                        },
                        {
                            "number": 40, "title": "REV-4 unobserved reviews", "state": "merged",
                            "source_branch": "b4", "target_branch": "main",
                            "created_at": "2026-02-02T10:00:00Z", "merged_at": "2026-02-06T10:00:00Z",
                            # No `reviews` key -> unobserved (must not match has_approved_review=False!)
                        },
                        {
                            "number": 50, "title": "REV-1 follow-up explicit zero reviews", "state": "merged",
                            "source_branch": "b5", "target_branch": "main",
                            "created_at": "2026-02-02T10:00:00Z", "merged_at": "2026-02-06T12:00:00Z",
                            "reviews": [],
                        },
                    ],
                }
            ],
        )
        store = LocalOrbitStore(tmp_path / "store")
        ingest_v0_snapshot(
            store=store,
            jira_fixture_path=_write_json(tmp_path / "j.json", jira_doc),
            github_fixture_path=_write_json(tmp_path / "g.json", gh_doc),
        )
        toolkit = OrbitV0Toolkit(store)

        # Merged + 0 APPROVED returns #10 (COMMENTED only) & #50 (reviews: []), NEVER #40 (unobserved) or #20 (APPROVED)
        no_app = toolkit.investigate_delivery_question(
            "acme", "REV", "2026-W06", pr_state="merged", has_approved_review=False
        )["data"]
        assert [c["number"] for c in no_app["code_entities"]] == [10, 50]
        assert no_app["code_entities"][0]["linked_work_item_keys"] == ["REV-1"]
        assert [w["key"] for w in no_app["work_items"]] == ["REV-1"]

        # Closed-unmerged + CHANGES_REQUESTED returns strictly #30 + REV-3
        cr = toolkit.investigate_delivery_question(
            "acme", "REV", "2026-W06", pr_state="closed_unmerged", has_changes_requested=True
        )["data"]
        assert [c["number"] for c in cr["code_entities"]] == [30]
        assert cr["code_entities"][0]["linked_work_item_keys"] == ["REV-3"]
        assert [w["key"] for w in cr["work_items"]] == ["REV-3"]

        # Approved reviews returns strictly #20 + REV-2
        app = toolkit.investigate_delivery_question(
            "acme", "REV", "2026-W06", has_approved_review=True
        )["data"]
        assert [c["number"] for c in app["code_entities"]] == [20]

        assert toolkit.investigate_delivery_question("acme", "REV", "2026-W06", pr_state="draft")["error"]["code"] == "INVALID_INPUT"

    def test_fix4_single_tenant_portfolio_and_cross_tenant_isolation(self, tmp_path: Path) -> None:
        store = LocalOrbitStore(tmp_path / "store")
        for org_key, proj_key, item_w1, item_w2 in (
            (
                "org-alpha",
                "PAY",
                {"source_id": "1", "key": "PAY-1", "title": "Pay setup", "item_type": "Task", "priority": "High", "status": "Open", "created_at": "2026-01-20T10:00:00Z", "updated_at": "2026-01-20T10:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": []},
                {"source_id": "1", "key": "PAY-1", "title": "Pay setup", "item_type": "Task", "priority": "High", "status": "Done", "created_at": "2026-01-20T10:00:00Z", "updated_at": "2026-02-05T10:00:00Z", "resolved_at": "2026-02-05T10:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": [{"field": "status", "from": "Open", "to": "Done", "changed_at": "2026-02-05T10:00:00Z"}]},
            ),
            (
                "org-alpha",
                "OPS",
                {"source_id": "2", "key": "OPS-1", "title": "Ops steady", "item_type": "Task", "priority": "Medium", "status": "Open", "created_at": "2026-01-20T10:00:00Z", "updated_at": "2026-01-20T10:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": []},
                {"source_id": "2", "key": "OPS-1", "title": "Ops steady", "item_type": "Task", "priority": "Medium", "status": "Open", "created_at": "2026-01-20T10:00:00Z", "updated_at": "2026-01-20T10:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": []},
            ),
            (
                "org-beta",
                "SECRET",
                {"source_id": "3", "key": "SECRET-1", "title": "Private Beta work", "item_type": "Task", "priority": "High", "status": "Open", "created_at": "2026-01-20T10:00:00Z", "updated_at": "2026-01-20T10:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": []},
                {"source_id": "3", "key": "SECRET-1", "title": "Private Beta work", "item_type": "Task", "priority": "High", "status": "Open", "created_at": "2026-01-20T10:00:00Z", "updated_at": "2026-01-20T10:00:00Z", "planned_at_period_start": True, "history_complete": True, "changes": []},
            ),
        ):
            p1 = _write_json(
                tmp_path / f"{org_key}_{proj_key}_w1.json",
                _make_jira_doc(
                    org_key=org_key, project_key=proj_key, label="2026-W05",
                    starts_at="2026-01-26T00:00:00Z", ends_at_exclusive="2026-02-02T00:00:00Z",
                    review_cutoff_at="2026-02-01T23:59:59Z", work_items=[item_w1],
                ),
            )
            p2 = _write_json(
                tmp_path / f"{org_key}_{proj_key}_w2.json",
                _make_jira_doc(
                    org_key=org_key, project_key=proj_key, label="2026-W06",
                    starts_at="2026-02-02T00:00:00Z", ends_at_exclusive="2026-02-09T00:00:00Z",
                    review_cutoff_at="2026-02-08T23:59:59Z", work_items=[item_w2],
                ),
            )
            ingest_v0_snapshot(store=store, jira_fixture_path=p1)
            ingest_v0_snapshot(store=store, jira_fixture_path=p2, prior_jira_fixture_path=p1)

        assert store.list_projects("org-alpha") == ["OPS", "PAY"]
        assert store.list_projects("org-beta") == ["SECRET"]
        with pytest.raises(TenantIsolationError):
            store.list_projects("../org-beta")

        toolkit = OrbitV0Toolkit(store)
        # Single-project summary discloses sibling project hint
        single = toolkit.get_review_summary("org-alpha", "PAY", "2026-W06")["data"]
        assert single["sibling_projects_in_org"] == ["OPS"]

        # Portfolio "*" / "ALL" aggregates OPS + PAY and strictly excludes org-beta SECRET
        for pkey in ("*", "ALL"):
            port_default = toolkit.get_review_summary("org-alpha", pkey, "2026-W06")["data"]
            assert port_default["projects_included"] == ["OPS", "PAY"]
            assert port_default["digests_omitted_by_default"] is True
            assert port_default["work_item_digest"] == []
            port_sum = toolkit.get_review_summary(
                "org-alpha",
                pkey,
                "2026-W06",
                include_digests=True,
            )["data"]
            assert [r["key"] for r in port_sum["work_item_digest"]] == ["OPS-1", "PAY-1"]
            assert all(r["key"] != "SECRET-1" for r in port_sum["work_item_digest"])

            port_cmp = toolkit.compare_review_periods("org-alpha", pkey, "2026-W05", "2026-W06")["data"]
            assert port_cmp["projects_included"] == ["OPS", "PAY"]
            assert [d["subject_key"] for d in port_cmp["work_item_deltas"]] == ["PAY-1"]
            assert [s["key"] for s in port_cmp["still_open_items"]] == ["OPS-1"]

            port_inv = toolkit.investigate_delivery_question("org-alpha", pkey, "2026-W06")["data"]
            assert port_inv["projects_included"] == ["OPS", "PAY"]
            assert [w["key"] for w in port_inv["work_items"]] == ["OPS-1", "PAY-1"]

        # org-beta sees strictly SECRET-1 only
        beta_sum = toolkit.get_review_summary("org-beta", "*", "2026-W06")["data"]
        assert beta_sum["projects_included"] == ["SECRET"]
        assert "sibling_projects_in_org" not in toolkit.get_review_summary("org-beta", "SECRET", "2026-W06")["data"]

    def test_fix5_cross_year_dates_and_deduplicated_markdown_note(self, tmp_path: Path) -> None:
        w1_doc = _make_jira_doc(
            org_key="acme", project_key="OPS", label="2021-W52",
            starts_at="2021-12-20T00:00:00Z", ends_at_exclusive="2021-12-25T00:00:00Z",
            review_cutoff_at="2021-12-24T23:59:59Z",
            work_items=[
                {
                    "source_id": "1", "key": "OPS-1", "title": "Multi-year stalled",
                    "item_type": "Task", "priority": "Medium", "status": "In Progress",
                    "created_at": "2015-01-20T10:00:00Z", "updated_at": "2015-01-25T10:00:00Z",
                    "planned_at_period_start": True, "history_complete": True,
                    "changes": [
                        {"field": "status", "from": "Open", "to": "In Progress", "changed_at": "2015-01-25T10:00:00Z"},
                    ],
                },
                {
                    "source_id": "2", "key": "OPS-2", "title": "Open late 2021",
                    "item_type": "Task", "priority": "Low", "status": "Open",
                    "created_at": "2021-12-22T10:00:00Z", "updated_at": "2021-12-22T10:00:00Z",
                    "planned_at_period_start": False, "history_complete": True, "changes": [],
                },
            ],
        )
        w2_doc = _make_jira_doc(
            org_key="acme", project_key="OPS", label="2022-W02",
            starts_at="2021-12-25T00:00:00Z", ends_at_exclusive="2022-01-16T00:00:00Z",
            review_cutoff_at="2022-01-15T23:59:59Z",
            work_items=[
                w1_doc["work_items"][0],
                {
                    "source_id": "2", "key": "OPS-2", "title": "Open late 2021",
                    "item_type": "Task", "priority": "Low", "status": "Done",
                    "created_at": "2021-12-22T10:00:00Z", "updated_at": "2021-12-29T10:00:00Z",
                    "resolved_at": "2021-12-29T10:00:00Z", "planned_at_period_start": False,
                    "history_complete": True,
                    "changes": [
                        {"field": "status", "from": "Open", "to": "Done", "changed_at": "2021-12-29T10:00:00Z"},
                    ],
                },
                {
                    "source_id": "3", "key": "OPS-3", "title": "Created in Dec 2021",
                    "item_type": "Task", "priority": "Low", "status": "Open",
                    "created_at": "2021-12-28T10:00:00Z", "updated_at": "2021-12-28T10:00:00Z",
                    "planned_at_period_start": False, "history_complete": True, "changes": [],
                },
            ],
        )
        # Same-year comparison keeps standard day+month without year
        same_year_doc = _make_jira_doc(
            org_key="acme", project_key="OPS", label="2022-W03",
            starts_at="2022-01-01T00:00:00Z", ends_at_exclusive="2022-02-01T00:00:00Z",
            review_cutoff_at="2022-01-31T23:59:59Z",
            work_items=[
                {
                    "source_id": "4", "key": "OPS-4", "title": "Same-year stalled",
                    "item_type": "Task", "priority": "Medium", "status": "In Progress",
                    "created_at": "2022-01-02T10:00:00Z", "updated_at": "2022-01-10T10:00:00Z",
                    "planned_at_period_start": True, "history_complete": True,
                    "changes": [
                        {"field": "status", "from": "Open", "to": "In Progress", "changed_at": "2022-01-10T10:00:00Z"},
                    ],
                }
            ],
        )

        norm_w2 = normalize_fixture(validate_fixture(w2_doc))
        stalled = evaluate_stalled_work(norm_w2.work_items[0], norm_w2)
        assert stalled is not None
        assert "on 25 January 2015, more than five complete days before the 15 January 2022 review cutoff." in stalled.deterministic_explanation  # type: ignore[union-attr]

        norm_same = normalize_fixture(validate_fixture(same_year_doc))
        stalled_same = evaluate_stalled_work(norm_same.work_items[0], norm_same)
        assert stalled_same is not None
        assert "on 10 January, more than five complete days before the 31 January review cutoff." in stalled_same.deterministic_explanation  # type: ignore[union-attr]

        note = "Unique boundary marker for deduplication verification."
        store = LocalOrbitStore(tmp_path / "store")
        res = ingest_v0_snapshot(
            store=store,
            jira_fixture_path=_write_json(tmp_path / "w2.json", w2_doc),
            prior_jira_fixture_path=_write_json(tmp_path / "w1.json", w1_doc),
            out_of_band_note=note,
        )
        assert res["markdown"].count(note) == 1
        assert "**Out-of-Band Note:**" not in res["markdown"]
        assert any(
            "29 December 2021" in d["deterministic_explanation"]
            for d in res["projection"]["changes_since_prior_review"]["work_item_deltas"]
            if d["subject_key"] == "OPS-2"
        )

        deltas_1b = evaluate_work_item_deltas(normalize_fixture(validate_fixture(w1_doc)), norm_w2)
        assert any("29 December 2021" in d["deterministic_explanation"] for d in deltas_1b if d["subject_key"] == "OPS-2")

    def test_fix6_status_category_alias_and_post_cutoff_accounting(self, tmp_path: Path) -> None:
        jira_doc = _make_jira_doc(
            org_key="acme",
            project_key="KAN",
            label="2026-W06",
            work_items=[
                {
                    "source_id": "1", "key": "KAN-1", "title": "Uses to_do alias",
                    "item_type": "Story", "priority": "High", "status": "Backlog",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-03T10:00:00Z",
                    "planned_at_period_start": True, "history_complete": True, "changes": [],
                },
                {
                    "source_id": "2", "key": "KAN-2", "title": "Unsupported bogus mapping",
                    "item_type": "Task", "priority": "Low", "status": "Mystery",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-03T10:00:00Z",
                    "planned_at_period_start": False, "history_complete": True, "changes": [],
                },
                {
                    "source_id": "3", "key": "KAN-3", "title": "Created after source_cutoff_at",
                    "item_type": "Task", "priority": "Low", "status": "Open",
                    "created_at": "2026-02-12T10:00:00Z", "updated_at": "2026-02-12T10:00:00Z",
                    "planned_at_period_start": False, "history_complete": True, "changes": [],
                },
            ],
            extra_status_mapping={"Backlog": "to_do", "Mystery": "invented_bucket"},
        )
        gh_doc = _make_gh_doc(
            fixture_id="gh-acme-kan-w06",
            cutoff="2026-02-08T23:59:59Z",
            repositories=[
                {
                    "repo_id": "acme/kan",
                    "owner": "acme",
                    "name": "kan",
                    "default_branch": "main",
                    "branches": [{"name": "main"}],
                    "pull_requests": [
                        {
                            "number": 88, "title": "KAN-1: Merge while Backlog", "state": "merged",
                            "source_branch": "feat/kan-1", "target_branch": "main",
                            "created_at": "2026-02-03T10:00:00Z", "merged_at": "2026-02-04T10:00:00Z",
                        }
                    ],
                }
            ],
        )

        store = LocalOrbitStore(tmp_path / "store")
        ingest_res = ingest_v0_snapshot(
            store=store,
            jira_fixture_path=_write_json(tmp_path / "j.json", jira_doc),
            github_fixture_path=_write_json(tmp_path / "g.json", gh_doc),
        )
        proj = ingest_res["projection"]
        # KAN-1 normalized "to_do" -> "todo" and unlocked ORBIT-XB-02 cleanly
        assert any(f["rule_id"] == "ORBIT-XB-02" and f["subject_ref"]["entity_id"] == "KAN-1" for f in proj["track_b_findings"])
        # KAN-2 bogus status_category flagged fail-closed as UNSUPPORTED_STATUS_CATEGORY & "unknown"
        assert any(c["code"] == "UNSUPPORTED_STATUS_CATEGORY" and c["subject_key"] == "KAN-2" for c in proj["limitations"]["data_quality_conditions"])
        # KAN-3 excluded as post-cutoff with explicit count & keys disclosed
        assert proj["supporting_facts"]["accepted_work_item_count"] == 2
        assert proj["supporting_facts"]["post_cutoff_excluded_count"] == 1
        assert proj["source_coverage"]["post_cutoff_excluded_count"] == 1
        assert proj["source_coverage"]["post_cutoff_excluded_keys"] == ["KAN-3"]
        assert [r["key"] for r in proj["work_items_index"]] == ["KAN-1", "KAN-2"]

        summ = OrbitV0Toolkit(store).get_review_summary("acme", "KAN", "2026-W06")["data"]
        assert summ["post_cutoff_excluded_count"] == 1
        assert summ["post_cutoff_excluded_keys"] == ["KAN-3"]

    def test_mcp_stdio_subprocess_round_trip_with_wave3a_filters(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "mcp_store"
        store = LocalOrbitStore(store_dir)
        p_doc = _make_jira_doc(
            org_key="acme", project_key="CORE", label="2026-W06",
            work_items=[
                {
                    "source_id": "1", "key": "CORE-1", "title": "Reopened item",
                    "item_type": "Bug", "priority": "High", "status": "Resolved",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-07T10:00:00Z",
                    "resolved_at": "2026-02-07T10:00:00Z", "planned_at_period_start": True, "history_complete": True,
                    "changes": [
                        {"field": "status", "from": "Resolved", "to": "Reopened", "changed_at": "2026-02-05T10:00:00Z"},
                        {"field": "status", "from": "Reopened", "to": "Resolved", "changed_at": "2026-02-07T10:00:00Z"},
                    ],
                },
            ],
        )
        ingest_v0_snapshot(store=store, jira_fixture_path=_write_json(tmp_path / "j.json", p_doc))

        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25"},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "get_review_summary",
                    "arguments": {
                        "organization_key": "acme",
                        "project_key": "*",
                        "review_label": "2026-W06",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "investigate_delivery_question",
                    "arguments": {
                        "organization_key": "acme",
                        "project_key": "*",
                        "review_label": "2026-W06",
                        "had_reopen_cycle": True,
                        "linkage_filter": "unlinked",
                    },
                },
            },
        ]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        proc = subprocess.run(
            [sys.executable, "-m", "shadow_orbit.v0_mcp_server", "--store-dir", str(store_dir)],
            input="\n".join(json.dumps(r) for r in requests) + "\n",
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        assert len(lines) == 4

        tools_list = {t["name"]: t for t in lines[1]["result"]["tools"]}
        inv_props = tools_list["investigate_delivery_question"]["inputSchema"]["properties"]
        for expected_prop in ("linkage_filter", "had_reopen_cycle", "pr_state", "has_approved_review", "has_changes_requested"):
            assert expected_prop in inv_props

        sum_data = lines[2]["result"]["structuredContent"]["data"]
        assert sum_data["projects_included"] == ["CORE"]
        assert sum_data["reopened_work_item_keys"] == ["CORE-1"]

        inv_data = lines[3]["result"]["structuredContent"]["data"]
        assert lines[3]["result"]["isError"] is False
        assert [w["key"] for w in inv_data["work_items"]] == ["CORE-1"]
        assert inv_data["filters_applied"]["linkage_filter"] == "unlinked"
        assert inv_data["filters_applied"]["had_reopen_cycle"] is True

    def test_wave3c_denominator_clarity_post_cutoff_note_and_due_date_keys(self, tmp_path: Path) -> None:
        from shadow_orbit.v0_review import POST_CUTOFF_EXCLUDED_NOTE

        jira_doc = _make_jira_doc(
            org_key="acme",
            project_key="KAN",
            label="2026-W06",
            work_items=[
                {
                    "source_id": "1", "key": "KAN-1", "title": "In window with due date",
                    "item_type": "Story", "priority": "Major", "status": "Open",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-02T10:00:00Z",
                    "due_at": "2026-02-12T00:00:00Z",
                    "planned_at_period_start": True, "history_complete": True, "changes": [],
                },
                {
                    "source_id": "2", "key": "KAN-2", "title": "In window missing due date",
                    "item_type": "Task", "priority": "Major", "status": "In Progress",
                    "created_at": "2026-02-03T10:00:00Z", "updated_at": "2026-02-04T10:00:00Z",
                    "due_at": None,
                    "planned_at_period_start": True, "history_complete": True, "changes": [],
                },
                {
                    "source_id": "3", "key": "KAN-3", "title": "Created after cutoff",
                    "item_type": "Task", "priority": "Major", "status": "Done",
                    "created_at": "2026-02-15T10:00:00Z", "updated_at": "2026-02-16T10:00:00Z",
                    "resolved_at": "2026-02-16T10:00:00Z", "due_at": "2026-02-20T00:00:00Z",
                    "planned_at_period_start": False, "history_complete": True, "changes": [],
                },
            ],
        )
        store = LocalOrbitStore(tmp_path / "store")
        ingest_res = ingest_v0_snapshot(store=store, jira_fixture_path=_write_json(tmp_path / "j.json", jira_doc))
        proj = ingest_res["projection"]
        miss_cond = next(c for c in proj["limitations"]["conditions"] if c["code"] == "MISSING_DUE_DATES")
        assert "1 of 2 accepted in-window work item(s) have no due_at timestamp" in miss_cond["message"]
        assert proj["limitations"]["post_cutoff_excluded_note"] == POST_CUTOFF_EXCLUDED_NOTE
        assert POST_CUTOFF_EXCLUDED_NOTE in ingest_res["markdown"]

        toolkit = OrbitV0Toolkit(store)
        summ = toolkit.get_review_summary(organization_key="acme", review_label="2026-W06")["data"]
        sf = summ["supporting_facts"]
        assert sf["accepted_in_window_work_item_count"] == 2
        assert sf["missing_due_date_in_window_count"] == 1
        assert sf["populated_due_date_in_window_count"] == 1
        assert not any(k.endswith("_keys") for k in sf)
        assert summ["populated_due_date_work_item_keys"] == [
            {"key": "KAN-1", "due_at": "2026-02-12T00:00:00Z"}
        ]
        assert summ["post_cutoff_excluded_count"] == 1
        assert summ["post_cutoff_excluded_keys"] == ["KAN-3"]
        assert summ["post_cutoff_excluded_note"] == POST_CUTOFF_EXCLUDED_NOTE
        assert summ["source_coverage"]["post_cutoff_excluded_note"] == POST_CUTOFF_EXCLUDED_NOTE

    def test_wave3c_default_portfolio_scope_warning_and_mcp_optional_project_key(self, tmp_path: Path) -> None:
        store_dir = tmp_path / "scope_store"
        store = LocalOrbitStore(store_dir)
        for pk, w1_status, w2_status in (("CORE", "Open", "Done"), ("OPS", "Open", "Open")):
            w1 = _make_jira_doc(
                org_key="org-a", project_key=pk, label="2026-W05",
                starts_at="2026-01-25T00:00:00Z", ends_at_exclusive="2026-02-01T00:00:00Z",
                review_cutoff_at="2026-01-31T23:59:59Z",
                work_items=[
                    {
                        "source_id": "1", "key": f"{pk}-1", "title": f"{pk} item",
                        "item_type": "Task", "priority": "Medium", "status": w1_status,
                        "created_at": "2026-01-26T10:00:00Z", "updated_at": "2026-01-26T10:00:00Z",
                        "planned_at_period_start": True, "history_complete": True, "changes": [],
                    }
                ],
            )
            w2 = _make_jira_doc(
                org_key="org-a", project_key=pk, label="2026-W06",
                work_items=[
                    {
                        "source_id": "1", "key": f"{pk}-1", "title": f"{pk} item",
                        "item_type": "Task", "priority": "Medium", "status": w2_status,
                        "created_at": "2026-01-26T10:00:00Z", "updated_at": "2026-02-05T10:00:00Z",
                        "resolved_at": "2026-02-05T10:00:00Z" if w2_status == "Done" else None,
                        "planned_at_period_start": True, "history_complete": True,
                        "changes": ([{"field": "status", "from": "Open", "to": "Done", "changed_at": "2026-02-05T10:00:00Z"}] if w2_status == "Done" else []),
                    }
                ],
            )
            ingest_v0_snapshot(store=store, jira_fixture_path=_write_json(tmp_path / f"{pk}_w1.json", w1))
            ingest_v0_snapshot(
                store=store,
                jira_fixture_path=_write_json(tmp_path / f"{pk}_w2.json", w2),
                prior_jira_fixture_path=_write_json(tmp_path / f"{pk}_w1_prior.json", w1),
            )
        beta_doc = _make_jira_doc(
            org_key="org-b", project_key="PRIV", label="2026-W06",
            work_items=[
                {
                    "source_id": "9", "key": "PRIV-1", "title": "Isolated",
                    "item_type": "Task", "priority": "Low", "status": "Open",
                    "created_at": "2026-02-01T10:00:00Z", "updated_at": "2026-02-01T10:00:00Z",
                    "planned_at_period_start": True, "history_complete": True, "changes": [],
                }
            ],
        )
        ingest_v0_snapshot(store=store, jira_fixture_path=_write_json(tmp_path / "beta.json", beta_doc))

        toolkit = OrbitV0Toolkit(store)
        # Default project_key="ALL" works without passing project_key across all 3 read tools
        def_sum = toolkit.get_review_summary(organization_key="org-a", review_label="2026-W06")["data"]
        assert def_sum["projects_included"] == ["CORE", "OPS"]
        assert "scope_warning" not in def_sum

        def_cmp = toolkit.compare_review_periods(
            organization_key="org-a", prior_review_label="2026-W05", current_review_label="2026-W06"
        )["data"]
        assert def_cmp["projects_included"] == ["CORE", "OPS"]
        assert "scope_warning" not in def_cmp

        def_inv = toolkit.investigate_delivery_question(organization_key="org-a", review_label="2026-W06")["data"]
        assert def_inv["projects_included"] == ["CORE", "OPS"]
        assert "scope_warning" not in def_inv

        # Single-project queries in multi-project org include explicit scope_warning + siblings
        for res_data in (
            toolkit.get_review_summary("org-a", "CORE", "2026-W06")["data"],
            toolkit.compare_review_periods("org-a", "CORE", "2026-W05", "2026-W06")["data"],
            toolkit.investigate_delivery_question("org-a", "CORE", "2026-W06")["data"],
        ):
            assert res_data["sibling_projects_in_org"] == ["OPS"]
            warn = res_data["scope_warning"]
            assert "Results are scoped strictly to project 'CORE' (1 of 2 projects in org 'org-a')." in warn
            assert "Other projects in this org (OPS) were NOT included; call again with project_key='ALL'" in warn
            assert "PRIV" not in warn

        # Single-project org emits neither sibling_projects_in_org nor scope_warning
        beta_sum = toolkit.get_review_summary("org-b", "PRIV", "2026-W06")["data"]
        assert "sibling_projects_in_org" not in beta_sum
        assert "scope_warning" not in beta_sum

        # Live MCP stdio tools/list & tools/call omitting project_key cleanly default to "ALL"
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "get_review_summary", "arguments": {"organization_key": "org-a", "review_label": "2026-W06"}},
            },
            {
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {"name": "investigate_delivery_question", "arguments": {"organization_key": "org-a", "review_label": "2026-W06"}},
            },
            {
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "compare_review_periods", "arguments": {"organization_key": "org-a", "prior_review_label": "2026-W05", "current_review_label": "2026-W06"}},
            },
        ]
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        proc = subprocess.run(
            [sys.executable, "-m", "shadow_orbit.v0_mcp_server", "--store-dir", str(store_dir)],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            text=True, capture_output=True, env=env, timeout=15, check=True,
        )
        replies = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
        tmap = {t["name"]: t for t in replies[1]["result"]["tools"]}
        for tname in ("get_review_summary", "compare_review_periods", "investigate_delivery_question"):
            assert "project_key" not in tmap[tname]["inputSchema"]["required"]
            assert tmap[tname]["inputSchema"]["properties"]["project_key"]["default"] == "ALL"
        for idx in (2, 3, 4):
            assert replies[idx]["result"]["isError"] is False
            assert replies[idx]["result"]["structuredContent"]["data"]["projects_included"] == ["CORE", "OPS"]

