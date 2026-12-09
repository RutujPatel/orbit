"""Synthetic regressions for pre-pilot cutoff and coverage handling."""

import json
from copy import deepcopy

import pytest

from shadow_orbit.jira_export import export_jira_rest_with_report
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit

from test_phase3_jira_export import _make_config, _rest_issue
from test_phase4_pr_body_mentions import _gh_doc, _jira_doc


def _jira(label="W1", project="CORE", statuses=("Open",)):
    doc = _jira_doc(*[(f"{project}-{i}", status) for i, status in enumerate(statuses, 1)],
                    project_key=project)
    doc["review_period"]["label"] = label
    if label == "W2":
        doc["review_period"].update(
            source_cutoff_at="2026-03-27T00:00:00Z",
            review_cutoff_at="2026-03-27T00:00:00Z",
            ends_at_exclusive="2026-03-28T00:00:00Z",
        )
    return doc


def _github(**overrides):
    pr = {
        "pr_id": "acme/core-svc/1",
        "number": 1,
        "title": "CORE-1 change",
        "state": "merged",
        "created_at": "2026-03-02T00:00:00Z",
        "merged_at": "2026-03-10T00:00:00Z",
    }
    pr.update(overrides)
    return _gh_doc([pr])


def _write(path, doc):
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _ingest(store, jira, github=None, **kwargs):
    root = store.root_dir.parent
    return ingest_v0_snapshot(
        store=store,
        jira_fixture_path=_write(root / "jira.json", jira),
        github_fixture_path=_write(root / "github.json", github) if github is not None else None,
        **kwargs,
    )


@pytest.fixture
def store(tmp_path):
    return LocalOrbitStore(tmp_path / "store")


@pytest.mark.parametrize("field", ["source_cutoff_at", "created_at", "merged_at", "closed_at",
                                   "committed_at", "submitted_at"])
def test_future_github_evidence_rejected(store, field):
    github = _github()
    future = "2026-03-23T00:00:00Z"
    repo = github["repositories"][0]
    pr = repo["pull_requests"][0]
    if field == "source_cutoff_at":
        github["observation_context"][field] = "2026-03-24T00:00:00Z"
        pr.update(created_at="2026-03-22T00:00:00Z", merged_at=future)
    elif field == "committed_at":
        repo["commits"] = [{"sha": "a" * 40, "message": "CORE-1", field: future}]
    elif field == "submitted_at":
        pr["reviews"] = [{"review_id": "1", "state": "APPROVED", field: future}]
    else:
        pr[field] = future
        if field == "created_at":
            pr["merged_at"] = future
    with pytest.raises(ValueError, match="GitHub"):
        _ingest(store, _jira(), github)
    assert store.list_review_labels("acme-org", "CORE") == []


def _entry(at, field, before, after):
    return {"created": at, "items": [{"field": field, "fromString": before, "toString": after}]}


@pytest.mark.parametrize("total,prior_due,expected", [
    (2, "2026-03-26", ("Medium", "2026-03-26T23:59:59Z")),
    (2, None, ("Medium", None)),
    (5, "2026-03-26", (None, None)),
])
def test_replay_priority_and_due_date(store, total, prior_due, expected):
    at = "2026-03-22T00:00:00Z"
    issue = _rest_issue(issue_id="1", key="CORE-1", status_name="Open", status_cat_key="new",
                        priority="High", duedate="2026-03-15", updated=at,
                        changelog={"startAt": 0, "total": total, "histories": [
                            _entry(at, "priority", "Medium", "High"),
                            _entry(at, "duedate", prior_due, "2026-03-15"),
                        ]})
    fixture = export_jira_rest_with_report({"issues": [issue]}, _make_config()).fixture
    item = fixture["work_items"][0]
    assert (item["priority"], item["due_at"]) == expected
    assert "OVERDUE_HIGH_PRIORITY" not in {
        rule for f in _ingest(store, fixture)["projection"]["track_a_findings"]
        for rule in f["rule_keys"]
    }


