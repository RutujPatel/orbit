"""Phase 3 tests: Jira REST/CSV export-to-fixture transformation module.

All inputs are 100% synthetic (acme-org / CORE / LEGACY). Zero network calls,
zero live credentials, and zero benchmark/customer data are used.
"""

from __future__ import annotations

import json
from pathlib import Path

from shadow_orbit.jira_export import (
    JiraExportConfig,
    export_jira_csv_to_fixture,
    export_jira_csv_with_report,
    export_jira_rest_to_fixture,
    export_jira_rest_with_report,
)
from shadow_orbit.normalization import normalize_fixture
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.validation import validate_fixture


def _make_config(**overrides) -> JiraExportConfig:
    defaults = dict(
        organization_key="acme-org",
        organization_name="Acme Org",
        team_key="core-eng",
        team_name="Core Engineering",
        site_key="acme-jira",
        project_key="CORE",
        project_name="Core Delivery",
        timezone="UTC",
        review_label="2026-W12",
        starts_at="2026-03-10T00:00:00Z",
        ends_at_exclusive="2026-03-21T00:00:00Z",
        review_cutoff_at="2026-03-20T00:00:00Z",
        source_cutoff_at="2026-03-20T00:00:00Z",
        priority_mapping={"High": "high", "Medium": "ordinary"},
    )
    defaults.update(overrides)
    return JiraExportConfig(**defaults)


def _rest_issue(
    *,
    issue_id: str,
    key: str,
    summary: str = "Synthetic issue",
    issue_type: str = "Story",
    priority: str = "Medium",
    status_name: str = "In Progress",
    status_cat_key: str = "indeterminate",
    created: str = "2026-03-01T10:00:00Z",
    updated: str = "2026-03-05T10:00:00Z",
    resolutiondate: str | None = None,
    duedate: str | None = None,
    assignee: str | None = "Alice",
    changelog: dict | None = ...,  # type: ignore[assignment]
) -> dict:
    fields: dict = {
        "summary": summary,
        "issuetype": {"name": issue_type},
        "priority": {"name": priority} if priority is not None else None,
        "status": {
            "name": status_name,
            "statusCategory": {"key": status_cat_key},
        },
        "created": created,
        "updated": updated,
        "resolutiondate": resolutiondate,
        "duedate": duedate,
        "assignee": {"displayName": assignee} if assignee is not None else None,
    }
    doc: dict = {"id": issue_id, "key": key, "fields": fields}
    if changelog is not ...:
        doc["changelog"] = changelog
    return doc


