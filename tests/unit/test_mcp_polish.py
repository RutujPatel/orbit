"""Synthetic unit tests for Native-MCP Polish:
- Fix A: Single-org organization_key default, S-033 multi-tenant fail-closed, & --default-organization-key
- Fix B: Surgical MCP payload compaction preserving Phase 2 truncation & pagination
- Fix C: Parent pull request context on commit-level ORBIT-XB-03 findings
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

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
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_store import LocalOrbitStore, TenantIsolationError
from shadow_orbit.v0_tools import OrbitV0Toolkit, TOOL_SCHEMAS


def _write_synthetic_store(
    store: LocalOrbitStore,
    base_dir: Path,
    *,
    org_key: str,
    project_key: str = "CORE",
    prior_label: str = "2026-W01",
    curr_label: str = "2026-W02",
) -> None:
    j1 = {
        "contract_version": "shadow-jira-fixture-v1",
        "fixture_id": f"{org_key}-{project_key}-j1",
        "organization": {"external_key": org_key, "name": f"{org_key} Org"},
        "project": {
            "provider": "jira",
            "project_key": project_key,
            "name": f"{project_key} Project",
            "site_key": f"jira-{org_key}",
        },
        "timezone": "UTC",
        "configuration": {
            "planning_basis": {"key": "manual", "description": "Synthetic"},
            "stalled_threshold_complete_days": 5,
            "status_mapping": {"To Do": "todo", "In Progress": "in_progress", "Done": "done"},
            "priority_mapping": {"High": "high", "Medium": "ordinary"},
        },
        "source_completeness": {"complete": True},
        "review_period": {
            "label": prior_label,
            "starts_at": "2026-01-01T00:00:00Z",
            "ends_at_exclusive": "2026-01-08T00:00:00Z",
            "source_cutoff_at": "2026-01-08T00:00:00Z",
            "review_cutoff_at": "2026-01-08T00:00:00Z",
        },
        "team": {"external_key": f"{project_key.lower()}-team", "name": f"{project_key} Team"},
        "work_items": [
            {
                "source_id": "1001",
                "key": f"{project_key}-1",
                "title": "Build core scheduler",
                "item_type": "Story",
                "priority": "High",
                "status": "In Progress",
                "status_category": "in_progress",
                "created_at": "2026-01-02T10:00:00Z",
                "updated_at": "2026-01-05T10:00:00Z",
                "planned_at_period_start": True,
                "history_complete": True,
                "changes": [
                    {
                        "field": "status",
                        "from": "To Do",
                        "to": "In Progress",
                        "changed_at": "2026-01-02T11:00:00Z",
                    }
                ],
            }
        ],
    }
    j2 = {
        **j1,
        "fixture_id": f"{org_key}-{project_key}-j2",
        "review_period": {
            "label": curr_label,
            "starts_at": "2026-01-08T00:00:00Z",
            "ends_at_exclusive": "2026-01-15T00:00:00Z",
            "source_cutoff_at": "2026-01-15T00:00:00Z",
            "review_cutoff_at": "2026-01-15T00:00:00Z",
        },
        "work_items": [
            {
                "source_id": "1001",
                "key": f"{project_key}-1",
                "title": "Build core scheduler",
                "item_type": "Story",
                "priority": "High",
                "status": "Done",
                "status_category": "done",
                "created_at": "2026-01-02T10:00:00Z",
                "updated_at": "2026-01-12T10:00:00Z",
                "resolved_at": "2026-01-12T10:00:00Z",
                "planned_at_period_start": True,
                "history_complete": True,
                "changes": [
                    {
                        "field": "status",
                        "from": "To Do",
                        "to": "In Progress",
                        "changed_at": "2026-01-02T11:00:00Z",
                    },
                    {
                        "field": "status",
                        "from": "In Progress",
                        "to": "Done",
                        "changed_at": "2026-01-12T10:00:00Z",
                    },
                ],
            },
            {
                "source_id": "1002",
                "key": f"{project_key}-2",
                "title": "Stalled dependency audit",
                "item_type": "Task",
                "priority": "Medium",
                "status": "In Progress",
                "status_category": "in_progress",
                "created_at": "2026-01-03T10:00:00Z",
                "updated_at": "2026-01-04T10:00:00Z",
                "planned_at_period_start": True,
                "history_complete": True,
                "changes": [
                    {
                        "field": "status",
                        "from": "To Do",
                        "to": "In Progress",
                        "changed_at": "2026-01-04T10:00:00Z",
                    }
                ],
            },
        ],
    }
    gh2 = {
        "contract_version": "shadow-github-fixture-v1",
        "fixture_id": f"{org_key}-{project_key}-gh2",
        "source_instance": {"source_kind": "github", "instance_id": f"gh-{org_key}"},
        "observation_context": {
            "observation_id": f"obs-gh-{org_key}",
            "source_cutoff_at": "2026-01-15T00:00:00Z",
        },
        "repositories": [
            {
                "repo_id": f"{org_key}/app",
                "owner": org_key,
                "name": "app",
                "default_branch": "main",
                "branches": [
                    {"name": "main", "head_commit_sha": "deadbeef12345678"}
                ],
                "commits": [
                    {
                        "sha": "deadbeef12345678",
                        "message": f"{project_key}-1 Follow-up post-resolution patch",
                        "author_login": "dev1",
                        "committed_at": "2026-01-14T12:00:00Z",
                    }
                ],
                "pull_requests": [
                    {
                        "number": 99,
                        "title": f"{project_key}-2 WIP integration PR",
                        "state": "open",
                        "author_login": "dev1",
                        "created_at": "2026-01-10T09:00:00Z",
                        "target_branch": "main",
                        "source_branch": f"feat/{project_key.lower()}-2",
                        "head_commit_sha": "deadbeef12345678",
                        "pull_request_commits": [{"sha": "deadbeef12345678"}],
                        "reviews": [],
                    }
                ],
            }
        ],
    }

    sub = base_dir / f"{org_key}_{project_key}"
    sub.mkdir(parents=True, exist_ok=True)
    p1 = sub / "j1.json"
    p2 = sub / "j2.json"
    g2 = sub / "gh2.json"
    p1.write_text(json.dumps(j1), encoding="utf-8")
    p2.write_text(json.dumps(j2), encoding="utf-8")
    g2.write_text(json.dumps(gh2), encoding="utf-8")

    ingest_v0_snapshot(store=store, jira_fixture_path=p1)
    ingest_v0_snapshot(
        store=store,
        jira_fixture_path=p2,
        github_fixture_path=g2,
        prior_jira_fixture_path=p1,
        prior_review_label=prior_label,
    )


def test_single_org_auto_resolution_and_s033_multi_tenant_fail_closed(tmp_path: Path) -> None:
    store = LocalOrbitStore(tmp_path / "store")
    tk_empty = OrbitV0Toolkit(store)

    # Empty store -> SNAPSHOT_NOT_FOUND when organization_key is omitted
    empty_res = tk_empty.get_review_summary(review_label="2026-W02")
    assert empty_res["ok"] is False
    assert empty_res["error"]["code"] == "SNAPSHOT_NOT_FOUND"

    # Populate single org (acme-org)
    _write_synthetic_store(store, tmp_path / "fix", org_key="acme-org", project_key="CORE")
    assert store.list_organizations() == ["acme-org"]

    tk_single = OrbitV0Toolkit(store)
    sum_res = tk_single.get_review_summary(review_label="2026-W02")
    assert sum_res["ok"] is True
    assert sum_res["data"]["review"]["organization_key"] == "acme-org"

    cmp_res = tk_single.compare_review_periods(
        prior_review_label="2026-W01", current_review_label="2026-W02"
    )
    assert cmp_res["ok"] is True
    assert cmp_res["data"]["organization_key"] == "acme-org"

    inv_res = tk_single.investigate_delivery_question(review_label="2026-W02")
    assert inv_res["ok"] is True
    fid = sum_res["data"]["finding_summaries"][0]["finding_id"]

    ev_res = tk_single.get_finding_evidence(
        project_key="CORE", review_label="2026-W02", finding_id=fid
    )
    assert ev_res["ok"] is True

    dec_res = tk_single.record_review_decision(
        project_key="CORE",
        review_label="2026-W02",
        decision_statement="Approved follow-up tracking.",
        recorded_by="em@acme",
        confirmed_by_human=True,
        idempotency_key="dec-single-1",
    )
    assert dec_res["ok"] is True
    assert dec_res["data"]["organization_key"] == "acme-org"

    cmt_res = tk_single.create_commitment(
        project_key="CORE",
        origin_review_label="2026-W02",
        summary="Close CORE-2 audit",
        owner="em@acme",
        due_at="2026-01-20T00:00:00Z",
        recorded_by="em@acme",
        confirmed_by_human=True,
        idempotency_key="cmt-single-1",
    )
    assert cmt_res["ok"] is True
    assert cmt_res["data"]["organization_key"] == "acme-org"

    # Explicit wrong org never silently falls back to acme-org
    wrong_res = tk_single.get_review_summary(
        organization_key="nonexistent-org", review_label="2026-W02"
    )
    assert wrong_res["ok"] is False
    assert wrong_res["error"]["code"] == "NOT_FOUND"
    assert "acme-org" not in wrong_res["error"]["message"]

    # Add second org (beta-org) -> omitted organization_key must FAIL CLOSED without leaking names (S-033)
    _write_synthetic_store(store, tmp_path / "fix", org_key="beta-org", project_key="CORE")
    assert store.list_organizations() == ["acme-org", "beta-org"]

    multi_err = tk_single.get_review_summary(review_label="2026-W02")
    assert multi_err["ok"] is False
    assert multi_err["error"]["code"] == "INVALID_INPUT"
    assert "acme-org" not in multi_err["error"]["message"]
    assert "beta-org" not in multi_err["error"]["message"]

    # Server/toolkit default_organization_key scopes omitted calls strictly to acme-org
    tk_default = OrbitV0Toolkit(store, default_organization_key="acme-org")
    def_res = tk_default.get_review_summary(review_label="2026-W02")
    assert def_res["ok"] is True
    assert def_res["data"]["review"]["organization_key"] == "acme-org"
    # Even with default set, explicit wrong org fails closed (never falls back)
    explicit_wrong = tk_default.get_review_summary(
        organization_key="nonexistent", review_label="2026-W02"
    )
    assert explicit_wrong["ok"] is False
    assert explicit_wrong["error"]["code"] == "NOT_FOUND"

    # Invalid default_organization_key raises TenantIsolationError
    with pytest.raises(TenantIsolationError):
        OrbitV0Toolkit(store, default_organization_key="../escape")


def test_stdio_mcp_optional_org_and_default_flag(tmp_path: Path) -> None:
    for s in TOOL_SCHEMAS:
        assert "organization_key" not in s["inputSchema"]["required"]

    store_dir = tmp_path / "mcp_store"
    store = LocalOrbitStore(store_dir)
    _write_synthetic_store(store, tmp_path / "fix", org_key="acme-org", project_key="CORE")
    _write_synthetic_store(store, tmp_path / "fix", org_key="beta-org", project_key="CORE")

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "shadow_orbit.v0_mcp_server",
            "--store-dir",
            str(store_dir),
            "--default-organization-key",
            "acme-org",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")},
    )
    assert proc.stdin is not None and proc.stdout is not None
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_review_summary", "arguments": {"review_label": "2026-W02"}},
        },
    ]
    for r in reqs:
        proc.stdin.write(json.dumps(r) + "\n")
    proc.stdin.close()
    lines = [json.loads(line) for line in proc.stdout.read().splitlines() if line.strip()]
    rc = proc.wait(timeout=10)
    assert rc == 0
    assert len(lines) == 3
    tools = lines[1]["result"]["tools"]
    assert all("organization_key" not in t["inputSchema"]["required"] for t in tools)
    call_res = lines[2]["result"]["structuredContent"]
    assert call_res["ok"] is True
    assert call_res["data"]["review"]["organization_key"] == "acme-org"


def test_commit_orbit_xb_03_surfaces_parent_pull_request_ids(tmp_path: Path) -> None:
    t_res = datetime(2026, 1, 10, 10, 0, 0, tzinfo=timezone.utc)
    t_pr = datetime(2026, 1, 9, 10, 0, 0, tzinfo=timezone.utc)
    t_cm = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    t_cut = datetime(2026, 1, 20, 0, 0, 0, tzinfo=timezone.utc)

    jira_src = SourceInstance("jira", "jira-acme")
    gh_src = SourceInstance("github", "gh-acme")
    jira_ctx = ObservationContext("obs-j", jira_src, t_cut)
    gh_ctx = ObservationContext("obs-gh", gh_src, t_cut)
    j_prov = ProvenanceRef(jira_src, "obs-j", "fix-j", "work_items[CORE-10]", "resolved_at")
    gh_prov = ProvenanceRef(gh_src, "obs-gh", "fix-gh", "pull_requests[99]", "pull_request_commits")

    jira_ref = EntityRef(jira_src, "jira_issue", "CORE-10")
    pr_ref = EntityRef(gh_src, "github_pull_request", "acme/app/99")
    cm_ref = EntityRef(gh_src, "github_commit", "acme/app/deadbeef")

    jira_obs = EvidenceObservation(
        entity_ref=jira_ref,
        observation_context=jira_ctx,
        observed_state=JiraIssueState(
            key="CORE-10",
            source_status="Done",
            source_priority="Medium",
            status_category="done",
            priority_band="medium",
            assignee="alice",
            created_at=t_pr,
            updated_at=t_res,
            resolved_at=t_res,
        ),
        provenance_refs=(j_prov,),
    )
    pr_obs = EvidenceObservation(
        entity_ref=pr_ref,
        observation_context=gh_ctx,
        observed_state=GitHubPullRequestState(
            number=99,
            title="Parent WIP PR",
            state="open",
            created_at=t_pr,
        ),
        provenance_refs=(gh_prov,),
    )
    cm_obs = EvidenceObservation(
        entity_ref=cm_ref,
        observation_context=gh_ctx,
        observed_state=GitHubCommitState(
            sha="deadbeef",
            message="CORE-10 follow up commit",
            committed_at=t_cm,
        ),
        provenance_refs=(gh_prov,),
    )

    bundle = EvidenceBundle(
        bundle_id="bundle-parent-pr",
        bundle_version="1.0.0",
        observation_contexts=(jira_ctx, gh_ctx),
        observations=(jira_obs, pr_obs, cm_obs),
        relationships=(
            EvidenceRelationship(
                subject_ref=cm_ref,
                object_ref=jira_ref,
                kind="mentions",
                basis="declared_mention",
                subject_observation_id="obs-gh",
                object_observation_id="obs-j",
                provenance_refs=(gh_prov,),
            ),
            EvidenceRelationship(
                subject_ref=pr_ref,
                object_ref=cm_ref,
                kind="contains_commit",
                basis="explicit_metadata",
                subject_observation_id="obs-gh",
                object_observation_id="obs-gh",
                provenance_refs=(gh_prov,),
            ),
        ),
    )

    res = evaluate_evidence_bundle(bundle)
    xb03 = [f for f in res.findings if f.rule_id == "ORBIT-XB-03"]
    assert len(xb03) == 1
    assert xb03[0].observed_facts["parent_pull_request_ids"] == ["acme/app/99"]

    # Without contains_commit, parent_pull_request_ids is omitted cleanly
    bundle_no_parent = EvidenceBundle(
        bundle_id="bundle-no-parent",
        bundle_version="1.0.0",
        observation_contexts=bundle.observation_contexts,
        observations=(jira_obs, cm_obs),
        relationships=(bundle.relationships[0],),
    )
    res_no = evaluate_evidence_bundle(bundle_no_parent)
    xb03_no = [f for f in res_no.findings if f.rule_id == "ORBIT-XB-03"]
    assert len(xb03_no) == 1
    assert "parent_pull_request_ids" not in xb03_no[0].observed_facts

    # Also verify get_review_summary & investigate_delivery_question surface parent_pull_request_ids
    store = LocalOrbitStore(tmp_path / "pstore")
    _write_synthetic_store(store, tmp_path / "pfix", org_key="acme-org", project_key="CORE")
    tk = OrbitV0Toolkit(store)
    default_summ = tk.get_review_summary(review_label="2026-W02")["data"]
    assert not [f for f in default_summ["finding_summaries"] if f["rule"] == "ORBIT-XB-03"]
    assert default_summ["observational_summary"]["omitted_by_default"] is True
    assert default_summ["observational_summary"]["total_omitted"] >= 1
    summ = tk.get_review_summary(
        review_label="2026-W02",
        include_observational=True,
    )["data"]
    xb3_sum = [f for f in summ["finding_summaries"] if f["rule"] == "ORBIT-XB-03"]
    assert xb3_sum and xb3_sum[0]["parent_pull_request_ids"] == ["acme-org/app/99"]

    inv = tk.investigate_delivery_question(review_label="2026-W02")["data"]
    xb3_inv = [f for f in inv["track_b_findings"] if f["rule_id"] == "ORBIT-XB-03"]
    assert xb3_inv and xb3_inv[0]["parent_pull_request_ids"] == ["acme-org/app/99"]


def test_payload_compaction_omits_redundant_bloat_preserving_phase2(tmp_path: Path) -> None:
    store = LocalOrbitStore(tmp_path / "cstore")
    _write_synthetic_store(store, tmp_path / "cfix", org_key="acme-org", project_key="CORE")
    tk = OrbitV0Toolkit(store)

    inv_default = tk.investigate_delivery_question(review_label="2026-W02")["data"]
    for ta in inv_default["track_a_findings"]:
        assert "underlying_matches" not in ta
        assert "evidence_references" not in ta
    for wi in inv_default["work_items"]:
        assert "due_at" not in wi or wi["due_at"] is not None
    for ce in inv_default["code_entities"]:
        assert "source_kind" not in ce
        assert "instance_id" not in ce
    # Phase 2 pagination contract remains intact
    assert {"offset", "limit", "totals", "collections", "truncated", "has_more", "next_offset"}.issubset(
        inv_default["pagination"].keys()
    )

    # include_provenance=True restores heavy provenance fields
    inv_prov = tk.investigate_delivery_question(
        review_label="2026-W02", include_provenance=True
    )["data"]
    assert inv_prov["track_a_findings"] and "underlying_matches" in inv_prov["track_a_findings"][0]
    assert inv_prov["code_entities"] and "source_kind" in inv_prov["code_entities"][0]
