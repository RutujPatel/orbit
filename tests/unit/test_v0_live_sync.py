"""Offline regressions for the live clients and their existing ingestion entry point."""

from collections import deque
from datetime import datetime, timezone
from importlib import import_module
import json

import pytest

from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit

from test_github_export import _commit, _pr, _review
from test_phase3_jira_export import _make_config, _rest_issue


CUTOFF = "2026-03-20T00:00:00Z"
JIRA = "https://acme-jira.atlassian.net"
GITHUB = "https://api.github.com"
REPO = "acme/app"
PR_URL = "https://github.com/acme/app/pull/1"
ISSUE_URL = f"{JIRA}/browse/CORE-1"
JIRA_TOKEN = "synthetic-jira-credential"
GITHUB_TOKEN = "synthetic-github-credential"
SCOPE = {"organization_key": "acme-org", "project_key": "CORE"}


@pytest.fixture
def clients():
    return tuple(import_module(f"shadow_orbit.v0_{name}_client") for name in ("jira", "github"))


class Transport:
    def __init__(self, *responses):
        self.responses = deque(responses)
        self.requests = []

    def __call__(self, request, timeout, max_bytes):
        from shadow_orbit.v0_source_http import HttpResponse

        self.requests.append(request)
        assert timeout > 0 and max_bytes > 0
        status, headers, data = self.responses.popleft()
        return HttpResponse(status, headers, json.dumps(data).encode())

    def urls(self):
        return [request.full_url for request in self.requests]


def ok(value, headers=None):
    return 200, headers or {}, value


def jira_config(module, **settings):
    return module.JiraCloudConfig("acme-jira", "synthetic@example.invalid", JIRA_TOKEN, **settings)


def github_config(module, **settings):
    return module.GitHubApiConfig(GITHUB_TOKEN, **settings)


def issue(number=1, **kwargs):
    return _rest_issue(issue_id=str(number), key=f"CORE-{number}", status_name="Open",
                       status_cat_key="new", **kwargs)


def pull(number=1, **kwargs):
    return _pr(number, title=f"CORE-{number} change", state="closed", merged_at="2026-03-05T10:00:00Z",
               closed_at="2026-03-05T10:00:00Z", **kwargs)


def test_jira_rejects_invalid_site_keys_and_redirect(clients):
    jira, _ = clients
    for bad in ("https://acme-jira.atlassian.net", "acme-jira.evil.invalid", "acme@jira", "-acme", "A" * 64):
        with pytest.raises(ValueError):
            jira.JiraCloudConfig(bad, "synthetic@example.invalid", JIRA_TOKEN)
    transport = Transport((302, {"Location": "https://example.invalid/not-jira"}, {}))
    client = jira.JiraCloudClient(jira_config(jira), transport=transport)
    with pytest.raises(ValueError, match="redirect"):
        client.validate_credentials()
    assert transport.urls() == [JIRA + "/rest/api/3/myself"]


def test_jira_cursor_and_changelog_pagination(clients):
    jira, _ = clients
    first, second = issue(), issue(2)
    transport = Transport(
        ok({"issues": [first], "nextPageToken": "next-page", "isLast": False}),
        ok({"issues": [second], "isLast": True}),
        ok({"startAt": 0, "total": 2, "isLast": False, "values": [{"id": "1"}]}),
        ok({"startAt": 1, "total": 2, "isLast": True, "values": [{"id": "2"}]}),
        ok({"startAt": 0, "total": 0, "isLast": True, "values": []}),
    )
    bundle = jira.JiraCloudClient(jira_config(jira), transport=transport).fetch_project_issues("CORE")
    assert bundle["isLast"] is True
    assert [row["key"] for row in bundle["issues"]] == ["CORE-1", "CORE-2"]
    assert bundle["issues"][0]["changelog"] == {
        "startAt": 0, "total": 2, "isLast": True, "histories": [{"id": "1"}, {"id": "2"}],
    }
    search = transport.requests[:2]
    assert all(req.get_method() == "POST" and req.full_url == JIRA + "/rest/api/3/search/jql"
               for req in search)
    body = json.loads(search[1].data)
    assert body["nextPageToken"] == "next-page" and '"CORE"' in body["jql"]
    assert {"status", "priority", "duedate", "project"} <= set(body["fields"])
    assert "startAt=1" in transport.urls()[3]


