"""Synthetic offline export and pilot-pipeline tests."""

from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from shadow_orbit.github_normalization import normalize_github_fixture
from shadow_orbit.github_validation import validate_github_fixture
from shadow_orbit.jira_export import export_jira_rest_to_fixture
from shadow_orbit.v0_store import LocalOrbitStore

from test_audit_part1_cutoff_and_coverage import _ingest, _jira
from test_phase3_jira_export import _make_config, _rest_issue
from test_v0_http_server import BETA_TOKEN, TOKEN, _call, _result
from test_v0_http_server import request_http as request_http, store as store


CUTOFF = "2026-03-20T00:00:00Z"
BEFORE = "2026-03-05T10:00:00Z"
AFTER = "2026-03-22T10:00:00Z"


def _pr(number=1, **kwargs):
    return {
        "number": number, "title": "Scope the user-facing update", "body": "References CORE-1.",
        "state": "open", "created_at": "2026-03-02T00:00:00Z", "updated_at": BEFORE,
        "merged_at": None, "closed_at": None,
        "head": {"ref": "change", "sha": "a" * 40, "repo": {"full_name": "acme/app"}},
        "base": {"ref": "main", "sha": "b" * 40, "repo": {"full_name": "acme/app"}},
        "user": {"login": "maintenance[bot]"},
        **kwargs,
    }


def _commit(sha="a", when=BEFORE):
    return {
        "sha": sha * 40, "author": {"login": "reviewer"},
        "commit": {"message": "Improve the update", "committer": {"date": when}},
    }


def _review(review_id=1, when=BEFORE):
    return {"id": review_id, "state": "APPROVED", "submitted_at": when, "user": {"login": "reviewer"}}


def _export(raw, **overrides):
    from shadow_orbit.github_export import GitHubExportConfig, export_github_rest_with_report

    settings = {"source_instance_id": "acme-gh", "repository": "acme/app",
                "source_cutoff_at": CUTOFF, "organization_key": "acme-org"}
    return export_github_rest_with_report(raw, GitHubExportConfig(**(settings | overrides)))


def _bundle(prs, **kwargs):
    return {"pull_requests": prs, "total_count": len(prs), "has_next_page": False, **kwargs}


def test_rest_roundtrip_preserves_governed_evidence(tmp_path):
    raw = _bundle(
        [_pr(state="closed", merged_at=BEFORE, closed_at=BEFORE)],
        commits_by_pr={"1": [_commit()]}, reviews_by_pr={"1": [_review()]},
    )
    original = deepcopy(raw)
    fixture, report = _export(raw)
    assert original == raw
    assert report.scope_complete and report.reviews_complete
    assert report.bot_author_pr_ids == ("acme/app/1",)
    validated = validate_github_fixture(fixture)
    assert not validated.quarantined_records and not validated.quality_issues
    normalized = normalize_github_fixture(validated)
    pr = next(obs.observed_state for obs in normalized.observations if obs.entity_ref.entity_kind == "github_pull_request")
    assert pr.state == "merged" and pr.body == "References CORE-1."
    assert pr.head_commit_sha == "a" * 40 and pr.base_commit_sha == "b" * 40
    assert pr.source_branch == "change" and pr.target_branch == "main"
    assert pr.pull_request_commit_shas == ("a" * 40,)
    assert {obs.entity_ref.entity_kind for obs in normalized.observations} >= {"github_commit", "github_review"}
    result = _ingest(LocalOrbitStore(tmp_path / "store"), _jira(), fixture, include_pr_body_mentions=True)
    assert [row["rule_id"] for row in result["projection"]["track_b_findings"]] == ["ORBIT-XB-02"]