def test_phase3_rest_bulkfetch_offsets_truncated_and_missing_changelog(tmp_path: Path):
    # CORE-1: complete changelog with +0530 / -0700 offsets
    i1 = _rest_issue(
        issue_id="1001",
        key="CORE-1",
        status_name="Done",
        status_cat_key="done",
        priority="High",
        created="2026-03-02T15:30:00+05:30",  # 2026-03-02T10:00:00Z
        updated="2026-03-15T09:00:00-07:00",  # 2026-03-15T16:00:00Z
        resolutiondate="2026-03-15T09:00:00-07:00",
        duedate="2026-03-25T12:00:00+02:00",  # 2026-03-25T10:00:00Z
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 1,
            "histories": [
                {
                    "id": "501",
                    "created": "2026-03-15T09:00:00-07:00",
                    "items": [
                        {
                            "field": "status",
                            "fromString": "In Progress",
                            "toString": "Done",
                        }
                    ],
                }
            ],
        },
    )
    # CORE-2: truncated changelog (total=145, len(histories)=2) -> history_complete=False
    i2 = _rest_issue(
        issue_id="1002",
        key="CORE-2",
        status_name="Done",
        status_cat_key="done",
        changelog={
            "startAt": 0,
            "maxResults": 2,
            "total": 145,
            "histories": [
                {
                    "id": "601",
                    "created": "2026-03-04T10:00:00Z",
                    "items": [{"field": "status", "fromString": "Open", "toString": "In Progress"}],
                },
                {
                    "id": "602",
                    "created": "2026-03-12T10:00:00Z",
                    "items": [{"field": "status", "fromString": "In Progress", "toString": "Done"}],
                },
            ],
        },
    )
    # CORE-3: missing changelog completely -> history_complete=False
    i3 = _rest_issue(issue_id="1003", key="CORE-3", status_name="Open", status_cat_key="new")
    # CORE-4: zero changes WITH explicit total=0 -> history_complete=True (never inferred from len(changes))
    i4 = _rest_issue(
        issue_id="1004",
        key="CORE-4",
        status_name="Open",
        status_cat_key="new",
        changelog={"startAt": 0, "maxResults": 100, "total": 0, "histories": []},
    )
    # CORE-5: changelog present with histories, but missing total/isLast -> history_complete=False
    i5 = _rest_issue(
        issue_id="1005",
        key="CORE-5",
        status_name="Done",
        status_cat_key="done",
        changelog={
            "histories": [
                {
                    "id": "701",
                    "created": "2026-03-11T10:00:00Z",
                    "items": [{"field": "status", "fromString": "Open", "toString": "Done"}],
                }
            ]
        },
    )

    cfg = _make_config(explicit_status_mapping={"In Progress": "in_progress"})
    bundle = export_jira_rest_with_report({"issues": [i1, i2, i3, i4, i5], "issueErrors": []}, cfg)
    doc = bundle.fixture

    assert doc["contract_version"] == "shadow-jira-fixture-v1"
    by_key = {w["key"]: w for w in doc["work_items"]}
    assert by_key["CORE-1"]["created_at"] == "2026-03-02T10:00:00Z"
    assert by_key["CORE-1"]["updated_at"] == "2026-03-15T16:00:00Z"
    assert by_key["CORE-1"]["resolved_at"] == "2026-03-15T16:00:00Z"
    assert by_key["CORE-1"]["due_at"] == "2026-03-25T10:00:00Z"
    assert by_key["CORE-1"]["changes"][0]["changed_at"] == "2026-03-15T16:00:00Z"

    assert by_key["CORE-1"]["history_complete"] is True
    assert by_key["CORE-2"]["history_complete"] is False
    assert by_key["CORE-3"]["history_complete"] is False
    assert by_key["CORE-4"]["history_complete"] is True
    assert by_key["CORE-5"]["history_complete"] is False

    # Validate -> Normalize -> Ingest pipeline succeeds cleanly
    validated = validate_fixture(doc)
    assert len(validated.quarantined_records) == 0
    assert len(validated.accepted_raw_items) == 5
    normalized = normalize_fixture(validated)
    assert len(normalized.work_items) == 5

    fixture_path = tmp_path / "exported_rest.json"
    fixture_path.write_text(json.dumps(doc), encoding="utf-8")
    store = LocalOrbitStore(tmp_path / "store")
    ing = ingest_v0_snapshot(store=store, jira_fixture_path=fixture_path)
    assert ing["review_label"] == "2026-W12"


