"""Unit and end-to-end tests for V0 snapshot ingestion, CLI loader, and MCP negotiation."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_mcp_server import (
    PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    handle_jsonrpc_message,
)
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit


REPO_ROOT = Path(__file__).resolve().parents[2]
WEEK1_JIRA = REPO_ROOT / "fixtures" / "jira" / "northstar_clean_week_1.json"
WEEK2_JIRA = REPO_ROOT / "fixtures" / "jira" / "northstar_clean_week_2.json"
LOADER_SCRIPT = REPO_ROOT / "scripts" / "load_v0_snapshot.py"


def _load_cli_module():
    spec = importlib.util.spec_from_file_location("load_v0_snapshot_cli", LOADER_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestMcpProtocolVersionNegotiation:
    @pytest.mark.parametrize("version", SUPPORTED_PROTOCOL_VERSIONS)
    def test_echoes_supported_protocol_versions(self, tmp_path: Path, version: str):
        toolkit = OrbitV0Toolkit(LocalOrbitStore(tmp_path))
        resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": version},
            },
            toolkit,
        )
        assert resp is not None
        assert resp["result"]["protocolVersion"] == version

    @pytest.mark.parametrize(
        "params",
        [
            {"protocolVersion": "2099-01-01"},
            {"protocolVersion": ""},
            {"protocolVersion": 20260728},
            {"protocolVersion": ["2026-07-28"]},
            {},
            None,
        ],
    )
    def test_falls_back_to_default_protocol_version_on_unknown_or_invalid(
        self, tmp_path: Path, params: Any
    ):
        toolkit = OrbitV0Toolkit(LocalOrbitStore(tmp_path))
        resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": params,
            },
            toolkit,
        )
        assert resp is not None
        assert resp["result"]["protocolVersion"] == PROTOCOL_VERSION


class TestV0IngestAndCliLoader:
    def test_ingest_jira_only_northstar_week1_resolves_raw_evidence(self, tmp_path: Path):
        store = LocalOrbitStore(tmp_path)
        result = ingest_v0_snapshot(
            store=store,
            jira_fixture_path=WEEK1_JIRA,
        )
        assert result["organization_key"] == "northstar-labs"
        assert result["project_key"] == "PLAT"
        assert result["review_label"] == "2026-W06"
        assert result["track_a_finding_count"] >= 1
        assert result["track_b_finding_count"] == 0
        assert result["projection"]["source_coverage"]["jira_status"] == "OBSERVED"
        assert result["projection"]["source_coverage"]["github_status"] == "NOT_REQUESTED"

        toolkit = OrbitV0Toolkit(store)
        summary = toolkit.get_review_summary("northstar-labs", "PLAT", "2026-W06")
        assert summary["ok"] is True
        first_finding_id = result["projection"]["track_a_findings"][0]["finding_id"]
        evidence = toolkit.get_finding_evidence(
            "northstar-labs", "PLAT", "2026-W06", first_finding_id
        )
        assert evidence["ok"] is True
        assert evidence["data"]["live_dereference"][0]["status"] == "RESOLVED"

    def test_ingest_jira_and_github_populates_track_b_and_dereferences_both(
        self, tmp_path: Path
    ):
        jira_doc = json.loads(WEEK1_JIRA.read_text(encoding="utf-8"))
        jira_doc["fixture_id"] = "mahout-w06-jira"
        jira_doc["organization"] = {"external_key": "apache", "name": "Apache"}
        jira_doc["team"] = {"external_key": "mahout-dev", "name": "Mahout Dev"}
        jira_doc["project"] = {
            "provider": "jira",
            "site_key": "apache-jira",
            "project_key": "MAHOUT",
            "name": "Apache Mahout",
        }
        jira_doc["work_items"] = [
            {
                "source_id": "1001",
                "key": "MAHOUT-1",
                "title": "Done item with open PR and followup commit",
                "item_type": "Task",
                "priority": "High",
                "status": "Done",
                "assignee": "alice",
                "created_at": "2026-02-01T10:00:00Z",
                "updated_at": "2026-02-04T10:00:00Z",
                "resolved_at": "2026-02-04T10:00:00Z",
                "due_at": "2026-02-12T10:00:00Z",
                "planned_at_period_start": True,
                "history_complete": True,
                "source_status_at_period_start": "To Do",
                "changes": [],
            },
            {
                "source_id": "1002",
                "key": "MAHOUT-2",
                "title": "Incomplete item with merged PR",
                "item_type": "Task",
                "priority": "High",
                "status": "In Progress",
                "assignee": "bob",
                "created_at": "2026-02-01T10:00:00Z",
                "updated_at": "2026-02-05T10:00:00Z",
                "resolved_at": None,
                "due_at": "2026-02-12T10:00:00Z",
                "planned_at_period_start": True,
                "history_complete": True,
                "source_status_at_period_start": "To Do",
                "changes": [],
            },
        ]
        jira_path = tmp_path / "mahout_jira.json"
        jira_path.write_text(json.dumps(jira_doc), encoding="utf-8")

        gh_doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "mahout-w06-gh",
            "source_instance": {"source_kind": "github", "instance_id": "gh-apache"},
            "observation_context": {
                "observation_id": "obs-gh-mahout",
                "source_cutoff_at": "2026-02-09T09:00:00Z",
            },
            "repositories": [
                {
                    "repo_id": "apache/mahout",
                    "owner": "apache",
                    "name": "mahout",
                    "commits": [
                        {
                            "sha": "abc123def456",
                            "message": "MAHOUT-1 post resolution fix",
                            "committed_at": "2026-02-06T11:00:00Z",
                        }
                    ],
                    "pull_requests": [
                        {
                            "number": 11,
                            "title": "Work MAHOUT-1",
                            "state": "open",
                            "created_at": "2026-02-03T10:00:00Z",
                            "updated_at": "2026-02-07T10:00:00Z",
                        },
                        {
                            "number": 12,
                            "title": "Complete MAHOUT-2",
                            "state": "merged",
                            "created_at": "2026-02-03T10:00:00Z",
                            "updated_at": "2026-02-06T10:00:00Z",
                            "merged_at": "2026-02-06T10:00:00Z",
                        },
                    ],
                }
            ],
        }
        gh_path = tmp_path / "mahout_gh.json"
        gh_path.write_text(json.dumps(gh_doc), encoding="utf-8")

        store = LocalOrbitStore(tmp_path / "store")
        res = ingest_v0_snapshot(
            store=store,
            jira_fixture_path=jira_path,
            github_fixture_path=gh_path,
        )
        assert res["track_b_finding_count"] == 3
        rules = {f["rule_id"] for f in res["projection"]["track_b_findings"]}
        assert rules == {"ORBIT-XB-01", "ORBIT-XB-02", "ORBIT-XB-03"}

        snap = store.load_review_snapshot("apache", "MAHOUT", "2026-W06")
        assert snap["evidence_bundle"] is not None
        assert set(snap["fixtures_by_id"].keys()) == {"mahout-w06-jira", "mahout-w06-gh"}

        toolkit = OrbitV0Toolkit(store)
        for finding in res["projection"]["track_b_findings"]:
            ev = toolkit.get_finding_evidence(
                "apache", "MAHOUT", "2026-W06", finding["finding_id"]
            )
            assert ev["ok"] is True
            assert len(ev["data"]["live_dereference"]) >= 1
            assert all(
                d["status"] == "RESOLVED" for d in ev["data"]["live_dereference"]
            )

        # Non-alpha project key requires explicit mention_prefixes
        bad_proj_doc = json.loads(jira_path.read_text(encoding="utf-8"))
        bad_proj_doc["project"]["project_key"] = "MAH-2"
        bad_proj_path = tmp_path / "mah2_jira.json"
        bad_proj_path.write_text(json.dumps(bad_proj_doc), encoding="utf-8")
        with pytest.raises(ValueError, match="mention_prefixes"):
            ingest_v0_snapshot(
                store=store,
                jira_fixture_path=bad_proj_path,
                github_fixture_path=gh_path,
            )

    def test_two_period_cli_and_mcp_continuity_flow(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ):
        cli = _load_cli_module()
        store_dir = tmp_path / "v0-store"

        # 1. Ingest Week 1 via CLI
        rc1 = cli.main(
            [
                "--store-dir",
                str(store_dir),
                "--jira-fixture",
                str(WEEK1_JIRA),
            ]
        )
        assert rc1 == 0
        out1 = json.loads(capsys.readouterr().out)
        assert out1["organization_key"] == "northstar-labs"
        assert out1["project_key"] == "PLAT"
        assert out1["review_label"] == "2026-W06"

        # 2. Record decision + commitment via MCP JSON-RPC calls
        toolkit = OrbitV0Toolkit(LocalOrbitStore(store_dir))
        dec_reply = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "record_review_decision",
                    "arguments": {
                        "organization_key": "northstar-labs",
                        "project_key": "PLAT",
                        "review_label": "2026-W06",
                        "decision_statement": "Escalate blocked PLAT items.",
                        "recorded_by": "em-lead",
                        "confirmed_by_human": True,
                        "idempotency_key": "cli-mcp-dec-1",
                        "linked_entity_ids": ["PLAT-104"],
                    },
                },
            },
            toolkit,
        )
        assert dec_reply is not None and dec_reply["result"]["isError"] is False
        decision_id = dec_reply["result"]["structuredContent"]["data"]["decision_id"]

        cmt_reply = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "create_commitment",
                    "arguments": {
                        "organization_key": "northstar-labs",
                        "project_key": "PLAT",
                        "origin_review_label": "2026-W06",
                        "origin_decision_id": decision_id,
                        "summary": "Unblock auth dependency before W7",
                        "owner": "em-lead",
                        "due_at": "2026-02-13T17:00:00Z",
                        "recorded_by": "em-lead",
                        "confirmed_by_human": True,
                        "idempotency_key": "cli-mcp-cmt-1",
                    },
                },
            },
            toolkit,
        )
        assert cmt_reply is not None and cmt_reply["result"]["isError"] is False
        commitment_id = cmt_reply["result"]["structuredContent"]["data"]["commitment_id"]

        # 3. Ingest Week 2 via CLI with prior fixture & prior label
        rc2 = cli.main(
            [
                "--store-dir",
                str(store_dir),
                "--jira-fixture",
                str(WEEK2_JIRA),
                "--prior-jira-fixture",
                str(WEEK1_JIRA),
                "--prior-review-label",
                "2026-W06",
            ]
        )
        assert rc2 == 0
        out2 = json.loads(capsys.readouterr().out)
        assert out2["review_label"] == "2026-W07"
        assert out2["open_commitment_count"] == 1

        # 4. compare_review_periods via MCP confirms commitment carried forward
        cmp_reply = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "compare_review_periods",
                    "arguments": {
                        "organization_key": "northstar-labs",
                        "project_key": "PLAT",
                        "prior_review_label": "2026-W06",
                        "current_review_label": "2026-W07",
                    },
                },
            },
            toolkit,
        )
        assert cmp_reply is not None and cmp_reply["result"]["isError"] is False
        progression = cmp_reply["result"]["structuredContent"]["data"][
            "commitment_progression"
        ]
        assert len(progression) == 1
        assert progression[0]["external_key"] == commitment_id
        assert progression[0]["current_status"] == "open"
        assert progression[0]["overdue_in_current"] is True

    def test_cli_flags_exit_codes_and_overwrite_conflict(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ):
        cli = _load_cli_module()
        monkeypatch.delenv("ORBIT_STORE_DIR", raising=False)

        # Missing --store-dir -> exit code 2
        rc_missing = cli.main(["--jira-fixture", str(WEEK1_JIRA)])
        cap = capsys.readouterr()
        assert rc_missing == 2
        assert cap.out == ""
        assert "ORBIT_STORE_DIR" in cap.err

        store_dir = tmp_path / "cli-store"
        md_out = tmp_path / "out" / "week1.md"

        # --print-markdown and --output-markdown
        rc_md = cli.main(
            [
                "--store-dir",
                str(store_dir),
                "--jira-fixture",
                str(WEEK1_JIRA),
                "--print-markdown",
                "--output-markdown",
                str(md_out),
            ]
        )
        cap_md = capsys.readouterr()
        assert rc_md == 0
        assert "# ORBIT Review Brief" in cap_md.out
        assert md_out.read_text(encoding="utf-8") == cap_md.out

        # Conflicting overwrite for existing 2026-W06 snapshot -> non-zero exit + clean stderr
        altered = json.loads(WEEK1_JIRA.read_text(encoding="utf-8"))
        altered["fixture_id"] = "altered-conflict-week-1"
        altered_path = tmp_path / "altered_w1.json"
        altered_path.write_text(json.dumps(altered), encoding="utf-8")

        rc_conflict = cli.main(
            [
                "--store-dir",
                str(store_dir),
                "--jira-fixture",
                str(altered_path),
            ]
        )
        cap_conflict = capsys.readouterr()
        assert rc_conflict == 1
        assert cap_conflict.out == ""
        assert "already exists with different content" in cap_conflict.err
        assert "Traceback" not in cap_conflict.err