def test_as_of_reconstruction_and_event_exclusion(tmp_path):
    raw = _bundle([
        _pr(1, state="closed", merged_at=AFTER, closed_at=AFTER, updated_at=AFTER,
            commits=[_commit(), _commit("c", AFTER)], reviews=[_review(), _review(2, AFTER)]),
        _pr(2, state="closed", closed_at=AFTER, updated_at=AFTER, commits=[], reviews=[]),
        _pr(3, created_at=AFTER, updated_at=AFTER, commits=[], reviews=[]),
        _pr(4, state="closed", merged_at=CUTOFF, closed_at=CUTOFF, updated_at=CUTOFF,
            commits=[_commit("d", CUTOFF)], reviews=[_review(4, CUTOFF)]),
    ])
    fixture, report = _export(raw)
    assert report.post_cutoff_excluded_pr_ids == ("acme/app/3",)
    assert report.post_cutoff_state_reconstructed_count == 2
    assert report.post_cutoff_excluded_commit_count == report.post_cutoff_excluded_review_count == 1
    repo, = fixture["repositories"]
    assert [pr["number"] for pr in repo["pull_requests"]] == [1, 2, 4]
    for row in repo["pull_requests"][:2]:
        assert row["state"] == "open" and row["merged_at"] is None and row["closed_at"] is None
        assert row["created_at"] <= row["updated_at"] <= CUTOFF
        assert "body" not in row and "head_commit_sha" not in row
    assert {row["sha"] for row in repo["commits"]} == {"a" * 40, "d" * 40}
    assert len(repo["pull_requests"][0]["reviews"]) == 1
    assert repo["pull_requests"][-1]["merged_at"] == CUTOFF
    _ingest(LocalOrbitStore(tmp_path / "store"), _jira(), fixture)


@pytest.mark.parametrize("missing", [{}, {"reviews": None}, {"reviews": [{"id": 2}]},
                                      {"reviews": {"items": [], "has_next_page": True}}])
def test_reviews_empty_requires_observed_collection(missing):
    fixture, report = _export(_bundle([_pr(1, reviews=[], commits=[]), _pr(2, commits=[], **missing)]))
    first, second = fixture["repositories"][0]["pull_requests"]
    assert first["reviews"] == []
    assert "reviews" not in second
    assert not report.reviews_complete and not report.scope_complete
    assert report.incomplete_review_pr_ids == ("acme/app/2",)
    assert not validate_github_fixture(fixture).quarantined_records


@pytest.mark.parametrize("metadata", [
    {"is_partial": True}, {"has_next_page": True}, {"total_count": 3}, {"errors": ["failed"]},
    {"truncated": True},
])
def test_partial_scope_is_never_reported_complete(metadata):
    raw = _bundle([_pr(reviews=[], commits=[])])
    raw.update(metadata)
    _, report = _export(raw)
    assert not report.scope_complete
    assert report.source_total_count == raw["total_count"]


def test_bare_list_retains_records_without_claiming_enumeration():
    fixture, report = _export([_pr(reviews=[], commits=[])])
    assert report.accepted_pr_count == 1 and not report.scope_complete
    assert fixture["source_completeness"]["pull_requests_complete"] is False


def test_multirepo_qualified_child_records_do_not_collide():
    second = _pr(base={"ref": "main", "repo": {"full_name": "acme/ops"}})
    fixture, report = _export(_bundle(
        [_pr(), second], commits_by_pr={"acme/app/1": [_commit()], "acme/ops/1": [_commit("c")]},
        reviews_by_pr={"acme/app/1": [_review(2)], "acme/ops/1": [_review(3)]},
    ))
    assert report.scope_complete
    assert [repo["repo_id"] for repo in fixture["repositories"]] == ["acme/app", "acme/ops"]
    assert [repo["pull_requests"][0]["reviews"][0]["review_id"] for repo in fixture["repositories"]] == ["2", "3"]
    assert [repo["commits"][0]["sha"] for repo in fixture["repositories"]] == ["a" * 40, "c" * 40]


def test_unknown_event_times_never_become_current_evidence():
    fixture, report = _export(_bundle([
        _pr(1, created_at="2026-03-05", reviews=[], commits=[]),
        _pr(2, state="closed", reviews=[_review(1, "bad")], commits=[_commit(when="bad")]),
    ]))
    pr, = fixture["repositories"][0]["pull_requests"]
    assert pr["state"] == "unknown"
    assert "pull_request_commits" not in pr and "reviews" not in pr
    assert not report.scope_complete and report.incomplete_review_pr_ids == ("acme/app/2",)


