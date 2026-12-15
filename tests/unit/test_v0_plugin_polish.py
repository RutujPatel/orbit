"""Synthetic regression tests for the plugin-facing pilot workflow."""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

import pytest

from shadow_orbit import v0_ingest
from shadow_orbit.github_export import GitHubExportConfig, export_github_rest_with_report
from shadow_orbit.v0_http_server import HttpAuthPrincipal, HttpServerConfig, create_server
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit, TOOL_SCHEMAS

from test_audit_part1_cutoff_and_coverage import _github, _ingest, _jira, _write
from test_v0_http_server import VERSION, _rpc, request_http as request_http, store as store


ROOT = Path(__file__).resolve().parents[2]
SCOPE = {"organization_key": "acme-org", "project_key": "CORE"}
PRIOR, CURRENT = "2026-W11", "2026-W12"
READ_TOOLS = {
    "list_accessible_projects",
    "get_review_summary", "get_finding_evidence", "compare_review_periods",
    "investigate_delivery_question",
}
WRITE_TOOLS = {
    "record_review_decision", "create_commitment", "update_commitment_status",
    "record_finding_disposition",
}


def _assert_annotations(tools):
    assert len(tools) == 9
    assert {tool["name"] for tool in tools} == READ_TOOLS | WRITE_TOOLS
    for tool in tools:
        title = tool["title"]
        assert isinstance(title, str) and " " in title and "_" not in title
        read_only = tool["name"] in READ_TOOLS
        expected = {"title": title, "readOnlyHint": read_only, "openWorldHint": False}
        if not read_only:
            expected.update(destructiveHint=False, idempotentHint=True)
        assert tool["annotations"] == expected


def test_direct_tool_annotations():
    _assert_annotations(TOOL_SCHEMAS)


def test_stdio_tool_annotations(tmp_path):
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    completed = subprocess.run(
        [sys.executable, "-m", "shadow_orbit.v0_mcp_server", "--store-dir", str(tmp_path)],
        cwd=ROOT, env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        input=json.dumps(request) + "\n", capture_output=True, text=True, timeout=15,
    )
    assert completed.returncode == 0 and completed.stderr == ""
    _assert_annotations(json.loads(completed.stdout)["result"]["tools"])


def test_http_tool_annotations(request_http):
    status, headers, _ = _rpc(request_http, "initialize", {"protocolVersion": VERSION})
    assert status == 200
    status, _, body = _rpc(request_http, "tools/list", headers={
        "Mcp-Session-Id": headers["mcp-session-id"], "MCP-Protocol-Version": VERSION,
    })
    assert status == 200
    _assert_annotations(json.loads(body)["result"]["tools"])


@pytest.mark.parametrize("principal", [None, "core-reviewer"], ids=["local", "hosted"])
def test_investigation_shows_confirmed_disposition(tmp_path, principal):
    store = LocalOrbitStore(tmp_path / "store")
    projection = _ingest(store, _jira(PRIOR), _github())["projection"]
    finding_id = projection["track_b_findings"][0]["finding_id"]
    toolkit = OrbitV0Toolkit(store, authenticated_principal=principal)
    assert toolkit.record_finding_disposition(
        **SCOPE, review_label=PRIOR, finding_id=finding_id, disposition="DEFERRED",
        confirmed_by_human=True, recorded_by="demo-manager",
    )["ok"]
    result = toolkit.investigate_delivery_question(**SCOPE, review_label=PRIOR)
    assert result["ok"], result
    finding = next(f for f in result["data"]["track_b_findings"] if f["finding_id"] == finding_id)
    assert finding["review_disposition"] == "DEFERRED"
    if principal is None:
        assert "approved_by" not in finding
    else:
        assert finding["approved_by"] == principal


def _empty_github(cutoff="2026-03-20T00:00:00Z"):
    config = GitHubExportConfig(
        source_instance_id="acme-gh", repository="acme/core-svc",
        source_cutoff_at=cutoff, organization_key=SCOPE["organization_key"],
    )
    fixture, report = export_github_rest_with_report(
        {"pull_requests": [], "total_count": 0, "has_next_page": False}, config,
    )
    assert report.scope_complete and fixture["repositories"] == []
    return fixture


def _assert_empty_coverage(store):
    snapshot = store.load_review_snapshot(**SCOPE, review_label=PRIOR)
    projection = snapshot["projection"]
    assert projection["source_coverage"]["github_status"] == "EMPTY"
    assert projection["limitations"]["bundle_quality_issue_count"] == 0


@pytest.mark.parametrize("status", [None, "EMPTY"], ids=["auto", "explicit"])
def test_empty_github_ingestion(tmp_path, status):
    store = LocalOrbitStore(tmp_path / "store")
    _ingest(store, _jira(PRIOR), _empty_github(), github_status=status)
    _assert_empty_coverage(store)