def test_phase3_cutoff_reverse_replay_and_reopened_stale_resolution_cleared():
    # Reopened before cutoff while Jira kept stale resolutiondate; also has resolution->None change
    reopened_stale = _rest_issue(
        issue_id="2001",
        key="CORE-10",
        status_name="In Progress",
        status_cat_key="indeterminate",
        created="2026-03-01T09:00:00Z",
        updated="2026-03-15T12:00:00Z",
        resolutiondate="2026-03-11T10:00:00Z",
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 2,
            "histories": [
                {
                    "id": "10",
                    "created": "2026-03-11T10:00:00Z",
                    "items": [{"field": "status", "fromString": "Open", "toString": "Done"}],
                },
                {
                    "id": "11",
                    "created": "2026-03-15T12:00:00Z",
                    "items": [
                        {"field": "status", "fromString": "Done", "toString": "In Progress"},
                        {"field": "resolution", "fromString": "Done", "toString": None},
                    ],
                },
            ],
        },
    )
    # Completed AFTER cutoff -> must appear In Progress at cutoff, no post-cutoff leak, resolved_at cleared
    resolved_after_cutoff = _rest_issue(
        issue_id="2002",
        key="CORE-11",
        status_name="Done",
        status_cat_key="done",
        created="2026-03-01T09:00:00Z",
        updated="2026-03-22T18:00:00Z",
        resolutiondate="2026-03-22T18:00:00Z",
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 2,
            "histories": [
                {
                    "id": "20",
                    "created": "2026-03-12T10:00:00Z",
                    "items": [{"field": "status", "fromString": "Open", "toString": "In Progress"}],
                },
                {
                    "id": "21",
                    "created": "2026-03-22T18:00:00Z",
                    "items": [{"field": "status", "fromString": "In Progress", "toString": "Done"}],
                },
            ],
        },
    )
    # Completed BEFORE cutoff, reopened AFTER cutoff -> at cutoff must be Done with preserved resolved_at
    reopened_after_cutoff = _rest_issue(
        issue_id="2003",
        key="CORE-12",
        status_name="In Progress",
        status_cat_key="indeterminate",
        created="2026-03-01T09:00:00Z",
        updated="2026-03-23T08:00:00Z",
        resolutiondate="2026-03-14T16:00:00Z",
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 2,
            "histories": [
                {
                    "id": "30",
                    "created": "2026-03-14T16:00:00Z",
                    "items": [{"field": "status", "fromString": "In Progress", "toString": "Done"}],
                },
                {
                    "id": "31",
                    "created": "2026-03-23T08:00:00Z",
                    "items": [{"field": "status", "fromString": "Done", "toString": "In Progress"}],
                },
            ],
        },
    )

    cfg = _make_config(
        explicit_status_mapping={"Open": "todo", "In Progress": "in_progress", "Done": "done"}
    )
    doc = export_jira_rest_to_fixture(
        {"issues": [reopened_stale, resolved_after_cutoff, reopened_after_cutoff]},
        cfg,
    )
    by_key = {w["key"]: w for w in doc["work_items"]}

    assert by_key["CORE-10"]["status"] == "In Progress"
    assert by_key["CORE-10"]["resolved_at"] == "2026-03-11T10:00:00Z"
    assert len(by_key["CORE-10"]["changes"]) == 3

    assert by_key["CORE-11"]["status"] == "In Progress"
    assert by_key["CORE-11"]["resolved_at"] is None
    assert by_key["CORE-11"]["updated_at"] == "2026-03-12T10:00:00Z"
    assert len(by_key["CORE-11"]["changes"]) == 1

    assert by_key["CORE-12"]["status"] == "Done"
    assert by_key["CORE-12"]["resolved_at"] == "2026-03-14T16:00:00Z"
    assert by_key["CORE-12"]["updated_at"] == "2026-03-14T16:00:00Z"
    assert len(by_key["CORE-12"]["changes"]) == 1

    validated = validate_fixture(doc)
    assert len(validated.quarantined_records) == 0


def test_phase3_non_english_statuses_and_unmapped_indeterminate_never_guessed():
    issues = [
        _rest_issue(issue_id="3001", key="CORE-30", status_name="Offen", status_cat_key="new"),
        _rest_issue(
            issue_id="3002",
            key="CORE-31",
            status_name="In Bearbeitung",
            status_cat_key="indeterminate",
        ),
        _rest_issue(
            issue_id="3003",
            key="CORE-32",
            status_name="Blockiert",
            status_cat_key="indeterminate",
        ),
        _rest_issue(
            issue_id="3004",
            key="CORE-33",
            status_name="Erledigt",
            status_cat_key="done",
            resolutiondate="2026-03-14T10:00:00Z",
        ),
    ]

    cfg = _make_config()  # derive_indeterminate defaults to False
    bundle = export_jira_rest_with_report({"issues": issues}, cfg)
    smap = bundle.fixture["configuration"]["status_mapping"]

    assert smap == {"Offen": "todo", "Erledigt": "done"}
    assert "In Bearbeitung" not in smap
    assert "Blockiert" not in smap
    assert set(bundle.status_mapping_result.unmapped_statuses) == {"Blockiert", "In Bearbeitung"}
    assert any(c.code == "STATUS_MAPPING_DERIVED" for c in bundle.status_mapping_result.data_quality_conditions)

    normalized = normalize_fixture(validate_fixture(bundle.fixture))
    norm_by_key = {w.key: w for w in normalized.work_items}
    assert norm_by_key["CORE-30"].status_category == "todo"
    assert norm_by_key["CORE-31"].status_category == "unknown"
    assert norm_by_key["CORE-32"].status_category == "unknown"
    assert norm_by_key["CORE-33"].status_category == "done"

    unknown_codes = [c.subject_key for c in normalized.data_quality_conditions if c.code == "UNKNOWN_STATUS"]
    assert set(unknown_codes) == {"CORE-31", "CORE-32"}