@pytest.mark.parametrize("overrides", [
    {"source_cutoff_at": "2026-03-20T00:00:00"},
    {"exported_at": "2026-03-19T00:00:00Z"},
    {"exported_at": "yesterday"},
])
def test_export_config_fails_closed_on_bad_time(overrides):
    with pytest.raises(ValueError):
        _export(_bundle([]), **overrides)


def test_exporter_cli_and_loader_feed_existing_http_server(request_http, store, tmp_path):
    raw_path = tmp_path / "github-raw.json"
    github_fixture = tmp_path / "github.json"
    report_path = tmp_path / "report.json"
    jira_fixture = tmp_path / "jira.json"
    root = Path(__file__).resolve().parents[2]
    env = os.environ | {"PYTHONPATH": str(root / "src")}
    raw_path.write_text(json.dumps(_bundle([_pr(reviews=[], commits=[_commit()])])))
    jira_config = _make_config(review_label="2026-W12")
    jira_fixture.write_text(json.dumps(export_jira_rest_to_fixture(
        {"issues": [_rest_issue(issue_id="1", key="CORE-1", status_name="Open", status_cat_key="new")],
         "total": 1},
        jira_config,
    )))
    export_run = subprocess.run(
        [sys.executable, "-m", "shadow_orbit.github_export", "--input", str(raw_path),
         "--output", str(github_fixture), "--repository", "acme/app", "--source-instance-id", "acme-gh",
         "--source-cutoff-at", CUTOFF, "--report-output", str(report_path)],
        env=env, cwd=root, capture_output=True, text=True, timeout=10,
    )
    assert export_run.returncode == 0, export_run.stderr
    report = json.loads(report_path.read_text())
    assert report == json.loads(export_run.stdout)
    assert report["scope_complete"]
    subprocess.run(
        [sys.executable, "scripts/load_v0_snapshot.py", "--store-dir", str(store.root_dir),
         "--jira-fixture", str(jira_fixture), "--github-fixture", str(github_fixture),
         "--github-status", "OBSERVED", "--include-pr-body-mentions"],
        env=env, cwd=root, check=True, capture_output=True, text=True, timeout=10,
    )
    result = _result(_call(request_http, "get_review_summary", {"project_key": "CORE", "review_label": "2026-W12"},
                           token=TOKEN))
    assert result["data"]["source_coverage"]["github_status"] == "OBSERVED"
    assert result["data"]["pull_request_summaries"][0]["review_state_counts"]["total"] == 0
    assert request_http("GET", "/brief/CORE/2026-W12", token=TOKEN)[0] == 200
    assert request_http("GET", "/brief/CORE/2026-W12", token=BETA_TOKEN)[0] == 404


def test_future_commit_sha_does_not_survive_as_a_head_reference():
    fixture, report = _export(_bundle([_pr(commits=[_commit(when=AFTER)], reviews=[])]))
    repo, = fixture["repositories"]
    pr, = repo["pull_requests"]
    assert report.post_cutoff_excluded_commit_count == 1
    assert "head_commit_sha" not in pr
    assert pr["pull_request_commits"] == [] and repo["commits"] == []


def test_future_closure_does_not_resolve_an_untimed_merge():
    fixture, report = _export(_bundle([
        _pr(state="closed", merged=True, closed_at=AFTER, updated_at=AFTER, commits=[], reviews=[]),
    ]))
    pr, = fixture["repositories"][0]["pull_requests"]
    assert pr["state"] == "unknown"
    assert pr["closed_at"] is None and report.post_cutoff_state_reconstructed_count == 0


def test_reordered_inputs_produce_identical_fixtures_and_reports():
    prs = [_pr(number=1, commits=[_commit("c"), _commit()], reviews=[_review(2), _review(1)]),
           _pr(number=2, commits=[_commit()], reviews=[])]
    permuted = deepcopy(prs[::-1])
    permuted[1]["commits"].reverse()
    permuted[1]["reviews"].reverse()
    result = _export(_bundle(prs), exported_at="2026-03-20T05:30:00+05:30")
    assert result == _export(_bundle(permuted), exported_at=CUTOFF)
