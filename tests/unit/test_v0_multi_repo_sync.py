"""Offline multi-repository collection, evidence identity, and operator entry points."""

from datetime import datetime
from importlib import import_module
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from shadow_orbit.github_export import GitHubExportConfig, export_github_rest_with_report
from shadow_orbit.v0_github_client import GitHubApiConfig, GitHubRestClient
from shadow_orbit.v0_jira_client import JiraCloudConfig
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_sync import SyncReviewConfig, sync_v0_review
from shadow_orbit.v0_tools import OrbitV0Toolkit
from test_github_export import _commit, _review
from test_phase3_jira_export import _make_config
from test_v0_live_sync import CUTOFF, GITHUB, GITHUB_TOKEN, JIRA_TOKEN, SCOPE, Transport, issue, ok, pull

BACK, FRONT = "acme/backend", "acme/frontend"
REPOS = (BACK, FRONT)
SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def config(**scope):
    return SyncReviewConfig(
        JiraCloudConfig("acme-jira", "em@example.invalid", JIRA_TOKEN),
        _make_config(),
        github=GitHubApiConfig(GITHUB_TOKEN),
        **scope,
    )


def creds():
    return [ok({"id": i, "full_name": repo}) for i, repo in enumerate(REPOS, 1)]


def provider(repo, active=True, partial=False):
    if not active:
        return [ok([])]
    key, sha = (2, "b") if repo == BACK else (1, "a")
    url = f"https://github.com/{repo}/pull/1"
    pr = pull(base={"ref": "main"}, head={"ref": "topic"}, html_url=url)
    pr.update(title=f"CORE-{key} change", body="")
    reviews = (
        (503, {}, {})
        if partial
        else ok([_review(key) | {"html_url": url + f"#pullrequestreview-{key}"}])
    )
    return [ok([pr]), ok([_commit(sha)]), reviews]


def client(*responses):
    transport = Transport(*responses)
    return GitHubRestClient(GitHubApiConfig(GITHUB_TOKEN, max_retries=0), transport=transport), transport


def test_qualified_children_and_scope():
    gh, wire = client(*creds(), *provider(BACK), *provider(FRONT))
    bundle, stats = gh.fetch_repositories_bundle([FRONT, BACK.upper(), BACK])
    assert [r["base"]["repo"]["full_name"] for r in bundle["pull_requests"]] == list(REPOS)
    assert list(stats) == list(REPOS)
    for repo, key, sha in [(BACK, 2, "b"), (FRONT, 1, "a")]:
        identity = f"{repo}/1"
        assert bundle["commits_by_pr"][identity][0]["sha"] == sha * 40
        assert bundle["reviews_by_pr"][identity][0]["id"] == key
        assert (
            stats[repo]["pull_request_count"]
            == stats[repo]["commit_count"]
            == stats[repo]["review_count"]
            == 1
        )
    assert len(bundle["commits_by_pr"]) == len(bundle["reviews_by_pr"]) == 2
    assert "total_count" not in bundle
    assert wire.urls()[:2] == [f"{GITHUB}/repos/{repo}" for repo in REPOS]
    assert all(req.get_method() == "GET" and req.host == "api.github.com" for req in wire.requests)


@pytest.mark.parametrize(
    "bad", [[BACK, "../secret"], [BACK, "https://example.invalid/acme/frontend"], BACK, [None]]
)
def test_invalid_scope_rejected_before_transport(bad):
    gh, wire = client()
    with pytest.raises(ValueError):
        gh.fetch_repositories_bundle(bad)
    assert not wire.requests


@pytest.mark.parametrize("status", [403, 404])
def test_all_permissions_before_data(status, tmp_path):
    gh, wire = client(creds()[0], (status, {}, {"message": GITHUB_TOKEN}))
    jira = Mock()
    cfg = config(github_repositories=REPOS)
    with pytest.raises(ValueError) as err:
        sync_v0_review(cfg, store=LocalOrbitStore(tmp_path), jira_client=jira, github_client=gh)
    assert GITHUB_TOKEN not in str(err.value) + repr(cfg)
    assert wire.urls() == [f"{GITHUB}/repos/{repo}" for repo in REPOS]
    jira.fetch_project_issues.assert_not_called()


