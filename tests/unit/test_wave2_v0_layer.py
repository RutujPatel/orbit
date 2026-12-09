"""Comprehensive unit & end-to-end tests for Wave 2 V0 Review, Store, Tools & MCP."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import io
import json
from pathlib import Path
from typing import Any

import pytest

from shadow_orbit.cross_system_fusion import correlate_cross_system_evidence
from shadow_orbit.evidence_assembly import assemble_evidence_bundle
from shadow_orbit.evidence_types import (
    EntityRef,
    EvidenceBundle,
    EvidenceObservation,
    EvidenceRelationship,
    GitHubCommitState,
    GitHubPullRequestState,
    GitHubRepositoryState,
    JiraIssueState,
    ObservationContext,
    ProvenanceRef,
    SourceInstance,
    UnresolvedReference,
    serialize_evidence_bundle,
)
from shadow_orbit.github_mentions import MentionLexicalPolicy
from shadow_orbit.github_normalization import normalize_github_fixture
from shadow_orbit.github_relationships import resolve_github_relationships
from shadow_orbit.github_validation import validate_github_fixture
from shadow_orbit.jira_evidence_adapter import adapt_jira_evidence
from shadow_orbit.normalization import normalize_fixture
from shadow_orbit.types import RuleMatch
from shadow_orbit.v0_mcp_server import handle_jsonrpc_message, main as mcp_main, serve_stdio
from shadow_orbit.v0_review import (
    SourceCoverage,
    build_v0_review_projection,
    render_v0_review_markdown,
    serialize_v0_projection,
)
from shadow_orbit.v0_store import (
    IdempotencyConflictError,
    ImmutableHistoryViolationError,
    LocalOrbitStore,
    OrbitStoreError,
    SnapshotNotFoundError,
    TenantIsolationError,
)
from shadow_orbit.v0_tools import OrbitV0Toolkit, TOOL_SCHEMAS
from shadow_orbit.validation import validate_fixture


UTC = timezone.utc


def _dt(year: int, month: int, day: int, hour: int = 12) -> datetime:
    return datetime(year, month, day, hour, 0, 0, tzinfo=UTC)


def _make_jira_doc(
    *,
    org_key: str = "acme",
    team_key: str = "core-platform",
    project_key: str = "MAHOUT",
    label: str = "2026-W06",
    starts_at: str = "2026-02-02T09:00:00Z",
    ends_at_exclusive: str = "2026-02-09T00:00:00Z",
    review_cutoff_at: str = "2026-02-09T09:00:00Z",
    source_cutoff_at: str = "2026-02-09T09:00:00Z",
    work_items: list[dict[str, Any]] | None = None,
    fixture_id: str | None = None,
) -> dict[str, Any]:
    return {
        "contract_version": "shadow-jira-fixture-v1",
        "fixture_id": fixture_id or f"jira-{org_key}-{project_key}-{label}",
        "organization": {
            "external_key": org_key,
            "name": f"{org_key.title()} Corp",
        },
        "team": {
            "external_key": team_key,
            "name": f"{team_key.title()} Team",
        },
        "project": {
            "provider": "jira",
            "site_key": f"{org_key}-jira",
            "project_key": project_key,
            "name": f"{project_key} Project",
        },
        "timezone": "UTC",
        "review_period": {
            "label": label,
            "starts_at": starts_at,
            "ends_at_exclusive": ends_at_exclusive,
            "review_cutoff_at": review_cutoff_at,
            "source_cutoff_at": source_cutoff_at,
        },
        "configuration": {
            "planning_basis": {
                "key": "explicit_flag",
                "description": "Explicit review flag.",
            },
            "stalled_threshold_complete_days": 3,
            "priority_mapping": {
                "P0": "high",
                "Critical": "high",
                "Normal": "ordinary",
                "Low": "ordinary",
            },
            "status_mapping": {
                "Queued": "todo",
                "Active": "in_progress",
                "Halted": "blocked",
                "Shipped": "done",
            },
        },
        "source_completeness": {
            "source_system": "jira",
            "status": "complete",
        },
        "work_items": work_items or [],
    }


def _make_item(
    key: str,
    *,
    source_id: str | None = None,
    title: str | None = None,
    priority: str = "Critical",
    status: str = "Active",
    created_at: str = "2026-02-01T10:00:00Z",
    updated_at: str = "2026-02-08T10:00:00Z",
    resolved_at: str | None = None,
    due_at: str | None = "2026-02-12T10:00:00Z",
    planned_at_period_start: bool | None = True,
    history_complete: bool = True,
    assignee: str | None = "dev-a",
    changes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "source_id": source_id or f"id-{key}",
        "key": key,
        "title": title or f"Implement {key}",
        "item_type": "Task",
        "priority": priority,
        "status": status,
        "assignee": assignee,
        "created_at": created_at,
        "updated_at": updated_at,
        "resolved_at": resolved_at,
        "due_at": due_at,
        "planned_at_period_start": planned_at_period_start,
        "history_complete": history_complete,
        "source_status_at_period_start": "Queued",
        "changes": changes or [],
    }


# ── 1. v0_review.py: Project-Agnostic Projection & Rule Combinations ─────────


class TestV0ReviewProjection:
    @pytest.mark.parametrize("project_key", ["GG", "MAHOUT", "KAFKA"])
    def test_arbitrary_projects_and_natural_track_a_rule_combinations(self, project_key: str):
        items = [
            # {BLOCKED_HIGH_PRIORITY}
            _make_item(
                f"{project_key}-1",
                priority="P0",
                status="Halted",
                due_at="2026-02-15T10:00:00Z",
                changes=[
                    {
                        "field": "status",
                        "from": "Active",
                        "to": "Halted",
                        "changed_at": "2026-02-04T10:00:00Z",
                    }
                ],
            ),
            # {OVERDUE_HIGH_PRIORITY}
            _make_item(
                f"{project_key}-2",
                priority="Critical",
                status="Active",
                due_at="2026-02-06T10:00:00Z",
                changes=[
                    {
                        "field": "status",
                        "from": "Queued",
                        "to": "Active",
                        "changed_at": "2026-02-07T10:00:00Z",
                    }
                ],
            ),
            # {STALLED_WORK}
            _make_item(
                f"{project_key}-3",
                priority="Normal",
                status="Active",
                due_at=None,
                changes=[
                    {
                        "field": "status",
                        "from": "Queued",
                        "to": "Active",
                        "changed_at": "2026-02-03T08:00:00Z",
                    }
                ],
            ),
            # {BLOCKED_HIGH_PRIORITY, OVERDUE_HIGH_PRIORITY}
            _make_item(
                f"{project_key}-4",
                priority="P0",
                status="Halted",
                due_at="2026-02-05T10:00:00Z",
                changes=[
                    {
                        "field": "status",
                        "from": "Active",
                        "to": "Halted",
                        "changed_at": "2026-02-03T12:00:00Z",
                    }
                ],
            ),
            # {OVERDUE_HIGH_PRIORITY, STALLED_WORK}
            _make_item(
                f"{project_key}-5",
                priority="Critical",
                status="Active",
                due_at="2026-02-05T10:00:00Z",
                changes=[
                    {
                        "field": "status",
                        "from": "Queued",
                        "to": "Active",
                        "changed_at": "2026-02-03T08:00:00Z",
                    }
                ],
            ),
            # Unknown status + Incomplete history item for dynamic limitations
            _make_item(
                f"{project_key}-6",
                priority="Critical",
                status="Awaiting Signoff",
                due_at="2026-02-05T10:00:00Z",
                history_complete=False,
            ),
        ]
        doc = _make_jira_doc(project_key=project_key, work_items=items)
        val = validate_fixture(doc)
        norm = normalize_fixture(val)
        cov = SourceCoverage(
            jira_status="OBSERVED",
            github_status="NOT_REQUESTED",
            source_cutoff_at=_dt(2026, 2, 9, 9),
        )
        proj = build_v0_review_projection(
            validated_jira=val,
            normalized_jira=norm,
            source_coverage=cov,
        )

        assert proj["review"]["project_key"] == project_key
        assert proj["configuration"]["high_priority_source_values"] == ["Critical", "P0"]

        by_subj = {f["subject_key"]: set(f["rule_keys"]) for f in proj["track_a_findings"]}
        assert by_subj == {
            f"{project_key}-1": {"BLOCKED_HIGH_PRIORITY"},
            f"{project_key}-2": {"OVERDUE_HIGH_PRIORITY"},
            f"{project_key}-3": {"STALLED_WORK"},
            f"{project_key}-4": {"BLOCKED_HIGH_PRIORITY", "OVERDUE_HIGH_PRIORITY"},
            f"{project_key}-5": {"OVERDUE_HIGH_PRIORITY", "STALLED_WORK"},
        }
        assert all(
            f["finding_id"].startswith("track_a_")
            for f in proj["track_a_findings"]
        )

        # Ensure limitations are strictly data-driven (zero PLAT-* leaks)
        rendered = render_v0_review_markdown(proj)
        assert "PLAT-" not in rendered
        assert f"{project_key}-6" in rendered
        assert any(
            c["code"] == "UNKNOWN_STATUS" and c["subject_key"] == f"{project_key}-6"
            for c in proj["limitations"]["conditions"]
        )
        assert any(
            c["code"] == "INCOMPLETE_HISTORY" and c["subject_key"] == f"{project_key}-6"
            for c in proj["limitations"]["conditions"]
        )

    def test_synthetic_rule_subsets_including_blocked_stalled_and_all_three(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        items = [
            _make_item(
                "KAFKA-10",
                priority="P0",
                status="Halted",
                due_at="2026-02-05T10:00:00Z",
                changes=[
                    {
                        "field": "status",
                        "from": "Queued",
                        "to": "Halted",
                        "changed_at": "2026-02-03T10:00:00Z",
                    }
                ],
            ),
            _make_item(
                "KAFKA-11",
                priority="P0",
                status="Halted",
                due_at="2026-02-05T10:00:00Z",
                changes=[
                    {
                        "field": "status",
                        "from": "Queued",
                        "to": "Halted",
                        "changed_at": "2026-02-03T10:00:00Z",
                    }
                ],
            ),
        ]
        doc = _make_jira_doc(project_key="KAFKA", work_items=items)
        val = validate_fixture(doc)
        norm = normalize_fixture(val)

        synthetic_matches = (
            RuleMatch(
                subject_key="KAFKA-10",
                rule_key="BLOCKED_HIGH_PRIORITY",
                rule_version="1",
                observed={"priority_band": "high", "status_category": "blocked"},
                threshold={},
                calculation="blocked",
                deterministic_explanation="KAFKA-10 blocked.",
                evidence_references=({"reference": "work_item:KAFKA-10", "role": "source_work_item"},),
            ),
            RuleMatch(
                subject_key="KAFKA-10",
                rule_key="STALLED_WORK",
                rule_version="1",
                observed={"elapsed_complete_days": 5},
                threshold={},
                calculation="stalled",
                deterministic_explanation="KAFKA-10 stalled.",
                evidence_references=({"reference": "work_item:KAFKA-10", "role": "source_work_item"},),
            ),
            RuleMatch(
                subject_key="KAFKA-11",
                rule_key="BLOCKED_HIGH_PRIORITY",
                rule_version="1",
                observed={"priority_band": "high", "status_category": "blocked"},
                threshold={},
                calculation="blocked",
                deterministic_explanation="KAFKA-11 blocked.",
                evidence_references=({"reference": "work_item:KAFKA-11", "role": "source_work_item"},),
            ),
            RuleMatch(
                subject_key="KAFKA-11",
                rule_key="OVERDUE_HIGH_PRIORITY",
                rule_version="1",
                observed={"due_at": "2026-02-05T10:00:00Z"},
                threshold={},
                calculation="overdue",
                deterministic_explanation="KAFKA-11 overdue.",
                evidence_references=({"reference": "work_item:KAFKA-11", "role": "source_work_item"},),
            ),
            RuleMatch(
                subject_key="KAFKA-11",
                rule_key="STALLED_WORK",
                rule_version="1",
                observed={"elapsed_complete_days": 5},
                threshold={},
                calculation="stalled",
                deterministic_explanation="KAFKA-11 stalled.",
                evidence_references=({"reference": "work_item:KAFKA-11", "role": "source_work_item"},),
            ),
        )
        monkeypatch.setattr(
            "shadow_orbit.v0_review.evaluate_week_one_rules",
            lambda _fixture: (synthetic_matches, ()),
        )

        proj = build_v0_review_projection(
            validated_jira=val,
            normalized_jira=norm,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
        )
        by_subj = {f["subject_key"]: f for f in proj["track_a_findings"]}
        assert by_subj["KAFKA-10"]["rule_keys"] == ["BLOCKED_HIGH_PRIORITY", "STALLED_WORK"]
        assert by_subj["KAFKA-11"]["rule_keys"] == [
            "BLOCKED_HIGH_PRIORITY",
            "OVERDUE_HIGH_PRIORITY",
            "STALLED_WORK",
        ]
        assert "blocked_since" in by_subj["KAFKA-11"]["material_values"]
        assert "elapsed_complete_days" in by_subj["KAFKA-11"]["material_values"]

    def test_track_b_xb01_xb02_xb03_and_determinism(self):
        jira_doc = _make_jira_doc(
            org_key="apache",
            team_key="mahout-team",
            project_key="MAHOUT",
            label="2026-W06",
            work_items=[
                # Resolved before PR updated -> triggers XB-01 (open PR) and XB-03 (post-res commit)
                _make_item(
                    "MAHOUT-1",
                    status="Shipped",
                    created_at="2026-02-01T10:00:00Z",
                    updated_at="2026-02-04T10:00:00Z",
                    resolved_at="2026-02-04T10:00:00Z",
                ),
                # Unresolved (Active) while PR merged -> triggers XB-02
                _make_item(
                    "MAHOUT-2",
                    status="Active",
                    created_at="2026-02-01T10:00:00Z",
                    updated_at="2026-02-05T10:00:00Z",
                ),
            ],
        )
        gh_doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-mahout-w06",
            "source_instance": {"source_kind": "github", "instance_id": "gh-prod"},
            "observation_context": {
                "observation_id": "obs-gh-w06",
                "source_cutoff_at": "2026-02-09T09:00:00Z",
            },
            "repositories": [
                {
                    "repo_id": "apache/mahout",
                    "owner": "apache",
                    "name": "mahout",
                    "commits": [
                        {
                            "sha": "deadbeef1234",
                            "message": "Followup MAHOUT-1 cleanup",
                            "committed_at": "2026-02-06T12:00:00Z",
                        }
                    ],
                    "pull_requests": [
                        {
                            "number": 101,
                            "title": "Fix MAHOUT-1",
                            "state": "open",
                            "created_at": "2026-02-03T10:00:00Z",
                            "updated_at": "2026-02-07T10:00:00Z",
                        },
                        {
                            "number": 102,
                            "title": "Ship MAHOUT-2",
                            "state": "merged",
                            "created_at": "2026-02-03T10:00:00Z",
                            "updated_at": "2026-02-06T10:00:00Z",
                            "merged_at": "2026-02-06T10:00:00Z",
                        },
                        {
                            "number": 103,
                            "title": "Missing ticket MAHOUT-999",
                            "state": "open",
                            "created_at": "2026-02-04T10:00:00Z",
                        },
                    ],
                }
            ],
        }

        val_j = validate_fixture(jira_doc)
        norm_j = normalize_fixture(val_j)
        val_g = validate_github_fixture(gh_doc)
        norm_g = normalize_github_fixture(val_g)

        j_ctx, j_obs, j_qi = adapt_jira_evidence(
            norm_j,
            source_instance=SourceInstance("jira", "jira-prod"),
            observation_id="obs-jira-w06",
            fixture_id=jira_doc["fixture_id"],
            source_cutoff_at=_dt(2026, 2, 9, 9),
        )
        g_rels, g_unres = resolve_github_relationships(norm_g)
        fusion = correlate_cross_system_evidence(
            j_obs,
            norm_g,
            MentionLexicalPolicy(project_key_prefixes=frozenset({"MAHOUT"})),
        )
        bundle = assemble_evidence_bundle(
            bundle_id="bundle-mahout-w06",
            bundle_version="1.0.0",
            jira_context=j_ctx,
            jira_observations=j_obs,
            jira_quality_issues=j_qi,
            github_fixture=norm_g,
            github_structural_relationships=g_rels,
            github_structural_unresolved=g_unres,
            github_mention_relationships=fusion.declared_mentions,
            github_mention_unresolved=fusion.unresolved_references,
            cross_system_alignments=fusion.state_alignments,
        )
        fixtures_by_id = {
            jira_doc["fixture_id"]: jira_doc,
            gh_doc["fixture_id"]: gh_doc,
        }
        cov = SourceCoverage(
            jira_status="OBSERVED",
            github_status="OBSERVED",
            source_cutoff_at=_dt(2026, 2, 9, 9),
        )

        p1 = build_v0_review_projection(
            validated_jira=val_j,
            normalized_jira=norm_j,
            source_coverage=cov,
            evidence_bundle=bundle,
            fixtures_by_id=fixtures_by_id,
        )
        p2 = build_v0_review_projection(
            validated_jira=val_j,
            normalized_jira=norm_j,
            source_coverage=cov,
            evidence_bundle=bundle,
            fixtures_by_id=fixtures_by_id,
        )

        assert serialize_v0_projection(p1) == serialize_v0_projection(p2)
        assert render_v0_review_markdown(p1) == render_v0_review_markdown(p2)

        rule_ids = {f["rule_id"] for f in p1["track_b_findings"]}
        assert rule_ids == {"ORBIT-XB-01", "ORBIT-XB-02", "ORBIT-XB-03"}
        # Unresolved MAHOUT-999 PR mention goes strictly to suppressed Track B evaluations
        assert p1["limitations"]["suppressed_track_b_count"] >= 1
        assert any(
            s["sufficiency"] == "UNRESOLVED"
            for s in p1["limitations"]["suppressed_track_b_evaluations"]
        )


# ── 2. Generic Deltas (Existing-Item newly_blocked) & Multi-Week Store Continuity ──


class TestStoreImmutabilityTenantIsolationAndContinuity:
    def test_existing_item_newly_blocked_and_multiweek_commitment_carry_forward(
        self, tmp_path: Path
    ):
        store = LocalOrbitStore(tmp_path / "orbit-store")

        w1_doc = _make_jira_doc(
            org_key="gg-org",
            team_key="gg-team",
            project_key="GG",
            label="2026-W06",
            starts_at="2026-02-02T09:00:00Z",
            ends_at_exclusive="2026-02-09T00:00:00Z",
            review_cutoff_at="2026-02-09T09:00:00Z",
            source_cutoff_at="2026-02-09T09:00:00Z",
            work_items=[
                _make_item("GG-10", status="Active", created_at="2026-02-01T10:00:00Z"),
                _make_item("GG-11", status="Active", created_at="2026-02-01T10:00:00Z"),
            ],
        )
        norm_w1 = normalize_fixture(validate_fixture(w1_doc))
        proj_w1 = build_v0_review_projection(
            validated_jira=validate_fixture(w1_doc),
            normalized_jira=norm_w1,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
        )
        store.save_review_snapshot("gg-org", "GG", "2026-W06", proj_w1)

        # Record decision + 4 commitments in W1
        dec1 = store.record_decision(
            organization_key="gg-org",
            project_key="GG",
            review_label="2026-W06",
            decision_statement="Prioritize unblocking GG-10.",
            recorded_by="em-alice",
            idempotency_key="dec-w1-1",
            linked_entity_ids=["GG-10"],
        )
        c_open_overdue = store.create_commitment(
            organization_key="gg-org",
            project_key="GG",
            origin_review_label="2026-W06",
            origin_decision_id=dec1.decision_id,
            summary="Clear dependency on GG-10",
            owner="em-alice",
            due_at="2026-02-12T09:00:00Z",
            recorded_by="em-alice",
            idempotency_key="cmt-1",
            created_at="2026-02-09T10:00:00Z",
        )
        c_completed = store.create_commitment(
            organization_key="gg-org",
            project_key="GG",
            origin_review_label="2026-W06",
            summary="Publish GG-11 rollout checklist",
            owner="eng-bob",
            due_at="2026-02-20T09:00:00Z",
            recorded_by="em-alice",
            idempotency_key="cmt-2",
            created_at="2026-02-09T10:00:00Z",
        )
        c_cancelled = store.create_commitment(
            organization_key="gg-org",
            project_key="GG",
            origin_review_label="2026-W06",
            summary="Deprecated manual audit",
            owner="eng-carol",
            due_at="2026-02-25T09:00:00Z",
            recorded_by="em-alice",
            idempotency_key="cmt-3",
            created_at="2026-02-09T10:00:00Z",
        )
        c_superseded = store.create_commitment(
            organization_key="gg-org",
            project_key="GG",
            origin_review_label="2026-W06",
            summary="Temporary workaround",
            owner="eng-bob",
            due_at="2026-02-28T09:00:00Z",
            recorded_by="em-alice",
            idempotency_key="cmt-4",
            created_at="2026-02-09T10:00:00Z",
        )

        # Week 2: GG-10 (pre-existing!) becomes blocked ("Halted"); GG-11 becomes completed ("Shipped")
        w2_doc = _make_jira_doc(
            org_key="gg-org",
            team_key="gg-team",
            project_key="GG",
            label="2026-W07",
            starts_at="2026-02-09T09:00:00Z",
            ends_at_exclusive="2026-02-16T00:00:00Z",
            review_cutoff_at="2026-02-16T09:00:00Z",
            source_cutoff_at="2026-02-16T09:00:00Z",
            work_items=[
                _make_item(
                    "GG-10",
                    status="Halted",
                    created_at="2026-02-01T10:00:00Z",
                    updated_at="2026-02-11T10:00:00Z",
                    changes=[
                        {
                            "field": "status",
                            "from": "Active",
                            "to": "Halted",
                            "changed_at": "2026-02-11T10:00:00Z",
                        }
                    ],
                ),
                _make_item(
                    "GG-11",
                    status="Shipped",
                    created_at="2026-02-01T10:00:00Z",
                    updated_at="2026-02-12T15:00:00Z",
                    resolved_at="2026-02-12T15:00:00Z",
                    changes=[
                        {
                            "field": "status",
                            "from": "Active",
                            "to": "Shipped",
                            "changed_at": "2026-02-12T15:00:00Z",
                        }
                    ],
                ),
            ],
        )
        store.transition_commitment_status(
            organization_key="gg-org",
            project_key="GG",
            commitment_id=c_completed.commitment_id,
            review_label="2026-W07",
            to_status="completed",
            recorded_by="em-alice",
            idempotency_key="tr-cmt-2",
        )
        hs_w2 = store.export_prior_human_state("gg-org", "GG", "2026-W06", "2026-W07")

        val_w2 = validate_fixture(w2_doc)
        norm_w2 = normalize_fixture(val_w2)
        proj_w2 = build_v0_review_projection(
            validated_jira=val_w2,
            normalized_jira=norm_w2,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
            prior_normalized_jira=norm_w1,
            prior_human_state=hs_w2,
        )
        store.save_review_snapshot("gg-org", "GG", "2026-W07", proj_w2)

        w2_deltas = proj_w2["changes_since_prior_review"]["work_item_deltas"]
        assert any(
            d["delta_key"] == "newly_blocked" and d["subject_key"] == "GG-10"
            for d in w2_deltas
        )
        completed_delta = next(
            d
            for d in w2_deltas
            if d["delta_key"] == "became_completed" and d["subject_key"] == "GG-11"
        )
        # Actual source_status names used, never hardcoded "Done"
        assert "Shipped" in completed_delta["deterministic_explanation"]
        assert "Done" not in completed_delta["deterministic_explanation"]
        # Never hardcodes "week-two"
        assert "week-two" not in json.dumps(proj_w2)

        assert proj_w2["commitments"]["open_count"] == 3
        assert proj_w2["commitments"]["overdue_open_count"] == 1
        assert proj_w2["commitments"]["completed_count"] == 1
        carried_w2_keys = {
            c["external_key"] for c in proj_w2["commitments"]["carried_forward_items"]
        }
        assert c_open_overdue.commitment_id in carried_w2_keys

        # Week 3: transition remaining two commitments to cancelled & superseded
        store.transition_commitment_status(
            organization_key="gg-org",
            project_key="GG",
            commitment_id=c_cancelled.commitment_id,
            review_label="2026-W08",
            to_status="cancelled",
            recorded_by="em-alice",
            idempotency_key="tr-cmt-3",
        )
        store.transition_commitment_status(
            organization_key="gg-org",
            project_key="GG",
            commitment_id=c_superseded.commitment_id,
            review_label="2026-W08",
            to_status="superseded",
            recorded_by="em-alice",
            idempotency_key="tr-cmt-4",
        )
        w3_doc = _make_jira_doc(
            org_key="gg-org",
            team_key="gg-team",
            project_key="GG",
            label="2026-W08",
            starts_at="2026-02-16T09:00:00Z",
            ends_at_exclusive="2026-02-23T00:00:00Z",
            review_cutoff_at="2026-02-23T09:00:00Z",
            source_cutoff_at="2026-02-23T09:00:00Z",
            work_items=deepcopy(w2_doc["work_items"]),
        )
        hs_w3 = store.export_prior_human_state("gg-org", "GG", "2026-W07", "2026-W08")
        proj_w3 = build_v0_review_projection(
            validated_jira=validate_fixture(w3_doc),
            normalized_jira=normalize_fixture(validate_fixture(w3_doc)),
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
            prior_normalized_jira=norm_w2,
            prior_human_state=hs_w3,
            prior_prepared_commitment_keys=frozenset(
                c["external_key"] for c in proj_w2["commitments"]["items"]
            ),
        )
        c_summary = proj_w3["commitments"]
        assert c_summary["total_count"] == 4
        assert c_summary["open_count"] == 1
        assert c_summary["completed_count"] == 1
        assert c_summary["cancelled_count"] == 1
        assert c_summary["superseded_count"] == 1
        # Historical origin review preserved unmutated
        for item in c_summary["items"]:
            assert item["origin_review_label"] == "2026-W06"

    def test_immutability_and_cross_tenant_isolation(self, tmp_path: Path):
        store = LocalOrbitStore(tmp_path)
        doc_a = _make_jira_doc(org_key="org-a", project_key="MAHOUT", label="2026-W06")
        val_a = validate_fixture(doc_a)
        norm_a = normalize_fixture(val_a)
        proj_a = build_v0_review_projection(
            validated_jira=val_a,
            normalized_jira=norm_a,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
        )
        snap1 = store.save_review_snapshot("org-a", "MAHOUT", "2026-W06", proj_a)
        # Re-saving identical content is an idempotent no-op
        snap2 = store.save_review_snapshot("org-a", "MAHOUT", "2026-W06", proj_a)
        assert snap1["content_sha256"] == snap2["content_sha256"]

        # Overwriting with modified content raises ImmutableHistoryViolationError
        tampered = deepcopy(proj_a)
        tampered["fixture_id"] = "tampered-id"
        with pytest.raises(ImmutableHistoryViolationError):
            store.save_review_snapshot("org-a", "MAHOUT", "2026-W06", tampered)

        # Cross-tenant isolation: org-b cannot see or read org-a snapshot
        assert store.list_review_labels("org-b", "MAHOUT") == []
        with pytest.raises(SnapshotNotFoundError):
            store.load_review_snapshot("org-b", "MAHOUT", "2026-W06")

        # Tenant key mismatch blocked
        with pytest.raises(TenantIsolationError):
            store.save_review_snapshot("org-b", "MAHOUT", "2026-W06", proj_a)

        # Path traversal attempts blocked
        for bad in ("../org-b", "org-a/../../etc", "..", "org\\a", ""):
            with pytest.raises(TenantIsolationError):
                store.load_review_snapshot(bad, "MAHOUT", "2026-W06")
            with pytest.raises(TenantIsolationError):
                store.list_review_labels("org-a", bad)


# ── 3. v0_tools.py: All 6 Tools, Confirmation Gate & Idempotency ───────────


class TestOrbitV0Toolkit:
    def test_all_six_tools_end_to_end_and_governance_gates(self, tmp_path: Path):
        store = LocalOrbitStore(tmp_path)
        toolkit = OrbitV0Toolkit(store)

        jira_w1 = _make_jira_doc(
            org_key="org-v0",
            team_key="team-v0",
            project_key="KAFKA",
            label="2026-W06",
            work_items=[
                _make_item(
                    "KAFKA-1",
                    status="Shipped",
                    created_at="2026-02-01T10:00:00Z",
                    updated_at="2026-02-04T10:00:00Z",
                    resolved_at="2026-02-04T10:00:00Z",
                ),
                _make_item(
                    "KAFKA-2",
                    priority="Critical",
                    status="Halted",
                    due_at="2026-02-06T10:00:00Z",
                    changes=[
                        {
                            "field": "status",
                            "from": "Queued",
                            "to": "Halted",
                            "changed_at": "2026-02-03T10:00:00Z",
                        }
                    ],
                ),
            ],
        )
        gh_w1 = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-kafka-w06",
            "source_instance": {"source_kind": "github", "instance_id": "gh-1"},
            "observation_context": {
                "observation_id": "obs-gh",
                "source_cutoff_at": "2026-02-09T09:00:00Z",
            },
            "repositories": [
                {
                    "repo_id": "apache/kafka",
                    "owner": "apache",
                    "name": "kafka",
                    "pull_requests": [
                        {
                            "number": 77,
                            "title": "Fix KAFKA-1",
                            "state": "open",
                            "created_at": "2026-02-03T10:00:00Z",
                            "updated_at": "2026-02-07T10:00:00Z",
                        }
                    ],
                }
            ],
        }
        val_j1 = validate_fixture(jira_w1)
        norm_j1 = normalize_fixture(val_j1)
        val_g1 = validate_github_fixture(gh_w1)
        norm_g1 = normalize_github_fixture(val_g1)
        j_ctx, j_obs, j_qi = adapt_jira_evidence(
            norm_j1,
            source_instance=SourceInstance("jira", "jira-1"),
            observation_id="obs-jira-w06",
            fixture_id=jira_w1["fixture_id"],
            source_cutoff_at=_dt(2026, 2, 9, 9),
        )
        g_rels, g_unres = resolve_github_relationships(norm_g1)
        fusion = correlate_cross_system_evidence(
            j_obs, norm_g1, MentionLexicalPolicy(project_key_prefixes=frozenset({"KAFKA"}))
        )
        bundle = assemble_evidence_bundle(
            bundle_id="b-kafka-w06",
            bundle_version="1.0.0",
            jira_context=j_ctx,
            jira_observations=j_obs,
            jira_quality_issues=j_qi,
            github_fixture=norm_g1,
            github_structural_relationships=g_rels,
            github_structural_unresolved=g_unres,
            github_mention_relationships=fusion.declared_mentions,
            github_mention_unresolved=fusion.unresolved_references,
            cross_system_alignments=fusion.state_alignments,
        )
        fixtures_by_id = {
            jira_w1["fixture_id"]: jira_w1,
            gh_w1["fixture_id"]: gh_w1,
        }
        proj1 = build_v0_review_projection(
            validated_jira=val_j1,
            normalized_jira=norm_j1,
            source_coverage=SourceCoverage(
                jira_status="OBSERVED",
                github_status="OBSERVED",
                source_cutoff_at=_dt(2026, 2, 9, 9),
            ),
            evidence_bundle=bundle,
            fixtures_by_id=fixtures_by_id,
        )
        store.save_review_snapshot(
            "org-v0",
            "KAFKA",
            "2026-W06",
            proj1,
            evidence_bundle_dict=serialize_evidence_bundle(bundle),
            fixtures_by_id=fixtures_by_id,
        )

        # Tool 1: get_review_summary
        summary_res = toolkit.get_review_summary("org-v0", "KAFKA", "2026-W06")
        assert summary_res["ok"] is True
        assert summary_res["data"]["review"]["project_key"] == "KAFKA"
        assert len(summary_res["data"]["finding_summaries"]) >= 2

        # Tool 2: get_finding_evidence with live provenance dereferencing (Track A & Track B)
        track_a_id = proj1["track_a_findings"][0]["finding_id"]
        track_b_id = proj1["track_b_findings"][0]["finding_id"]
        ev_a = toolkit.get_finding_evidence("org-v0", "KAFKA", "2026-W06", track_a_id)
        assert ev_a["ok"] is True
        assert ev_a["data"]["live_dereference"][0]["status"] == "RESOLVED"

        ev_b = toolkit.get_finding_evidence("org-v0", "KAFKA", "2026-W06", track_b_id)
        assert ev_b["ok"] is True
        assert ev_b["data"]["track"] == "B"
        assert ev_b["data"]["live_dereference"]
        assert all(
            entry["status"] == "RESOLVED" for entry in ev_b["data"]["live_dereference"]
        )

        # Missing finding -> NOT_FOUND
        ev_missing = toolkit.get_finding_evidence("org-v0", "KAFKA", "2026-W06", "missing-id")
        assert ev_missing["ok"] is False
        assert ev_missing["error"]["code"] == "NOT_FOUND"

        # Tool 4: investigate_delivery_question (omits structural links by default; includes when enabled)
        inv_default = toolkit.investigate_delivery_question(
            "org-v0",
            "KAFKA",
            "2026-W06",
            entity_ids=["KAFKA-1", "apache/kafka/77", "apache/kafka"],
            include_unconfirmed_mentions=True,
        )
        assert inv_default["ok"] is True
        assert inv_default["data"]["filters_applied"]["include_structural_links"] is False
        rels_default = inv_default["data"]["cross_system_relationships"]
        assert rels_default["explicit_and_structural_links"] == []
        assert rels_default["structural_links_omitted_count"] >= 1
        assert len(rels_default["unconfirmed_mentions"]) >= 1
        assert any(
            ce["entity_kind"] == "github_pull_request" and ce["number"] == 77
            for ce in inv_default["data"]["code_entities"]
        )

        inv_with_mentions = toolkit.investigate_delivery_question(
            "org-v0",
            "KAFKA",
            "2026-W06",
            entity_ids=["KAFKA-1", "apache/kafka/77", "apache/kafka"],
            include_unconfirmed_mentions=True,
            include_structural_links=True,
        )
        assert inv_with_mentions["ok"] is True
        rels = inv_with_mentions["data"]["cross_system_relationships"]
        assert rels["structural_links_omitted_count"] == 0
        assert len(rels["explicit_and_structural_links"]) >= 1
        assert len(rels["unconfirmed_mentions"]) >= 1

        inv_no_mentions = toolkit.investigate_delivery_question(
            "org-v0",
            "KAFKA",
            "2026-W06",
            entity_ids=["KAFKA-1", "apache/kafka/77"],
            include_unconfirmed_mentions=False,
        )
        assert inv_no_mentions["data"]["cross_system_relationships"]["unconfirmed_mentions"] == []
        assert (
            inv_no_mentions["data"]["cross_system_relationships"][
                "unconfirmed_mentions_excluded_count"
            ]
            >= 1
        )
        assert inv_no_mentions["data"]["evidence_boundaries"]["observed_channels"] == [
            "jira",
            "github",
        ]

        # Tool 5: record_review_decision (S-005 confirmation + S-026 idempotency)
        denied_dec = toolkit.record_review_decision(
            organization_key="org-v0",
            project_key="KAFKA",
            review_label="2026-W06",
            decision_statement="Resolve KAFKA-1 PR status.",
            recorded_by="em-alice",
            confirmed_by_human=False,
            idempotency_key="tool-dec-1",
            linked_entity_ids=[track_b_id],
        )
        assert denied_dec["ok"] is False
        assert denied_dec["error"]["code"] == "CONFIRMATION_REQUIRED"

        ok_dec = toolkit.record_review_decision(
            organization_key="org-v0",
            project_key="KAFKA",
            review_label="2026-W06",
            decision_statement="Resolve KAFKA-1 PR status.",
            recorded_by="em-alice",
            confirmed_by_human=True,
            idempotency_key="tool-dec-1",
            linked_entity_ids=[track_b_id],
        )
        assert ok_dec["ok"] is True
        assert ok_dec["data"]["origin"] == "FINDING_BACKED"

        replay_dec = toolkit.record_review_decision(
            organization_key="org-v0",
            project_key="KAFKA",
            review_label="2026-W06",
            decision_statement="Resolve KAFKA-1 PR status.",
            recorded_by="em-alice",
            confirmed_by_human=True,
            idempotency_key="tool-dec-1",
            linked_entity_ids=[track_b_id],
        )
        assert replay_dec["ok"] is True
        assert replay_dec["data"]["decision_id"] == ok_dec["data"]["decision_id"]

        conflict_dec = toolkit.record_review_decision(
            organization_key="org-v0",
            project_key="KAFKA",
            review_label="2026-W06",
            decision_statement="DIFFERENT STATEMENT",
            recorded_by="em-alice",
            confirmed_by_human=True,
            idempotency_key="tool-dec-1",
            linked_entity_ids=[track_b_id],
        )
        assert conflict_dec["ok"] is False
        assert conflict_dec["error"]["code"] == "CONFLICT"

        # Tool 6: create_commitment (S-005 confirmation + validation + S-026 idempotency)
        denied_cmt = toolkit.create_commitment(
            organization_key="org-v0",
            project_key="KAFKA",
            origin_review_label="2026-W06",
            summary="Close PR #77",
            owner="eng-bob",
            due_at="2026-02-15T12:00:00Z",
            recorded_by="em-alice",
            confirmed_by_human=False,
            idempotency_key="tool-cmt-1",
        )
        assert denied_cmt["ok"] is False
        assert denied_cmt["error"]["code"] == "CONFIRMATION_REQUIRED"

        naive_due_cmt = toolkit.create_commitment(
            organization_key="org-v0",
            project_key="KAFKA",
            origin_review_label="2026-W06",
            summary="Close PR #77",
            owner="eng-bob",
            due_at="2026-02-15T12:00:00",  # missing tz
            recorded_by="em-alice",
            confirmed_by_human=True,
            idempotency_key="tool-cmt-naive",
        )
        assert naive_due_cmt["ok"] is False
        assert naive_due_cmt["error"]["code"] == "INVALID_INPUT"

        ok_cmt = toolkit.create_commitment(
            organization_key="org-v0",
            project_key="KAFKA",
            origin_review_label="2026-W06",
            summary="Close PR #77",
            owner="eng-bob",
            due_at="2026-02-15T12:00:00Z",
            recorded_by="em-alice",
            confirmed_by_human=True,
            idempotency_key="tool-cmt-1",
            origin_decision_id=ok_dec["data"]["decision_id"],
        )
        assert ok_cmt["ok"] is True

        replay_cmt = toolkit.create_commitment(
            organization_key="org-v0",
            project_key="KAFKA",
            origin_review_label="2026-W06",
            summary="Close PR #77",
            owner="eng-bob",
            due_at="2026-02-15T12:00:00Z",
            recorded_by="em-alice",
            confirmed_by_human=True,
            idempotency_key="tool-cmt-1",
            origin_decision_id=ok_dec["data"]["decision_id"],
        )
        assert replay_cmt["ok"] is True
        assert replay_cmt["data"]["commitment_id"] == ok_cmt["data"]["commitment_id"]

        conflict_cmt = toolkit.create_commitment(
            organization_key="org-v0",
            project_key="KAFKA",
            origin_review_label="2026-W06",
            summary="Changed summary",
            owner="eng-bob",
            due_at="2026-02-15T12:00:00Z",
            recorded_by="em-alice",
            confirmed_by_human=True,
            idempotency_key="tool-cmt-1",
            origin_decision_id=ok_dec["data"]["decision_id"],
        )
        assert conflict_cmt["ok"] is False
        assert conflict_cmt["error"]["code"] == "CONFLICT"

        # Save Week 2 snapshot with UNAVAILABLE GitHub & resolved KAFKA-2 + new blocked KAFKA-1
        jira_w2 = _make_jira_doc(
            org_key="org-v0",
            team_key="team-v0",
            project_key="KAFKA",
            label="2026-W07",
            starts_at="2026-02-09T09:00:00Z",
            ends_at_exclusive="2026-02-16T00:00:00Z",
            review_cutoff_at="2026-02-16T09:00:00Z",
            source_cutoff_at="2026-02-16T09:00:00Z",
            work_items=[
                _make_item(
                    "KAFKA-1",
                    priority="Critical",
                    status="Halted",
                    created_at="2026-02-01T10:00:00Z",
                    updated_at="2026-02-12T10:00:00Z",
                    changes=[
                        {
                            "field": "status",
                            "from": "Shipped",
                            "to": "Halted",
                            "changed_at": "2026-02-12T10:00:00Z",
                        }
                    ],
                ),
                _make_item(
                    "KAFKA-2",
                    priority="Critical",
                    status="Shipped",
                    resolved_at="2026-02-10T10:00:00Z",
                    changes=[
                        {
                            "field": "status",
                            "from": "Halted",
                            "to": "Shipped",
                            "changed_at": "2026-02-10T10:00:00Z",
                        }
                    ],
                ),
            ],
        )
        hs_w2 = store.export_prior_human_state("org-v0", "KAFKA", "2026-W06", "2026-W07")
        proj2 = build_v0_review_projection(
            validated_jira=validate_fixture(jira_w2),
            normalized_jira=normalize_fixture(validate_fixture(jira_w2)),
            source_coverage=SourceCoverage("OBSERVED", "UNAVAILABLE"),
            prior_normalized_jira=norm_j1,
            prior_human_state=hs_w2,
        )
        store.save_review_snapshot("org-v0", "KAFKA", "2026-W07", proj2)

        # Discloses UNAVAILABLE GitHub in investigate_delivery_question
        inv_w2 = toolkit.investigate_delivery_question("org-v0", "KAFKA", "2026-W07")
        assert inv_w2["ok"] is True
        assert inv_w2["data"]["evidence_boundaries"]["non_observed_channels"] == {
            "github": "UNAVAILABLE"
        }

        # Tool 3: compare_review_periods
        cmp_res = toolkit.compare_review_periods("org-v0", "KAFKA", "2026-W06", "2026-W07")
        assert cmp_res["ok"] is True
        assert any(
            d["delta_key"] == "newly_blocked" and d["subject_key"] == "KAFKA-1"
            for d in cmp_res["data"]["work_item_deltas"]
        )
        assert any(r["subject"] == "KAFKA-2" for r in cmp_res["data"]["resolved_findings"])
        assert any(a["subject"] == "KAFKA-1" for a in cmp_res["data"]["newly_appeared_findings"])
        assert len(cmp_res["data"]["commitment_progression"]) == 1


# ── 4. v0_mcp_server.py: JSON-RPC 2.0 & Stdio Transport ────────────────────


class TestV0McpServer:
    def test_mcp_protocol_handlers_and_stdio_loop(self, tmp_path: Path):
        store = LocalOrbitStore(tmp_path)
        doc = _make_jira_doc(org_key="mcp-org", project_key="GG", label="2026-W06")
        val = validate_fixture(doc)
        norm = normalize_fixture(val)
        proj = build_v0_review_projection(
            validated_jira=val,
            normalized_jira=norm,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
        )
        store.save_review_snapshot("mcp-org", "GG", "2026-W06", proj)
        toolkit = OrbitV0Toolkit(store)

        # initialize
        init_resp = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            toolkit,
        )
        assert init_resp is not None
        assert init_resp["result"]["serverInfo"]["name"] == "shadow-orbit-v0"

        # notification without id produces None
        assert (
            handle_jsonrpc_message(
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                toolkit,
            )
            is None
        )

        # ping
        ping_resp = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            toolkit,
        )
        assert ping_resp == {"jsonrpc": "2.0", "id": 2, "result": {}}

        # tools/list returns all 8 TOOL_SCHEMAS
        list_resp = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            toolkit,
        )
        assert list_resp is not None
        assert [t["name"] for t in list_resp["result"]["tools"]] == [
            t["name"] for t in TOOL_SCHEMAS
        ]
        assert len(list_resp["result"]["tools"]) == 8

        # tools/call success
        call_resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "get_review_summary",
                    "arguments": {
                        "organization_key": "mcp-org",
                        "project_key": "GG",
                        "review_label": "2026-W06",
                    },
                },
            },
            toolkit,
        )
        assert call_resp is not None
        assert call_resp["result"]["isError"] is False
        assert call_resp["result"]["structuredContent"]["ok"] is True

        # tools/call governed confirmation failure -> structured isError=True
        denied_call = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "record_review_decision",
                    "arguments": {
                        "organization_key": "mcp-org",
                        "project_key": "GG",
                        "review_label": "2026-W06",
                        "decision_statement": "Test",
                        "recorded_by": "em",
                        "confirmed_by_human": False,
                        "idempotency_key": "k1",
                    },
                },
            },
            toolkit,
        )
        assert denied_call is not None
        assert denied_call["result"]["isError"] is True
        assert (
            denied_call["result"]["structuredContent"]["error"]["code"]
            == "CONFIRMATION_REQUIRED"
        )

        # Invalid params (-32602) & unknown method/tool (-32601)
        bad_args = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "get_review_summary", "arguments": {"unexpected": 1}},
            },
            toolkit,
        )
        assert bad_args is not None and bad_args["error"]["code"] == -32602

        unknown_tool = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "nonexistent_tool", "arguments": {}},
            },
            toolkit,
        )
        assert unknown_tool is not None and unknown_tool["error"]["code"] == -32601

        unknown_method = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 8, "method": "resources/list"},
            toolkit,
        )
        assert unknown_method is not None and unknown_method["error"]["code"] == -32601

        # serve_stdio: valid line + notification + invalid JSON -> clean JSON-RPC lines only
        stdin_stream = io.StringIO(
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"})
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
            + "\n"
            + "{bad-json\n"
        )
        stdout_stream = io.StringIO()
        stderr_stream = io.StringIO()
        rc = serve_stdio(
            toolkit,
            stdin=stdin_stream,
            stdout=stdout_stream,
            stderr=stderr_stream,
        )
        assert rc == 0
        out_lines = [json.loads(line) for line in stdout_stream.getvalue().splitlines() if line]
        assert len(out_lines) == 2
        assert out_lines[0]["id"] == 10
        assert out_lines[1]["error"]["code"] == -32700


# ── 5. Adversarial & Hardening Coverage ────────────────────────────────────


class TestWave2AdversarialHardening:
    def test_on_disk_snapshot_tamper_detected_on_load_and_save(self, tmp_path: Path):
        store = LocalOrbitStore(tmp_path)
        doc = _make_jira_doc(org_key="sec-org", project_key="GG", label="2026-W06")
        val = validate_fixture(doc)
        norm = normalize_fixture(val)
        proj = build_v0_review_projection(
            validated_jira=val,
            normalized_jira=norm,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
        )
        store.save_review_snapshot("sec-org", "GG", "2026-W06", proj)

        snap_file = tmp_path / "orgs" / "sec-org" / "projects" / "GG" / "snapshots" / "2026-W06.json"
        tampered = json.loads(snap_file.read_text(encoding="utf-8"))
        # Mutate projection while keeping content_sha256 unchanged
        tampered["projection"]["fixture_id"] = "tampered-fixture-id"
        snap_file.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

        with pytest.raises(ImmutableHistoryViolationError, match="tamper"):
            store.load_review_snapshot("sec-org", "GG", "2026-W06")

        with pytest.raises(ImmutableHistoryViolationError, match="tamper"):
            store.save_review_snapshot("sec-org", "GG", "2026-W06", proj)

    def test_corrupted_jsonl_ledger_raises_immutability_violation_and_toolkit_integrity_error(
        self, tmp_path: Path
    ):
        store = LocalOrbitStore(tmp_path)
        toolkit = OrbitV0Toolkit(store)
        decisions_path = (
            tmp_path / "orgs" / "org-bad" / "projects" / "GG" / "ledger" / "decisions.jsonl"
        )
        decisions_path.parent.mkdir(parents=True, exist_ok=True)

        # 1. Truncated JSON line
        decisions_path.write_text('{"decision_id": "dec_1"\n', encoding="utf-8")
        with pytest.raises(ImmutableHistoryViolationError, match="Corrupted JSONL"):
            store.list_decisions("org-bad", "GG")

        res = toolkit.record_review_decision(
            organization_key="org-bad",
            project_key="GG",
            review_label="2026-W06",
            decision_statement="Proceed",
            recorded_by="em",
            confirmed_by_human=True,
            idempotency_key="dec-k1",
        )
        assert res["ok"] is False
        assert res["error"]["code"] == "INTEGRITY_ERROR"

        # 2. Non-dict JSON array line
        decisions_path.write_text("[1, 2, 3]\n", encoding="utf-8")
        with pytest.raises(ImmutableHistoryViolationError, match="Malformed non-object JSONL"):
            store.list_decisions("org-bad", "GG")

    def test_truthy_non_bool_confirmation_and_bare_string_validation_and_origin_idempotency(
        self, tmp_path: Path
    ):
        store = LocalOrbitStore(tmp_path)
        toolkit = OrbitV0Toolkit(store)

        # Truthy non-boolean confirmation values rejected strictly (S-005)
        for truthy_val in ("true", 1, ["yes"], {"confirmed": True}):
            res_dec = toolkit.record_review_decision(
                organization_key="org-sec",
                project_key="GG",
                review_label="2026-W06",
                decision_statement="Ship release",
                recorded_by="em",
                confirmed_by_human=truthy_val,  # type: ignore[arg-type]
                idempotency_key="k-truthy-dec",
            )
            assert res_dec["ok"] is False
            assert res_dec["error"]["code"] == "CONFIRMATION_REQUIRED"

            res_cmt = toolkit.create_commitment(
                organization_key="org-sec",
                project_key="GG",
                origin_review_label="2026-W06",
                summary="Follow up",
                owner="em",
                due_at="2026-02-15T12:00:00Z",
                recorded_by="em",
                confirmed_by_human=truthy_val,  # type: ignore[arg-type]
                idempotency_key="k-truthy-cmt",
            )
            assert res_cmt["ok"] is False
            assert res_cmt["error"]["code"] == "CONFIRMATION_REQUIRED"

        # Bare string or non-string elements in linked_entity_ids rejected cleanly
        with pytest.raises(OrbitStoreError, match="list or tuple of strings"):
            store.record_decision(
                organization_key="org-sec",
                project_key="GG",
                review_label="2026-W06",
                decision_statement="Fix GG-10",
                recorded_by="em",
                idempotency_key="k-bare-str",
                linked_entity_ids="GG-10",  # type: ignore[arg-type]
            )

        res_bare = toolkit.record_review_decision(
            organization_key="org-sec",
            project_key="GG",
            review_label="2026-W06",
            decision_statement="Fix GG-10",
            recorded_by="em",
            confirmed_by_human=True,
            idempotency_key="k-bare-str",
            linked_entity_ids="GG-10",  # type: ignore[arg-type]
        )
        assert res_bare["ok"] is False
        assert res_bare["error"]["code"] == "INVALID_INPUT"

        # Invalid element types in investigate_delivery_question filters
        doc = _make_jira_doc(
            org_key="org-sec",
            project_key="GG",
            label="2026-W06",
            work_items=[_make_item("GG-10", priority="P0", status="Halted")],
        )
        val = validate_fixture(doc)
        norm = normalize_fixture(val)
        proj = build_v0_review_projection(
            validated_jira=val,
            normalized_jira=norm,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
        )
        assert (
            toolkit.investigate_delivery_question(
                "org-sec", "GG", "2026-W06", entity_ids=[123]  # type: ignore[list-item]
            )["error"]["code"]
            in {"NOT_FOUND", "INVALID_INPUT"}
        )

        # origin=None retry remains idempotent even if snapshot is saved between retries
        dec_before_snap = store.record_decision(
            organization_key="org-sec",
            project_key="GG",
            review_label="2026-W06",
            decision_statement="Unblock GG-10",
            recorded_by="em",
            idempotency_key="k-origin-retry",
            linked_entity_ids=["GG-10"],
        )
        assert dec_before_snap.origin == "MANUAL"
        store.save_review_snapshot("org-sec", "GG", "2026-W06", proj)
        dec_after_snap = store.record_decision(
            organization_key="org-sec",
            project_key="GG",
            review_label="2026-W06",
            decision_statement="Unblock GG-10",
            recorded_by="em",
            idempotency_key="k-origin-retry",
            linked_entity_ids=["GG-10"],
        )
        assert dec_after_snap.decision_id == dec_before_snap.decision_id

        assert (
            toolkit.investigate_delivery_question(
                "org-sec", "GG", "2026-W06", entity_ids=[123]  # type: ignore[list-item]
            )["error"]["code"]
            == "INVALID_INPUT"
        )
        assert (
            toolkit.investigate_delivery_question(
                "org-sec", "GG", "2026-W06", status_categories=[{"bad": 1}]  # type: ignore[list-item]
            )["error"]["code"]
            == "INVALID_INPUT"
        )

    def test_future_period_isolation_in_export_prior_human_state(self, tmp_path: Path):
        store = LocalOrbitStore(tmp_path)
        for label, cutoff in (
            ("2026-W06", "2026-02-09T09:00:00Z"),
            ("2026-W07", "2026-02-16T09:00:00Z"),
            ("2026-W08", "2026-02-23T09:00:00Z"),
        ):
            doc = _make_jira_doc(
                org_key="fut-org",
                project_key="MAHOUT",
                label=label,
                ends_at_exclusive=cutoff,
                review_cutoff_at=cutoff,
                source_cutoff_at=cutoff,
            )
            val = validate_fixture(doc)
            norm = normalize_fixture(val)
            proj = build_v0_review_projection(
                validated_jira=val,
                normalized_jira=norm,
                source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
            )
            store.save_review_snapshot("fut-org", "MAHOUT", label, proj)

        c_w6 = store.create_commitment(
            organization_key="fut-org",
            project_key="MAHOUT",
            origin_review_label="2026-W06",
            summary="W6 commitment",
            owner="alice",
            due_at="2026-02-14T10:00:00Z",
            recorded_by="em",
            idempotency_key="w6-c",
            created_at="2026-02-09T10:00:00Z",
        )
        c_w8 = store.create_commitment(
            organization_key="fut-org",
            project_key="MAHOUT",
            origin_review_label="2026-W08",
            summary="W8 future commitment",
            owner="bob",
            due_at="2026-02-28T10:00:00Z",
            recorded_by="em",
            idempotency_key="w8-c",
            created_at="2026-02-23T10:00:00Z",
        )
        # Transition c_w6 during W8
        store.transition_commitment_status(
            organization_key="fut-org",
            project_key="MAHOUT",
            commitment_id=c_w6.commitment_id,
            review_label="2026-W08",
            to_status="completed",
            recorded_by="em",
            idempotency_key="tr-w8-c6",
            recorded_at="2026-02-23T11:00:00Z",
        )

        hs_w7 = store.export_prior_human_state("fut-org", "MAHOUT", "2026-W06", "2026-W07")
        exported_keys = {c.external_key for c in hs_w7.commitments}
        assert exported_keys == {c_w6.commitment_id}
        assert c_w8.commitment_id not in exported_keys
        # W8 completion must NOT leak backward into W7 preparation
        assert hs_w7.commitments[0].status_at_prior_review_completion == "open"
        assert hs_w7.commitments[0].status_at_current_preparation == "open"

        # Exporting W7 -> W8 picks up both W6 & W8? Wait: origin W8 excluded for W8 prep, W6 shows W8 completion
        hs_w8 = store.export_prior_human_state("fut-org", "MAHOUT", "2026-W07", "2026-W08")
        assert [c.status_at_current_preparation for c in hs_w8.commitments] == ["completed"]

    def test_multi_instance_compare_review_periods_does_not_collapse_shared_entity_id(
        self, tmp_path: Path
    ):
        store = LocalOrbitStore(tmp_path)
        toolkit = OrbitV0Toolkit(store)

        def _snap_with_two_instances(label: str, *, include_second: bool) -> dict[str, Any]:
            doc = _make_jira_doc(org_key="acme-org", project_key="CORE", label=label)
            val = validate_fixture(doc)
            norm = normalize_fixture(val)
            proj = build_v0_review_projection(
                validated_jira=val,
                normalized_jira=norm,
                source_coverage=SourceCoverage("OBSERVED", "OBSERVED"),
            )
            f_site_a = {
                "finding_id": f"tb-a-{label}",
                "track": "B",
                "rule_id": "ORBIT-XB-01",
                "rule_version": "1.0.0",
                "subject_ref": {
                    "source_instance": {"source_kind": "jira", "instance_id": "site-a"},
                    "entity_kind": "jira_issue",
                    "entity_id": "CORE-1",
                },
                "corroborating_refs": [
                    {
                        "source_instance": {"source_kind": "github", "instance_id": "gh-1"},
                        "entity_kind": "github_pull_request",
                        "entity_id": "acme/service/1",
                    }
                ],
                "disposition": "TRIGGERED",
                "sufficiency": "PROVEN",
                "deterministic_explanation": "Site A finding.",
                "observed_facts": {},
                "provenance_refs": [],
            }
            f_site_b = {
                "finding_id": f"tb-b-{label}",
                "track": "B",
                "rule_id": "ORBIT-XB-01",
                "rule_version": "1.0.0",
                "subject_ref": {
                    "source_instance": {"source_kind": "jira", "instance_id": "site-b"},
                    "entity_kind": "jira_issue",
                    "entity_id": "CORE-1",
                },
                "corroborating_refs": [
                    {
                        "source_instance": {"source_kind": "github", "instance_id": "gh-1"},
                        "entity_kind": "github_pull_request",
                        "entity_id": "acme/service/1",
                    }
                ],
                "disposition": "TRIGGERED",
                "sufficiency": "PROVEN",
                "deterministic_explanation": "Site B finding.",
                "observed_facts": {},
                "provenance_refs": [],
            }
            proj["track_b_findings"] = [f_site_a, f_site_b] if include_second else [f_site_a]
            return proj

        store.save_review_snapshot(
            "acme-org", "CORE", "2026-W06", _snap_with_two_instances("2026-W06", include_second=True)
        )
        store.save_review_snapshot(
            "acme-org", "CORE", "2026-W07", _snap_with_two_instances("2026-W07", include_second=False)
        )

        cmp_res = toolkit.compare_review_periods("acme-org", "CORE", "2026-W06", "2026-W07")
        assert cmp_res["ok"] is True
        assert len(cmp_res["data"]["persisting_findings"]) == 1
        assert cmp_res["data"]["resolved_findings"] == []
        missing, = cmp_res["data"]["unable_to_reassess_findings"]
        assert missing["subject_ref"]["source_instance"]["instance_id"] == "site-b"
        assert missing["reason"] == "subject_not_observed"

    def test_non_adjacent_compare_review_periods_fallback_detects_due_date_and_overdue(
        self, tmp_path: Path
    ):
        store = LocalOrbitStore(tmp_path)
        toolkit = OrbitV0Toolkit(store)

        w6_doc = _make_jira_doc(
            org_key="cmp-org",
            project_key="KAFKA",
            label="2026-W06",
            starts_at="2026-02-02T09:00:00Z",
            ends_at_exclusive="2026-02-09T00:00:00Z",
            review_cutoff_at="2026-02-09T09:00:00Z",
            source_cutoff_at="2026-02-09T09:00:00Z",
            work_items=[
                _make_item("KAFKA-10", status="Active", due_at="2026-02-20T10:00:00Z"),
                _make_item("KAFKA-11", status="Active", due_at="2026-02-18T10:00:00Z"),
            ],
        )
        w8_doc = _make_jira_doc(
            org_key="cmp-org",
            project_key="KAFKA",
            label="2026-W08",
            starts_at="2026-02-16T09:00:00Z",
            ends_at_exclusive="2026-02-23T00:00:00Z",
            review_cutoff_at="2026-02-23T09:00:00Z",
            source_cutoff_at="2026-02-23T09:00:00Z",
            work_items=[
                # KAFKA-10 due date shifted AND now overdue relative to W8 cutoff
                _make_item("KAFKA-10", status="Active", due_at="2026-02-21T10:00:00Z"),
                # KAFKA-11 kept same due date 2026-02-18, now overdue relative to W8 cutoff
                _make_item("KAFKA-11", status="Active", due_at="2026-02-18T10:00:00Z"),
            ],
        )
        for lbl, d in (("2026-W06", w6_doc), ("2026-W08", w8_doc)):
            val = validate_fixture(d)
            norm = normalize_fixture(val)
            proj = build_v0_review_projection(
                validated_jira=val,
                normalized_jira=norm,
                source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
            )
            store.save_review_snapshot("cmp-org", "KAFKA", lbl, proj)

        cmp_res = toolkit.compare_review_periods("cmp-org", "KAFKA", "2026-W06", "2026-W08")
        assert cmp_res["ok"] is True
        assert cmp_res["data"]["comparison_mode"] == "snapshot_index_fallback"
        delta_pairs = {(d["delta_key"], d["subject_key"]) for d in cmp_res["data"]["work_item_deltas"]}
        assert ("due_date_changed", "KAFKA-10") in delta_pairs
        assert ("newly_overdue", "KAFKA-10") in delta_pairs
        assert ("newly_overdue", "KAFKA-11") in delta_pairs

    def test_markdown_unknown_priority_invalid_timestamp_and_max_repeated_transitions(self):
        w1_doc = _make_jira_doc(
            project_key="MAHOUT",
            label="2026-W06",
            work_items=[
                _make_item("MAHOUT-50", priority="Critical", status="Shipped", due_at="2026-02-12T10:00:00Z"),
            ],
        )
        w2_doc = _make_jira_doc(
            project_key="MAHOUT",
            label="2026-W07",
            starts_at="2026-02-09T09:00:00Z",
            ends_at_exclusive="2026-02-16T00:00:00Z",
            review_cutoff_at="2026-02-16T09:00:00Z",
            source_cutoff_at="2026-02-16T09:00:00Z",
            work_items=[
                # Repeated blocked and due_at transitions: max timestamps must win, done -> blocked detected
                _make_item(
                    "MAHOUT-50",
                    priority="UnmappedUrgency",
                    status="Halted",
                    due_at="invalid-date",
                    changes=[
                        {
                            "field": "status",
                            "from": "Shipped",
                            "to": "Halted",
                            "changed_at": "2026-02-10T10:00:00Z",
                        },
                        {
                            "field": "status",
                            "from": "Active",
                            "to": "Halted",
                            "changed_at": "2026-02-14T15:00:00Z",
                        },
                        {
                            "field": "due_at",
                            "from": "2026-02-12T10:00:00Z",
                            "to": "2026-02-13T10:00:00Z",
                            "changed_at": "2026-02-10T12:00:00Z",
                        },
                        {
                            "field": "due_at",
                            "from": "2026-02-13T10:00:00Z",
                            "to": None,
                            "changed_at": "2026-02-14T16:00:00Z",
                        },
                    ],
                )
            ],
        )
        norm_w1 = normalize_fixture(validate_fixture(w1_doc))
        val_w2 = validate_fixture(w2_doc)
        norm_w2 = normalize_fixture(val_w2)
        proj_w2 = build_v0_review_projection(
            validated_jira=val_w2,
            normalized_jira=norm_w2,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
            prior_normalized_jira=norm_w1,
        )

        deltas = proj_w2["changes_since_prior_review"]["work_item_deltas"]
        blocked = next(d for d in deltas if d["delta_key"] == "newly_blocked")
        assert blocked["current_values"]["blocked_since"] == "2026-02-14T15:00:00Z"
        due_delta = next(d for d in deltas if d["delta_key"] == "due_date_changed")
        assert "change:MAHOUT-50:due_at:2026-02-14T16:00:00Z" in due_delta["evidence_references"]

        md = render_v0_review_markdown(proj_w2)
        assert "UNKNOWN_PRIORITY" in md
        assert "INVALID_OPTIONAL_TIMESTAMP" in md

    def test_mcp_32603_resilience_and_error_redaction_and_main_oserror(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ):
        store = LocalOrbitStore(tmp_path)
        toolkit = OrbitV0Toolkit(store)

        # Inject unexpected RuntimeError into get_review_summary -> MCP returns -32603 cleanly without crashing
        secret_detail = "/secret/internal/path/boom"
        def _boom(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError(secret_detail)

        monkeypatch.setattr(toolkit, "get_review_summary", _boom)

        stdin_stream = io.StringIO(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {
                        "name": "get_review_summary",
                        "arguments": {
                            "organization_key": "o",
                            "project_key": "p",
                            "review_label": "r",
                        },
                    },
                }
            )
            + "\n"
            + json.dumps({"jsonrpc": "2.0", "id": 100, "method": "ping"})
            + "\n"
        )
        stdout_stream = io.StringIO()
        rc = serve_stdio(toolkit, stdin=stdin_stream, stdout=stdout_stream)
        assert rc == 0
        replies = [json.loads(line) for line in stdout_stream.getvalue().splitlines() if line]
        assert len(replies) == 2
        assert replies[0]["id"] == 99
        assert replies[0]["error"]["code"] == -32603
        assert secret_detail not in json.dumps(replies[0])
        assert replies[1] == {"jsonrpc": "2.0", "id": 100, "result": {}}

        # _map_store_error also never leaks raw RuntimeError string
        mapped = toolkit._map_store_error(RuntimeError(secret_detail))
        assert mapped["error"]["code"] == "INTERNAL_ERROR"
        assert secret_detail not in json.dumps(mapped)

        # main() handles invalid/non-directory store_dir OSError gracefully -> exit code 2
        bad_store_path = tmp_path / "not_a_dir.txt"
        bad_store_path.write_text("file", encoding="utf-8")
        exit_rc = mcp_main(["--store-dir", str(bad_store_path)])
        captured = capsys.readouterr()
        assert exit_rc == 2
        assert captured.out == ""
        assert "Error" in captured.err

    def test_unresolved_reference_rejects_invalid_kind_and_compact_code_entities(
        self, tmp_path: Path
    ):
        gh_src = SourceInstance("github", "gh-1")
        pr_ref = EntityRef(gh_src, "github_pull_request", "acme/app/42")
        with pytest.raises(ValueError, match="Unknown relationship kind"):
            UnresolvedReference(
                source_ref=pr_ref,
                source_observation_id="obs-gh",
                target_entity_kind="jira_issue",
                target_identifier="APP-1",
                relationship_kind="candidate_ancestor_commit",  # type: ignore[arg-type]
                reason="invalid kind test",
                provenance_refs=(ProvenanceRef(gh_src, "obs-gh"),),
            )

        jira_doc = _make_jira_doc(
            org_key="acme",
            team_key="core",
            project_key="APP",
            label="2026-W06",
            starts_at="2026-02-02T09:00:00Z",
            ends_at_exclusive="2026-02-09T00:00:00Z",
            review_cutoff_at="2026-02-09T09:00:00Z",
            source_cutoff_at="2026-02-09T09:00:00Z",
            work_items=[
                _make_item("APP-1", status="Active", created_at="2026-02-01T10:00:00Z"),
            ],
        )
        gh_doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-acme-w06",
            "source_instance": {"source_kind": "github", "instance_id": "gh-1"},
            "observation_context": {
                "observation_id": "obs-gh",
                "source_cutoff_at": "2026-02-09T09:00:00Z",
            },
            "repositories": [
                {
                    "repo_id": "acme/app",
                    "owner": "acme",
                    "name": "app",
                    "default_branch": "develop",
                    "branches": [{"name": "develop"}, {"name": "feature/app-1"}],
                    "commits": [
                        {
                            "sha": "abc123def456",
                            "message": "Implement APP-1 hook",
                            "author_login": "dev-alice",
                            "committed_at": "2026-02-05T11:00:00Z",
                        }
                    ],
                    "pull_requests": [
                        {
                            "number": 42,
                            "title": "Promotion to staging",
                            "state": "merged",
                            "author_login": "dev-alice",
                            "source_branch": "feature/app-1",
                            "target_branch": "develop",
                            "created_at": "2026-02-05T10:00:00Z",
                            "merged_at": "2026-02-06T10:00:00Z",
                        }
                    ],
                }
            ],
        }

        val_j = validate_fixture(jira_doc)
        norm_j = normalize_fixture(val_j)
        val_g = validate_github_fixture(gh_doc)
        norm_g = normalize_github_fixture(val_g)
        j_ctx, j_obs, j_qi = adapt_jira_evidence(
            norm_j,
            source_instance=SourceInstance("jira", "jira-prod"),
            observation_id="obs-jira",
            fixture_id=jira_doc["fixture_id"],
            source_cutoff_at=_dt(2026, 2, 9, 9),
        )
        g_rels, g_unres = resolve_github_relationships(norm_g)
        fusion = correlate_cross_system_evidence(
            j_obs, norm_g, MentionLexicalPolicy(project_key_prefixes=frozenset({"APP"}))
        )
        bundle = assemble_evidence_bundle(
            bundle_id="b-acme-w06",
            bundle_version="1.0.0",
            jira_context=j_ctx,
            jira_observations=j_obs,
            jira_quality_issues=j_qi,
            github_fixture=norm_g,
            github_structural_relationships=g_rels,
            github_structural_unresolved=g_unres,
            github_mention_relationships=fusion.declared_mentions,
            github_mention_unresolved=fusion.unresolved_references,
            cross_system_alignments=fusion.state_alignments,
        )
        fixtures_by_id = {
            jira_doc["fixture_id"]: jira_doc,
            gh_doc["fixture_id"]: gh_doc,
        }
        proj = build_v0_review_projection(
            validated_jira=val_j,
            normalized_jira=norm_j,
            source_coverage=SourceCoverage(
                jira_status="OBSERVED",
                github_status="OBSERVED",
                source_cutoff_at=_dt(2026, 2, 9, 9),
            ),
            evidence_bundle=bundle,
            fixtures_by_id=fixtures_by_id,
        )
        store = LocalOrbitStore(tmp_path)
        store.save_review_snapshot(
            "acme",
            "APP",
            "2026-W06",
            proj,
            evidence_bundle_dict=serialize_evidence_bundle(bundle),
            fixtures_by_id=fixtures_by_id,
        )
        toolkit = OrbitV0Toolkit(store)

        # Default mode: omits commits/branches on unfiltered broad scan & omits structural links
        res_compact = toolkit.investigate_delivery_question("acme", "APP", "2026-W06")
        assert res_compact["ok"] is True
        data_compact = res_compact["data"]
        assert data_compact["filters_applied"]["include_structural_links"] is False
        assert data_compact["filters_applied"]["limit"] == 20
        assert data_compact["cross_system_relationships"]["explicit_and_structural_links"] == []
        assert data_compact["cross_system_relationships"]["structural_links_omitted_count"] >= 3
        assert data_compact["code_entities_omitted_by_kind_filter_count"] >= 3
        assert data_compact["pagination"]["limit"] == 20
        assert data_compact["pagination"]["truncated"] is False

        kinds = {c["entity_kind"] for c in data_compact["code_entities"]}
        assert kinds == {"github_pull_request"}
        for ce in data_compact["code_entities"]:
            assert "source_instance" not in ce
            assert "provenance_refs" not in ce

        # Summary includes deterministic breakdowns and code entity counts
        summary_res = toolkit.get_review_summary("acme", "APP", "2026-W06")
        assert summary_res["ok"] is True
        assert summary_res["data"]["work_item_breakdowns"] == {
            "by_status": {"Active": 1},
            "by_status_category": {"in_progress": 1},
            "by_priority": {"Critical": 1},
            "by_priority_band": {"high": 1},
        }
        assert summary_res["data"]["code_entity_counts"] == {
            "pull_requests_total": 1,
            "pull_requests_open": 0,
            "pull_requests_merged": 1,
            "pull_requests_closed_unmerged": 0,
            "commits_total": 1,
            "branches_total": 2,
        }
        assert summary_res["data"]["pull_request_summaries"] == [
            {
                "number": 42,
                "state": "merged",
                "source_branch": "feature/app-1",
                "target_branch": "develop",
                "title": "Promotion to staging",
            }
        ]
        assert summary_res["data"]["pull_requests_truncated"] is False
        assert isinstance(summary_res["data"]["unresolved_reference_summary"], list)
        assert summary_res["data"]["work_item_digest"] == [
            {
                "key": "APP-1",
                "priority": "Critical",
                "status": "Active",
                "due_at": "2026-02-12T10:00:00Z",
            }
        ]
        assert summary_res["data"]["work_item_digest_total"] == 1
        assert summary_res["data"]["work_item_digest_truncated"] is False
        assert isinstance(summary_res["data"]["suppressed_track_b_summaries"], list)
        sf = summary_res["data"]["supporting_facts"]
        assert "missing_due_date_count" in sf
        assert not any(k.endswith("_keys") for k in sf)

        # Same-tenant review-label discovery on NOT_FOUND (never leaks other tenants)
        other_store_proj = build_v0_review_projection(
            validated_jira=val_j,
            normalized_jira=norm_j,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
        )
        other_doc = _make_jira_doc(
            org_key="other-tenant",
            team_key="t",
            project_key="APP",
            label="2026-W99-SECRET",
            starts_at="2026-02-02T09:00:00Z",
            ends_at_exclusive="2026-02-09T00:00:00Z",
            review_cutoff_at="2026-02-09T09:00:00Z",
            source_cutoff_at="2026-02-09T09:00:00Z",
            work_items=[
                _make_item("APP-99", status="Active", created_at="2026-02-01T10:00:00Z"),
            ],
        )
        other_val = validate_fixture(other_doc)
        other_proj = build_v0_review_projection(
            validated_jira=other_val,
            normalized_jira=normalize_fixture(other_val),
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED"),
        )
        store.save_review_snapshot("other-tenant", "APP", "2026-W99-SECRET", other_proj)

        nf_res = toolkit.get_review_summary("acme", "APP", "T2")
        assert nf_res["ok"] is False
        assert nf_res["error"]["code"] == "NOT_FOUND"
        assert "2026-W06" in nf_res["error"]["message"]
        assert "2026-W99-SECRET" not in nf_res["error"]["message"]

        # Invalid code_entity_kinds (e.g. "jira_issue") rejected cleanly with hint
        bad_kind_res = toolkit.investigate_delivery_question(
            "acme", "APP", "2026-W06", code_entity_kinds=["jira_issue"]
        )
        assert bad_kind_res["ok"] is False
        assert bad_kind_res["error"]["code"] == "INVALID_INPUT"
        assert "jira_issue" in bad_kind_res["error"]["message"]
        assert "github_pull_request" in bad_kind_res["error"]["message"]
        assert "work_items" in bad_kind_res["error"]["message"]

        # Explicit code_entity_kinds and text_query surface commits cleanly
        commits_by_kind = toolkit.investigate_delivery_question(
            "acme", "APP", "2026-W06", code_entity_kinds=["github_commit"]
        )
        assert [c["sha"] for c in commits_by_kind["data"]["code_entities"]] == ["abc123def456"]

        commit_by_text = toolkit.investigate_delivery_question(
            "acme", "APP", "2026-W06", text_query="Implement APP-1"
        )
        assert [c["sha"] for c in commit_by_text["data"]["code_entities"]] == ["abc123def456"]

        # Filter code_entities by bare PR number, SHA, or branch name
        pr_only = toolkit.investigate_delivery_question(
            "acme", "APP", "2026-W06", entity_ids=["42"]
        )
        assert [c["entity_id"] for c in pr_only["data"]["code_entities"]] == ["acme/app/42"]
        assert pr_only["data"]["code_entities"][0]["target_branch"] == "develop"

        sha_only = toolkit.investigate_delivery_question(
            "acme", "APP", "2026-W06", entity_ids=["abc123def456"]
        )
        assert [c["sha"] for c in sha_only["data"]["code_entities"]] == ["abc123def456"]

        branch_only = toolkit.investigate_delivery_question(
            "acme", "APP", "2026-W06", entity_ids=["feature/app-1"]
        )
        assert [c["name"] for c in branch_only["data"]["code_entities"]] == ["feature/app-1"]

        # Pagination limit enforcement & invalid limit validation
        all_kinds = toolkit.investigate_delivery_question(
            "acme",
            "APP",
            "2026-W06",
            code_entity_kinds=["github_pull_request", "github_commit", "github_branch"],
            limit=1,
        )
        assert len(all_kinds["data"]["code_entities"]) == 1
        assert all_kinds["data"]["pagination"]["limit"] == 1
        assert all_kinds["data"]["pagination"]["totals"]["code_entities"] == 4
        assert all_kinds["data"]["pagination"]["truncated"] is True

        for bad_limit in (0, -1, 101, True):
            bad_lim_res = toolkit.investigate_delivery_question(
                "acme", "APP", "2026-W06", limit=bad_limit  # type: ignore[arg-type]
            )
            assert bad_lim_res["ok"] is False
            assert bad_lim_res["error"]["code"] == "INVALID_INPUT"

        # Default mode omits heavy provenance_refs/observed_facts (progressive retrieval);
        # opt-in include_structural_links=True & include_provenance=True return full details
        assert all(
            "provenance_refs" not in rel
            for rel in data_compact["cross_system_relationships"]["unconfirmed_mentions"]
        )
        res_full = toolkit.investigate_delivery_question(
            "acme",
            "APP",
            "2026-W06",
            include_structural_links=True,
            include_provenance=True,
        )
        assert res_full["data"]["filters_applied"]["include_provenance"] is True
        assert res_full["data"]["cross_system_relationships"]["structural_links_omitted_count"] == 0
        assert len(res_full["data"]["cross_system_relationships"]["explicit_and_structural_links"]) >= 3
        assert all(
            "provenance_refs" in rel
            for rel in res_full["data"]["cross_system_relationships"]["explicit_and_structural_links"]
        )

        # Non-boolean include_structural_links / include_provenance rejected cleanly
        bad_flag = toolkit.investigate_delivery_question(
            "acme", "APP", "2026-W06", include_structural_links="yes"  # type: ignore[arg-type]
        )
        assert bad_flag["ok"] is False
        assert bad_flag["error"]["code"] == "INVALID_INPUT"
        bad_prov = toolkit.investigate_delivery_question(
            "acme", "APP", "2026-W06", include_provenance="yes"  # type: ignore[arg-type]
        )
        assert bad_prov["ok"] is False
        assert bad_prov["error"]["code"] == "INVALID_INPUT"

    def test_pr_review_state_counts_and_github_review_kind(self, tmp_path: Path) -> None:
        """PR summaries/entities surface deterministic review_state_counts; github_review kind queries cleanly."""
        jira_doc = _make_jira_doc(
            org_key="acme",
            project_key="REV",
            label="2026-W07",
            work_items=[
                _make_item("REV-1", status="In Progress", created_at="2026-02-01T10:00:00Z"),
            ],
        )
        gh_doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-acme-rev-w07",
            "source_instance": {"source_kind": "github", "instance_id": "github-prod"},
            "observation_context": {
                "observation_id": "obs-gh-rev",
                "source_cutoff_at": "2026-02-09T09:00:00Z",
            },
            "repositories": [
                {
                    "repo_id": "acme/rev",
                    "owner": "acme",
                    "name": "rev",
                    "default_branch": "main",
                    "branches": [{"name": "main"}, {"name": "feat/rev-1"}, {"name": "feat/rev-2"}],
                    "commits": [],
                    "pull_requests": [
                        {
                            "number": 101,
                            "title": "REV-1 observed reviews",
                            "state": "open",
                            "author_login": "dev-a",
                            "source_branch": "feat/rev-1",
                            "target_branch": "main",
                            "created_at": "2026-02-05T10:00:00Z",
                            "reviews": [
                                {
                                    "review_id": "r1",
                                    "state": "APPROVED",
                                    "reviewer_login": "rev-alice",
                                    "submitted_at": "2026-02-06T10:00:00Z",
                                },
                                {
                                    "review_id": "r2",
                                    "state": "CHANGES_REQUESTED",
                                    "reviewer_login": "rev-bob",
                                    "submitted_at": "2026-02-06T11:00:00Z",
                                },
                                {
                                    "review_id": "r3",
                                    "state": "COMMENTED",
                                    "reviewer_login": "rev-carol",
                                    "submitted_at": "2026-02-06T12:00:00Z",
                                },
                                {
                                    "review_id": "r4",
                                    "state": "COMMENTED",
                                    "reviewer_login": "rev-alice",
                                    "submitted_at": "2026-02-06T13:00:00Z",
                                },
                            ],
                        },
                        {
                            "number": 102,
                            "title": "Unreviewed PR (no review observations)",
                            "state": "open",
                            "author_login": "dev-b",
                            "source_branch": "feat/rev-2",
                            "target_branch": "main",
                            "created_at": "2026-02-05T12:00:00Z",
                        },
                    ],
                }
            ],
        }

        val_j = validate_fixture(jira_doc)
        norm_j = normalize_fixture(val_j)
        val_g = validate_github_fixture(gh_doc)
        norm_g = normalize_github_fixture(val_g)
        j_ctx, j_obs, j_qi = adapt_jira_evidence(
            norm_j,
            source_instance=SourceInstance("jira", "jira-prod"),
            observation_id="obs-jira-rev",
            fixture_id=jira_doc["fixture_id"],
            source_cutoff_at=_dt(2026, 2, 9, 9),
        )
        g_rels, g_unres = resolve_github_relationships(norm_g)
        fusion = correlate_cross_system_evidence(
            j_obs, norm_g, MentionLexicalPolicy(project_key_prefixes=frozenset({"REV"}))
        )
        bundle = assemble_evidence_bundle(
            bundle_id="b-acme-rev-w07",
            bundle_version="1.0.0",
            jira_context=j_ctx,
            jira_observations=j_obs,
            jira_quality_issues=j_qi,
            github_fixture=norm_g,
            github_structural_relationships=g_rels,
            github_structural_unresolved=g_unres,
            github_mention_relationships=fusion.declared_mentions,
            github_mention_unresolved=fusion.unresolved_references,
            cross_system_alignments=fusion.state_alignments,
        )
        fixtures_by_id = {
            jira_doc["fixture_id"]: jira_doc,
            gh_doc["fixture_id"]: gh_doc,
        }
        proj = build_v0_review_projection(
            validated_jira=val_j,
            normalized_jira=norm_j,
            source_coverage=SourceCoverage(
                jira_status="OBSERVED",
                github_status="OBSERVED",
                source_cutoff_at=_dt(2026, 2, 9, 9),
            ),
            evidence_bundle=bundle,
            fixtures_by_id=fixtures_by_id,
        )
        store = LocalOrbitStore(tmp_path)
        store.save_review_snapshot(
            "acme",
            "REV",
            "2026-W07",
            proj,
            evidence_bundle_dict=serialize_evidence_bundle(bundle),
            fixtures_by_id=fixtures_by_id,
        )
        toolkit = OrbitV0Toolkit(store)

        summary_res = toolkit.get_review_summary("acme", "REV", "2026-W07")
        assert summary_res["ok"] is True
        pr_summaries = {r["number"]: r for r in summary_res["data"]["pull_request_summaries"]}
        assert pr_summaries[101]["review_state_counts"] == {
            "APPROVED": 1,
            "CHANGES_REQUESTED": 1,
            "COMMENTED": 2,
            "total": 4,
        }
        assert pr_summaries[102].get("review_state_counts") is None

        inv_prs = toolkit.investigate_delivery_question("acme", "REV", "2026-W07")
        assert inv_prs["ok"] is True
        ce_by_num = {c["number"]: c for c in inv_prs["data"]["code_entities"]}
        assert ce_by_num[101]["review_state_counts"] == {
            "APPROVED": 1,
            "CHANGES_REQUESTED": 1,
            "COMMENTED": 2,
            "total": 4,
        }
        assert ce_by_num[102].get("review_state_counts") is None

        inv_reviews = toolkit.investigate_delivery_question(
            "acme", "REV", "2026-W07", code_entity_kinds=["github_review"]
        )
        assert inv_reviews["ok"] is True
        rev_rows = inv_reviews["data"]["code_entities"]
        assert len(rev_rows) == 4
        assert all(r["entity_kind"] == "github_review" for r in rev_rows)
        assert all(r["pull_request_id"] == "acme/rev/101" for r in rev_rows)
        assert {r["review_id"] for r in rev_rows} == {"r1", "r2", "r3", "r4"}
        assert {r["reviewer_login"] for r in rev_rows} == {"rev-alice", "rev-bob", "rev-carol"}
        r2_row = next(r for r in rev_rows if r["review_id"] == "r2")
        assert r2_row["state"] == "CHANGES_REQUESTED"
        assert r2_row["submitted_at"] == "2026-02-06T11:00:00Z"

    def test_lifecycle_transitions_period_delta_metadata_and_cross_repo_alignments(
        self, tmp_path: Path
    ) -> None:
        """Targeted investigate surfaces lifecycle/transitions/cross-repo metadata; deltas carry title/dates."""
        from shadow_orbit.evidence_types import CrossSystemStateAlignment

        w1_doc = _make_jira_doc(
            org_key="acme",
            project_key="LIFE",
            label="2026-W06",
            starts_at="2026-02-02T09:00:00Z",
            ends_at_exclusive="2026-02-09T00:00:00Z",
            review_cutoff_at="2026-02-09T09:00:00Z",
            source_cutoff_at="2026-02-09T09:00:00Z",
            work_items=[
                _make_item(
                    "LIFE-1",
                    title="Persisted active item",
                    status="Active",
                    created_at="2026-02-01T08:00:00Z",
                    updated_at="2026-02-04T10:00:00Z",
                ),
                _make_item(
                    "LIFE-2",
                    title="Completes in W07",
                    status="Active",
                    created_at="2026-02-03T10:00:00Z",
                    updated_at="2026-02-04T10:00:00Z",
                ),
            ],
        )
        w2_doc = _make_jira_doc(
            org_key="acme",
            project_key="LIFE",
            label="2026-W07",
            starts_at="2026-02-09T09:00:00Z",
            ends_at_exclusive="2026-02-16T00:00:00Z",
            review_cutoff_at="2026-02-16T09:00:00Z",
            source_cutoff_at="2026-02-16T09:00:00Z",
            work_items=[
                _make_item(
                    "LIFE-1",
                    title="Persisted active item",
                    status="Active",
                    created_at="2026-02-01T08:00:00Z",
                    updated_at="2026-02-04T10:00:00Z",
                ),
                _make_item(
                    "LIFE-2",
                    title="Completes in W07",
                    status="Shipped",
                    created_at="2026-02-03T10:00:00Z",
                    updated_at="2026-02-12T15:00:00Z",
                    resolved_at="2026-02-12T15:00:00Z",
                    due_at="2026-02-15T00:00:00Z",
                    changes=[
                        {
                            "field": "status",
                            "from": "Queued",
                            "to": "Active",
                            "changed_at": "2026-02-04T09:00:00Z",
                        },
                        {
                            "field": "status",
                            "from": "Active",
                            "to": "Shipped",
                            "changed_at": "2026-02-12T15:00:00Z",
                        },
                    ],
                ),
            ],
        )
        gh_doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-acme-life-w07",
            "source_instance": {"source_kind": "github", "instance_id": "github-prod"},
            "observation_context": {
                "observation_id": "obs-gh-life",
                "source_cutoff_at": "2026-02-16T09:00:00Z",
            },
            "repositories": [
                {
                    "repo_id": "external-org/legacy-repo",
                    "owner": "external-org",
                    "name": "legacy-repo",
                    "default_branch": "main",
                    "branches": [{"name": "main"}],
                    "commits": [],
                    "pull_requests": [
                        {
                            "number": 254,
                            "title": "Redirected external PR for LIFE-2",
                            "state": "merged",
                            "source_branch": "main",
                            "target_branch": "main",
                            "created_at": "2026-02-10T10:00:00Z",
                            "merged_at": "2026-02-12T14:00:00Z",
                        }
                    ],
                }
            ],
        }

        val_w1 = validate_fixture(w1_doc)
        norm_w1 = normalize_fixture(val_w1)
        val_w2 = validate_fixture(w2_doc)
        norm_w2 = normalize_fixture(val_w2)
        val_g = validate_github_fixture(gh_doc)
        norm_g = normalize_github_fixture(val_g)
        j_ctx, j_obs, j_qi = adapt_jira_evidence(
            norm_w2,
            source_instance=SourceInstance("jira", "jira-prod"),
            observation_id="obs-jira-life",
            fixture_id=w2_doc["fixture_id"],
            source_cutoff_at=_dt(2026, 2, 16, 9),
        )
        g_rels, g_unres = resolve_github_relationships(norm_g)
        life2_obs = next(o for o in j_obs if o.entity_ref.entity_id == "LIFE-2")
        pr254_obs = next(o for o in norm_g.observations if o.entity_ref.entity_id == "external-org/legacy-repo/254")
        ext_rel = EvidenceRelationship(
            subject_ref=pr254_obs.entity_ref,
            object_ref=life2_obs.entity_ref,
            kind="explicit_link",
            basis="explicit_metadata",
            subject_observation_id=pr254_obs.observation_context.observation_id,
            object_observation_id=life2_obs.observation_context.observation_id,
            provenance_refs=pr254_obs.provenance_refs,
        )
        ext_align = CrossSystemStateAlignment(
            subject_ref=life2_obs.entity_ref,
            corroborating_ref=pr254_obs.entity_ref,
            relationship_kind="description_pr_url",
            state_comparison="CONSISTENT",
            temporal_comparison="COHERENT",
            rationale="basis=description_pr_url; repo=external-org/legacy-repo; redirect_status=REDIRECTED",
            provenance_refs=pr254_obs.provenance_refs,
        )
        bundle = assemble_evidence_bundle(
            bundle_id="b-acme-life-w07",
            bundle_version="1.0.0",
            jira_context=j_ctx,
            jira_observations=j_obs,
            jira_quality_issues=j_qi,
            github_fixture=norm_g,
            github_structural_relationships=g_rels,
            github_structural_unresolved=g_unres,
            github_mention_relationships=(ext_rel,),
            github_mention_unresolved=(),
            cross_system_alignments=(ext_align,),
        )
        fixtures_by_id = {w2_doc["fixture_id"]: w2_doc, gh_doc["fixture_id"]: gh_doc}
        proj_w1 = build_v0_review_projection(
            validated_jira=val_w1,
            normalized_jira=norm_w1,
            source_coverage=SourceCoverage("OBSERVED", "NOT_REQUESTED", source_cutoff_at=_dt(2026, 2, 9, 9)),
        )
        proj_w2 = build_v0_review_projection(
            validated_jira=val_w2,
            normalized_jira=norm_w2,
            source_coverage=SourceCoverage("OBSERVED", "OBSERVED", source_cutoff_at=_dt(2026, 2, 16, 9)),
            evidence_bundle=bundle,
            fixtures_by_id=fixtures_by_id,
            prior_normalized_jira=norm_w1,
        )
        store = LocalOrbitStore(tmp_path)
        store.save_review_snapshot("acme", "LIFE", "2026-W06", proj_w1)
        store.save_review_snapshot(
            "acme",
            "LIFE",
            "2026-W07",
            proj_w2,
            evidence_bundle_dict=serialize_evidence_bundle(bundle),
            fixtures_by_id=fixtures_by_id,
        )
        toolkit = OrbitV0Toolkit(store)

        # 1. get_review_summary exposes resolved_at only when non-null
        sum_w2 = toolkit.get_review_summary("acme", "LIFE", "2026-W07")["data"]
        dig = {r["key"]: r for r in sum_w2["work_item_digest"]}
        assert "resolved_at" not in dig["LIFE-1"]
        assert dig["LIFE-2"]["resolved_at"] == "2026-02-12T15:00:00Z"

        # 2. Targeted investigate_delivery_question exposes created_at, resolved_at, due_at, title, transitions
        inv_life2 = toolkit.investigate_delivery_question("acme", "LIFE", "2026-W07", entity_ids=["LIFE-2"])["data"]
        wi2 = inv_life2["work_items"][0]
        assert wi2["title"] == "Completes in W07"
        assert wi2["created_at"] == "2026-02-03T10:00:00Z"
        assert wi2["resolved_at"] == "2026-02-12T15:00:00Z"
        assert wi2["due_at"] == "2026-02-15T00:00:00Z"
        assert wi2["status_transitions"] == [
            {"at": "2026-02-04T09:00:00Z", "from": "Queued", "to": "Active"},
            {"at": "2026-02-12T15:00:00Z", "from": "Active", "to": "Shipped"},
        ]
        # Jira-key lookup expands linked PR into code_entities in 1 call with repo_id, state, merged_at, title
        assert len(inv_life2["code_entities"]) == 1
        linked_pr_ce = inv_life2["code_entities"][0]
        assert linked_pr_ce["entity_id"] == "external-org/legacy-repo/254"
        assert linked_pr_ce["repo_id"] == "external-org/legacy-repo"
        assert linked_pr_ce["state"] == "merged"
        assert linked_pr_ce["merged_at"] == "2026-02-12T14:00:00Z"
        assert linked_pr_ce["title"] == "Redirected external PR for LIFE-2"

        # 3. cross_system_relationships surfaces external repo/redirect metadata for Jira OR repo/PR filter
        for filter_ids in (["LIFE-2"], ["external-org/legacy-repo"], ["external-org/legacy-repo/254"]):
            inv_rel = toolkit.investigate_delivery_question(
                "acme", "LIFE", "2026-W07", entity_ids=filter_ids
            )["data"]
            links = inv_rel["cross_system_relationships"]["explicit_and_structural_links"]
            assert len(links) == 1
            assert links[0]["source_id"] == "external-org/legacy-repo/254"
            assert links[0]["target_id"] == "LIFE-2"
            assert links[0]["repo_id"] == "external-org/legacy-repo"
            assert links[0]["basis"] == "description_pr_url"
            assert links[0]["redirect_status"] == "REDIRECTED"

        # 4. compare_review_periods enriches deltas + still_open_items summary
        cmp_life = toolkit.compare_review_periods("acme", "LIFE", "2026-W06", "2026-W07")["data"]
        d2 = next(d for d in cmp_life["work_item_deltas"] if d["subject_key"] == "LIFE-2")
        assert d2["title"] == "Completes in W07"
        assert d2["created_at"] == "2026-02-03T10:00:00Z"
        assert d2["prior_status"] == "Active"
        assert d2["current_status"] == "Shipped"
        assert d2["resolved_at"] == "2026-02-12T15:00:00Z"
        assert cmp_life["unchanged_in_progress_count"] == 1
        assert [s["key"] for s in cmp_life["still_open_items"]] == ["LIFE-1"]