def test_phase3_moved_key_accepted_prefixes_and_key_transition_preserved():
    moved_retaining_old_prefix = _rest_issue(
        issue_id="4001",
        key="LEGACY-7",
        status_name="Open",
        status_cat_key="new",
    )
    moved_with_new_key_transition = _rest_issue(
        issue_id="4002",
        key="CORE-8",
        status_name="Open",
        status_cat_key="new",
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 1,
            "histories": [
                {
                    "id": "901",
                    "created": "2026-03-04T11:00:00Z",
                    "items": [{"field": "Key", "fromString": "LEGACY-2", "toString": "CORE-8"}],
                }
            ],
        },
    )

    cfg = _make_config(accepted_key_prefixes=["LEGACY"])
    doc = export_jira_rest_to_fixture(
        {"issues": [moved_retaining_old_prefix, moved_with_new_key_transition]},
        cfg,
    )
    validated = validate_fixture(doc)
    assert len(validated.quarantined_records) == 0
    assert {w["key"] for w in validated.accepted_raw_items} == {"LEGACY-7", "CORE-8"}

    core8 = next(w for w in doc["work_items"] if w["key"] == "CORE-8")
    assert core8["changes"] == [
        {
            "field": "Key",
            "from": "LEGACY-2",
            "to": "CORE-8",
            "changed_at": "2026-03-04T11:00:00Z",
        }
    ]


def test_phase3_invalid_timestamps_go_to_quarantine_uncoerced():
    valid_item = _rest_issue(issue_id="5000", key="CORE-20", status_name="Open", status_cat_key="new")
    bad_created = _rest_issue(
        issue_id="5001",
        key="CORE-21",
        status_name="Open",
        status_cat_key="new",
        created="not-a-timestamp",
    )
    naive_updated = _rest_issue(
        issue_id="5002",
        key="CORE-22",
        status_name="Open",
        status_cat_key="new",
        updated="2026-03-05T10:00:00",
    )
    bad_change_ts = _rest_issue(
        issue_id="5003",
        key="CORE-23",
        status_name="Open",
        status_cat_key="new",
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 1,
            "histories": [
                {
                    "id": "950",
                    "created": "2026-03-04 12:00:00",  # naive timestamp
                    "items": [{"field": "status", "fromString": "Open", "toString": "Open"}],
                }
            ],
        },
    )
    bad_optional_ts = _rest_issue(
        issue_id="5004",
        key="CORE-24",
        status_name="Done",
        status_cat_key="done",
        resolutiondate="bad-res",
        duedate="2026-03-10T12:00:00",  # naive datetime with time component (no tz)
    )

    doc = export_jira_rest_to_fixture(
        {"issues": [valid_item, bad_created, naive_updated, bad_change_ts, bad_optional_ts]},
        _make_config(),
    )
    by_key = {w["key"]: w for w in doc["work_items"]}
    # Invalid timestamps preserved verbatim (never coerced)
    assert by_key["CORE-21"]["created_at"] == "not-a-timestamp"
    assert by_key["CORE-22"]["updated_at"] == "2026-03-05T10:00:00"
    assert by_key["CORE-23"]["changes"][0]["changed_at"] == "2026-03-04 12:00:00"
    assert by_key["CORE-24"]["resolved_at"] == "bad-res"
    assert by_key["CORE-24"]["due_at"] == "2026-03-10T12:00:00"

    validated = validate_fixture(doc)
    quarantined_by_key = {q.source_key: q.reason_code for q in validated.quarantined_records}
    assert quarantined_by_key == {
        "CORE-21": "INVALID_REQUIRED_TIMESTAMP",
        "CORE-22": "INVALID_REQUIRED_TIMESTAMP",
        "CORE-23": "INVALID_REQUIRED_TIMESTAMP",
    }
    assert {w["key"] for w in validated.accepted_raw_items} == {"CORE-20", "CORE-24"}
    opt_ts_conds = [c for c in validated.validation_conditions if c.code == "INVALID_OPTIONAL_TIMESTAMP"]
    assert len(opt_ts_conds) == 2
    assert all(c.subject_key == "CORE-24" for c in opt_ts_conds)


