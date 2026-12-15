"""Synthetic TDD tests for closed-loop continuity MCP tools (S-005, S-024, S-026, S-027/S-032, S-033):
- Tool 1: update_commitment_status
- Tool 2: record_finding_disposition
- Live stdio JSON-RPC server verification (8 tools)
"""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit


def _make_synthetic_jira_doc(
    *,
    org_key: str = "acme-org",
    project_key: str = "CORE",
    label: str = "2026-W06",
    starts_at: str = "2026-02-02T09:00:00Z",
    ends_at_exclusive: str = "2026-02-09T00:00:00Z",
    source_cutoff_at: str = "2026-02-09T09:00:00Z",
    review_cutoff_at: str = "2026-02-09T09:00:00Z",
    work_items: list[dict] | None = None,
) -> dict:
    if work_items is None:
        work_items = [
            {
                "source_id": "1001",
                "key": f"{project_key}-1",
                "title": "Harden scheduler retry backoff",
                "item_type": "Story",
                "priority": "High",
                "status": "Blocked",
                "status_category": "in_progress",
                "created_at": "2026-01-25T10:00:00Z",
                "updated_at": "2026-02-06T10:00:00Z",
                "due_at": "2026-02-05T00:00:00Z",
                "planned_at_period_start": True,
                "history_complete": True,
                "changes": [
                    {
                        "field": "status",
                        "from": "In Progress",
                        "to": "Blocked",
                        "changed_at": "2026-02-04T10:00:00Z",
                    }
                ],
            },
            {
                "source_id": "1002",
                "key": f"{project_key}-2",
                "title": "Clean up telemetry emitter",
                "item_type": "Task",
                "priority": "High",
                "status": "In Progress",
                "status_category": "in_progress",
                "created_at": "2026-01-26T10:00:00Z",
                "updated_at": "2026-02-07T10:00:00Z",
                "due_at": "2026-02-04T00:00:00Z",
                "planned_at_period_start": True,
                "history_complete": True,
                "changes": [],
            },
        ]
    return {
        "contract_version": "shadow-jira-fixture-v1",
        "fixture_id": f"{org_key}-{project_key}-{label}",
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
            "status_mapping": {
                "To Do": "todo",
                "In Progress": "in_progress",
                "Blocked": "in_progress",
                "Done": "done",
            },
            "priority_mapping": {"High": "high", "Medium": "ordinary"},
        },
        "source_completeness": {"complete": True},
        "review_period": {
            "label": label,
            "starts_at": starts_at,
            "ends_at_exclusive": ends_at_exclusive,
            "source_cutoff_at": source_cutoff_at,
            "review_cutoff_at": review_cutoff_at,
        },
        "team": {"external_key": f"{project_key.lower()}-team", "name": f"{project_key} Team"},
        "work_items": work_items,
    }


def _seed_snapshot(
    store: LocalOrbitStore,
    base_dir: Path,
    *,
    org_key: str = "acme-org",
    project_key: str = "CORE",
    label: str = "2026-W06",
    jira_doc: dict | None = None,
    prior_jira_path: Path | None = None,
    prior_review_label: str | None = None,
) -> tuple[Path, dict]:
    doc = jira_doc or _make_synthetic_jira_doc(org_key=org_key, project_key=project_key, label=label)
    base_dir.mkdir(parents=True, exist_ok=True)
    doc_path = base_dir / f"{org_key}_{project_key}_{label}.json"
    doc_path.write_text(json.dumps(doc), encoding="utf-8")
    ingest_v0_snapshot(
        store=store,
        jira_fixture_path=doc_path,
        prior_jira_fixture_path=prior_jira_path,
        prior_review_label=prior_review_label,
    )
    return doc_path, store.load_review_snapshot(org_key, project_key, label)