def test_empty_github_uses_only_header_validation(tmp_path, monkeypatch):
    def reject_repository_validation(_document):
        pytest.fail("An empty export should only require header validation")

    monkeypatch.setattr(v0_ingest, "validate_github_fixture", reject_repository_validation)
    store = LocalOrbitStore(tmp_path / "store")
    _ingest(store, _jira(PRIOR), _empty_github(), github_status="EMPTY")
    _assert_empty_coverage(store)


@pytest.mark.parametrize("field", ["contract_version", "source_instance", "observation_context",
                                   "missing_cutoff", "future_cutoff", "naive_cutoff"])
def test_empty_github_still_validates_header_and_cutoff(tmp_path, field):
    fixture = _empty_github()
    if field == "missing_cutoff":
        del fixture["observation_context"]["source_cutoff_at"]
    elif field in {"future_cutoff", "naive_cutoff"}:
        fixture["observation_context"]["source_cutoff_at"] = (
            "2026-03-21T00:00:00Z" if field == "future_cutoff" else "2026-03-20T00:00:00"
        )
    else:
        fixture[field] = None
    store = LocalOrbitStore(tmp_path / "store")
    with pytest.raises(ValueError):
        _ingest(store, _jira(PRIOR), fixture, github_status="EMPTY")
    assert store.list_review_labels(**SCOPE) == []


def test_empty_github_loader_cli(tmp_path):
    store_path = tmp_path / "store"
    completed = subprocess.run([
        sys.executable, str(ROOT / "scripts/load_v0_snapshot.py"), "--store-dir", str(store_path),
        "--jira-fixture", str(_write(tmp_path / "jira.json", _jira(PRIOR))),
        "--github-fixture", str(_write(tmp_path / "github.json", _empty_github())),
        "--github-status", "EMPTY",
    ], cwd=ROOT, capture_output=True, text=True, timeout=15)
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    assert json.loads(completed.stdout)["review_label"] == PRIOR
    _assert_empty_coverage(LocalOrbitStore(store_path))


@pytest.mark.parametrize("settings", [
    {"max_sessions": 0}, {"max_sessions": True}, {"session_ttl_seconds": 0},
    {"session_ttl_seconds": float("inf")}, {"session_ttl_seconds": float("nan")},
])
def test_session_limits_must_be_positive_finite_numbers(settings):
    principal = HttpAuthPrincipal("core-reviewer", "acme-org", "synthetic-test-credential")
    with pytest.raises(ValueError):
        HttpServerConfig(principals=(principal,), **settings)


