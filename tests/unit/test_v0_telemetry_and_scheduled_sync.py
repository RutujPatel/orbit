"""Offline acceptance checks for the pilot's usage log and scheduled sync."""

import fcntl
import json
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from http.client import HTTPConnection
from importlib import import_module
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import pytest
from test_audit_part1_cutoff_and_coverage import _ingest, _jira
from test_v0_live_sync import SCOPE, issue

from shadow_orbit import v0_http_server as http
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
TOKEN = "synthetic-bearer-private"
HTTP_FIELDS = {
    "event_type",
    "timestamp",
    "request_id",
    "method",
    "endpoint",
    "principal_id",
    "organization_key",
    "project_key",
    "session_id_hash",
    "rpc_method",
    "tool_name",
    "http_status",
    "ok",
    "error_code",
    "latency_ms",
}
SYNC_FIELDS = {
    "event_type",
    "timestamp",
    "sync_run_id",
    "organization_key",
    "project_key",
    "review_label",
    "ok",
    "status",
    "jira_status",
    "github_status",
    "error_code",
    "latency_ms",
}


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@contextmanager
def listener(tmp_path, log):
    store = LocalOrbitStore(tmp_path / "store")
    doc = _jira("2026-W11")
    doc["work_items"][0]["title"] = "synthetic sensitive issue title"
    _ingest(store, doc)
    principal = http.HttpAuthPrincipal("em", "acme-org", TOKEN, frozenset({"CORE"}))
    with http.create_server(
        store, http.HttpServerConfig((principal,)), port=0, usage_log_path=log
    ) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def request(
            method="POST", path="/mcp", rpc="ping", params=None, headers=None, notification=False
        ):
            message = {"jsonrpc": "2.0", "method": rpc, "params": params or {}}
            if not notification:
                message["id"] = 1
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(
                    method,
                    path,
                    json.dumps(message) if method == "POST" else None,
                    {
                        "Authorization": "Bearer " + TOKEN,
                        "Content-Type": "application/json",
                        **(headers or {}),
                    },
                )
                response = conn.getresponse()
                body = response.read()
                return response.status, dict(response.getheaders()), body
            finally:
                conn.close()

        try:
            yield request, store
        finally:
            server.shutdown()
            worker.join()