def test_jira_partial_page_and_changelog_failure(clients):
    jira, _ = clients
    transport = Transport(
        ok({"issues": [issue()], "isLast": False, "nextPageToken": "next"}),
        (503, {}, {"errorMessages": [JIRA_TOKEN + "-suppressed"]}),
    )
    client = jira.JiraCloudClient(jira_config(jira, max_retries=0), transport=transport)
    bundle = client.fetch_project_issues("CORE", max_pages=1)
    assert bundle["isLast"] is False
    assert bundle["issues"][0]["changelog"]["isLast"] is False


@pytest.mark.parametrize("which", ["jira", "github"])
def test_retries_and_secret_safe_authentication(clients, which):
    jira, github = clients
    sleep = []
    credential = JIRA_TOKEN if which == "jira" else GITHUB_TOKEN
    transport = Transport((429, {"Retry-After": "2"}, {"message": credential}), (503, {}, {}),
                          (401, {}, {"message": credential}), ok({}))
    if which == "jira":
        config = jira_config(jira)
        client = jira.JiraCloudClient(config, transport=transport, sleep=sleep.append)
        validate = client.validate_credentials
    else:
        config = github_config(github)
        client = github.GitHubRestClient(config, transport=transport, sleep=sleep.append)
        validate = lambda: client.validate_credentials(REPO)
    with pytest.raises(ValueError, match="401") as error:
        validate()
    assert sleep == [2.0, 1.0]
    assert len(transport.requests) == 3
    assert all(credential not in rendered for rendered in (repr(config), repr(client), str(error.value)))


def test_github_link_child_partial_and_pinned_version(clients):
    _, github = clients
    pulls = f"{GITHUB}/repos/{REPO}/pulls"
    next_pulls = pulls + "?page=2"
    commits = pulls + "/1/commits"
    transport = Transport(
        ok([pull()], {"Link": f'<{next_pulls}>; rel="next"'}),
        ok([pull(2)]),
        ok([_commit()], {"Link": f'<{commits}?page=2>; rel="next"'}),
        ok([_review()]),
        ok([]),
        ok([]),
    )
    client = github.GitHubRestClient(github_config(github), transport=transport)
    bundle = client.fetch_repository_bundle(REPO, max_child_pages=1)
    assert [p["number"] for p in bundle["pull_requests"]] == [1, 2]
    assert bundle["commits_by_pr"]["1"] == {"items": [_commit()], "has_next_page": True}
    assert bundle["reviews_by_pr"]["2"] == []
    assert bundle["is_partial"] is True and bundle["has_next_page"] is False
    assert transport.urls()[1] == next_pulls
    for req in transport.requests:
        headers = {k.lower(): v for k, v in req.header_items()}
        assert req.get_method() == "GET"
        assert headers["x-github-api-version"] == "2022-11-28"
        assert headers["accept"] == "application/vnd.github+json"


@pytest.mark.parametrize("target", ["http://api.github.com/repos/acme/app/pulls",
                                    "https://example.invalid/repos/acme/app/pulls"])
def test_github_redirect_and_next_link_are_host_locked(clients, target):
    _, github = clients
    for response in ((307, {"Location": target}, {}), ok([], {"Link": f'<{target}>; rel="next"'})):
        transport = Transport(response)
        client = github.GitHubRestClient(github_config(github), transport=transport)
        with pytest.raises(ValueError, match="redirect|pagination"):
            client.fetch_repository_bundle(REPO)
        assert len(transport.requests) == 1


def test_github_update_filter_and_rate_limit(clients):
    _, github = clients
    pulls = f"{GITHUB}/repos/{REPO}/pulls"
    transport = Transport(
        (403, {"X-RateLimit-Remaining": "0"}, {}),
        ok([pull(updated_at="2026-03-06T00:00:00Z")], {"Link": f'<{pulls}?page=2>; rel="next"'}),
    )
    sleeps = []
    client = github.GitHubRestClient(github_config(github), transport=transport, sleep=sleeps.append)
    result = client.fetch_repository_bundle(REPO, updated_since="2026-03-07T00:00:00Z")
    assert result["pull_requests"] == [] and result["has_next_page"] is False
    assert sleeps == [0.5]