class TestUpdateCommitmentStatus:
    def test_requires_human_confirmation_and_validates_inputs(self, tmp_path: Path) -> None:
        store = LocalOrbitStore(tmp_path / "store")
        _seed_snapshot(store, tmp_path / "fix", org_key="acme-org", project_key="CORE", label="2026-W06")
        cmt = store.create_commitment(
            organization_key="acme-org",
            project_key="CORE",
            origin_review_label="2026-W06",
            summary="Unblock CORE-1 scheduler dependency",
            owner="alice",
            due_at="2026-02-12T10:00:00Z",
            recorded_by="em-alice",
            idempotency_key="cmt-1",
        )
        toolkit = OrbitV0Toolkit(store)

        # Missing / false confirmed_by_human -> CONFIRMATION_REQUIRED before any store write
        err_omitted = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=cmt.commitment_id,
            new_status="COMPLETED",
        )
        assert err_omitted["ok"] is False
        assert err_omitted["error"]["code"] == "CONFIRMATION_REQUIRED"

        err_false = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=cmt.commitment_id,
            new_status="COMPLETED",
            confirmed_by_human=False,
        )
        assert err_false["ok"] is False
        assert err_false["error"]["code"] == "CONFIRMATION_REQUIRED"
        assert store.get_commitment("acme-org", "CORE", cmt.commitment_id).status == "open"

        # Invalid status fails closed
        err_status = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=cmt.commitment_id,
            new_status="OPEN",
            confirmed_by_human=True,
        )
        assert err_status["ok"] is False
        assert err_status["error"]["code"] == "INVALID_INPUT"

        # Missing commitment fails closed
        err_missing = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id="cmt_nonexistent",
            new_status="COMPLETED",
            confirmed_by_human=True,
        )
        assert err_missing["ok"] is False
        assert err_missing["error"]["code"] in ("NOT_FOUND", "COMMITMENT_NOT_FOUND")

    def test_idempotency_replay_conflict_and_multi_org_isolation(self, tmp_path: Path) -> None:
        store = LocalOrbitStore(tmp_path / "store")
        _seed_snapshot(store, tmp_path / "fix", org_key="acme-org", project_key="CORE", label="2026-W06")
        cmt = store.create_commitment(
            organization_key="acme-org",
            project_key="CORE",
            origin_review_label="2026-W06",
            summary="Verify failover test run",
            owner="bob",
            due_at="2026-02-12T10:00:00Z",
            recorded_by="em-alice",
            idempotency_key="cmt-k1",
        )
        toolkit = OrbitV0Toolkit(store)

        # Single-org auto-resolution succeeds when organization_key is omitted
        first = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=cmt.commitment_id,
            new_status="COMPLETED",
            confirmed_by_human=True,
            note="Verified green in staging",
            idempotency_key="upd-k1",
        )
        assert first["ok"] is True
        assert first["data"]["status"] == "completed"

        # Identical idempotency replay succeeds cleanly without creating duplicate rows
        replay = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=cmt.commitment_id,
            new_status="COMPLETED",
            confirmed_by_human=True,
            note="Verified green in staging",
            idempotency_key="upd-k1",
        )
        assert replay["ok"] is True
        assert replay["data"]["commitment_id"] == cmt.commitment_id
        assert replay["data"]["status"] == "completed"

        # Conflicting payload with same idempotency_key fails closed with CONFLICT
        conflict = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=cmt.commitment_id,
            new_status="CANCELLED",
            confirmed_by_human=True,
            note="Changed mind",
            idempotency_key="upd-k1",
        )
        assert conflict["ok"] is False
        assert conflict["error"]["code"] == "CONFLICT"

        # Different idempotency key on already-terminal commitment also fails closed (CONFLICT)
        retransition = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=cmt.commitment_id,
            new_status="CANCELLED",
            confirmed_by_human=True,
            idempotency_key="upd-k2",
        )
        assert retransition["ok"] is False
        assert retransition["error"]["code"] == "CONFLICT"

        # Multi-org S-033 fail-closed without leaking org names
        _seed_snapshot(store, tmp_path / "fix", org_key="beta-org", project_key="CORE", label="2026-W06")
        multi_err = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=cmt.commitment_id,
            new_status="COMPLETED",
            confirmed_by_human=True,
        )
        assert multi_err["ok"] is False
        assert multi_err["error"]["code"] == "INVALID_INPUT"
        assert "acme-org" not in multi_err["error"]["message"]
        assert "beta-org" not in multi_err["error"]["message"]

    def test_two_period_continuity_across_completed_cancelled_superseded(self, tmp_path: Path) -> None:
        store = LocalOrbitStore(tmp_path / "store")
        w1_doc = _make_synthetic_jira_doc(
            org_key="acme-org",
            project_key="CORE",
            label="2026-W06",
            starts_at="2026-02-02T09:00:00Z",
            ends_at_exclusive="2026-02-09T00:00:00Z",
            source_cutoff_at="2026-02-09T09:00:00Z",
            review_cutoff_at="2026-02-09T09:00:00Z",
        )
        w2_doc = _make_synthetic_jira_doc(
            org_key="acme-org",
            project_key="CORE",
            label="2026-W07",
            starts_at="2026-02-09T09:00:00Z",
            ends_at_exclusive="2026-02-16T00:00:00Z",
            source_cutoff_at="2026-02-16T09:00:00Z",
            review_cutoff_at="2026-02-16T09:00:00Z",
        )
        for wi in w2_doc["work_items"]:
            wi["updated_at"] = "2026-02-14T10:00:00Z"
            for ch in wi.get("changes", []):
                ch["changed_at"] = "2026-02-14T10:00:00Z"
        w1_path, _ = _seed_snapshot(
            store,
            tmp_path / "fix",
            org_key="acme-org",
            project_key="CORE",
            label="2026-W06",
            jira_doc=w1_doc,
        )

        # Create 4 commitments in Cycle 1
        c_comp = store.create_commitment(
            organization_key="acme-org",
            project_key="CORE",
            origin_review_label="2026-W06",
            summary="Ship retry jitter",
            owner="alice",
            due_at="2026-02-12T10:00:00Z",
            recorded_by="em-alice",
            idempotency_key="c-comp",
        )
        c_canc = store.create_commitment(
            organization_key="acme-org",
            project_key="CORE",
            origin_review_label="2026-W06",
            summary="Old legacy migration",
            owner="bob",
            due_at="2026-02-12T10:00:00Z",
            recorded_by="em-alice",
            idempotency_key="c-canc",
        )
        c_sup = store.create_commitment(
            organization_key="acme-org",
            project_key="CORE",
            origin_review_label="2026-W06",
            summary="Initial schema draft",
            owner="carol",
            due_at="2026-02-12T10:00:00Z",
            recorded_by="em-alice",
            idempotency_key="c-sup",
        )
        c_open = store.create_commitment(
            organization_key="acme-org",
            project_key="CORE",
            origin_review_label="2026-W06",
            summary="Monitor memory usage",
            owner="dave",
            due_at="2026-02-18T10:00:00Z",
            recorded_by="em-alice",
            idempotency_key="c-open",
        )
        c_replacement = store.create_commitment(
            organization_key="acme-org",
            project_key="CORE",
            origin_review_label="2026-W07",
            summary="Revised schema v2",
            owner="carol",
            due_at="2026-02-20T10:00:00Z",
            recorded_by="em-alice",
            idempotency_key="c-rep",
        )

        # Ingest Cycle 2 snapshot BEFORE transitioning commitments, then transition via MCP toolkit
        _seed_snapshot(
            store,
            tmp_path / "fix",
            org_key="acme-org",
            project_key="CORE",
            label="2026-W07",
            jira_doc=w2_doc,
            prior_jira_path=w1_path,
            prior_review_label="2026-W06",
        )
        toolkit = OrbitV0Toolkit(store)

        res1 = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=c_comp.commitment_id,
            new_status="COMPLETED",
            confirmed_by_human=True,
            note="Merged PR and verified",
        )
        res2 = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=c_canc.commitment_id,
            new_status="CANCELLED",
            confirmed_by_human=True,
            note="No longer needed",
        )
        res3 = toolkit.update_commitment_status(
            project_key="CORE",
            commitment_id=c_sup.commitment_id,
            new_status="SUPERSEDED",
            confirmed_by_human=True,
            superseded_by_commitment_id=c_replacement.commitment_id,
            note="Replaced by schema v2",
        )
        assert res1["ok"] is True and res2["ok"] is True and res3["ok"] is True

        # 1. export_prior_human_state reflects all 3 terminal transitions cleanly
        hs = store.export_prior_human_state("acme-org", "CORE", "2026-W06", "2026-W07")
        by_id = {c.external_key: c for c in hs.commitments}
        assert by_id[c_comp.commitment_id].status_at_current_preparation == "completed"
        assert by_id[c_canc.commitment_id].status_at_current_preparation == "cancelled"
        assert by_id[c_sup.commitment_id].status_at_current_preparation == "superseded"
        assert by_id[c_open.commitment_id].status_at_current_preparation == "open"

        # 2. get_review_summary in Cycle 2 reflects updated commitment buckets & removes closed from open_count
        summ = toolkit.get_review_summary(project_key="CORE", review_label="2026-W07")
        assert summ["ok"] is True
        counts = summ["data"]["commitment_counts"]
        assert counts["open_count"] == 2  # Carry-forward plus the replacement created for this review.
        assert summ["data"]["at_preparation"]["commitment_counts"]["open_count"] == 4
        assert counts["completed_count"] == 1
        assert counts["cancelled_count"] == 1
        assert counts["superseded_count"] == 1

        # 3. compare_review_periods reflects terminal statuses in commitment_progression
        cmp_res = toolkit.compare_review_periods(
            project_key="CORE",
            prior_review_label="2026-W06",
            current_review_label="2026-W07",
        )
        assert cmp_res["ok"] is True
        prog_by_id = {
            c["external_key"]: c for c in cmp_res["data"]["commitment_progression"]
        }
        assert prog_by_id[c_comp.commitment_id]["current_status"] == "completed"
        assert prog_by_id[c_canc.commitment_id]["current_status"] == "cancelled"
        assert prog_by_id[c_sup.commitment_id]["current_status"] == "superseded"
        assert prog_by_id[c_open.commitment_id]["current_status"] == "open"


