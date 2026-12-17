"""Tests for S-033 safe Jira browse base URLs, link propagation, and evidence deduplication."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from shadow_orbit.github_export import (
    GitHubExportConfig,
    export_github_rest_with_report,
)
from shadow_orbit.jira_export import JiraExportConfig, export_jira_rest_with_report
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_source_links import jira_browse_url, validate_jira_browse_base_url
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit
from shadow_orbit.validation import validate_fixture


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://issues.redhat.com", "https://issues.redhat.com"),
        ("https://issues.redhat.com/", "https://issues.redhat.com"),
        ("https://ISSUES.REDHAT.COM:443/jira/", "https://issues.redhat.com/jira"),
        ("https://jira.example.org/ctx", "https://jira.example.org/ctx"),
    ],
)
def test_validate_jira_browse_base_url_accepts_public_https(raw: str, expected: str) -> None:
    assert validate_jira_browse_base_url(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "http://issues.redhat.com",
        "https://user:pass@issues.redhat.com",
        "https://issues.redhat.com?foo=1",
        "https://issues.redhat.com#frag",
        "https://issues.redhat.com:8443",
        "https://localhost",
        "https://jira.localhost",
        "https://jira.local",
        "https://jira.internal",
        "https://router.home",
        "https://10.0.0.1.arpa",
        "https://intranet",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://[::1]",
        "https://issues.redhat.com/a/../b",
        "https://issues.redhat.com//evil",
        "https://issues.redhat.com/%2e%2e",
        "https://issues.redhat.com\n",
    ],
)
def test_validate_jira_browse_base_url_rejects_unsafe_inputs(bad: str) -> None:
    with pytest.raises(ValueError):
        validate_jira_browse_base_url(bad)
    assert jira_browse_url("issues-redhat", "WINDUP-1", browse_base_url=bad) is None


def test_jira_browse_url_cloud_and_custom_base() -> None:
    assert (
        jira_browse_url("acme-jira", "CORE-42")
        == "https://acme-jira.atlassian.net/browse/CORE-42"
    )
    assert (
        jira_browse_url("issues-redhat", "WINDUP-2705", browse_base_url="https://issues.redhat.com")
        == "https://issues.redhat.com/browse/WINDUP-2705"
    )


def _jira_server_doc(review_label: str, starts_at: str, cutoff_at: str, *, status: str = "Open") -> dict[str, Any]:
    raw_issue = {
        "id": "101",
        "key": "WINDUP-2705",
        "self": "https://issues.redhat.com/rest/api/2/issue/101",
        "fields": {
            "summary": "Changed requested limit",
            "issuetype": {"name": "Task"},
            "priority": {"name": "Major"},
            "status": {"name": status, "statusCategory": {"key": "indeterminate"}},
            "assignee": {"displayName": "Dev"},
            "created": "2020-08-01T10:00:00.000+0000",
            "updated": "2020-08-20T10:00:00.000+0000",
            "resolutiondate": None,
            "duedate": None,
        },
        "changelog": {"total": 0, "histories": []},
    }
    cfg = JiraExportConfig(
        organization_key="redhat-scale",
        organization_name="RedHat",
        team_key="windup",
        team_name="WINDUP",
        site_key="issues-redhat",
        project_key="WINDUP",
        project_name="WINDUP",
        review_label=review_label,
        starts_at=starts_at,
        ends_at_exclusive=cutoff_at,
        review_cutoff_at=cutoff_at,
        explicit_status_mapping={"Pull Request Sent": "in_progress"},
        jira_browse_base_url="https://issues.redhat.com",
    )
    return export_jira_rest_with_report({"issues": [raw_issue], "total": 1, "startAt": 0, "isLast": True}, cfg).fixture


def _gh_pr_doc(cutoff_at: str) -> dict[str, Any]:
    raw_pr = {
        "number": 68,
        "title": "WINDUP-2705 Changed requested limit",
        "body": "Fixes WINDUP-2705",
        "state": "closed",
        "draft": False,
        "user": {"login": "dev", "type": "User"},
        "head": {"ref": "WINDUP-2705", "sha": "a" * 40},
        "base": {"ref": "main"},
        "html_url": "https://github.com/windup/windup-distribution/pull/68",
        "created_at": "2020-08-18T10:00:00Z",
        "updated_at": "2020-08-19T12:00:00Z",
        "closed_at": "2020-08-19T12:00:00Z",
        "merged_at": "2020-08-19T12:00:00Z",
        "merge_commit_sha": "b" * 40,
        "commits": [],
        "reviews": [],
    }
    gcfg = GitHubExportConfig(
        source_instance_id="github-public-redhat",
        repository="windup/windup-distribution",
        source_cutoff_at=cutoff_at,
        exported_at=cutoff_at,
        organization_key="redhat-scale",
    )
    doc, _ = export_github_rest_with_report({"pull_requests": [raw_pr], "is_complete": True}, gcfg)
    return doc


def test_non_cloud_jira_links_propagate_and_evidence_deduplicates(tmp_path: Path) -> None:
    j_w1 = _jira_server_doc("2020-W34", "2020-08-17T00:00:00Z", "2020-08-24T00:00:00Z", status="Pull Request Sent")
    j_w2 = _jira_server_doc("2020-W35", "2020-08-24T00:00:00Z", "2020-08-31T00:00:00Z", status="Pull Request Sent")
    g_w1 = _gh_pr_doc("2020-08-24T00:00:00Z")
    g_w2 = _gh_pr_doc("2020-08-31T00:00:00Z")

    # Validation rejects unsafe browse_base_url injected into a fixture document.
    bad_doc = json.loads(json.dumps(j_w2))
    bad_doc["project"]["browse_base_url"] = "http://localhost:8080"
    with pytest.raises(ValueError, match="https://"):
        validate_fixture(bad_doc)

    p_j1, p_j2 = tmp_path / "j1.json", tmp_path / "j2.json"
    p_g1, p_g2 = tmp_path / "g1.json", tmp_path / "g2.json"
    p_j1.write_text(json.dumps(j_w1), encoding="utf-8")
    p_j2.write_text(json.dumps(j_w2), encoding="utf-8")
    p_g1.write_text(json.dumps(g_w1), encoding="utf-8")
    p_g2.write_text(json.dumps(g_w2), encoding="utf-8")

    store = LocalOrbitStore(tmp_path / "store")
    ingest_v0_snapshot(
        store=store, jira_fixture_path=p_j1, github_fixture_path=p_g1,
        mention_prefixes=["WINDUP"], include_pr_body_mentions=True,
    )
    ingest_v0_snapshot(
        store=store, jira_fixture_path=p_j2, github_fixture_path=p_g2,
        prior_jira_fixture_path=p_j1, prior_review_label="2020-W34",
        mention_prefixes=["WINDUP"], include_pr_body_mentions=True,
    )

    tk = OrbitV0Toolkit(store, default_organization_key="redhat-scale")
    expected_jira = "https://issues.redhat.com/browse/WINDUP-2705"
    expected_pr = "https://github.com/windup/windup-distribution/pull/68"

    summary = tk.get_review_summary("redhat-scale", "WINDUP", "2020-W35")["data"]
    assert summary["work_item_digest"][0]["source_url"] == expected_jira
    xb2 = next(f for f in summary["finding_summaries"] if f["rule"] == "ORBIT-XB-02")
    assert xb2["source_url"] == expected_jira
    assert any(u["url"] == expected_pr for u in xb2["related_urls"])

    diff = tk.compare_review_periods("redhat-scale", "WINDUP", "2020-W34", "2020-W35")["data"]
    assert diff["still_open_items"][0]["source_url"] == expected_jira
    per_xb2 = next(f for f in diff["persisting_findings"] if "ORBIT-XB-02" in f["rules"])
    assert per_xb2["source_url"] == expected_jira
    assert any(u["url"] == expected_pr for u in per_xb2["related_urls"])

    inv = tk.investigate_delivery_question("redhat-scale", "WINDUP", "2020-W35", entity_ids=["WINDUP-2705"])["data"]
    assert inv["work_items"][0]["source_url"] == expected_jira
    inv_xb2 = next(f for f in inv["track_b_findings"] if f["rule_id"] == "ORBIT-XB-02")
    assert inv_xb2["source_url"] == expected_jira
    assert any(u["url"] == expected_pr for u in inv_xb2["related_urls"])

    ev = tk.get_finding_evidence("redhat-scale", "WINDUP", "2020-W35", xb2["finding_id"])["data"]
    deref = ev["live_dereference"]
    urls = [row.get("source_url") for row in deref]
    assert urls.count(expected_jira) == 1
    assert urls.count(expected_pr) == 1  # deduplicated from multiple PR provenance refs!
    pr_row = next(row for row in deref if row.get("source_url") == expected_pr)
    assert len(pr_row["source_field_paths"]) >= 2
    assert set(pr_row["source_field_paths"]) >= {"title", "source_branch", "body"}


def test_deduplicate_live_dereference_preserves_initial_record_value() -> None:
    from shadow_orbit.v0_tools import _deduplicate_live_dereference

    rows = [
        {"fixture_id": "g1", "record_locator": "pr:1", "status": "RESOLVED", "source_url": "https://github.com/a/b/pull/1", "source_field_path": None, "field_value": {"id": 1}},
        {"fixture_id": "g1", "record_locator": "pr:1", "status": "RESOLVED", "source_url": "https://github.com/a/b/pull/1", "source_field_path": "body", "field_value": "Fixes X"},
        {"fixture_id": "g1", "record_locator": "pr:1", "status": "RESOLVED", "source_url": "https://github.com/a/b/pull/1", "source_field_path": "title", "field_value": "PR 1"},
    ]
    deduped = _deduplicate_live_dereference(rows)
    assert len(deduped) == 1
    row = deduped[0]
    assert row["source_field_path"] == "body"
    assert row["source_field_paths"] == ["body", "title"]
    assert row["field_values"] == {"record": {"id": 1}, "body": "Fixes X", "title": "PR 1"}