def test_http_session_capacity_and_expiry(tmp_path):
    now = 1_000.0
    principal = HttpAuthPrincipal("core-reviewer", "acme-org", "synthetic-test-credential")
    config = HttpServerConfig(principals=(principal,), max_sessions=2, session_ttl_seconds=60)
    with create_server(LocalOrbitStore(tmp_path), config, port=0, clock=lambda: now) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def request(method, session=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            headers = {
                "Authorization": f"Bearer {principal.token}",
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            if session is not None:
                headers["Mcp-Session-Id"] = session
            message = {"jsonrpc": "2.0", "id": 1, "method": method,
                       "params": {"protocolVersion": VERSION} if method == "initialize" else {}}
            try:
                conn.request("POST", "/mcp", body=json.dumps(message), headers=headers)
                response = conn.getresponse()
                return response.status, response.getheader("Mcp-Session-Id"), json.loads(response.read())
            finally:
                conn.close()

        try:
            sessions = []
            for _ in range(3):
                status, session, _ = request("initialize")
                assert status == 200 and session
                sessions.append(session)
                now += 1
            oldest, second, third = sessions
            status, _, body = request("tools/list", oldest)
            assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"
            assert request("tools/list", second)[0] == 200
            assert request("tools/list", third)[0] == 200

            now += 30
            assert request("tools/list", third)[0] == 200
            now += 30
            status, _, body = request("tools/list", second)
            assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"
            assert request("tools/list", third)[0] == 200
            with server.session_lock:
                assert set(server.sessions) == {third}

            now += 61
            status, _, body = request("tools/list", third)
            assert status == 404 and body["error"]["code"] == "SESSION_NOT_FOUND"
            with server.session_lock:
                assert server.sessions == {}
        finally:
            server.shutdown()
            worker.join(timeout=5)


def _seed(store_dir, *flags):
    return subprocess.run(
        [sys.executable, str(ROOT / "scripts/seed_demo_store.py"), "--store-dir", str(store_dir), *flags],
        cwd=ROOT, capture_output=True, text=True, timeout=20,
    )


def test_demo_seed_persists_findings_and_verified_history(tmp_path):
    completed = _seed(tmp_path)
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    summary = json.loads(completed.stdout)
    assert summary["organization_key"] == SCOPE["organization_key"]
    assert summary["project_key"] == SCOPE["project_key"]
    assert len(summary["client_test_prompts"]) >= 4

    store = LocalOrbitStore(tmp_path)
    assert store.list_organizations() == [SCOPE["organization_key"]]
    assert store.list_review_labels(**SCOPE) == sorted([PRIOR, CURRENT])
    week_one = store.load_review_snapshot(**SCOPE, review_label=PRIOR)["projection"]
    assert {"STALLED_WORK", "OVERDUE_HIGH_PRIORITY"} <= {
        rule for f in week_one["track_a_findings"] for rule in f["rule_keys"]
    }
    mismatch = next(f for f in week_one["track_b_findings"] if f["rule_id"] == "ORBIT-XB-02")
    decision, = store.list_decisions(**SCOPE)
    commitment, = store.list_commitments(**SCOPE)
    assert decision.review_label == commitment.origin_review_label == PRIOR
    assert commitment.status == "open" and commitment.origin_decision_id == decision.decision_id
    week_two = store.load_review_snapshot(**SCOPE, review_label=CURRENT)["projection"]
    carried, = week_two["commitments"]["carried_forward_items"]
    assert carried["external_key"] == commitment.commitment_id
    assert carried["status_at_preparation"] == "open"

    toolkit = OrbitV0Toolkit(store)
    review = toolkit.get_review_summary(**SCOPE, review_label=PRIOR)
    evidence = toolkit.get_finding_evidence(**SCOPE, review_label=PRIOR, finding_id=mismatch["finding_id"])
    comparison = toolkit.compare_review_periods(**SCOPE, prior_review_label=PRIOR, current_review_label=CURRENT)
    investigation = toolkit.investigate_delivery_question(**SCOPE, review_label=CURRENT)
    for response in (review, evidence, comparison, investigation):
        assert response["ok"], response
    assert evidence["data"]["live_dereference"]
    assert all(row["status"] == "RESOLVED" for row in evidence["data"]["live_dereference"])
    changes = comparison["data"]
    assert changes["resolved_findings"]
    assert changes["persisting_findings"] or changes["newly_appeared_findings"]
    progression, = changes["commitment_progression"]
    assert (progression["external_key"], progression["prior_status"], progression["current_status"]) == (
        commitment.commitment_id, "open", "open",
    )


@pytest.mark.parametrize("flags", [(), ("--force-fresh",)])
def test_demo_seed_refuses_existing_org_data(tmp_path, flags):
    existing = tmp_path / "orgs" / "acme-org" / "sentinel"
    existing.parent.mkdir(parents=True)
    existing.write_text("existing synthetic data", encoding="utf-8")
    completed = _seed(tmp_path, *flags)
    assert completed.returncode != 0 and "already" in completed.stderr
    assert existing.read_text(encoding="utf-8") == "existing synthetic data"
    assert list(existing.parent.iterdir()) == [existing]


def test_history_tool_descriptions_suggest_the_short_path():
    descriptions = {tool["name"]: tool["description"].lower() for tool in TOOL_SCHEMAS}
    summary = descriptions["get_review_summary"]
    assert "start" in summary and "since preparation" in summary
    assert all(name in summary for name in ("decisions", "commitments", "dispositions"))
    assert "unable to reassess" in descriptions["compare_review_periods"]
    assert "source links" in descriptions["get_finding_evidence"]
    assert "get_review_summary" in descriptions["investigate_delivery_question"]


def test_demo_prints_write_and_approval_prompt(tmp_path):
    completed = _seed(tmp_path)
    assert completed.returncode == 0, completed.stderr
    prompts = json.loads(completed.stdout)["client_test_prompts"]
    assert len(prompts) == 5
    assert "DEFERRED" in prompts[-1] and "approved_by" in prompts[-1]
    assert "finding_" in prompts[-1] and "confirm" in prompts[-1].lower()


@pytest.mark.parametrize("html_url", [
    None, "http://github.com/acme/app/pull/1", "https://github.com.example.invalid/acme/app/pull/1",
    "https://github.com@host.invalid/acme/app/pull/1", "javascript:alert(1)",
    "https://github.com/acme/other/pull/1", "https://github.com/acme/app/pull/2",
    "https://github.com/acme/app/pull/1?redirect=elsewhere",
    "https://github.com/acme/app/pull/1",
])
def test_offline_source_urls_require_grounded_metadata(tmp_path, html_url):
    from shadow_orbit.jira_export import export_jira_rest_with_report
    from test_github_export import _bundle, _export, _pr
    from test_phase3_jira_export import _make_config, _rest_issue

    jira = export_jira_rest_with_report(
        {"issues": [_rest_issue(issue_id="1", key="CORE-1", status_name="Open", status_cat_key="new")],
         "isLast": True},
        _make_config(review_label=PRIOR),
    ).fixture
    raw_pr = _pr(html_url=html_url, state="closed", merged_at="2026-03-05T10:00:00Z")
    github, _ = _export(_bundle([raw_pr], commits_by_pr={"1": []}, reviews_by_pr={"1": []}))
    store = LocalOrbitStore(tmp_path / "store")
    _ingest(store, jira, github)
    summary = OrbitV0Toolkit(store).get_review_summary(**SCOPE, review_label=PRIOR)["data"]
    assert "source_url" not in summary["work_item_digest"][0]
    pr = summary["pull_request_summaries"][0]
    if html_url == "https://github.com/acme/app/pull/1":
        assert pr["source_url"] == html_url
    else:
        assert "source_url" not in pr