def test_http_privacy_and_outcomes(tmp_path):
    log = tmp_path / "usage.jsonl"
    ids = []
    with listener(tmp_path, log) as (request, store):

        def check(*args, status=200, error=None, **kwargs):
            actual, headers, _body = request(*args, **kwargs)
            assert actual == status
            event = rows(log)[-1]
            assert set(event) == HTTP_FIELDS
            assert event["request_id"] == headers["X-Request-Id"]
            assert event["http_status"] == actual and event["ok"] == (error is None)
            assert event["error_code"] == error
            ids.append(event["request_id"])
            return headers, event

        check("GET", "/healthz")
        _, denied = check(headers={"Authorization": "Bearer wrong"}, status=401, error="UNAUTHORIZED")
        assert denied["principal_id"] is None
        _, other = check("GET", "/arbitrary-private-path?private-query", status=404, error="NOT_FOUND")
        assert other["endpoint"] == "/other"
        headers, init = check(rpc="initialize")
        session = headers["Mcp-Session-Id"]
        assert init["session_id_hash"] == sha256(session.encode()).hexdigest()[:12]
        session_header = {"Mcp-Session-Id": session}
        check(rpc="notifications/initialized", notification=True, headers=session_header, status=202)
        check(rpc="tools/list", headers=session_header)
        scope = {"project_key": "CORE", "review_label": "2026-W11"}

        def call(name, args, error=None):
            _, event = check(
                rpc="tools/call",
                params={"name": name, "arguments": args},
                error=error,
                headers=session_header,
            )
            assert event["principal_id"] == "em" and event["organization_key"] == "acme-org"
            assert (
                event["rpc_method"] == "tools/call"
                and event["session_id_hash"] == init["session_id_hash"]
            )
            return event

        assert call("get_review_summary", scope)["project_key"] == "CORE"
        decision = dict(scope, decision_statement="private decision statement", recorded_by="em")
        call("record_review_decision", decision, "CONFIRMATION_REQUIRED")
        call("record_review_decision", dict(decision, confirmed_by_human=True))
        call(
            "create_commitment",
            {
                "project_key": "CORE",
                "summary": "private commitment summary",
                "origin_review_label": scope["review_label"],
                "confirmed_by_human": True,
                "owner": "em",
                "due_at": "2026-04-01T00:00:00Z",
                "recorded_by": "em",
            },
        )
        assert (
            call("get_review_summary", dict(scope, project_key="forbidden-project"), "ACCESS_DENIED")[
                "project_key"
            ]
            is None
        )
        call("get_review_summary", dict(scope, organization_key="forbidden-org"), "TENANT_MISMATCH")
        assert call("unknown-" + TOKEN, scope, "METHOD_NOT_FOUND")["tool_name"] == "unknown"
        _, brief = check("GET", "/brief/CORE/2026-W11?private-query")
        assert brief["endpoint"] == "/brief" and brief["project_key"] == "CORE"
        (ledger,) = store.root_dir.rglob("decisions.jsonl")
        ledger.write_text("corrupt\n")
        check("GET", "/brief/CORE/2026-W11", status=500, error="INTEGRITY_ERROR")
        check("DELETE", headers=session_header, status=204)
    assert len(set(ids)) == len(rows(log)) == len(ids)
    for value in (
        TOKEN,
        session,
        "private decision statement",
        "private commitment summary",
        "synthetic sensitive issue title",
        "private-query",
        "arbitrary-private-path",
        "forbidden-org",
        "forbidden-project",
    ):
        assert value.encode() not in log.read_bytes()


def test_http_opt_in_and_flag(tmp_path, monkeypatch):
    env = {"ORBIT_AUTH_TOKEN": TOKEN, "ORBIT_ORGANIZATION_KEY": "acme-org"}
    assert http.HttpServerConfig.from_env(env).usage_log_path is None
    env_path = tmp_path / "env-log"
    assert (
        http.HttpServerConfig.from_env(env | {"ORBIT_USAGE_LOG_PATH": str(env_path)}).usage_log_path
        == env_path
    )
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    seen = []

    def capture(store, config, **kwargs):
        seen.append(kwargs.get("usage_log_path") or config.usage_log_path)
        raise OSError

    monkeypatch.setattr(http, "create_server", capture)
    monkeypatch.setenv("ORBIT_USAGE_LOG_PATH", str(env_path))
    assert http.main(["--store-dir", str(tmp_path), "--usage-log-path", str(tmp_path / "flag")]) == 2
    assert seen == [tmp_path / "flag"]


def test_http_log_failure_isolated(tmp_path, capsys):
    parent = tmp_path / "regular"
    parent.touch()
    with listener(tmp_path, parent / "private-path") as (request, _):
        for _ in range(2):
            status, headers, body = request()
            assert status == 200 and json.loads(body)["result"] == {} and headers["X-Request-Id"]
    warnings = capsys.readouterr().err.splitlines()
    assert len(warnings) == 1 and "private-path" not in warnings[0]


