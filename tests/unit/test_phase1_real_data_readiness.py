"""Phase 1 real-data readiness tests: configuration, grammar, stale resolution, moved keys.

All inputs are 100% synthetic. Zero customer or benchmark data is used.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path

import pytest

from shadow_orbit.cross_system_fusion import correlate_cross_system_evidence
from shadow_orbit.evidence_evaluation import evaluate_evidence_bundle
from shadow_orbit.evidence_types import (
    EntityRef,
    EvidenceBundle,
    EvidenceObservation,
    EvidenceRelationship,
    GitHubCommitState,
    GitHubPullRequestState,
    JiraIssueState,
    ObservationContext,
    ProvenanceRef,
    SourceInstance,
)
from shadow_orbit.github_mentions import (
    MentionLexicalPolicy,
    resolve_github_jira_mentions,
)
from shadow_orbit.github_normalization import normalize_github_fixture
from shadow_orbit.github_validation import validate_github_fixture
from shadow_orbit.normalization import normalize_fixture
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.validation import validate_fixture


T0 = datetime(2026, 3, 1, 9, 0, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 3, 5, 12, 0, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 3, 12, 12, 0, 0, tzinfo=timezone.utc)
T_CUTOFF = datetime(2026, 3, 20, 0, 0, 0, tzinfo=timezone.utc)

JIRA_SRC = SourceInstance("jira", "acme-jira")
GH_SRC = SourceInstance("github", "acme-gh")
JIRA_CTX = ObservationContext("obs-j-1", JIRA_SRC, source_cutoff_at=T_CUTOFF)
GH_CTX = ObservationContext("obs-g-1", GH_SRC, source_cutoff_at=T_CUTOFF)


def _synthetic_jira_doc(
    *,
    project_key: str = "NEWPROJ",
    work_items: list[dict] | None = None,
    accepted_key_prefixes: list[str] | None = None,
) -> dict:
    config: dict = {
        "planning_basis": {"key": "manual", "description": "Synthetic config"},
        "stalled_threshold_complete_days": 5,
        "status_mapping": {
            "Open": "todo",
            "In Progress": "in_progress",
            "Blocked": "blocked",
            "Done": "done",
        },
        "priority_mapping": {
            "High": "high",
            "Medium": "ordinary",
        },
    }
    if accepted_key_prefixes is not None:
        config["accepted_key_prefixes"] = accepted_key_prefixes

    return {
        "contract_version": "shadow-jira-fixture-v1",
        "fixture_id": f"synthetic-{project_key.lower()}-1",
        "organization": {"external_key": "acme-org", "name": "Acme Org"},
        "team": {"external_key": "core-eng", "name": "Core Eng"},
        "project": {
            "provider": "jira",
            "site_key": "acme-jira",
            "project_key": project_key,
            "name": f"{project_key} Delivery",
        },
        "timezone": "UTC",
        "review_period": {
            "label": "2026-W12",
            "starts_at": "2026-03-01T00:00:00Z",
            "ends_at_exclusive": "2026-03-21T00:00:00Z",
            "review_cutoff_at": "2026-03-20T00:00:00Z",
            "source_cutoff_at": "2026-03-20T00:00:00Z",
        },
        "configuration": config,
        "source_completeness": {"complete": True},
        "work_items": work_items
        or [
            {
                "source_id": "1001",
                "key": f"{project_key}-1",
                "title": "Synthetic issue",
                "item_type": "Story",
                "priority": "Medium",
                "status": "In Progress",
                "created_at": "2026-03-02T10:00:00Z",
                "updated_at": "2026-03-04T10:00:00Z",
                "resolved_at": None,
                "due_at": None,
                "planned_at_period_start": False,
                "history_complete": True,
                "changes": [
                    {
                        "field": "status",
                        "from": "Open",
                        "to": "In Progress",
                        "changed_at": "2026-03-03T10:00:00Z",
                    }
                ],
            }
        ],
    }


def _synthetic_github_doc(repo_id: str, prs: list[dict], commits: list[dict] | None = None) -> dict:
    owner, name = repo_id.split("/", 1)
    return {
        "contract_version": "shadow-github-fixture-v1",
        "fixture_id": "synthetic-gh-1",
        "source_instance": {"source_kind": "github", "instance_id": "acme-gh"},
        "observation_context": {
            "observation_id": "obs-gh-1",
            "source_cutoff_at": "2026-03-20T00:00:00Z",
        },
        "repositories": [
            {
                "repo_id": repo_id,
                "owner": owner,
                "name": name,
                "pull_requests": prs,
                "commits": commits or [],
            }
        ],
    }


# ---------------------------------------------------------------------------
# Item 1: Status mapping assistant (configuration layer)
# ---------------------------------------------------------------------------


def test_item1_status_mapping_assistant_defaults_and_explicit_override():
    from shadow_orbit.status_mapping import build_status_mapping

    observed = [
        ("Nouveau", "new"),
        ("Nouveau", "new"),
        ("In QA", "indeterminate"),
        ("Blocked", "indeterminate"),
        ("Needs Triage", "undefined"),
        ("Termine", "done"),
        ("On Hold", "indeterminate"),
    ]
    res = build_status_mapping(
        observed,
        explicit_mapping={"On Hold": "blocked", "Nouveau": "in_progress"},
        derive_indeterminate=False,
    )

    # Explicit always overrides derived defaults; never infers "blocked" automatically
    assert res.status_mapping["On Hold"] == "blocked"
    assert res.status_mapping["Nouveau"] == "in_progress"
    assert res.status_mapping["Termine"] == "done"
    assert "In QA" not in res.status_mapping
    assert "Blocked" not in res.status_mapping
    assert "Needs Triage" not in res.status_mapping

    assert res.provenance == {
        "Nouveau": "explicit",
        "On Hold": "explicit",
        "Termine": "derived_from_provider_category",
    }
    assert set(res.unmapped_statuses) == {"Blocked", "In QA", "Needs Triage"}

    # Derived value emits explicit STATUS_MAPPING_DERIVED condition
    assert any(
        c.code == "STATUS_MAPPING_DERIVED" and "Termine" in c.message and "done" in c.message
        for c in res.data_quality_conditions
    )

    # Report lists every unmapped or derived status with counts and human decision note
    by_status = {row["status"]: row for row in res.report}
    assert set(by_status) == {"Blocked", "In QA", "Needs Triage", "Termine"}
    assert by_status["Termine"]["decision_state"] == "derived_from_provider_category"
    assert by_status["Termine"]["issue_count"] == 1
    assert by_status["In QA"]["decision_state"] == "unmapped"
    assert by_status["In QA"]["issue_count"] == 1
    assert "decide" in by_status["In QA"]["note"].lower()
    assert "Blocked" in by_status


def test_item1_status_mapping_assistant_opt_in_derive_indeterminate():
    from shadow_orbit.status_mapping import build_status_mapping

    observed = [
        ("In QA", "indeterminate"),
        ("In QA", "indeterminate"),
        ("Waiting Deploy", "undefined"),
        ("Blocked", "indeterminate"),
    ]
    res = build_status_mapping(observed, derive_indeterminate=True)

    # Opt-in maps indeterminate & undefined -> in_progress (NEVER blocked)
    assert res.status_mapping["In QA"] == "in_progress"
    assert res.status_mapping["Waiting Deploy"] == "in_progress"
    assert res.status_mapping["Blocked"] == "in_progress"
    assert res.unmapped_statuses == ()
    assert all(
        v == "derived_from_provider_category" for v in res.provenance.values()
    )

    derived_msgs = " ".join(
        c.message for c in res.data_quality_conditions if c.code == "STATUS_MAPPING_DERIVED"
    )
    assert "In QA" in derived_msgs
    assert "Waiting Deploy" in derived_msgs
    assert "Blocked" in derived_msgs

    by_status = {row["status"]: row for row in res.report}
    assert by_status["In QA"]["issue_count"] == 2
    assert "person" in by_status["Waiting Deploy"]["note"].lower()


def test_item1_status_mapping_rejects_non_canonical_explicit_category():
    from shadow_orbit.status_mapping import build_status_mapping

    with pytest.raises(ValueError, match="canonical"):
        build_status_mapping(
            [("Custom", "indeterminate")],
            explicit_mapping={"Custom": "invented_category"},
        )


# ---------------------------------------------------------------------------
# Item 2: Project key grammar [A-Z][A-Z0-9_]*
# ---------------------------------------------------------------------------


def test_item2_project_key_grammar_accepts_digits_and_underscores_and_preserves_boundaries(
    tmp_path: Path,
):
    policy = MentionLexicalPolicy(frozenset({"K8S", "TEAM2", "SEC_1"}))
    pr_obs = EvidenceObservation(
        entity_ref=EntityRef(GH_SRC, "github_pull_request", "acme/app/10"),
        observation_context=GH_CTX,
        observed_state=GitHubPullRequestState(
            number=10,
            title="Fix K8S-12, TEAM2-45, [SEC_1-9]; ignore XK8S-12 k8s-12 CVE-2024-1234 UTF-8",
            state="open",
        ),
    )
    gh_norm = normalize_github_fixture(
        validate_github_fixture(
            _synthetic_github_doc(
                "acme/app",
                [
                    {
                        "number": 10,
                        "title": pr_obs.observed_state.title,
                        "state": "open",
                    }
                ],
            )
        )
    )
    jira_obs = tuple(
        EvidenceObservation(
            entity_ref=EntityRef(JIRA_SRC, "jira_issue", k),
            observation_context=JIRA_CTX,
            observed_state=JiraIssueState(
                key=k,
                source_status="In Progress",
                source_priority="Medium",
                status_category="in_progress",
                priority_band="ordinary",
                assignee=None,
                created_at=T0,
                updated_at=T1,
            ),
        )
        for k in ("K8S-12", "TEAM2-45", "SEC_1-9")
    )

    rels, unres = resolve_github_jira_mentions(gh_norm, jira_obs, JIRA_SRC, policy)
    assert {r.object_ref.entity_id for r in rels} == {"K8S-12", "TEAM2-45", "SEC_1-9"}
    assert unres == ()

    # v0_ingest automatic mention policy also accepts K8S / TEAM2 / SEC_1 without manual override
    store = LocalOrbitStore(tmp_path / "store")
    j_path = tmp_path / "team2_jira.json"
    g_path = tmp_path / "team2_gh.json"
    j_path.write_text(
        json.dumps(_synthetic_jira_doc(project_key="TEAM2")),
        encoding="utf-8",
    )
    g_path.write_text(
        json.dumps(
            _synthetic_github_doc(
                "acme/app",
                [{"number": 1, "title": "TEAM2-1 patch", "state": "open"}],
            )
        ),
        encoding="utf-8",
    )
    summary = ingest_v0_snapshot(store=store, jira_fixture_path=j_path, github_fixture_path=g_path)
    assert summary["project_key"] == "TEAM2"


def test_item2_invalid_prefixes_still_rejected():
    for bad in ("k8s", "Team2", "2TEAM", "_SEC", "TEAM-2"):
        with pytest.raises(ValueError):
            MentionLexicalPolicy(frozenset({bad}))


# ---------------------------------------------------------------------------
# Item 3: Reopened tickets with stale resolved_at
# ---------------------------------------------------------------------------


def test_item3_reopened_stale_resolved_at_skipped_and_flagged():
    jira_ref = EntityRef(JIRA_SRC, "jira_issue", "CORE-50")
    jira_obs = EvidenceObservation(
        entity_ref=jira_ref,
        observation_context=JIRA_CTX,
        observed_state=JiraIssueState(
            key="CORE-50",
            source_status="Reopened",
            source_priority="High",
            status_category="todo",
            priority_band="high",
            assignee="eng1",
            created_at=T0,
            updated_at=T2,
            resolved_at=T1,  # Stale prior resolution timestamp
        ),
        provenance_refs=(ProvenanceRef(JIRA_SRC, JIRA_CTX.observation_id, "j-1", "work_items[0]"),),
    )

    pr_doc = _synthetic_github_doc(
        "acme/core",
        [
            {
                "number": 77,
                "title": "CORE-50 follow-up",
                "state": "merged",
                "created_at": "2026-03-06T00:00:00Z",
                "merged_at": "2026-03-12T12:00:00Z",
            }
        ],
        commits=[
            {
                "sha": "deadbeef1234",
                "message": "CORE-50 commit after old resolution",
                "committed_at": "2026-03-12T13:00:00Z",
            }
        ],
    )
    gh_norm = normalize_github_fixture(validate_github_fixture(pr_doc))
    policy = MentionLexicalPolicy(frozenset({"CORE"}))

    # 1. Cross-system fusion must not compute INVERTED vs stale resolved_at and must emit STALE_RESOLUTION
    fusion = correlate_cross_system_evidence((jira_obs,), gh_norm, policy, JIRA_SRC)
    pr_align = next(a for a in fusion.state_alignments if a.corroborating_ref.entity_kind == "github_pull_request")
    assert pr_align.temporal_comparison == "INDETERMINATE"
    assert "post-resolution" not in pr_align.rationale

    commit_align = next(a for a in fusion.state_alignments if a.corroborating_ref.entity_kind == "github_commit")
    assert commit_align.temporal_comparison == "COHERENT"
    assert "post-resolution" not in commit_align.rationale
    assert any(
        c.code == "STALE_RESOLUTION" and c.subject_key == "CORE-50"
        for c in fusion.data_quality_conditions
    )

    # 2. Evidence evaluation must not fire ORBIT-XB-03 on stale resolved_at, must keep ORBIT-XB-02, and emit STALE_RESOLUTION
    bundle = EvidenceBundle(
        bundle_id="b-stale-res",
        bundle_version="1.0.0",
        observation_contexts=(JIRA_CTX, GH_CTX),
        observations=(jira_obs, *gh_norm.observations),
        relationships=fusion.declared_mentions,
        cross_system_alignments=fusion.state_alignments,
    )
    res = evaluate_evidence_bundle(bundle)
    assert [f for f in res.findings if f.rule_id == "ORBIT-XB-03"] == []
    assert [f for f in res.suppressed_evaluations if f.rule_id == "ORBIT-XB-03"] == []
    assert len([f for f in res.findings if f.rule_id == "ORBIT-XB-02"]) == 1
    assert any(
        c.code == "STALE_RESOLUTION" and c.subject_key == "CORE-50"
        for c in res.data_quality_conditions
    )


def test_item3_v0_ingest_surfaces_stale_resolution_into_limitations(tmp_path: Path):
    store = LocalOrbitStore(tmp_path / "store")
    j_doc = _synthetic_jira_doc(
        project_key="CORE",
        work_items=[
            {
                "source_id": "50",
                "key": "CORE-50",
                "title": "Reopened item with stale resolution",
                "item_type": "Bug",
                "priority": "High",
                "status": "Open",
                "created_at": "2026-03-01T09:00:00Z",
                "updated_at": "2026-03-12T12:00:00Z",
                "resolved_at": "2026-03-05T12:00:00Z",
                "due_at": None,
                "planned_at_period_start": False,
                "history_complete": True,
                "changes": [],
            }
        ],
    )
    g_doc = _synthetic_github_doc(
        "acme/core",
        [
            {
                "number": 77,
                "title": "CORE-50 follow-up",
                "state": "merged",
                "created_at": "2026-03-06T00:00:00Z",
                "merged_at": "2026-03-12T12:00:00Z",
            }
        ],
    )
    j_path = tmp_path / "j.json"
    g_path = tmp_path / "g.json"
    j_path.write_text(json.dumps(j_doc), encoding="utf-8")
    g_path.write_text(json.dumps(g_doc), encoding="utf-8")

    out = ingest_v0_snapshot(store=store, jira_fixture_path=j_path, github_fixture_path=g_path)
    proj = out["projection"]
    assert [f for f in proj["track_b_findings"] if f["rule_id"] == "ORBIT-XB-03"] == []
    assert any(
        c["code"] == "STALE_RESOLUTION" and c["subject_key"] == "CORE-50"
        for c in proj["limitations"]["data_quality_conditions"]
    )


def test_item3_unknown_status_with_resolved_at_fails_closed_without_stale_resolution():
    jira_ref = EntityRef(JIRA_SRC, "jira_issue", "CORE-51")
    jira_obs = EvidenceObservation(
        entity_ref=jira_ref,
        observation_context=JIRA_CTX,
        observed_state=JiraIssueState(
            key="CORE-51",
            source_status="Deployed to Prod",
            source_priority="High",
            status_category="unknown",
            priority_band="high",
            assignee="eng1",
            created_at=T0,
            updated_at=T2,
            resolved_at=T1,
        ),
        provenance_refs=(ProvenanceRef(JIRA_SRC, JIRA_CTX.observation_id, "j-1", "work_items[0]"),),
    )
    pr_doc = _synthetic_github_doc(
        "acme/core",
        [
            {
                "number": 88,
                "title": "CORE-51 deploy follow-up",
                "state": "merged",
                "created_at": "2026-03-06T00:00:00Z",
                "merged_at": "2026-03-12T12:00:00Z",
            }
        ],
    )
    gh_norm = normalize_github_fixture(validate_github_fixture(pr_doc))
    policy = MentionLexicalPolicy(frozenset({"CORE"}))

    fusion = correlate_cross_system_evidence((jira_obs,), gh_norm, policy, JIRA_SRC)
    assert len(fusion.state_alignments) == 1
    assert fusion.state_alignments[0].temporal_comparison != "INVERTED"
    assert not any(c.code == "STALE_RESOLUTION" for c in fusion.data_quality_conditions)

    bundle = EvidenceBundle(
        bundle_id="b-unknown-res",
        bundle_version="1.0.0",
        observation_contexts=(JIRA_CTX, GH_CTX),
        observations=(jira_obs, *gh_norm.observations),
        relationships=fusion.declared_mentions,
        cross_system_alignments=fusion.state_alignments,
    )
    res = evaluate_evidence_bundle(bundle)
    assert [f for f in res.findings if f.rule_id == "ORBIT-XB-03"] == []
    assert [f for f in res.suppressed_evaluations if f.rule_id == "ORBIT-XB-03"] == []
    assert not any(c.code == "STALE_RESOLUTION" for c in res.data_quality_conditions)


# ---------------------------------------------------------------------------
# Item 4: Moved issues with optional accepted_key_prefixes
# ---------------------------------------------------------------------------


def test_item4_moved_issues_strict_default_vs_accepted_key_prefixes():
    moved_item = {
        "source_id": "2002",
        "key": "LEGACY-42",
        "title": "Moved issue from legacy project",
        "item_type": "Bug",
        "priority": "High",
        "status": "In Progress",
        "created_at": "2026-03-02T10:00:00Z",
        "updated_at": "2026-03-04T10:00:00Z",
        "resolved_at": None,
        "due_at": None,
        "planned_at_period_start": False,
        "history_complete": True,
        "changes": [],
    }
    foreign_item = deepcopy(moved_item)
    foreign_item["source_id"] = "2003"
    foreign_item["key"] = "FOREIGN-99"

    # Strict default: both LEGACY-42 and FOREIGN-99 quarantined, message names accepted_key_prefixes
    strict_doc = _synthetic_jira_doc(project_key="NEWPROJ")
    strict_doc["work_items"].append(moved_item)
    strict_val = validate_fixture(strict_doc)
    assert [r.key for r in normalize_fixture(strict_val).work_items] == ["NEWPROJ-1"]
    assert len(strict_val.quarantined_records) == 1
    assert strict_val.quarantined_records[0].reason_code == "PROJECT_KEY_MISMATCH"
    assert "accepted_key_prefixes" in strict_val.quarantined_records[0].reason

    # With accepted_key_prefixes configured: LEGACY-42 accepted, FOREIGN-99 quarantined
    configured_doc = _synthetic_jira_doc(
        project_key="NEWPROJ",
        accepted_key_prefixes=["LEGACY"],
    )
    configured_doc["work_items"].extend([moved_item, foreign_item])
    conf_val = validate_fixture(configured_doc)
    assert [r["key"] for r in conf_val.accepted_raw_items] == ["NEWPROJ-1", "LEGACY-42"]
    assert [q.source_key for q in conf_val.quarantined_records] == ["FOREIGN-99"]
    assert "accepted_key_prefixes" in conf_val.quarantined_records[0].reason

    # Invalid accepted_key_prefixes fails closed at validation boundary
    bad_doc = _synthetic_jira_doc(project_key="NEWPROJ", accepted_key_prefixes=[""])
    with pytest.raises(ValueError, match="accepted_key_prefixes"):
        validate_fixture(bad_doc)


def test_item4_v0_ingest_unions_project_and_configuration_accepted_key_prefixes(tmp_path: Path):
    doc = _synthetic_jira_doc(
        project_key="NEWPROJ",
        accepted_key_prefixes=["OLD_B"],
        work_items=[
            {
                "source_id": "3001",
                "key": "OLD_A-1",
                "title": "Moved from OLD_A",
                "item_type": "Story",
                "priority": "Medium",
                "status": "In Progress",
                "created_at": "2026-03-02T10:00:00Z",
                "updated_at": "2026-03-04T10:00:00Z",
                "resolved_at": None,
                "due_at": None,
                "planned_at_period_start": False,
                "history_complete": True,
                "changes": [],
            },
            {
                "source_id": "3002",
                "key": "OLD_B-2",
                "title": "Moved from OLD_B",
                "item_type": "Bug",
                "priority": "High",
                "status": "Done",
                "created_at": "2026-03-02T10:00:00Z",
                "updated_at": "2026-03-05T10:00:00Z",
                "resolved_at": "2026-03-05T10:00:00Z",
                "due_at": None,
                "planned_at_period_start": False,
                "history_complete": True,
                "changes": [],
            },
        ],
    )
    doc["project"]["accepted_key_prefixes"] = ["OLD_A"]

    j_path = tmp_path / "union_jira.json"
    g_path = tmp_path / "union_gh.json"
    j_path.write_text(json.dumps(doc), encoding="utf-8")
    g_path.write_text(
        json.dumps(
            _synthetic_github_doc(
                "acme/app",
                [
                    {"number": 11, "title": "Fix OLD_A-1 path", "state": "open"},
                    {"number": 12, "title": "Fix OLD_B-2 bug", "state": "merged", "created_at": "2026-03-03T10:00:00Z", "merged_at": "2026-03-04T10:00:00Z"},
                ],
            )
        ),
        encoding="utf-8",
    )

    store = LocalOrbitStore(tmp_path / "store")
    out = ingest_v0_snapshot(store=store, jira_fixture_path=j_path, github_fixture_path=g_path)
    proj = out["projection"]
    assert proj["limitations"]["quarantined_record_count"] == 0
    by_key = {row["key"]: row for row in proj["work_items_index"]}
    assert set(by_key) == {"OLD_A-1", "OLD_B-2"}
    assert by_key["OLD_A-1"]["linked_pr_ids"] == ["acme/app/11"]
    assert by_key["OLD_B-2"]["linked_pr_ids"] == ["acme/app/12"]