@pytest.mark.parametrize(
    "back,front,partial,status",
    [
        (True, True, False, "OBSERVED"),
        (False, True, False, "OBSERVED"),
        (True, False, False, "OBSERVED"),
        (False, False, False, "EMPTY"),
        (True, True, True, "PARTIAL"),
    ],
)
def test_coverage_and_review_evidence(tmp_path, back, front, partial, status):
    def sources():
        return client(*creds(), *provider(BACK, back, partial), *provider(FRONT, front))[0]

    raw, stats = sources().fetch_repositories_bundle(REPOS)
    assert raw["is_partial"] == partial
    export = GitHubExportConfig("github.com", BACK, CUTOFF, organization_key=SCOPE["organization_key"])
    fixture, report = export_github_rest_with_report(raw, export)
    assert report.scope_complete == (not partial)
    reverse_raw, _ = sources().fetch_repositories_bundle(tuple(reversed(REPOS)))
    assert fixture == export_github_rest_with_report(reverse_raw, export)[0]
    jira = Mock()
    jira.fetch_project_issues.return_value = {"issues": [issue(1), issue(2)], "isLast": True}
    store = LocalOrbitStore(tmp_path / "store")
    result = sync_v0_review(
        config(github_repositories=REPOS),
        store=store,
        github_client=sources(),
        jira_client=jira,
        clock=lambda: datetime.fromisoformat(CUTOFF),
    )
    assert result["projection"]["source_coverage"]["github_status"] == status
    assert result["github_repositories"] == list(REPOS) and result["github_repository_stats"] == stats
    assert GITHUB_TOKEN not in json.dumps(stats)
    scope = dict(SCOPE, review_label=result["review_label"])
    toolkit = OrbitV0Toolkit(store)
    summary = toolkit.get_review_summary(**scope)["data"]
    expected = {
        f"https://github.com/{repo}/pull/1" for repo, active in [(BACK, back), (FRONT, front)] if active
    }
    assert {row["source_url"] for row in summary["pull_request_summaries"]} == expected
    if status == "OBSERVED":
        findings = [f for f in summary["finding_summaries"] if f["rule"] == "ORBIT-XB-02"]
        assert len(findings) == len(expected)
        for f in findings:
            repo = {"CORE-1": FRONT, "CORE-2": BACK}[f["subject"]]
            url = f"https://github.com/{repo}/pull/1"
            rows = toolkit.get_finding_evidence(**scope, finding_id=f["finding_id"])["data"][
                "live_dereference"
            ]
            assert {
                r["source_url"]
                for r in rows
                if r.get("source_url", "").startswith("https://github.com/")
            } == {url}
            answer = toolkit.investigate_delivery_question(**scope, entity_ids=[f["subject"]])["data"]
            assert {
                c["entity_id"]
                for c in answer["code_entities"]
                if c["entity_kind"] == "github_pull_request"
            } == {f"{repo}/1"}


@pytest.mark.parametrize(
    "spec,expected",
    [
        ({"repository": BACK}, (BACK,)),
        ({"github_repository": FRONT}, (FRONT,)),
        ({"github_repositories": [FRONT, BACK.upper(), BACK]}, REPOS),
    ],
)
def test_config_and_scheduled_sync(tmp_path, monkeypatch, capsys, spec, expected):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    runner = import_module("run_scheduled_sync")
    assert config(**spec).github_repositories == expected
    with pytest.raises(ValueError):
        config(github_repository=FRONT, github_repositories=(BACK,))
    fake = Mock(
        return_value={
            "projection": {"source_coverage": {"jira_status": "OBSERVED", "github_status": "EMPTY"}}
        }
    )
    monkeypatch.setattr(runner, "sync_v0_review", fake)
    for k, v in {
        "ORBIT_JIRA_EMAIL": "em@example.invalid",
        "ORBIT_JIRA_API_TOKEN": JIRA_TOKEN,
        "ORBIT_GITHUB_TOKEN": GITHUB_TOKEN,
    }.items():
        monkeypatch.setenv(k, v)
    path = tmp_path / "schedule.json"
    settings = dict(
        SCOPE, store_dir=str(tmp_path / "store"), state_dir=str(tmp_path / "state"), site_key="acme-jira"
    )
    path.write_text(json.dumps(settings | spec))
    assert runner.main(["--config", str(path)]) == 0
    assert fake.call_args.args[0].github_repositories == expected
    path.write_text(json.dumps(settings | {"github_repository": BACK, "github_repositories": [FRONT]}))
    assert runner.main(["--config", str(path), "--dry-run"]) == 1
    assert GITHUB_TOKEN not in capsys.readouterr().out


@pytest.mark.parametrize("repos", [(BACK,), (FRONT, BACK)])
def test_validate_only(monkeypatch, capsys, repos):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    cli = import_module("sync_v0_review")
    gh, wire = client(*[ok({"full_name": r}) for r in sorted(repos)])
    jira = Mock()
    monkeypatch.setattr(cli, "JiraCloudClient", lambda cfg: jira)
    monkeypatch.setattr(cli, "GitHubRestClient", lambda cfg: gh)
    for k, v in {
        "ORBIT_JIRA_EMAIL": "em@example.invalid",
        "ORBIT_JIRA_API_TOKEN": JIRA_TOKEN,
        "ORBIT_GITHUB_TOKEN": GITHUB_TOKEN,
    }.items():
        monkeypatch.setenv(k, v)
    args = [item for repo in repos for item in ("--github-repo", repo)]
    assert cli.main(["--validate-only", "--site-key", "acme-jira", *args]) == 0
    jira.validate_credentials.assert_called_once()
    assert json.loads(capsys.readouterr().out)["github_repositories"] == sorted(repos)
    assert wire.urls() == [f"{GITHUB}/repos/{r}" for r in sorted(repos)]