@pytest.mark.parametrize("coverage", ["OBSERVED", "PARTIAL", "EMPTY"])
def test_sync_ingests_verified_review(tmp_path, clients, coverage):
    jira, github = clients
    sync = import_module("shadow_orbit.v0_sync")
    jira_transport = Transport(
        ok({"accountId": "synthetic-account"}),
        ok({"issues": [issue()], "isLast": True}),
        ok({"startAt": 0, "total": 0, "isLast": True, "values": []}),
    )
    gh_replies = [ok({"id": 42, "full_name": REPO})]
    if coverage == "EMPTY":
        gh_replies.append(ok([]))
    else:
        gh_replies.extend([ok([pull(html_url=PR_URL)]), ok([])])
        gh_replies.append(ok([]) if coverage == "OBSERVED" else (503, {}, {}))
    gh_transport = Transport(*gh_replies)
    config = sync.SyncReviewConfig(
        jira=jira_config(jira), jira_export=_make_config(),
        github=github_config(github, max_retries=0), repository=REPO,
        save_fixtures_dir=tmp_path / "fixtures",
    )
    store = LocalOrbitStore(tmp_path / "store")
    result = sync.sync_v0_review(
        config, store=store, clock=lambda: datetime(2026, 3, 20, tzinfo=timezone.utc),
        jira_client=jira.JiraCloudClient(config.jira, transport=jira_transport),
        github_client=github.GitHubRestClient(config.github, transport=gh_transport),
    )
    assert result["projection"]["source_coverage"]["github_status"] == coverage
    assert result["projection"]["review"]["source_cutoff_at"] == CUTOFF
    assert len(list((tmp_path / "fixtures").glob("*.json"))) == 2
    assert jira_transport.urls()[0].endswith("/myself")
    assert gh_transport.urls()[0] == f"{GITHUB}/repos/{REPO}"
    toolkit = OrbitV0Toolkit(store)
    summary = toolkit.get_review_summary(**SCOPE, review_label=result["review_label"])["data"]
    assert summary["work_item_digest"][0]["source_url"] == ISSUE_URL
    if coverage != "EMPTY":
        assert summary["pull_request_summaries"][0]["source_url"] == PR_URL
        mismatch = next(f for f in result["projection"]["track_b_findings"] if f["rule_id"] == "ORBIT-XB-02")
        evidence = toolkit.get_finding_evidence(**SCOPE, review_label=result["review_label"],
                                               finding_id=mismatch["finding_id"])["data"]
        by_url = {row["source_url"]: row for row in evidence["live_dereference"] if "source_url" in row}
        assert by_url[ISSUE_URL]["record_locator"] == "work_items[0]"
        assert by_url[PR_URL]["record_locator"] == "repositories[0].pull_requests[0]"
        assert {row["status"] for row in by_url.values()} == {"RESOLVED"}
    investigation = toolkit.investigate_delivery_question(
        **SCOPE, review_label=result["review_label"], entity_ids=["CORE-1"],
    )["data"]
    assert investigation["work_items"][0]["source_url"] == ISSUE_URL


def test_github_child_urls_keep_matching_commit_and_review_only():
    from test_github_export import _bundle, _export

    sha = "a" * 40
    commit_url = f"https://github.com/{REPO}/commit/{sha}"
    review_url = PR_URL + "#pullrequestreview-1"
    fixture, _ = _export(_bundle(
        [pull(html_url=PR_URL)],
        commits_by_pr={"1": [_commit() | {"html_url": commit_url}]},
        reviews_by_pr={"1": [_review() | {"html_url": review_url},
                             _review(2) | {"html_url": PR_URL + "#pullrequestreview-42"}]},
    ))
    repository, = fixture["repositories"]
    assert repository["commits"][0]["source_url"] == commit_url
    reviews = repository["pull_requests"][0]["reviews"]
    assert reviews[0]["source_url"] == review_url
    assert "source_url" not in reviews[1]


