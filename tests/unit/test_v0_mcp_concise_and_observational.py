"""Tests for Ticket 03: concise MCP text summaries, observational rollups, and compact portfolio digests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_mcp_server import handle_jsonrpc_message
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit


def _ingest_two_period_portfolio(tmp_path: Path) -> tuple[LocalOrbitStore, str]:
    store = LocalOrbitStore(tmp_path / "store")
    org = "acme-org"
    for project_key in ("CORE", "PLAT"):
        j1: dict[str, Any] = {
            "contract_version": "shadow-jira-fixture-v1",
            "fixture_id": f"{org}-{project_key}-w1-j",
            "organization": {"external_key": org, "name": "Acme"},
            "project": {
                "provider": "jira",
                "project_key": project_key,
                "name": project_key,
                "site_key": "acme-site",
                "browse_base_url": "https://jira.example.org",
            },
            "timezone": "UTC",
            "configuration": {
                "planning_basis": {"key": "manual", "description": "Synthetic"},
                "stalled_threshold_complete_days": 5,
                "status_mapping": {"To Do": "todo", "In Progress": "in_progress", "Done": "done"},
                "priority_mapping": {"High": "high", "Medium": "ordinary"},
            },
            "source_completeness": {
                "complete": True,
                "post_cutoff_excluded_count": 1,
                "post_cutoff_excluded_keys": [f"{project_key}-99"],
                "post_cutoff_excluded_note": (
                    "Work items created after source_cutoff_at are excluded from this snapshot."
                ),
            },
            "review_period": {
                "label": "2026-W01",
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
                    "source_url": f"https://jira.example.org/browse/{project_key}-1",
                    "title": "Closed early task",
                    "item_type": "Story",
                    "priority": "High",
                    "status": "Done",
                    "status_category": "done",
                    "assignee": "Alice",
                    "created_at": "2026-01-02T10:00:00Z",
                    "updated_at": "2026-01-05T10:00:00Z",
                    "resolved_at": "2026-01-05T10:00:00Z",
                    "planned_at_period_start": True,
                    "history_complete": True,
                    "changes": [
                        {
                            "field": "status",
                            "from": "In Progress",
                            "to": "Done",
                            "changed_at": "2026-01-05T10:00:00Z",
                        }
                    ],
                },
                {
                    "source_id": "1002",
                    "key": f"{project_key}-2",
                    "source_url": f"https://jira.example.org/browse/{project_key}-2",
                    "title": "Stalled dependency audit",
                    "item_type": "Task",
                    "priority": "Medium",
                    "status": "In Progress",
                    "status_category": "in_progress",
                    "assignee": "Bob",
                    "created_at": "2026-01-03T10:00:00Z",
                    "updated_at": "2026-01-03T10:00:00Z",
                    "planned_at_period_start": True,
                    "history_complete": True,
                    "changes": [
                        {
                            "field": "status",
                            "from": "To Do",
                            "to": "In Progress",
                            "changed_at": "2026-01-03T10:00:00Z",
                        }
                    ],
                },
            ],
        }
        j2: dict[str, Any] = {
            **j1,
            "fixture_id": f"{org}-{project_key}-w2-j",
            "source_completeness": {"complete": True},
            "review_period": {
                "label": "2026-W02",
                "starts_at": "2026-01-08T00:00:00Z",
                "ends_at_exclusive": "2026-01-15T00:00:00Z",
                "source_cutoff_at": "2026-01-15T00:00:00Z",
                "review_cutoff_at": "2026-01-15T00:00:00Z",
            },
            "work_items": [
                j1["work_items"][0],
                {
                    **j1["work_items"][1],
                    "priority": "High",
                    "due_at": "2026-01-10T00:00:00Z",
                },
            ],
        }
        gh1: dict[str, Any] = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": f"{org}-{project_key}-w1-gh",
            "source_instance": {"source_kind": "github", "instance_id": f"gh-{org}"},
            "observation_context": {
                "observation_id": f"obs-w1-{org}",
                "source_cutoff_at": "2026-01-08T00:00:00Z",
            },
            "repositories": [
                {
                    "repo_id": f"{org}/app",
                    "owner": org,
                    "name": "app",
                    "default_branch": "main",
                    "branches": [{"name": "main", "head_commit_sha": "aaaa1111bbbb2222"}],
                    "commits": [
                        {
                            "sha": "aaaa1111bbbb2222",
                            "message": f"{project_key}-1 Late W1 follow-up patch",
                            "author_login": "dev1",
                            "committed_at": "2026-01-06T12:00:00Z",
                        }
                    ],
                    "pull_requests": [],
                }
            ],
        }
        gh2: dict[str, Any] = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": f"{org}-{project_key}-w2-gh",
            "source_instance": {"source_kind": "github", "instance_id": f"gh-{org}"},
            "observation_context": {
                "observation_id": f"obs-w2-{org}",
                "source_cutoff_at": "2026-01-15T00:00:00Z",
            },
            "repositories": [
                {
                    "repo_id": f"{org}/app",
                    "owner": org,
                    "name": "app",
                    "default_branch": "main",
                    "branches": [{"name": "main", "head_commit_sha": "deadbeef12345678"}],
                    "commits": [
                        {
                            "sha": "deadbeef12345678",
                            "message": f"{project_key}-1 Post-resolution patch",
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
        j1_path = tmp_path / f"{project_key}_w1_j.json"
        j2_path = tmp_path / f"{project_key}_w2_j.json"
        g1_path = tmp_path / f"{project_key}_w1_g.json"
        g2_path = tmp_path / f"{project_key}_w2_g.json"
        j1_path.write_text(json.dumps(j1), encoding="utf-8")
        j2_path.write_text(json.dumps(j2), encoding="utf-8")
        g1_path.write_text(json.dumps(gh1), encoding="utf-8")
        g2_path.write_text(json.dumps(gh2), encoding="utf-8")
        ingest_v0_snapshot(store=store, jira_fixture_path=j1_path, github_fixture_path=g1_path)
        ingest_v0_snapshot(
            store=store,
            jira_fixture_path=j2_path,
            github_fixture_path=g2_path,
            prior_jira_fixture_path=j1_path,
        )

    tk = OrbitV0Toolkit(store, authenticated_principal="reviewer@example.com")
    created = tk.create_commitment(
        organization_key=org,
        project_key="CORE",
        origin_review_label="2026-W02",
        summary="Unblock CORE-2 by Friday",
        owner="Bob",
        due_at="2026-01-20T00:00:00Z",
        recorded_by="Bob",
        confirmed_by_human=True,
        idempotency_key="commit-core-2",
    )
    assert created["ok"] is True
    return store, org


def test_observational_rollup_and_portfolio_digests_on_summary_and_diff(tmp_path: Path) -> None:
    store, org = _ingest_two_period_portfolio(tmp_path)
    tk = OrbitV0Toolkit(store)

    # Portfolio default omits ORBIT-XB-03 and omits digests cleanly without setting any_truncated
    port = tk.get_review_summary(org, "ALL", "2026-W02")["data"]
    assert port["digests_omitted_by_default"] is True
    assert port["work_item_digest"] == []
    assert port["pull_request_summaries"] == []
    assert port["linkage_overview"]["unlinked_work_item_keys"] == []
    assert port["work_item_digest_total"] == 4
    assert port["truncation"]["any_truncated"] is False
    assert all(f["rule"] != "ORBIT-XB-03" for f in port["finding_summaries"])
    obs = port["observational_summary"]
    assert obs["omitted_by_default"] is True
    assert obs["counts_by_rule"]["ORBIT-XB-03"] == 2
    assert obs["total_omitted"] == 2
    assert 1 <= len(obs["sample_items"]) <= 3

    # Opt-in include_observational=True & include_digests=True restore full details
    port_full = tk.get_review_summary(
        org,
        "ALL",
        "2026-W02",
        include_observational=True,
        include_digests=True,
    )["data"]
    assert port_full["digests_omitted_by_default"] is False
    assert len(port_full["work_item_digest"]) == 4
    assert any(f["rule"] == "ORBIT-XB-03" for f in port_full["finding_summaries"])
    assert port_full["observational_summary"]["omitted_by_default"] is False
    assert port_full["observational_summary"]["total_omitted"] == 0

    # Single-project default keeps full digests while still rolling up ORBIT-XB-03
    single = tk.get_review_summary(org, "CORE", "2026-W02")["data"]
    assert not single.get("digests_omitted_by_default")
    assert len(single["work_item_digest"]) == 2
    assert all(f["rule"] != "ORBIT-XB-03" for f in single["finding_summaries"])
    assert single["observational_summary"]["omitted_by_default"] is True
    assert single["observational_summary"]["total_omitted"] == 1

    # Legacy post_cutoff_excluded_note wording containing source_cutoff_at is normalized to plain English
    w1_single = tk.get_review_summary(org, "CORE", "2026-W01")["data"]
    note_text = w1_single.get("post_cutoff_excluded_note") or ""
    assert "source_cutoff_at" not in note_text
    assert "excluded from this snapshot" in note_text

    # compare_review_periods rolls up ORBIT-XB-03 by default and restores with include_observational=True
    diff_default = tk.compare_review_periods(org, "ALL", "2026-W01", "2026-W02")["data"]
    for bucket in (
        "newly_appeared_findings",
        "resolved_findings",
        "persisting_findings",
        "unable_to_reassess_findings",
    ):
        assert all("ORBIT-XB-03" not in (row.get("rules") or []) for row in diff_default[bucket])
    assert diff_default["observational_summary"]["omitted_by_default"] is True
    assert diff_default["observational_summary"]["total_omitted"] >= 1

    diff_full = tk.compare_review_periods(
        org,
        "ALL",
        "2026-W01",
        "2026-W02",
        include_observational=True,
    )["data"]
    all_rows = [
        row
        for bucket in (
            "newly_appeared_findings",
            "resolved_findings",
            "persisting_findings",
            "unable_to_reassess_findings",
        )
        for row in diff_full[bucket]
    ]
    assert any("ORBIT-XB-03" in (row.get("rules") or []) for row in all_rows)
    assert diff_full["observational_summary"]["omitted_by_default"] is False


def test_mcp_tools_call_returns_concise_text_and_full_structured_content(tmp_path: Path) -> None:
    store, org = _ingest_two_period_portfolio(tmp_path)
    tk = OrbitV0Toolkit(store)

    resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "get_review_summary",
                "arguments": {
                    "organization_key": org,
                    "project_key": "ALL",
                    "review_label": "2026-W02",
                },
            },
        },
        tk,
    )
    assert resp is not None
    result = resp["result"]
    assert result["isError"] is False
    text = result["content"][0]["text"]
    assert len(text.encode("utf-8")) <= 4096
    assert "Freshness:" in text and "cutoff=" in text and "verified=" in text
    assert "CORE" in text and "PLAT" in text
    assert "https://jira.example.org/browse/CORE-2" in text
    assert "Observational rollup:" in text
    assert "structuredContent" in text
    assert "Open commitments" in text
    assert result["structuredContent"]["ok"] is True
    assert result["structuredContent"]["data"]["digests_omitted_by_default"] is True

    # compare_review_periods also emits concise plain text + full structuredContent
    diff_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "compare_review_periods",
                "arguments": {
                    "organization_key": org,
                    "project_key": "ALL",
                    "prior_review_label": "2026-W01",
                    "current_review_label": "2026-W02",
                },
            },
        },
        tk,
    )
    assert diff_resp is not None
    diff_res = diff_resp["result"]
    assert diff_res["isError"] is False
    diff_text = diff_res["content"][0]["text"]
    assert len(diff_text.encode("utf-8")) <= 4096
    assert "Transitions:" in diff_text
    assert "Observational rollup:" in diff_text
    assert "structuredContent" in diff_text
    assert diff_res["structuredContent"]["ok"] is True

    # Error payloads stay JSON in content[0].text with isError=True
    err_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "get_review_summary",
                "arguments": {
                    "organization_key": org,
                    "project_key": "UNKNOWN",
                    "review_label": "2026-W02",
                },
            },
        },
        tk,
    )
    assert err_resp is not None
    err_res = err_resp["result"]
    assert err_res["isError"] is True
    parsed_err = json.loads(err_res["content"][0]["text"])
    assert parsed_err["ok"] is False
    assert parsed_err == err_res["structuredContent"]

    # investigate_delivery_question includes findings + real status (no '(None)')
    inv_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "investigate_delivery_question",
                "arguments": {
                    "organization_key": org,
                    "project_key": "CORE",
                    "review_label": "2026-W02",
                    "entity_ids": ["CORE-2"],
                },
            },
        },
        tk,
    )
    assert inv_resp is not None
    inv_text = inv_resp["result"]["content"][0]["text"]
    assert "(None)" not in inv_text
    assert "WI CORE-2 (In Progress)" in inv_text
    assert "OVERDUE_HIGH_PRIORITY" in inv_text

    # Write tool calls preserve compact JSON in content[0].text per spec
    write_tk = OrbitV0Toolkit(store, authenticated_principal="alice")
    dec_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "record_review_decision",
                "arguments": {
                    "organization_key": org,
                    "project_key": "CORE",
                    "review_label": "2026-W02",
                    "decision_statement": "Prioritize CORE-2",
                    "recorded_by": "alice",
                    "confirmed_by_human": True,
                    "idempotency_key": "dec-core-w2",
                },
            },
        },
        write_tk,
    )
    assert dec_resp is not None
    dec_parsed = json.loads(dec_resp["result"]["content"][0]["text"])
    assert dec_parsed["ok"] is True and dec_parsed == dec_resp["result"]["structuredContent"]
