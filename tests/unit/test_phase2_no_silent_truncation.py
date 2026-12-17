"""Phase 2 tests: explicit truncation disclosure, bounded arrays, and offset pagination.

All fixtures are 100% synthetic (acme-org / SCALE / CORE).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_mcp_server import handle_jsonrpc_message
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit, TOOL_SCHEMAS


def _iso_dt(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _build_scale_fixtures(
    tmp_path: Path,
    *,
    org_key: str = "acme-org",
    project_key: str = "SCALE",
    num_issues: int = 120,
    num_prs: int = 60,
    due_dates_count: int = 70,
    post_cutoff_count: int = 0,
    prior_mode: bool = False,
) -> tuple[Path, Path]:
    base = datetime(2026, 4, 1, 9, 0, 0, tzinfo=timezone.utc)
    label = "2026-W14" if prior_mode else "2026-W15"
    starts_at = "2026-03-25T00:00:00Z" if prior_mode else "2026-04-01T00:00:00Z"
    cutoff = "2026-04-01T00:00:00Z" if prior_mode else "2026-04-15T00:00:00Z"
    ends_at = "2026-04-02T00:00:00Z" if prior_mode else "2026-04-16T00:00:00Z"

    work_items: list[dict] = []
    for i in range(1, num_issues + 1):
        created = base - timedelta(days=5) if prior_mode else base + timedelta(hours=i % 24)
        updated = created + timedelta(hours=2)
        if prior_mode:
            status = "In Progress"
            resolved_at = None
        else:
            # First 80 become Done (generating 80+ deltas), remainder stay In Progress (generating 70+ still_open)
            if i <= 80 and num_issues >= 120:
                status = "Done"
                resolved_at = _iso_dt(base + timedelta(days=2, hours=i % 12))
            else:
                status = "In Progress"
                resolved_at = None

        due_at = _iso_dt(base + timedelta(days=10)) if i <= due_dates_count else None
        changes = []
        if status == "Done":
            changes.append(
                {
                    "field": "status",
                    "from": "In Progress",
                    "to": "Done",
                    "changed_at": resolved_at,
                }
            )
        work_items.append(
            {
                "source_id": str(10000 + i),
                "key": f"{project_key}-{i}",
                "title": f"Synthetic work item {i}",
                "item_type": "Story",
                "priority": "High" if i % 3 == 0 else "Medium",
                "status": status,
                "assignee": f"dev{(i % 5) + 1}",
                "created_at": _iso_dt(created),
                "updated_at": _iso_dt(updated),
                "resolved_at": resolved_at,
                "due_at": due_at,
                "planned_at_period_start": bool(i <= 100),
                "history_complete": True,
                "changes": changes,
            }
        )

    for j in range(1, post_cutoff_count + 1):
        idx = num_issues + j
        work_items.append(
            {
                "source_id": str(20000 + j),
                "key": f"{project_key}-{idx}",
                "title": f"Post cutoff item {j}",
                "item_type": "Task",
                "priority": "Medium",
                "status": "Open",
                "created_at": "2026-04-15T12:00:00Z",
                "updated_at": "2026-04-15T12:00:00Z",
                "resolved_at": None,
                "due_at": None,
                "planned_at_period_start": False,
                "history_complete": True,
                "changes": [],
            }
        )

    jira_doc = {
        "contract_version": "shadow-jira-fixture-v1",
        "fixture_id": f"jira-{project_key.lower()}-{label}",
        "organization": {"external_key": org_key, "name": "Acme Org"},
        "team": {"external_key": "scale-eng", "name": "Scale Eng"},
        "project": {
            "provider": "jira",
            "site_key": "acme-jira",
            "project_key": project_key,
            "name": f"{project_key} Team",
        },
        "timezone": "UTC",
        "review_period": {
            "label": label,
            "starts_at": starts_at,
            "ends_at_exclusive": ends_at,
            "review_cutoff_at": cutoff,
            "source_cutoff_at": cutoff,
        },
        "configuration": {
            "planning_basis": {"key": "manual", "description": "Synthetic"},
            "stalled_threshold_complete_days": 5,
            "status_mapping": {
                "Open": "todo",
                "In Progress": "in_progress",
                "Blocked": "blocked",
                "Done": "done",
            },
            "priority_mapping": {"High": "high", "Medium": "ordinary"},
        },
        "source_completeness": {"complete": True},
        "work_items": work_items,
    }

    merged_at = "2026-03-31T10:00:00Z" if prior_mode else "2026-04-03T10:00:00Z"
    prs: list[dict] = []
    for p in range(1, num_prs + 1):
        # Reference two distinct issues per PR when num_issues >= 2*num_prs so 120 mention edges exist
        if num_issues >= num_prs * 2:
            title = f"{project_key}-{p} and {project_key}-{p + num_prs}: PR #{p}"
        else:
            title = f"{project_key}-{min(p, num_issues)}: PR #{p}"
        prs.append(
            {
                "number": p,
                "title": title,
                "state": "open" if p % 2 == 0 else "merged",
                "created_at": "2026-03-30T10:00:00Z" if prior_mode else "2026-04-02T10:00:00Z",
                "merged_at": merged_at if p % 2 == 1 else None,
                "author_login": f"dev{(p % 4) + 1}",
                "source_branch": f"feat/{project_key}-{p}",
                "target_branch": "main",
            }
        )

    gh_doc = {
        "contract_version": "shadow-github-fixture-v1",
        "fixture_id": f"gh-{project_key.lower()}-{label}",
        "source_instance": {"source_kind": "github", "instance_id": "acme-gh"},
        "observation_context": {
            "observation_id": f"obs-gh-{label}",
            "source_cutoff_at": cutoff,
        },
        "repositories": [
            {
                "repo_id": f"acme/{project_key.lower()}-svc",
                "owner": "acme",
                "name": f"{project_key.lower()}-svc",
                "pull_requests": prs,
            }
        ],
    }

    j_path = tmp_path / f"{project_key.lower()}_{label}_jira.json"
    g_path = tmp_path / f"{project_key.lower()}_{label}_gh.json"
    j_path.write_text(json.dumps(jira_doc), encoding="utf-8")
    g_path.write_text(json.dumps(gh_doc), encoding="utf-8")
    return j_path, g_path


def test_phase2_get_review_summary_truncation_disclosure_single_portfolio_and_small(tmp_path: Path):
    store = LocalOrbitStore(tmp_path / "store")
    j_path, g_path = _build_scale_fixtures(
        tmp_path,
        project_key="SCALE",
        num_issues=150,
        num_prs=60,
        due_dates_count=70,
        post_cutoff_count=5,
    )
    ingest_v0_snapshot(store=store, jira_fixture_path=j_path, github_fixture_path=g_path)

    # Second project in same org with small 5-issue snapshot
    j_small, g_small = _build_scale_fixtures(
        tmp_path,
        project_key="CORE",
        num_issues=5,
        num_prs=3,
        due_dates_count=2,
        post_cutoff_count=0,
    )
    ingest_v0_snapshot(store=store, jira_fixture_path=j_small, github_fixture_path=g_small)

    toolkit = OrbitV0Toolkit(store)

    # 1. Single-project 150-issue snapshot discloses exact counts & truncation metadata
    single = toolkit.get_review_summary("acme-org", "SCALE", "2026-W15")["data"]
    assert "truncation" in single
    trunc = single["truncation"]
    assert trunc["any_truncated"] is True
    assert "investigate_delivery_question" in trunc["hint"]
    assert trunc["work_item_digest"] == {
        "total_count": 150,
        "returned_count": 25,
        "omitted_count": 125,
        "truncated": True,
    }
    assert trunc["pull_request_summaries"] == {
        "total_count": 60,
        "returned_count": 20,
        "omitted_count": 40,
        "truncated": True,
    }
    assert trunc["populated_due_date_work_item_keys"] == {
        "total_count": 70,
        "returned_count": 50,
        "omitted_count": 20,
        "truncated": True,
    }
    for bounded_field in (
        "finding_summaries",
        "cross_repo_and_alias_links",
        "reopened_work_item_keys",
        "post_cutoff_excluded_keys",
        "unlinked_work_item_keys",
        "unresolved_reference_summary",
        "suppressed_track_b_summaries",
    ):
        assert bounded_field in trunc
        assert set(trunc[bounded_field]) == {
            "total_count",
            "returned_count",
            "omitted_count",
            "truncated",
        }
    snap_lim = store.load_review_snapshot("acme-org", "SCALE", "2026-W15")["projection"]["limitations"]
    assert snap_lim["populated_due_date_truncation"] == {
        "total_count": 70,
        "returned_count": 50,
        "omitted_count": 20,
        "truncated": True,
    }

    # 2. Portfolio "ALL" defaults omit digests without setting any_truncated, while
    #    explicit include_digests=True combines SCALE (150) + CORE (5) = 155 issues, 63 PRs
    default_port = toolkit.get_review_summary("acme-org", "ALL", "2026-W15")["data"]
    assert default_port["digests_omitted_by_default"] is True
    assert default_port["work_item_digest"] == []
    assert default_port["pull_request_summaries"] == []
    assert default_port["work_item_digest_total"] == 155

    port = toolkit.get_review_summary(
        "acme-org",
        "ALL",
        "2026-W15",
        include_digests=True,
    )["data"]
    ptrunc = port["truncation"]
    assert port["digests_omitted_by_default"] is False
    assert ptrunc["any_truncated"] is True
    assert ptrunc["work_item_digest"] == {
        "total_count": 155,
        "returned_count": 60,
        "omitted_count": 95,
        "truncated": True,
    }
    assert ptrunc["pull_request_summaries"] == {
        "total_count": 63,
        "returned_count": 40,
        "omitted_count": 23,
        "truncated": True,
    }

    # 3. Small 5-issue snapshot reports any_truncated=False
    small_sum = toolkit.get_review_summary("acme-org", "CORE", "2026-W15")["data"]
    assert small_sum["truncation"]["any_truncated"] is False
    assert small_sum["truncation"]["work_item_digest"] == {
        "total_count": 5,
        "returned_count": 5,
        "omitted_count": 0,
        "truncated": False,
    }


def test_phase2_investigate_offset_pagination_lossless_and_fail_closed(tmp_path: Path):
    store = LocalOrbitStore(tmp_path / "store")
    j_path, g_path = _build_scale_fixtures(
        tmp_path,
        project_key="SCALE",
        num_issues=120,
        num_prs=60,
        due_dates_count=10,
    )
    ingest_v0_snapshot(store=store, jira_fixture_path=j_path, github_fixture_path=g_path)
    toolkit = OrbitV0Toolkit(store)

    # Page through 120 work items, 60 PRs, and 120 mention edges in slices of 25
    seen_work_keys: list[str] = []
    seen_pr_ids: list[str] = []
    seen_mention_pairs: list[tuple[str, str]] = []
    offset = 0
    pages = 0
    while True:
        res = toolkit.investigate_delivery_question(
            "acme-org",
            "SCALE",
            "2026-W15",
            limit=25,
            offset=offset,
        )
        assert res["ok"] is True
        data = res["data"]
        pag = data["pagination"]
        assert pag["offset"] == offset
        assert pag["limit"] == 25
        assert len(data["work_items"]) <= 25
        assert len(data["code_entities"]) <= 25
        assert len(data["cross_system_relationships"]["unconfirmed_mentions"]) <= 25

        seen_work_keys.extend(w["key"] for w in data["work_items"])
        seen_pr_ids.extend(c["entity_id"] for c in data["code_entities"])
        seen_mention_pairs.extend(
            (r["subject_ref"]["entity_id"], r["object_ref"]["entity_id"])
            for r in data["cross_system_relationships"]["unconfirmed_mentions"]
        )
        pages += 1
        if not pag["has_more"]:
            assert pag["next_offset"] is None
            break
        assert pag["next_offset"] == offset + 25
        offset = pag["next_offset"]

    assert pages == 5
    assert len(seen_work_keys) == 120
    assert len(set(seen_work_keys)) == 120
    assert len(seen_pr_ids) == 60
    assert len(set(seen_pr_ids)) == 60
    assert len(seen_mention_pairs) == 120
    assert len(set(seen_mention_pairs)) == 120

    # First page must expose bounded mention arrays & explicit truncation
    p0 = toolkit.investigate_delivery_question("acme-org", "SCALE", "2026-W15", limit=25, offset=0)["data"]
    assert p0["truncation"]["any_truncated"] is True
    assert p0["truncation"]["unconfirmed_mentions"]["total_count"] == 120
    assert p0["truncation"]["unconfirmed_mentions"]["returned_count"] == 25

    # Invalid offsets fail closed
    for bad_offset in (-1, True, "0"):
        err = toolkit.investigate_delivery_question(
            "acme-org", "SCALE", "2026-W15", offset=bad_offset  # type: ignore[arg-type]
        )
        assert err["ok"] is False
        assert err["error"]["code"] == "INVALID_INPUT"


def test_phase2_compare_review_periods_bounded_without_duplicate_deltas(tmp_path: Path):
    store = LocalOrbitStore(tmp_path / "store")
    j_prior, g_prior = _build_scale_fixtures(
        tmp_path,
        project_key="SCALE",
        num_issues=150,
        num_prs=5,
        due_dates_count=10,
        prior_mode=True,
    )
    j_curr, g_curr = _build_scale_fixtures(
        tmp_path,
        project_key="SCALE",
        num_issues=150,
        num_prs=5,
        due_dates_count=10,
        prior_mode=False,
    )
    ingest_v0_snapshot(store=store, jira_fixture_path=j_prior, github_fixture_path=g_prior)
    ingest_v0_snapshot(
        store=store,
        jira_fixture_path=j_curr,
        github_fixture_path=g_curr,
        prior_jira_fixture_path=j_prior,
    )

    toolkit = OrbitV0Toolkit(store)
    single_cmp = toolkit.compare_review_periods("acme-org", "SCALE", "2026-W14", "2026-W15")["data"]
    # 150 issues: 80 became_completed + 70 remain In Progress (70 still_open_items > 25 cap)
    assert len(single_cmp["still_open_items"]) == 25
    assert single_cmp["truncation"]["any_truncated"] is True
    assert single_cmp["truncation"]["still_open_items"] == {
        "total_count": 70,
        "returned_count": 25,
        "omitted_count": 45,
        "truncated": True,
    }

    # Add CORE with 35 more deltas to push portfolio work_item_deltas past 100 (80 + 35 = 115)
    j_core_p, g_core_p = _build_scale_fixtures(
        tmp_path, project_key="CORE", num_issues=35, num_prs=1, prior_mode=True
    )
    j_core_c, g_core_c = _build_scale_fixtures(
        tmp_path, project_key="CORE", num_issues=35, num_prs=1, prior_mode=False
    )
    # Mark all 35 CORE current issues Done so CORE emits 35 became_completed deltas
    core_doc = json.loads(j_core_c.read_text(encoding="utf-8"))
    for wi in core_doc["work_items"]:
        wi["status"] = "Done"
        wi["resolved_at"] = "2026-04-03T12:00:00Z"
        wi["changes"] = [
            {"field": "status", "from": "In Progress", "to": "Done", "changed_at": "2026-04-03T12:00:00Z"}
        ]
    j_core_c.write_text(json.dumps(core_doc), encoding="utf-8")

    ingest_v0_snapshot(store=store, jira_fixture_path=j_core_p, github_fixture_path=g_core_p)
    ingest_v0_snapshot(
        store=store,
        jira_fixture_path=j_core_c,
        github_fixture_path=g_core_c,
        prior_jira_fixture_path=j_core_p,
    )

    port_cmp = toolkit.compare_review_periods("acme-org", "ALL", "2026-W14", "2026-W15")["data"]
    assert len(port_cmp["work_item_deltas"]) == 100
    assert port_cmp["truncation"]["work_item_deltas"] == {
        "total_count": 115,
        "returned_count": 100,
        "omitted_count": 15,
        "truncated": True,
    }
    # No duplicate delta list copy inside per_project
    assert "work_item_deltas" not in port_cmp["per_project"]["SCALE"]
    assert port_cmp["per_project"]["SCALE"]["work_item_delta_count"] == 80
    assert port_cmp["per_project"]["CORE"]["work_item_delta_count"] == 35


def test_phase2_mcp_stdio_advertises_offset_and_returns_pagination(tmp_path: Path):
    inv_schema = next(s for s in TOOL_SCHEMAS if s["name"] == "investigate_delivery_question")
    assert "offset" in inv_schema["inputSchema"]["properties"]

    store = LocalOrbitStore(tmp_path / "store")
    j_path, g_path = _build_scale_fixtures(tmp_path, num_issues=30, num_prs=10, due_dates_count=5)
    ingest_v0_snapshot(store=store, jira_fixture_path=j_path, github_fixture_path=g_path)
    toolkit = OrbitV0Toolkit(store)

    list_resp = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        toolkit,
    )
    assert list_resp is not None
    mcp_inv = next(t for t in list_resp["result"]["tools"] if t["name"] == "investigate_delivery_question")
    assert "offset" in mcp_inv["inputSchema"]["properties"]

    call_resp = handle_jsonrpc_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "investigate_delivery_question",
                "arguments": {
                    "organization_key": "acme-org",
                    "project_key": "SCALE",
                    "review_label": "2026-W15",
                    "limit": 10,
                    "offset": 20,
                },
            },
        },
        toolkit,
    )
    assert call_resp is not None
    assert call_resp["result"]["isError"] is False
    sc = call_resp["result"]["structuredContent"]["data"]
    assert len(sc["work_items"]) == 10
    assert sc["pagination"]["offset"] == 20
    assert sc["pagination"]["has_more"] is False
    assert sc["pagination"]["next_offset"] is None


def test_phase2_source_coverage_post_cutoff_excluded_keys_also_capped(tmp_path: Path):
    store = LocalOrbitStore(tmp_path / "store")
    j_scale, g_scale = _build_scale_fixtures(
        tmp_path,
        project_key="SCALE",
        num_issues=2,
        num_prs=1,
        due_dates_count=0,
        post_cutoff_count=105,
    )
    ingest_v0_snapshot(store=store, jira_fixture_path=j_scale, github_fixture_path=g_scale)

    j_core, g_core = _build_scale_fixtures(
        tmp_path,
        project_key="CORE",
        num_issues=2,
        num_prs=1,
        due_dates_count=0,
        post_cutoff_count=5,
    )
    ingest_v0_snapshot(store=store, jira_fixture_path=j_core, github_fixture_path=g_core)

    toolkit = OrbitV0Toolkit(store)
    single = toolkit.get_review_summary("acme-org", "SCALE", "2026-W15")["data"]
    assert len(single["post_cutoff_excluded_keys"]) == 100
    assert len(single["source_coverage"]["post_cutoff_excluded_keys"]) == 100
    assert single["post_cutoff_excluded_count"] == 105
    assert single["source_coverage"]["post_cutoff_excluded_count"] == 105

    port = toolkit.get_review_summary("acme-org", "ALL", "2026-W15")["data"]
    assert len(port["post_cutoff_excluded_keys"]) == 100
    assert len(port["source_coverage"]["post_cutoff_excluded_keys"]) == 100
    assert port["post_cutoff_excluded_count"] == 110
    assert port["source_coverage"]["post_cutoff_excluded_count"] == 110