def test_replay_uses_instants_with_fractional_precision():
    issue = _rest_issue(issue_id="1", key="CORE-1", status_name="Done",
                        updated="2026-03-22T03:00:00.5Z",
                        changelog={"startAt": 0, "total": 2, "histories": [
                            _entry("2026-03-22T03:00:00Z", "status", "Open", "Review"),
                            _entry("2026-03-22T04:00:00.5+01:00", "status", "Review", "Done"),
                        ]})
    fixture = export_jira_rest_with_report({"issues": [issue]}, _make_config()).fixture
    assert fixture["work_items"][0]["status"] == "Open"


@pytest.mark.parametrize("metadata", [{"total": 100, "isLast": False}, {"startAt": 2, "total": 100},
                                     {"total": 100, "issueErrors": [{"message": "Unavailable"}]}])
def test_partial_jira_search_reports_source_total(metadata):
    issue = _rest_issue(issue_id="1", key="CORE-1")
    result = export_jira_rest_with_report({"issues": [issue], **metadata}, _make_config())
    assert result.fixture["source_completeness"]["scope_complete"] is False
    assert result.reconciliation["source_total_count"] == 100
    assert result.fixture["source_completeness"]["reconciliation"]["source_total_count"] == 100


@pytest.mark.parametrize("entry", [None, {"created": "2026-03-10T00:00:00Z"},
                                   {"created": "2026-03-10T00:00:00Z", "items": {}},
                                   {"created": "invalid", "items": []}])
def test_malformed_changelog_cannot_be_complete(entry):
    issue = _rest_issue(issue_id="1", key="CORE-1",
                        changelog={"startAt": 0, "total": 1, "histories": [entry]})
    result = export_jira_rest_with_report({"issues": [issue]}, _make_config())
    assert result.fixture["work_items"][0]["history_complete"] is False


@pytest.mark.parametrize("coverage", ["NOT_REQUESTED", "UNAVAILABLE", "EMPTY", "PARTIAL"])
def test_missing_github_never_resolves_prior_finding(store, coverage):
    original = _ingest(store, _jira(), _github())["projection"]["track_b_findings"][0]
    _ingest(store, _jira("W2"), github_status=coverage)
    result = OrbitV0Toolkit(store).compare_review_periods("acme-org", "CORE", "W1", "W2")["data"]
    assert not result["resolved_findings"]
    item, = result["unable_to_reassess_findings"]
    assert item["prior_finding_id"] == original["finding_id"]
    assert item["reason"] == f"source_coverage_unavailable:github:{coverage}"
    assert result["truncation"]["unable_to_reassess_findings"]["total_count"] == 1


def test_suppressed_finding_is_not_resolved(store):
    _ingest(store, _jira(), _github())
    _ingest(store, _jira("W2"), _github(merged_at=None))
    result = OrbitV0Toolkit(store).compare_review_periods("acme-org", "CORE", "W1", "W2")["data"]
    assert not result["resolved_findings"]
    assert result["unable_to_reassess_findings"][0]["reason"] == "evaluation_suppressed"


def test_only_known_open_and_unchanged_in_progress_counts(store):
    for label in ("W1", "W2"):
        _ingest(store, _jira(label, statuses=("Open", "Unmapped")))
    result = OrbitV0Toolkit(store).compare_review_periods("acme-org", "CORE", "W1", "W2")["data"]
    assert [item["key"] for item in result["still_open_items"]] == ["CORE-1"]
    assert result["unchanged_in_progress_count"] == 0


@pytest.mark.parametrize("reviews,expected", [([{"review_id": "bad"}], None), ([], {"total": 0})])
def test_zero_reviews_requires_empty_list(store, reviews, expected):
    _ingest(store, _jira(), _github(reviews=reviews))
    result = OrbitV0Toolkit(store).get_review_summary("acme-org", "CORE", "W1")["data"]
    assert result["pull_request_summaries"][0].get("review_state_counts") == expected


@pytest.mark.parametrize("mismatch", ["organization", "project", "period", "stored_cutoff", "label"])
def test_prior_jira_disagreement_rejected(store, tmp_path, mismatch):
    prior = _jira()
    _ingest(store, deepcopy(prior))
    if mismatch == "organization":
        prior["organization"]["external_key"] = "another-org"
    elif mismatch == "project":
        prior = _jira(project="OPS")
    elif mismatch == "period":
        prior["review_period"].update(_jira("W2")["review_period"], label="W1")
    elif mismatch == "stored_cutoff":
        prior["review_period"]["review_cutoff_at"] = "2026-03-21T00:00:00Z"
    else:
        prior["review_period"]["label"] = "another-week"
    with pytest.raises(ValueError, match="prior"):
        _ingest(store, _jira("W2"), prior_review_label="W1",
                prior_jira_fixture_path=_write(tmp_path / "prior.json", prior))