def test_phase3_csv_export_unknown_history_duplicate_columns_and_ingest(tmp_path: Path):
    # Realistic Jira CSV export with duplicate "Labels" headers, mixed offsets, stale Resolved, unmapped status
    csv_text = (
        "Summary,Issue key,Issue id,Issue Type,Status,Priority,Assignee,Created,Updated,Resolved,Due date,Labels,Labels\n"
        "Finish audit trail,CORE-40,6001,Story,Done,High,Maya,2026-03-01T14:30:00+05:30,2026-03-10T10:00:00Z,2026-03-10T10:00:00Z,,sec,ops\n"
        "Reopened CSV issue,CORE-41,6002,Bug,In Progress,Medium,Noah,2026-03-02T09:00:00Z,2026-03-12T10:00:00Z,2026-03-08T10:00:00Z,,,\n"
        "Custom workflow item,CORE-42,6003,Task,En cours,Medium,,2026-03-03T09:00:00Z,2026-03-11T09:00:00Z,,,,\n"
        "Broken date row,CORE-43,6004,Story,Done,Medium,,bad-created,2026-03-11T09:00:00Z,,,,\n"
    )
    csv_path = tmp_path / "jira_export.csv"
    csv_path.write_text(csv_text, encoding="utf-8")

    cfg = _make_config(
        explicit_status_mapping={"Done": "done", "In Progress": "in_progress"}
    )
    bundle = export_jira_csv_with_report(csv_path, cfg)
    doc = bundle.fixture
    assert doc["source_completeness"]["history_complete_by_default"] is False
    assert doc["source_completeness"]["input_format"] == "jira_csv"

    by_key = {w["key"]: w for w in doc["work_items"]}
    assert all(w["history_complete"] is False for w in doc["work_items"])
    assert all(w["changes"] == [] for w in doc["work_items"])
    assert by_key["CORE-40"]["created_at"] == "2026-03-01T09:00:00Z"
    assert by_key["CORE-40"]["resolved_at"] == "2026-03-10T10:00:00Z"
    # Pre-cutoff Resolved on reopened CORE-41 is preserved so downstream surfaces STALE_RESOLUTION
    assert by_key["CORE-41"]["resolved_at"] == "2026-03-08T10:00:00Z"
    # Invalid Created preserved uncoerced
    assert by_key["CORE-43"]["created_at"] == "bad-created"

    validated = validate_fixture(doc)
    assert [q.source_key for q in validated.quarantined_records] == ["CORE-43"]
    normalized = normalize_fixture(validated)
    assert any(
        c.code == "UNKNOWN_STATUS" and c.subject_key == "CORE-42"
        for c in normalized.data_quality_conditions
    )
    assert all(
        any(c.code == "PARTIAL_HISTORY" and c.subject_key == k for c in normalized.data_quality_conditions)
        for k in ("CORE-40", "CORE-41", "CORE-42")
    )

    out_path = tmp_path / "csv_fixture.json"
    out_path.write_text(json.dumps(doc), encoding="utf-8")
    store = LocalOrbitStore(tmp_path / "store")
    res = ingest_v0_snapshot(store=store, jira_fixture_path=out_path)
    assert res["limitation_condition_count"] > 0

    # Direct convenience function returns identical dict
    direct_doc = export_jira_csv_to_fixture(csv_text, cfg)
    assert direct_doc == doc