def test_report_cli(tmp_path, monkeypatch):
    path = tmp_path / "log"
    events = []
    for day, principal, tool, session, latency in [
        (1, "em", "get_review_summary", "1" * 12, 10),
        (2, "em", "get_review_summary", "2" * 12, 20),
        (2, "qa", "record_review_decision", "3" * 12, 30),
    ]:
        events.append(
            {
                "event_type": "http_request",
                "timestamp": f"2026-03-{day:02d}T22:00:00Z",
                "principal_id": principal,
                "organization_key": "acme-org",
                "session_id_hash": session,
                "rpc_method": "tools/call",
                "tool_name": tool,
                "latency_ms": latency,
                "ok": latency != 30,
                "error_code": "CONFIRMATION_REQUIRED" if latency == 30 else None,
            }
        )
    for ok in (True, False):
        events.append(
            {
                "event_type": "sync_run",
                "ok": ok,
                "status": "success" if ok else "failed",
                "error_code": None if ok else "SYNC_FAILED",
                "latency_ms": 900,
            }
        )
    path.write_text("".join(json.dumps(x) + "\n" for x in events))
    script = [sys.executable, str(SCRIPTS / "orbit_usage_report.py")]
    report = json.loads(subprocess.check_output(script + ["--log-path", str(path), "--format", "json"]))
    assert report["http_requests"] == 3 and report["active_principals"] == 2
    assert report["active_days_per_principal"] == {"acme-org/em": 2, "acme-org/qa": 1}
    assert report["unique_sessions"] == 3 and report["repeat_principals"] == 1
    assert report["tool_calls"] == {"get_review_summary": 2, "record_review_decision": 1}
    assert report["errors"] == {"CONFIRMATION_REQUIRED": 1, "SYNC_FAILED": 1}
    assert report["http_latency_ms"] == {"p50": 20, "p95": 30}
    assert report["sync_runs"] == {"success": 1, "failed": 1}
    monkeypatch.setenv("ORBIT_USAGE_LOG_PATH", str(path))
    human = subprocess.check_output(script, text=True)
    assert all(label in human for label in ("acme-org/em", "get_review_summary", "p95", "failed"))


@pytest.fixture
def schedule(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    runner = import_module("run_scheduled_sync")
    for key, value in {
        "ORBIT_JIRA_EMAIL": "test@example.invalid",
        "ORBIT_JIRA_API_TOKEN": "private-jira",
        "ORBIT_GITHUB_TOKEN": "private-github",
        "ORBIT_USAGE_LOG_PATH": str(tmp_path / "log"),
    }.items():
        monkeypatch.setenv(key, value)
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                **SCOPE,
                "site_key": "acme",
                "store_dir": str(tmp_path / "store"),
                "state_dir": str(tmp_path / "state"),
                "cadence": "daily",
                "repository": "acme/app",
            }
        )
    )
    return runner, ["--config", str(config)]


def test_schedule_chaining_force_and_recovery(schedule, tmp_path, monkeypatch, capsys):
    from shadow_orbit.v0_sync import sync_v0_review

    runner, argv = schedule
    calls = []

    def offline(config, **kwargs):
        calls.append(config)
        jira = Mock()
        issues = [issue()]
        if config.prior_review_label:
            issues.append(issue(2, created="2026-03-21T06:00:00Z", updated="2026-03-21T06:00:00Z"))
        jira.fetch_project_issues.return_value = {"issues": issues, "isLast": True}
        gh = Mock()
        gh.fetch_repository_bundle.return_value = {
            "pull_requests": [],
            "commits_by_pr": {},
            "reviews_by_pr": {},
            "has_next_page": False,
        }
        return sync_v0_review(config, jira_client=jira, github_client=gh, **kwargs)

    monkeypatch.setattr(runner, "sync_v0_review", offline)
    store = LocalOrbitStore(tmp_path / "store")

    def invoke(day, *options):
        code = runner.main(argv + list(options), clock=lambda: datetime(2026, 3, day, 12, tzinfo=UTC))
        return code, json.loads(capsys.readouterr().out)

    assert invoke(20)[1]["status"] == "success"
    label = "2026-03-20"
    (fixture,) = (tmp_path / "state" / "fixtures").rglob("*-jira.fixture.json")
    commitment = OrbitV0Toolkit(store).create_commitment(
        **SCOPE,
        origin_review_label=label,
        summary="private commitment",
        owner="em",
        due_at="2026-04-01T00:00:00Z",
        recorded_by="em",
        confirmed_by_human=True,
    )
    assert commitment["ok"]
    fixture.unlink()  # Simulate a crash after publishing the snapshot, before exporting the fixture.
    assert invoke(20)[1]["status"] == "skipped_existing"
    assert fixture.is_file() and len(calls) == 1
    assert invoke(21)[1]["status"] == "success"
    assert calls[1].prior_review_label == label
    snap = store.load_review_snapshot(**SCOPE, review_label="2026-03-21")
    changes = snap["projection"]["changes_since_prior_review"]
    assert changes["available"] and changes["work_item_delta_count"] > 0
    items = snap["projection"]["commitments"]["carried_forward_items"]
    assert items[0]["external_key"] == commitment["data"]["commitment_id"]
    assert invoke(21, "--force")[1]["status"] != "skipped_existing" and len(calls) == 3
    events = rows(tmp_path / "log")
    assert len(events) == 4 and all(set(row) == SYNC_FIELDS for row in events)
    assert events[0]["github_status"] == "EMPTY" and events[0]["jira_status"] == "OBSERVED"
    assert not any(
        s in (tmp_path / "log").read_text()
        for s in ("private-github", "private-jira", "private commitment")
    )