@pytest.mark.parametrize("label,reason", [("W1", "only_in_prior"), ("W2", "only_in_current")])
def test_portfolio_discloses_projects_without_both_periods(store, label, reason):
    _ingest(store, _jira())
    _ingest(store, _jira("W2"))
    _ingest(store, _jira(label, "OPS"))
    result = OrbitV0Toolkit(store).compare_review_periods("acme-org", "ALL", "W1", "W2")["data"]
    assert result["projects_included"] == ["CORE"]
    assert result["omitted_projects"] == [{"project_key": "OPS", "reason": reason}]


def test_portfolio_keeps_code_entities_from_distinct_instances(store):
    for project, instance in [("CORE", "acme-gh-one"), ("OPS", "acme-gh-two")]:
        github = _github()
        github["source_instance"]["instance_id"] = instance
        _ingest(store, _jira(project=project), github)
    toolkit = OrbitV0Toolkit(store)
    for include_provenance in (False, True):
        result = toolkit.investigate_delivery_question(
            "acme-org", "ALL", "W1", include_provenance=include_provenance
        )["data"]
        assert {entity["project_key"] for entity in result["code_entities"]} == {"CORE", "OPS"}


def test_observed_pair_with_ended_condition_can_resolve(store):
    _ingest(store, _jira(), _github())
    _ingest(store, _jira("W2", statuses=("Done",)), _github())
    result = OrbitV0Toolkit(store).compare_review_periods("acme-org", "CORE", "W1", "W2")["data"]
    assert [row["rules"] for row in result["resolved_findings"]] == [["ORBIT-XB-02"]]
    assert not result["unable_to_reassess_findings"]


def test_missing_pair_does_not_imply_resolution(store):
    _ingest(store, _jira(), _github())
    _ingest(store, _jira("W2"), _github(title="No ticket reference"))
    result = OrbitV0Toolkit(store).compare_review_periods("acme-org", "CORE", "W1", "W2")["data"]
    assert not result["resolved_findings"]
    assert result["unable_to_reassess_findings"][0]["reason"] == "relationship_not_observed"


def test_equal_cutoff_github_timestamp_is_accepted(store):
    _ingest(store, _jira(), _github(merged_at="2026-03-20T00:00:00Z"))
    assert store.list_review_labels("acme-org", "CORE") == ["W1"]


def test_partial_export_retains_coverage_in_review(store):
    issue = _rest_issue(issue_id="1", key="CORE-1")
    fixture = export_jira_rest_with_report({"issues": [issue], "total": 2}, _make_config()).fixture
    assert _ingest(store, fixture)["projection"]["source_coverage"]["jira_status"] == "PARTIAL"


def test_disjoint_portfolio_discloses_both_projects(store):
    _ingest(store, _jira())
    _ingest(store, _jira("W2", "OPS"))
    result = OrbitV0Toolkit(store).compare_review_periods("acme-org", "ALL", "W1", "W2")["data"]
    assert result["projects_included"] == []
    assert result["omitted_projects"] == [
        {"project_key": "CORE", "reason": "only_in_prior"},
        {"project_key": "OPS", "reason": "only_in_current"},
    ]


@pytest.mark.parametrize("prior_value", [{}, {"from": "2"}, {"fromString": ["Medium"]}])
def test_unverifiable_prior_priority_stays_unknown(prior_value):
    at = "2026-03-22T00:00:00Z"
    issue = _rest_issue(
        issue_id="1", key="CORE-1", priority="High", updated=at,
        changelog={"total": 1, "histories": [
            {"created": at, "items": [{"field": "priority", "toString": "High", **prior_value}]},
        ]},
    )
    fixture = export_jira_rest_with_report({"issues": [issue]}, _make_config()).fixture
    assert fixture["work_items"][0]["priority"] is None