class TestRecordFindingDisposition:
    def test_validation_confirmation_and_finding_existence(self, tmp_path: Path) -> None:
        store = LocalOrbitStore(tmp_path / "store")
        _, snap = _seed_snapshot(
            store, tmp_path / "fix", org_key="acme-org", project_key="CORE", label="2026-W06"
        )
        finding_id = snap["projection"]["track_a_findings"][0]["finding_id"]
        toolkit = OrbitV0Toolkit(store)

        # CONFIRMATION_REQUIRED when omitted or false
        err_omit = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id=finding_id,
            disposition="ACKNOWLEDGED",
        )
        assert err_omit["ok"] is False
        assert err_omit["error"]["code"] == "CONFIRMATION_REQUIRED"

        err_false = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id=finding_id,
            disposition="ACKNOWLEDGED",
            confirmed_by_human=False,
        )
        assert err_false["ok"] is False
        assert err_false["error"]["code"] == "CONFIRMATION_REQUIRED"

        # Invalid disposition fails closed with INVALID_INPUT
        err_disp = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id=finding_id,
            disposition="IGNORED",
            confirmed_by_human=True,
        )
        assert err_disp["ok"] is False
        assert err_disp["error"]["code"] == "INVALID_INPUT"

        # Nonexistent finding_id in valid snapshot fails closed with FINDING_NOT_FOUND
        err_missing_f = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id="finding_does_not_exist",
            disposition="ACKNOWLEDGED",
            confirmed_by_human=True,
        )
        assert err_missing_f["ok"] is False
        assert err_missing_f["error"]["code"] == "FINDING_NOT_FOUND"

        # Missing snapshot fails closed with NOT_FOUND
        err_missing_snap = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W99",
            finding_id=finding_id,
            disposition="ACKNOWLEDGED",
            confirmed_by_human=True,
        )
        assert err_missing_snap["ok"] is False
        assert err_missing_snap["error"]["code"] == "NOT_FOUND"

        # Multi-org S-033 fail-closed without leaking org names when organization_key is omitted
        _seed_snapshot(
            store, tmp_path / "fix", org_key="beta-org", project_key="CORE", label="2026-W06"
        )
        multi_err = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id=finding_id,
            disposition="ACKNOWLEDGED",
            confirmed_by_human=True,
        )
        assert multi_err["ok"] is False
        assert multi_err["error"]["code"] == "INVALID_INPUT"
        assert "acme-org" not in multi_err["error"]["message"]
        assert "beta-org" not in multi_err["error"]["message"]

    def test_idempotency_append_only_latest_wins_and_multi_period_visibility(
        self, tmp_path: Path
    ) -> None:
        store = LocalOrbitStore(tmp_path / "store")
        w1_doc = _make_synthetic_jira_doc(
            org_key="acme-org",
            project_key="CORE",
            label="2026-W06",
            starts_at="2026-02-02T09:00:00Z",
            ends_at_exclusive="2026-02-09T00:00:00Z",
            source_cutoff_at="2026-02-09T09:00:00Z",
            review_cutoff_at="2026-02-09T09:00:00Z",
        )
        w2_doc = _make_synthetic_jira_doc(
            org_key="acme-org",
            project_key="CORE",
            label="2026-W07",
            starts_at="2026-02-09T09:00:00Z",
            ends_at_exclusive="2026-02-16T00:00:00Z",
            source_cutoff_at="2026-02-16T09:00:00Z",
            review_cutoff_at="2026-02-16T09:00:00Z",
        )
        for wi in w2_doc["work_items"]:
            wi["updated_at"] = "2026-02-14T10:00:00Z"
            for ch in wi.get("changes", []):
                ch["changed_at"] = "2026-02-14T10:00:00Z"
        w1_path, snap1 = _seed_snapshot(
            store, tmp_path / "fix", org_key="acme-org", project_key="CORE", label="2026-W06", jira_doc=w1_doc
        )
        _, snap2 = _seed_snapshot(
            store,
            tmp_path / "fix",
            org_key="acme-org",
            project_key="CORE",
            label="2026-W07",
            jira_doc=w2_doc,
            prior_jira_path=w1_path,
            prior_review_label="2026-W06",
        )
        findings1 = snap1["projection"]["track_a_findings"]
        assert len(findings1) >= 2
        f_first = findings1[0]["finding_id"]
        f_second = findings1[1]["finding_id"]

        toolkit = OrbitV0Toolkit(store)

        # First disposition + idempotent replay + conflict
        r1 = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id=f_first,
            disposition="DISCUSSED",
            confirmed_by_human=True,
            rationale="Discussed in Monday sync",
            idempotency_key="disp-k1",
        )
        assert r1["ok"] is True
        assert r1["data"]["disposition"] == "DISCUSSED"

        r1_replay = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id=f_first,
            disposition="DISCUSSED",
            confirmed_by_human=True,
            rationale="Discussed in Monday sync",
            idempotency_key="disp-k1",
        )
        assert r1_replay["ok"] is True
        assert r1_replay["data"]["disposition_id"] == r1["data"]["disposition_id"]

        r1_conflict = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id=f_first,
            disposition="DEFERRED",
            confirmed_by_human=True,
            rationale="Changed rationale",
            idempotency_key="disp-k1",
        )
        assert r1_conflict["ok"] is False
        assert r1_conflict["error"]["code"] == "CONFLICT"

        # Append-only re-disposition with different/omitted idempotency_key -> both rows preserved, latest wins
        r2 = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W06",
            finding_id=f_first,
            disposition="DEFERRED",
            confirmed_by_human=True,
            rationale="Defer until API freeze",
        )
        assert r2["ok"] is True
        assert r2["data"]["disposition"] == "DEFERRED"

        history = store.list_finding_dispositions("acme-org", "CORE", review_label="2026-W06", finding_id=f_first)
        assert [h.disposition for h in history] == ["DISCUSSED", "DEFERRED"]

        # Verify ledger JSONL rows contain payload_sha256
        ledger_file = (
            Path(tmp_path / "store")
            / "orgs"
            / "acme-org"
            / "projects"
            / "CORE"
            / "ledger"
            / "finding_dispositions.jsonl"
        )
        rows = [json.loads(line) for line in ledger_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(rows) == 2
        assert all(isinstance(row.get("payload_sha256"), str) and len(row["payload_sha256"]) == 64 for row in rows)

        # Visibility on get_review_summary: f_first has latest ("DEFERRED"); undispositioned f_second omits "disposition"
        summ_w1 = toolkit.get_review_summary(project_key="CORE", review_label="2026-W06")
        assert summ_w1["ok"] is True
        by_fid = {row["finding_id"]: row for row in summ_w1["data"]["finding_summaries"]}
        assert by_fid[f_first]["disposition"] == "DEFERRED"
        assert "disposition" not in by_fid[f_second]

        # Visibility across periods on compare_review_periods: persisting finding carries disposition from prior period
        cmp_res = toolkit.compare_review_periods(
            project_key="CORE",
            prior_review_label="2026-W06",
            current_review_label="2026-W07",
        )
        assert cmp_res["ok"] is True
        pers_by_prior = {
            row["prior_finding_id"]: row for row in cmp_res["data"]["persisting_findings"]
        }
        assert pers_by_prior[f_first]["disposition"] == "DEFERRED"
        assert pers_by_prior[f_first]["prior_disposition"] == "DEFERRED"
        assert "disposition" not in pers_by_prior[f_second]

        # Current period re-disposition overrides disposition cleanly while keeping prior_disposition
        f_first_w2 = pers_by_prior[f_first]["current_finding_id"]
        r3 = toolkit.record_finding_disposition(
            project_key="CORE",
            review_label="2026-W07",
            finding_id=f_first_w2,
            disposition="RESOLVED",
            confirmed_by_human=True,
            rationale="Fix deployed in W07",
        )
        assert r3["ok"] is True
        cmp_res2 = toolkit.compare_review_periods(
            project_key="CORE",
            prior_review_label="2026-W06",
            current_review_label="2026-W07",
        )
        pers_by_prior2 = {
            row["prior_finding_id"]: row for row in cmp_res2["data"]["persisting_findings"]
        }
        assert pers_by_prior2[f_first]["disposition"] == "RESOLVED"
        assert pers_by_prior2[f_first]["prior_disposition"] == "DEFERRED"


def test_live_stdio_jsonrpc_lists_8_tools_and_executes_both_closed_loop_tools(tmp_path: Path) -> None:
    store_dir = tmp_path / "mcp_store"
    store = LocalOrbitStore(store_dir)
    _, snap1 = _seed_snapshot(
        store, tmp_path / "fix", org_key="acme-org", project_key="CORE", label="2026-W06"
    )
    finding_id = snap1["projection"]["track_a_findings"][0]["finding_id"]
    cmt = store.create_commitment(
        organization_key="acme-org",
        project_key="CORE",
        origin_review_label="2026-W06",
        summary="Resolve CORE-1 blocker",
        owner="alice",
        due_at="2026-02-12T10:00:00Z",
        recorded_by="em-alice",
        idempotency_key="mcp-cmt-1",
    )

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "shadow_orbit.v0_mcp_server",
            "--store-dir",
            str(store_dir),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")},
    )
    assert proc.stdin is not None and proc.stdout is not None

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "record_finding_disposition",
                "arguments": {
                    "project_key": "CORE",
                    "review_label": "2026-W06",
                    "finding_id": finding_id,
                    "disposition": "ACKNOWLEDGED",
                    "confirmed_by_human": True,
                    "rationale": "Tracked in sprint sync",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "update_commitment_status",
                "arguments": {
                    "project_key": "CORE",
                    "commitment_id": cmt.commitment_id,
                    "new_status": "COMPLETED",
                    "confirmed_by_human": True,
                    "note": "Completed in W06 follow-up",
                },
            },
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "get_review_summary",
                "arguments": {
                    "project_key": "CORE",
                    "review_label": "2026-W06",
                },
            },
        },
    ]
    for req in requests:
        proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.close()
    responses = [json.loads(line) for line in proc.stdout.read().splitlines() if line.strip()]
    rc = proc.wait(timeout=10)
    assert rc == 0
    assert len(responses) == 5

    listed_tools = [t["name"] for t in responses[1]["result"]["tools"]]
    assert len(listed_tools) == 9
    assert "list_accessible_projects" in listed_tools
    assert "update_commitment_status" in listed_tools
    assert "record_finding_disposition" in listed_tools

    disp_res = responses[2]["result"]["structuredContent"]
    assert responses[2]["result"]["isError"] is False
    assert disp_res["ok"] is True
    assert disp_res["data"]["disposition"] == "ACKNOWLEDGED"

    cmt_res = responses[3]["result"]["structuredContent"]
    assert responses[3]["result"]["isError"] is False
    assert cmt_res["ok"] is True
    assert cmt_res["data"]["status"] == "completed"

    summ_res = responses[4]["result"]["structuredContent"]
    assert responses[4]["result"]["isError"] is False
    assert any(
        row["finding_id"] == finding_id and row.get("disposition") == "ACKNOWLEDGED"
        for row in summ_res["data"]["finding_summaries"]
    )