def test_sync_checks_both_credentials_before_collection(tmp_path, clients):
    jira, github = clients
    sync = import_module("shadow_orbit.v0_sync")
    jira_transport = Transport(ok({"accountId": "synthetic-account"}))
    github_transport = Transport((401, {}, {"message": GITHUB_TOKEN}))
    config = sync.SyncReviewConfig(jira_config(jira), _make_config(),
                                   github=github_config(github), repository=REPO)
    store = LocalOrbitStore(tmp_path / "store")
    with pytest.raises(ValueError, match="401"):
        sync.sync_v0_review(
            config, store=store,
            jira_client=jira.JiraCloudClient(config.jira, transport=jira_transport),
            github_client=github.GitHubRestClient(config.github, transport=github_transport),
        )
    assert jira_transport.urls() == [JIRA + "/rest/api/3/myself"]
    assert github_transport.urls() == [f"{GITHUB}/repos/{REPO}"]
    assert store.list_review_labels(**SCOPE) == []


def test_jira_only_sync_carries_prior_commitment(tmp_path, clients):
    jira, _ = clients
    sync = import_module("shadow_orbit.v0_sync")
    store = LocalOrbitStore(tmp_path / "store")
    for day, label, prior in [(20, "2026-W11", None), (21, "2026-W12", "2026-W11")]:
        transport = Transport(ok({"accountId": "synthetic-account"}),
                              ok({"issues": [issue()], "isLast": True}),
                              ok({"startAt": 0, "total": 0, "isLast": True, "values": []}))
        config = sync.SyncReviewConfig(jira_config(jira), _make_config(review_label=label),
                                       prior_review_label=prior)
        result = sync.sync_v0_review(
            config, store=store, clock=lambda: datetime(2026, 3, day, tzinfo=timezone.utc),
            jira_client=jira.JiraCloudClient(config.jira, transport=transport),
        )
        assert result["projection"]["source_coverage"]["github_status"] == "NOT_REQUESTED"
        if prior is None:
            commitment = OrbitV0Toolkit(store).create_commitment(
                **SCOPE, origin_review_label=label, summary="Check staging", owner="demo-engineer",
                due_at="2026-03-25T00:00:00Z", recorded_by="demo-reviewer", confirmed_by_human=True,
            )
            assert commitment["ok"], commitment
    carried, = result["projection"]["commitments"]["carried_forward_items"]
    assert carried["external_key"] == commitment["data"]["commitment_id"]


def test_success_response_cannot_reflect_credential(clients):
    jira, _ = clients
    transport = Transport(ok({"accountId": "synthetic-account", "displayName": JIRA_TOKEN}))
    client = jira.JiraCloudClient(jira_config(jira), transport=transport)
    with pytest.raises(ValueError, match="credential material") as error:
        client.validate_credentials()
    assert JIRA_TOKEN not in str(error.value)


def test_cli_validates_only_with_environment_credentials(monkeypatch, capsys):
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "scripts/sync_v0_review.py"
    spec = spec_from_file_location("sync_v0_review_cli", path)
    cli = module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setenv("ORBIT_JIRA_EMAIL", "synthetic@example.invalid")
    monkeypatch.setenv("ORBIT_JIRA_API_TOKEN", JIRA_TOKEN)
    monkeypatch.setenv("ORBIT_GITHUB_TOKEN", GITHUB_TOKEN)
    jira = Transport(ok({"accountId": "synthetic-account"}))
    github = Transport(ok({"id": 42, "full_name": REPO}))
    monkeypatch.setattr(cli, "JiraCloudClient", lambda config:
                        import_module("shadow_orbit.v0_jira_client").JiraCloudClient(config, transport=jira))
    monkeypatch.setattr(cli, "GitHubRestClient", lambda config:
                        import_module("shadow_orbit.v0_github_client").GitHubRestClient(config, transport=github))

    assert cli.main(["--validate-only", "--site-key", "acme-jira", "--repository", REPO]) == 0
    out = capsys.readouterr()
    assert json.loads(out.out) == {"jira": "authenticated", "github": "authenticated"}
    assert out.err == ""
    assert jira.urls() == [JIRA + "/rest/api/3/myself"]
    assert github.urls() == [f"{GITHUB}/repos/{REPO}"]
    with pytest.raises(SystemExit) as error:
        cli.main(["--validate-only", "--site-key", "acme-jira", "--api-token", JIRA_TOKEN])
    assert error.value.code == 2
    out = capsys.readouterr()
    assert JIRA_TOKEN not in out.err and "environment variables" in out.err