def test_phase3_preserves_pre_cutoff_resolved_at_on_reopened_and_unmapped_statuses(tmp_path: Path):
    # Issue A: reopened pre-cutoff (In Progress) keeping stale resolutiondate <= cutoff
    issue_a = _rest_issue(
        issue_id="7001",
        key="CORE-70",
        status_name="In Progress",
        status_cat_key="indeterminate",
        created="2026-03-01T09:00:00Z",
        updated="2026-03-15T12:00:00Z",
        resolutiondate="2026-03-08T10:00:00Z",
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 2,
            "histories": [
                {
                    "id": "1",
                    "created": "2026-03-08T10:00:00Z",
                    "items": [{"field": "status", "fromString": "Open", "toString": "Done"}],
                },
                {
                    "id": "2",
                    "created": "2026-03-15T12:00:00Z",
                    "items": [{"field": "status", "fromString": "Done", "toString": "In Progress"}],
                },
            ],
        },
    )
    # Issue B: unmapped custom status with statusCategory=indeterminate and valid resolved_at <= cutoff
    issue_b = _rest_issue(
        issue_id="7002",
        key="CORE-71",
        status_name="Deployed to Prod",
        status_cat_key="indeterminate",
        created="2026-03-01T09:00:00Z",
        updated="2026-03-10T10:00:00Z",
        resolutiondate="2026-03-10T10:00:00Z",
        changelog={"startAt": 0, "maxResults": 100, "total": 0, "histories": []},
    )
    # Issue C: resolved AFTER cutoff -> cleared to None
    issue_c = _rest_issue(
        issue_id="7003",
        key="CORE-72",
        status_name="Done",
        status_cat_key="done",
        created="2026-03-01T09:00:00Z",
        updated="2026-03-22T12:00:00Z",
        resolutiondate="2026-03-22T12:00:00Z",
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 1,
            "histories": [
                {
                    "id": "3",
                    "created": "2026-03-22T12:00:00Z",
                    "items": [{"field": "status", "fromString": "In Progress", "toString": "Done"}],
                }
            ],
        },
    )

    cfg = _make_config(
        explicit_status_mapping={"Open": "todo", "In Progress": "in_progress", "Done": "done"},
        derive_indeterminate=False,
    )
    doc = export_jira_rest_to_fixture({"issues": [issue_a, issue_b, issue_c]}, cfg)
    by_key = {w["key"]: w for w in doc["work_items"]}

    assert by_key["CORE-70"]["status"] == "In Progress"
    assert by_key["CORE-70"]["resolved_at"] == "2026-03-08T10:00:00Z"
    assert by_key["CORE-71"]["status"] == "Deployed to Prod"
    assert by_key["CORE-71"]["resolved_at"] == "2026-03-10T10:00:00Z"
    assert by_key["CORE-72"]["status"] == "In Progress"
    assert by_key["CORE-72"]["resolved_at"] is None

    j_path = tmp_path / "jira_micro1.json"
    g_path = tmp_path / "gh_micro1.json"
    j_path.write_text(json.dumps(doc), encoding="utf-8")
    g_path.write_text(
        json.dumps(
            {
                "contract_version": "shadow-github-fixture-v1",
                "fixture_id": "gh-core-micro1",
                "source_instance": {"source_kind": "github", "instance_id": "acme-gh"},
                "observation_context": {
                    "observation_id": "obs-gh-micro1",
                    "source_cutoff_at": "2026-03-20T00:00:00Z",
                },
                "repositories": [
                    {
                        "repo_id": "acme/core",
                        "owner": "acme",
                        "name": "core",
                        "pull_requests": [
                            {
                                "pr_id": "acme/core/70",
                                "number": 70,
                                "title": "CORE-70 reopen follow-up",
                                "state": "merged",
                                "created_at": "2026-03-05T00:00:00Z",
                                "merged_at": "2026-03-12T12:00:00Z",
                            },
                            {
                                "pr_id": "acme/core/71",
                                "number": 71,
                                "title": "CORE-71 unmapped deploy follow-up",
                                "state": "merged",
                                "created_at": "2026-03-05T00:00:00Z",
                                "merged_at": "2026-03-12T12:00:00Z",
                            },
                        ],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    store = LocalOrbitStore(tmp_path / "store")
    ing = ingest_v0_snapshot(store=store, jira_fixture_path=j_path, github_fixture_path=g_path)
    proj = ing["projection"]
    dq_conds = proj["limitations"]["data_quality_conditions"]

    assert any(
        c["code"] == "STALE_RESOLUTION" and c["subject_key"] == "CORE-70"
        for c in dq_conds
    )
    assert not any(
        c["code"] == "STALE_RESOLUTION" and c["subject_key"] == "CORE-71"
        for c in dq_conds
    )
    assert [f for f in proj["track_b_findings"] if f["rule_id"] == "ORBIT-XB-03"] == []


def test_phase3_truncated_changelog_skips_backward_status_replay_but_filters_post_cutoff_changes():
    truncated_issue = _rest_issue(
        issue_id="8001",
        key="CORE-80",
        status_name="Done",
        status_cat_key="done",
        created="2026-03-01T09:00:00Z",
        updated="2026-03-22T10:00:00Z",
        changelog={
            "startAt": 0,
            "maxResults": 2,
            "total": 125,  # truncated -> history_complete=False
            "histories": [
                {
                    "id": "10",
                    "created": "2026-03-12T10:00:00Z",
                    "items": [{"field": "status", "fromString": "Open", "toString": "In Progress"}],
                },
                {
                    "id": "11",
                    "created": "2026-03-22T10:00:00Z",
                    "items": [{"field": "status", "fromString": "In Progress", "toString": "Done"}],
                },
            ],
        },
    )

    doc = export_jira_rest_to_fixture({"issues": [truncated_issue]}, _make_config())
    item = doc["work_items"][0]
    assert item["history_complete"] is False
    assert item["status"] == "Done"  # NOT rewritten via partial reverse replay
    assert len(item["changes"]) == 1
    assert item["changes"][0]["changed_at"] == "2026-03-12T10:00:00Z"


def test_phase3_updated_at_clamp_never_precedes_created_at():
    skewed_issue = _rest_issue(
        issue_id="9001",
        key="CORE-90",
        status_name="In Progress",
        status_cat_key="indeterminate",
        created="2026-03-10T12:00:00Z",
        updated="2026-03-22T10:00:00Z",  # > cutoff
        changelog={
            "startAt": 0,
            "maxResults": 100,
            "total": 1,
            "histories": [
                {
                    "id": "1",
                    # Clock-skewed pre-cutoff entry earlier than created_at
                    "created": "2026-03-09T08:00:00Z",
                    "items": [{"field": "priority", "fromString": "Low", "toString": "Medium"}],
                }
            ],
        },
    )

    doc = export_jira_rest_to_fixture({"issues": [skewed_issue]}, _make_config())
    item = doc["work_items"][0]
    assert item["updated_at"] == "2026-03-10T12:00:00Z"
    validated = validate_fixture(doc)
    assert len(validated.quarantined_records) == 0


def test_phase3_bare_calendar_duedate_converted_in_configured_timezone(tmp_path: Path):
    due_valid = _rest_issue(
        issue_id="9101",
        key="CORE-91",
        priority="High",
        status_name="In Progress",
        status_cat_key="indeterminate",
        duedate="2026-03-10",
    )
    due_naive_dt = _rest_issue(
        issue_id="9102",
        key="CORE-92",
        priority="High",
        status_name="In Progress",
        status_cat_key="indeterminate",
        duedate="2026-03-10T12:00:00",  # naive datetime with time must remain uncoerced
    )
    due_invalid_cal = _rest_issue(
        issue_id="9103",
        key="CORE-93",
        priority="Medium",
        status_name="In Progress",
        status_cat_key="indeterminate",
        duedate="2020-02-30",  # invalid calendar date must remain uncoerced
    )

    # 1. UTC end-of-day conversion + OVERDUE_HIGH_PRIORITY firing past cutoff
    utc_cfg = _make_config(
        timezone="UTC",
        explicit_status_mapping={"In Progress": "in_progress"},
    )
    utc_doc = export_jira_rest_to_fixture(
        {"issues": [due_valid, due_naive_dt, due_invalid_cal]}, utc_cfg
    )
    utc_by_key = {w["key"]: w for w in utc_doc["work_items"]}
    assert utc_by_key["CORE-91"]["due_at"] == "2026-03-10T23:59:59Z"
    assert utc_by_key["CORE-92"]["due_at"] == "2026-03-10T12:00:00"
    assert utc_by_key["CORE-93"]["due_at"] == "2020-02-30"

    val = validate_fixture(utc_doc)
    opt_conds = [c for c in val.validation_conditions if c.code == "INVALID_OPTIONAL_TIMESTAMP"]
    assert {c.subject_key for c in opt_conds} == {"CORE-92", "CORE-93"}

    # Clean single valid item runs end-to-end and fires OVERDUE_HIGH_PRIORITY
    clean_doc = export_jira_rest_to_fixture({"issues": [due_valid]}, utc_cfg)
    j_path = tmp_path / "due_utc.json"
    j_path.write_text(json.dumps(clean_doc), encoding="utf-8")
    ing = ingest_v0_snapshot(store=LocalOrbitStore(tmp_path / "store"), jira_fixture_path=j_path)
    assert any(
        f["subject_key"] == "CORE-91" and "OVERDUE_HIGH_PRIORITY" in f["rule_keys"]
        for f in ing["projection"]["track_a_findings"]
    )

    # 2. Non-UTC timezone conversion (America/New_York on 2026-03-10 is EDT = UTC-04:00)
    ny_cfg = _make_config(
        timezone="America/New_York",
        explicit_status_mapping={"In Progress": "in_progress"},
    )
    ny_doc = export_jira_rest_to_fixture({"issues": [due_valid]}, ny_cfg)
    assert ny_doc["work_items"][0]["due_at"] == "2026-03-11T03:59:59Z"

    # 3. Same YYYY-MM-DD conversion applies to Jira CSV exports
    csv_text = (
        "Summary,Issue key,Issue id,Issue Type,Status,Priority,Assignee,Created,Updated,Resolved,Due date\n"
        "CSV due item,CORE-94,9104,Story,In Progress,High,Alice,2026-03-01T10:00:00Z,2026-03-05T10:00:00Z,,2026-03-10\n"
    )
    csv_doc = export_jira_csv_to_fixture(csv_text, ny_cfg)
    assert csv_doc["work_items"][0]["due_at"] == "2026-03-11T03:59:59Z"


def test_phase3_standard_priority_mapping_includes_lowest():
    from shadow_orbit.jira_export import STANDARD_JIRA_PRIORITY_MAPPING

    assert STANDARD_JIRA_PRIORITY_MAPPING.get("Lowest") == "ordinary"
    issue = _rest_issue(
        issue_id="9201",
        key="CORE-95",
        priority="Lowest",
        status_name="Open",
        status_cat_key="new",
    )
    doc = export_jira_rest_to_fixture(
        {"issues": [issue]},
        _make_config(priority_mapping=STANDARD_JIRA_PRIORITY_MAPPING),
    )
    norm = normalize_fixture(validate_fixture(doc))
    assert norm.work_items[0].priority_band == "ordinary"
    assert not any(c.code == "UNKNOWN_PRIORITY" for c in norm.data_quality_conditions)