def test_truncated_pr_page_marks_scope_partial():
    url = f"{GITHUB}/repos/{BACK}/pulls?page=2"
    gh, _ = client(*creds(), ok([], {"Link": f'<{url}>; rel="next"'}), ok([]))
    bundle, stats = gh.fetch_repositories_bundle(REPOS, max_pr_pages=1)
    assert bundle["has_next_page"] and bundle["is_partial"]
    assert stats[BACK]["is_partial"] and not stats[FRONT]["is_partial"]


@pytest.mark.parametrize("totals,expected", [((0, 0), 0), ((0, None), None), ((0, True), None)])
def test_reported_totals(totals, expected, monkeypatch):
    gh, _ = client(*creds())

    def bundle(repo, **kwargs):
        result = {"pull_requests": [], "has_next_page": False}
        total = totals[REPOS.index(repo)]
        if total is not None:
            result["total_count"] = total
        return result

    monkeypatch.setattr(gh, "fetch_repository_bundle", bundle)
    merged, _ = gh.fetch_repositories_bundle(REPOS)
    if expected is None:
        assert "total_count" not in merged
    else:
        assert merged["total_count"] == expected


@pytest.mark.parametrize("base", [None, {"repo": "invalid"}, {"repo": {"full_name": FRONT}}])
def test_inconsistent_base_fails_closed(base):
    gh, _ = client(*creds(), ok([pull(base=base)]), ok([]), ok([]))
    with pytest.raises(ValueError):
        gh.fetch_repositories_bundle(REPOS)


def test_secrets_in_scope_rejected_before_cli_validation(monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    cli = import_module("sync_v0_review")
    monkeypatch.setenv("ORBIT_JIRA_EMAIL", "em@example.invalid")
    monkeypatch.setenv("ORBIT_JIRA_API_TOKEN", JIRA_TOKEN)
    monkeypatch.setenv("ORBIT_GITHUB_TOKEN", GITHUB_TOKEN)
    jira = Mock()
    monkeypatch.setattr(cli, "JiraCloudClient", jira)
    assert (
        cli.main(["--validate-only", "--site-key", "acme-jira", "--github-repo", "acme/" + JIRA_TOKEN])
        == 1
    )
    jira.assert_not_called()
    assert JIRA_TOKEN not in capsys.readouterr().err


def test_cli_collects_both_repositories(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    cli = import_module("sync_v0_review")
    module = import_module("shadow_orbit.v0_sync")
    gh, wire = client(*creds(), *provider(BACK), *provider(FRONT))
    jira = Mock()
    jira.fetch_project_issues.return_value = {"issues": [issue(), issue(2)], "isLast": True}

    def offline_sync(config, *, store):
        return module.sync_v0_review(config, store=store, clock=lambda: datetime.fromisoformat(CUTOFF))

    monkeypatch.setattr(cli, "sync_v0_review", offline_sync)
    monkeypatch.setattr(module, "GitHubRestClient", lambda config: gh)
    monkeypatch.setattr(module, "JiraCloudClient", lambda config: jira)
    monkeypatch.setenv("ORBIT_JIRA_EMAIL", "em@example.invalid")
    monkeypatch.setenv("ORBIT_JIRA_API_TOKEN", JIRA_TOKEN)
    monkeypatch.setenv("ORBIT_GITHUB_TOKEN", GITHUB_TOKEN)
    assert (
        cli.main(
            [
                "--site-key",
                "acme-jira",
                "--github-repo",
                FRONT,
                "--github-repo",
                BACK,
                "--store-dir",
                str(tmp_path),
                "--organization-key",
                "acme-org",
                "--project-key",
                "CORE",
                "--review-label",
                "multi-test",
                "--starts-at",
                "2026-03-01T00:00:00Z",
                "--ends-at-exclusive",
                "2026-03-21T00:00:00Z",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert not any(secret in out for secret in (GITHUB_TOKEN, JIRA_TOKEN))
    summary = json.loads(out)
    assert summary["github_repositories"] == list(REPOS) and set(
        summary["github_repository_stats"]
    ) == set(REPOS)
    assert (
        summary["source_coverage"]["github_status"] == "OBSERVED"
        and summary["track_b_finding_count"] == 2
    )
    assert wire.urls()[:2] == [f"{GITHUB}/repos/{r}" for r in REPOS]