def test_schedule_lock_dry_run_and_failure(schedule, tmp_path, monkeypatch, capsys):
    runner, argv = schedule
    provider = Mock(side_effect=ValueError("secret-provider-data"))
    monkeypatch.setattr(runner, "sync_v0_review", provider)
    clock = lambda: datetime(2025, 12, 29, 12, tzinfo=UTC)
    assert runner.main(argv + ["--cadence", "weekly", "--dry-run"], clock=clock) == 0
    dry = json.loads(capsys.readouterr().out)
    assert dry["review_label"] == "2026-W01" and dry["status"] == "dry_run"
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    with (state / ".sync.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert runner.main(argv, clock=clock) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "skipped_locked"
    assert not provider.called
    assert runner.main(argv + ["--review-label", "cycle-1"], clock=clock) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed" and provider.called
    assert "secret-provider-data" not in (tmp_path / "log").read_text()


def test_logger_field_allowlist_and_disabled(tmp_path):
    from shadow_orbit.v0_telemetry import TelemetryLogger, hash_session_id

    path = tmp_path / "events"
    event = {
        "event_type": "http_request",
        "tool_name": "arbitrary-private-tool",
        "rpc_method": "arbitrary-private-rpc",
        "endpoint": "/arbitrary-private-path",
        "arguments": {"secret": "private-input"},
    }
    TelemetryLogger(None).write(event)
    assert not path.exists()
    logger = TelemetryLogger(path)
    logger.write({"event_type": "arbitrary-private-kind"})
    logger.write(event)
    (row,) = rows(path)
    assert set(row) == HTTP_FIELDS and "private" not in path.read_text()
    assert hash_session_id(TOKEN) == sha256(TOKEN.encode()).hexdigest()[:12]


def _append_events(path):
    from shadow_orbit.v0_telemetry import TelemetryLogger

    logger = TelemetryLogger(path)
    for _ in range(30):
        logger.write({"event_type": "http_request", "method": "GET", "endpoint": "/healthz"})


def test_concurrent_log_writers(tmp_path):
    from concurrent.futures import ProcessPoolExecutor

    path = tmp_path / "usage"
    with ProcessPoolExecutor(max_workers=3) as pool:
        list(pool.map(_append_events, [path] * 3))
    events = rows(path)
    assert len(events) == 90 and all(set(row) == HTTP_FIELDS for row in events)
    assert path.stat().st_mode & 0o077 == 0


def test_schedule_log_failure_preserves_success(schedule, tmp_path, monkeypatch, capsys):
    runner, argv = schedule
    fake = Mock(
        return_value={
            "projection": {"source_coverage": {"jira_status": "OBSERVED", "github_status": "EMPTY"}}
        }
    )
    monkeypatch.setattr(runner, "sync_v0_review", fake)
    code = runner.main(argv + ["--usage-log-path", str(tmp_path / "config.json" / "unwritable")])
    captured = capsys.readouterr()
    assert code == 0 and fake.called and json.loads(captured.out)["status"] == "success"
    assert captured.err.strip() == "ORBIT usage log unavailable."
