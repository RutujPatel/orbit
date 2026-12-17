"""Synthetic tests using a real loopback HTTP listener."""

import json
import os
import signal
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from threading import Barrier, Thread

import pytest
from test_audit_part1_cutoff_and_coverage import _github, _ingest, _jira

from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit

LABEL = "2026-W06"
TOKEN = "test-core-credential"
OTHER_TOKEN = "test-other-credential"
BETA_TOKEN = "test-beta-credential"
VERSION = "2025-11-25"


@pytest.fixture
def store(tmp_path):
    store = LocalOrbitStore(tmp_path / "store")
    for org, project in (("acme-org", "CORE"), ("acme-org", "OPS"), ("beta-org", "CORE")):
        document = _jira(LABEL, project=project)
        document["organization"]["external_key"] = org
        _ingest(store, document, _github())
    return store


@pytest.fixture
def request_http(store):
    from shadow_orbit.v0_http_server import (
        HttpAuthPrincipal,
        HttpServerConfig,
        create_server,
    )

    config = HttpServerConfig(principals=(
        HttpAuthPrincipal("core-reviewer", "acme-org", TOKEN, frozenset({"CORE"})),
        HttpAuthPrincipal("other-reviewer", "acme-org", OTHER_TOKEN),
        HttpAuthPrincipal("beta-reviewer", "beta-org", BETA_TOKEN),
    ), max_body_bytes=2048)
    with create_server(store, config, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def request(method, path="/mcp", *, token=TOKEN, headers=None, body=None):
            request_headers = {"Accept": "application/json, text/event-stream"}
            if token is not None:
                request_headers["Authorization"] = f"Bearer {token}"
            if body is not None:
                request_headers["Content-Type"] = "application/json"
            request_headers.update(headers or {})
            if isinstance(body, dict):
                body = json.dumps(body)
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=request_headers)
                response = conn.getresponse()
                return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
            finally:
                conn.close()

        try:
            yield request
        finally:
            server.shutdown()
            worker.join(timeout=5)


def _rpc(request, method, params=None, **kwargs):
    return request("POST", body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                   **kwargs)


def _call(request, name, arguments, **kwargs):
    status, _, raw = _rpc(request, "tools/call", {"name": name, "arguments": arguments}, **kwargs)
    assert status == 200
    return json.loads(raw)


def _result(rpc):
    return rpc["result"]["structuredContent"]


def test_health_is_public_without_metadata(request_http):
    status, headers, body = request_http("GET", "/healthz", token=None)
    assert status == 200
    assert json.loads(body) == {"status": "ok", "service": "orbit-v0-mcp"}
    assert headers["server"] == "orbit-v0-mcp"


@pytest.mark.parametrize("method,path", [
    ("POST", "/mcp"), ("GET", "/mcp"), ("DELETE", "/mcp"), ("GET", f"/brief/CORE/{LABEL}"),
])
@pytest.mark.parametrize("token", [None, "unknown-test-credential"])
def test_missing_or_invalid_bearer_rejected(request_http, method, path, token):
    status, headers, body = request_http(method, path, token=token)
    assert status == 401
    assert headers["www-authenticate"] == "Bearer"
    assert not any(value in body for value in (b"acme-org", b"beta-org", TOKEN.encode()))


def test_initialize_tools_and_scoped_brief(request_http):
    status, headers, body = _rpc(request_http, "initialize", {"protocolVersion": VERSION})
    assert status == 200 and json.loads(body)["result"]["protocolVersion"] == VERSION
    session = headers["mcp-session-id"]
    assert len(session) == 32
    assert headers["mcp-protocol-version"] == VERSION
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    request_headers = {"MCP-Session-Id": session, "MCP-Protocol-Version": VERSION}
    status, _, body = _rpc(request_http, "tools/list", headers=request_headers)
    assert status == 200
    assert {tool["name"] for tool in json.loads(body)["result"]["tools"]} == {
        "list_accessible_projects",
        "get_review_summary", "get_finding_evidence", "compare_review_periods",
        "investigate_delivery_question", "record_review_decision", "create_commitment",
        "update_commitment_status", "record_finding_disposition",
    }
    result = _call(request_http, "get_review_summary", {"project_key": "CORE", "review_label": LABEL},
                   headers=request_headers)
    assert _result(result)["data"]["review"]["organization_key"] == "acme-org"
    assert "OPS" not in json.dumps(result)
    status, headers, body = request_http("GET", f"/brief/CORE/{LABEL}")
    assert status == 200
    assert headers["content-type"] == "text/markdown; charset=utf-8"
    assert b"CORE" in body


@pytest.mark.parametrize("project", ["OPS", "", "   ", ["CORE"]])
def test_project_scope_denies_outside_scope_blank_or_invalid_project(request_http, project):
    result = _call(request_http, "get_review_summary", {"review_label": LABEL, "project_key": project})
    assert _result(result)["error"]["code"] == "ACCESS_DENIED"
    assert "OPS" not in json.dumps(result)
    assert request_http("GET", f"/brief/OPS/{LABEL}")[0] == 403


@pytest.mark.parametrize("project", ["ALL", "*", None, "__omit__"])
def test_portfolio_read_tools_scope_all_to_authorized_projects(request_http, store, project):
    next_label = "2026-W07"
    doc = _jira(next_label, project="CORE")
    doc["organization"]["external_key"] = "acme-org"
    _ingest(store, doc, _github())

    def _with_project(base):
        if project == "__omit__":
            return dict(base)
        return {**base, "project_key": project}

    summary = _call(request_http, "get_review_summary", _with_project({"review_label": LABEL}))
    summary_data = _result(summary)["data"]
    assert summary_data["projects_included"] == ["CORE"]
    assert "OPS" not in json.dumps(summary)

    diff = _call(
        request_http,
        "compare_review_periods",
        _with_project({"prior_review_label": LABEL, "current_review_label": next_label}),
    )
    diff_data = _result(diff)["data"]
    assert diff_data["projects_included"] == ["CORE"]
    assert "OPS" not in json.dumps(diff)

    inv = _call(request_http, "investigate_delivery_question", _with_project({"review_label": LABEL}))
    inv_data = _result(inv)["data"]
    assert inv_data["projects_included"] == ["CORE"]
    assert "OPS" not in json.dumps(inv)


def test_get_review_summary_allows_null_arguments_for_scoped_principal(request_http):
    status, _, raw = _rpc(request_http, "tools/call", {"name": "get_review_summary", "arguments": None})
    assert status == 200
    data = _result(json.loads(raw))["data"]
    assert data["projects_included"] == ["CORE"]
    assert "OPS" not in json.dumps(data)


_SINGLE_PROJECT_OR_WRITE_TOOLS = (
    "get_finding_evidence",
    "record_review_decision",
    "create_commitment",
    "update_commitment_status",
    "record_finding_disposition",
)


@pytest.mark.parametrize("tool_name", _SINGLE_PROJECT_OR_WRITE_TOOLS)
@pytest.mark.parametrize("project", ["ALL", "*", None, "__omit__", "OPS"])
def test_single_project_and_write_tools_still_deny_portfolio_or_unauthorized(
    request_http, tool_name, project,
):
    args = {} if project == "__omit__" else {"project_key": project}
    result = _call(request_http, tool_name, args)
    assert _result(result)["error"]["code"] == "ACCESS_DENIED"
    assert "OPS" not in json.dumps(result)


@pytest.mark.parametrize("tool_name", _SINGLE_PROJECT_OR_WRITE_TOOLS)
def test_single_project_and_write_tools_deny_null_arguments(request_http, tool_name):
    status, _, raw = _rpc(request_http, "tools/call", {"name": tool_name, "arguments": None})
    assert status == 200
    assert _result(json.loads(raw))["error"]["code"] == "ACCESS_DENIED"


@pytest.mark.parametrize("organization", ["beta-org", None])
def test_explicit_cross_tenant_rejected(request_http, organization):
    reply = _call(request_http, "get_review_summary", {
        "organization_key": organization, "project_key": "CORE", "review_label": LABEL,
    })
    assert _result(reply)["error"]["code"] == "TENANT_MISMATCH"
    assert "beta-org" not in json.dumps(reply)


def test_sessions_bind_principal_tenant_and_version_and_can_be_revoked(request_http):
    _, headers, _ = _rpc(request_http, "initialize", {"protocolVersion": VERSION})
    session = {"Mcp-Session-Id": headers["mcp-session-id"]}
    assert _rpc(request_http, "ping", headers=session, token=OTHER_TOKEN)[0] == 403
    assert _rpc(request_http, "ping", headers=session, token=BETA_TOKEN)[0] == 403
    assert request_http("DELETE", headers=session, token=BETA_TOKEN)[0] == 403
    assert _rpc(request_http, "ping", headers=session | {"MCP-Protocol-Version": "unsupported"})[0] == 400
    status, headers, _ = _rpc(request_http, "ping", headers=session)
    assert status == 200 and headers["mcp-protocol-version"] == VERSION
    assert request_http("DELETE", headers=session)[0] == 204
    assert _rpc(request_http, "ping", headers=session)[0] == 404
    assert request_http("DELETE", headers=session)[0] == 404


def test_transport_guards(request_http):
    assert _rpc(request_http, "ping", headers={"Origin": "https://outside.example"})[0] == 403
    for origin in ("http://localhost:4321", "http://127.0.0.1", "http://[::1]:8900"):
        assert _rpc(request_http, "ping", headers={"Origin": origin})[0] == 200
    assert _rpc(request_http, "ping", headers={"Origin": "http://localhost.outside.example"})[0] == 403
    assert request_http("POST", body="x" * 2049)[0] == 413
    assert request_http("POST", body="", headers={"Content-Length": "2049"})[0] == 413
    assert request_http("POST", body="{}", headers={"Content-Type": "text/plain"})[0] == 415
    status, _, body = request_http("POST", body="{")
    assert status == 400 and json.loads(body)["error"]["code"] == -32700
    assert request_http("POST", body={"jsonrpc": "2.0", "method": "notifications/initialized"})[::2] == (202, b"")
    status, headers, _ = request_http("GET")
    assert status == 405 and headers["allow"] == "POST, DELETE"
    assert request_http("GET", f"/brief/%2e%2e/{LABEL}")[0] == 400
    assert request_http("GET", "/brief/CORE/missing")[0] == 404


def test_writes_require_confirmation_stamp_actor_and_verify_digest(request_http, store):
    finding = store.load_review_snapshot("acme-org", "CORE", LABEL)["projection"]["track_b_findings"][0]
    scope = {"project_key": "CORE", "review_label": LABEL}
    decision = {**scope, "decision_statement": "Wait for sign-off", "recorded_by": "meeting notes"}
    create = {"project_key": "CORE", "origin_review_label": LABEL, "summary": "Confirm sign-off",
              "owner": "reviewer", "due_at": "2026-04-01T00:00:00Z", "recorded_by": "meeting notes"}
    disposition = {**scope, "finding_id": finding["finding_id"], "disposition": "DEFERRED"}
    transition = {**scope, "commitment_id": "missing", "new_status": "COMPLETED"}
    for name, args in (("record_review_decision", decision), ("create_commitment", create),
                       ("record_finding_disposition", disposition), ("update_commitment_status", transition)):
        for confirmation in (None, False, "true"):
            override = {} if confirmation is None else {"confirmed_by_human": confirmation}
            outcome = _result(_call(request_http, name, args | override))
            assert outcome["error"]["code"] == "CONFIRMATION_REQUIRED"

    assert "error" in _call(request_http, "record_review_decision", decision | {
        "approved_by": "spoofed", "confirmed_by_human": True,
    })
    for name, args in (("record_review_decision", decision), ("create_commitment", create),
                       ("record_finding_disposition", disposition), ("update_commitment_status", transition)):
        result = _result(_call(request_http, name, args | {"confirmed_by_human": True}))
        assert result["data"]["approved_by"] == "core-reviewer"
        if name == "create_commitment":
            transition["commitment_id"] = result["data"]["commitment_id"]
    for tool in ("get_review_summary", "investigate_delivery_question"):
        data = _result(_call(request_http, tool, scope))["data"]
        assert data["decisions"][0]["approved_by"] == "core-reviewer"
        assert data["commitments"][0]["approved_by"] == "core-reviewer"
        assert data["commitments"][0]["latest_transition"]["approved_by"] == "core-reviewer"
        findings = data["finding_summaries"] if tool == "get_review_summary" else data["track_b_findings"]
        assert findings[0]["approved_by"] == "core-reviewer"

    path = store.root_dir / "orgs/acme-org/projects/CORE/ledger/commitment_transitions.jsonl"
    row = json.loads(path.read_text())
    row["approved_by"] = "spoofed"
    path.write_text(json.dumps(row) + "\n")
    data = _result(_call(request_http, "get_review_summary", scope))
    assert data["error"]["code"] == "INTEGRITY_ERROR"
    status, _, body = request_http("GET", f"/brief/CORE/{LABEL}")
    assert status == 500 and json.loads(body)["error"]["code"] == "INTEGRITY_ERROR"


def test_concurrent_http_retries_write_one_row_per_identity(request_http, store):
    barrier = Barrier(10)

    def write(index):
        args = {"project_key": "CORE", "review_label": LABEL, "recorded_by": "manager",
                "confirmed_by_human": True, "decision_statement": "Wait for sign-off"}
        if index % 2:
            args["idempotency_key"] = "selected-operation"
        barrier.wait(timeout=5)
        return _result(_call(request_http, "record_review_decision", args))["data"]["decision_id"]

    with ThreadPoolExecutor(max_workers=10) as pool:
        ids = list(pool.map(write, range(10)))
    assert len(set(ids[::2])) == len(set(ids[1::2])) == 1
    rows = store.list_decisions("acme-org", "CORE")
    assert len(rows) == 2 and all(row.approved_by == "core-reviewer" for row in rows)


def test_auth_configuration_rejects_empty_duplicate_and_invalid_settings():
    from shadow_orbit.v0_http_server import HttpAuthPrincipal, HttpServerConfig

    for environment in ({}, {"ORBIT_AUTH_PRINCIPALS_JSON": "[]"},
                        {"ORBIT_AUTH_TOKEN": "", "ORBIT_ORGANIZATION_KEY": "acme-org"},
                        {"ORBIT_AUTH_TOKEN": TOKEN, "ORBIT_ORGANIZATION_KEY": "../acme-org"}):
        with pytest.raises(ValueError) as error:
            HttpServerConfig.from_env(environment)
        assert TOKEN not in str(error.value)
    with pytest.raises(ValueError) as error:
        HttpServerConfig(principals=(
            HttpAuthPrincipal("core-reviewer", "acme-org", TOKEN),
            HttpAuthPrincipal("beta-reviewer", "beta-org", TOKEN),
        ))
    assert TOKEN not in str(error.value)
    config = HttpServerConfig.from_env({
        "ORBIT_AUTH_TOKEN": TOKEN, "ORBIT_ORGANIZATION_KEY": "acme-org",
        "ORBIT_ALLOWED_PROJECTS": "CORE", "ORBIT_ALLOWED_ORIGINS": "https://client.example",
    })
    assert config.principals[0].principal_id == "pilot-operator"
    assert config.principals[0].allowed_project_keys == frozenset({"CORE"})
    assert TOKEN not in repr(config)


def test_local_records_keep_their_shape_and_hosted_attribution_is_optional(store):
    args = {"organization_key": "acme-org", "project_key": "CORE", "review_label": LABEL,
            "recorded_by": "manager", "confirmed_by_human": True}
    local = OrbitV0Toolkit(store).record_review_decision(**args, decision_statement="Local")
    assert "approved_by" not in local["data"]
    with pytest.raises(ValueError):
        OrbitV0Toolkit(store, authenticated_principal=" ")
    hosted = OrbitV0Toolkit(store, authenticated_principal="core-reviewer")
    result = hosted.record_review_decision(**args, decision_statement="Hosted")
    assert result["data"]["approved_by"] == "core-reviewer"


def test_exact_configured_origins_override_loopback_defaults():
    from shadow_orbit.v0_http_server import HttpServerConfig

    config = HttpServerConfig.from_env({
        "ORBIT_AUTH_PRINCIPALS_JSON": json.dumps([
            {"principal_id": "core-reviewer", "organization_key": "acme-org", "token": TOKEN,
             "allowed_project_keys": ["CORE"]},
            {"principal_id": "beta-reviewer", "organization_key": "beta-org", "token": BETA_TOKEN},
        ]),
        "ORBIT_ALLOWED_ORIGINS": "https://client.example",
    })
    assert config.permits_origin("https://client.example")
    assert not config.permits_origin("https://client.example:443")
    assert not config.permits_origin("http://localhost:8080")


@pytest.mark.parametrize("termination", [signal.SIGTERM, signal.SIGINT])
def test_cli_binds_and_shuts_down_cleanly(tmp_path, termination):
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
        "ORBIT_AUTH_TOKEN": TOKEN,
        "ORBIT_ORGANIZATION_KEY": "acme-org",
        "ORBIT_STORE_DIR": str(tmp_path),
    }
    env.pop("ORBIT_AUTH_PRINCIPALS_JSON", None)
    with subprocess.Popen(
        [sys.executable, "-m", "shadow_orbit.v0_http_server", "--port", "0"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as proc:
        try:
            banner = proc.stdout.readline().strip()
            assert banner.startswith("127.0.0.1:") and banner.endswith(" (1 principals)")
            assert TOKEN not in banner and "acme-org" not in banner
            port = int(banner.split(":")[1].split(" ")[0])
            conn = HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/healthz")
                reply = conn.getresponse()
                assert reply.status == 200
                assert json.loads(reply.read())["status"] == "ok"
            finally:
                conn.close()
            proc.send_signal(termination)
            stdout, stderr = proc.communicate(timeout=5)
            assert proc.returncode == 0
            assert stdout == stderr == ""
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def test_bad_requests_do_not_echo_bearer_credentials(request_http):

    status, _, raw = _rpc(request_http, "tools/call", {
        "name": TOKEN, "arguments": {"project_key": "CORE"},
    })
    assert status == 200 and json.loads(raw)["error"]["code"] == -32601
    assert TOKEN.encode() not in raw
    status, _, body = request_http("POST", body={"jsonrpc": "2.0", "id": TOKEN, "method": "ping"})
    assert status == 200 and json.loads(body)["error"]["code"] == -32600
    assert TOKEN.encode() not in body
    status, _, body = request_http(TOKEN.upper())
    assert status == 501 and TOKEN.upper().encode() not in body


def test_orbit_integrity_error_is_returned_for_tampered_brief_snapshot(request_http, store):
    path = store.root_dir / "orgs/acme-org/projects/CORE/snapshots" / f"{LABEL}.json"
    envelope = json.loads(path.read_text())
    envelope["projection"]["review"]["organization_name"] = "Modified"
    path.write_text(json.dumps(envelope))
    status, _, body = request_http("GET", f"/brief/CORE/{LABEL}")
    assert status == 500 and json.loads(body)["error"]["code"] == "INTEGRITY_ERROR"


def test_project_snapshot_metadata_lightweight_ordering_and_safety(tmp_path, monkeypatch):
    from shadow_orbit import v0_store
    from shadow_orbit.v0_store import TenantIsolationError

    store = LocalOrbitStore(tmp_path / "store")
    # Non-chronological labels: z-early has earlier cutoff than a-late.
    doc_early = _jira("z-early", project="CORE")
    doc_early["organization"]["external_key"] = "acme-org"
    doc_early["review_period"].update(
        review_cutoff_at="2026-03-21T12:00:00Z",
        source_cutoff_at="2026-03-21T12:00:00Z",
        ends_at_exclusive="2026-03-22T00:00:00Z",
    )
    _ingest(store, doc_early, _github())

    doc_late = _jira("a-late", project="CORE")
    doc_late["organization"]["external_key"] = "acme-org"
    doc_late["review_period"].update(
        review_cutoff_at="2026-03-27T18:00:00Z",
        source_cutoff_at="2026-03-27T18:00:00Z",
        ends_at_exclusive="2026-03-28T00:00:00Z",
    )
    _ingest(store, doc_late, _github())

    snap_dir = store.root_dir / "orgs/acme-org/projects/CORE/snapshots"
    # Corrupt JSON, mismatched tenant key, malformed cutoff, and symlink file.
    (snap_dir / "bad-json.json").write_text("{not-json", encoding="utf-8")
    wrong_org = json.loads((snap_dir / "z-early.json").read_text(encoding="utf-8"))
    wrong_org["organization_key"] = "beta-org"
    wrong_org["review_label"] = "wrong-org"
    (snap_dir / "wrong-org.json").write_text(json.dumps(wrong_org), encoding="utf-8")

    bad_cutoff = json.loads((snap_dir / "z-early.json").read_text(encoding="utf-8"))
    bad_cutoff["review_label"] = "bad-cutoff"
    bad_cutoff["projection"]["review"]["review_cutoff_at"] = "not-a-timestamp"
    (snap_dir / "bad-cutoff.json").write_text(json.dumps(bad_cutoff), encoding="utf-8")

    outside = tmp_path / "outside.json"
    outside.write_text((snap_dir / "a-late.json").read_text(encoding="utf-8"), encoding="utf-8")
    (snap_dir / "linked.json").symlink_to(outside)
    # Non-regular directory named *.json is counted as unreadable rather than silently skipped.
    (snap_dir / "dir-entry.json").mkdir()

    # Confirm neither project_snapshot_metadata nor list_accessible_projects hashes or loads full snapshots.
    def _boom(*args, **kwargs):
        raise AssertionError("Lightweight metadata helper must not hash or load full snapshots.")

    monkeypatch.setattr(v0_store, "_sha256_canonical", _boom)
    monkeypatch.setattr(v0_store, "_canonical_json_bytes", _boom)
    monkeypatch.setattr(store, "load_review_snapshot", _boom)

    meta = store.project_snapshot_metadata("acme-org", "CORE")
    assert meta == {
        "snapshot_count": 2,
        "latest_review_label": "a-late",
        "latest_review_cutoff_at": "2026-03-27T18:00:00Z",
        "unreadable_snapshot_count": 5,
    }
    listed = OrbitV0Toolkit(store).list_accessible_projects("acme-org")
    assert listed["ok"] is True
    assert listed["data"]["projects"] == [{
        "project_key": "CORE",
        **meta,
    }]

    # Missing/unseeded project returns zeros.
    assert store.project_snapshot_metadata("acme-org", "UNSEEDED") == {
        "snapshot_count": 0,
        "latest_review_label": None,
        "latest_review_cutoff_at": None,
        "unreadable_snapshot_count": 0,
    }

    # Symlinked snapshots dir, project dir, orgs/<org>, and orgs/<org>/projects all fail closed.
    sym_proj_dir = store.root_dir / "orgs/acme-org/projects/SYMP"
    sym_proj_dir.mkdir(parents=True)
    outside_dir = tmp_path / "outside_snaps"
    outside_dir.mkdir()
    (sym_proj_dir / "snapshots").symlink_to(outside_dir)
    with pytest.raises(TenantIsolationError):
        store.project_snapshot_metadata("acme-org", "SYMP")

    (store.root_dir / "orgs/acme-org/projects/SYMLINK_PROJ").symlink_to(
        store.root_dir / "orgs/acme-org/projects/CORE"
    )
    with pytest.raises(TenantIsolationError):
        store.project_snapshot_metadata("acme-org", "SYMLINK_PROJ")

    (store.root_dir / "orgs/sym-org").symlink_to(store.root_dir / "orgs/acme-org")
    with pytest.raises(TenantIsolationError):
        store.project_snapshot_metadata("sym-org", "CORE")

    sym_projects_org = store.root_dir / "orgs/sym-projects-org"
    sym_projects_org.mkdir()
    (sym_projects_org / "projects").symlink_to(store.root_dir / "orgs/acme-org/projects")
    with pytest.raises(TenantIsolationError):
        store.project_snapshot_metadata("sym-projects-org", "CORE")


def test_project_snapshot_metadata_preserves_sha256_checks_on_reads(tmp_path):
    from shadow_orbit.v0_store import OrbitStoreIntegrityError

    store = LocalOrbitStore(tmp_path / "store")
    doc = _jira(LABEL, project="CORE")
    doc["organization"]["external_key"] = "acme-org"
    _ingest(store, doc, _github())

    path = store.root_dir / "orgs/acme-org/projects/CORE/snapshots" / f"{LABEL}.json"
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["projection"]["review"]["organization_name"] = "Tampered"
    path.write_text(json.dumps(envelope), encoding="utf-8")

    # Lightweight listing still reads metadata without hashing.
    meta = store.project_snapshot_metadata("acme-org", "CORE")
    assert meta["snapshot_count"] == 1
    assert meta["latest_review_label"] == LABEL
    # Full reads keep strict SHA-256 tamper verification.
    with pytest.raises(OrbitStoreIntegrityError):
        store.load_review_snapshot("acme-org", "CORE", LABEL)
    with pytest.raises(OrbitStoreIntegrityError):
        store.list_review_labels("acme-org", "CORE")
    summary_res = OrbitV0Toolkit(store).get_review_summary(
        organization_key="acme-org", project_key="CORE", review_label=LABEL,
    )
    assert summary_res["ok"] is False
    assert summary_res["error"]["code"] == "INTEGRITY_ERROR"


def test_list_accessible_projects_scoped_unseeded_empty_and_cross_tenant(store):
    from shadow_orbit.v0_http_server import (
        HttpAuthPrincipal,
        HttpServerConfig,
        create_server,
    )

    with pytest.raises(ValueError):
        HttpAuthPrincipal("bad-all", "acme-org", "tok-bad", frozenset({"ALL"}))

    config = HttpServerConfig(principals=(
        HttpAuthPrincipal("scoped-with-new", "acme-org", "tok-scoped-new", frozenset({"CORE", "NEWPROJ"})),
        HttpAuthPrincipal("empty-scope", "acme-org", "tok-empty", frozenset()),
        HttpAuthPrincipal("org-wide", "acme-org", "tok-org", None),
    ))
    with create_server(store, config, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def call(tok, method="tools/call", params=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
                conn.request("POST", "/mcp", body=body, headers={
                    "Authorization": f"Bearer {tok}",
                    "Content-Type": "application/json",
                })
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                conn.close()

        try:
            # Scoped principal sees CORE (with 1 snapshot) + NEWPROJ (unseeded, 0 snapshots), never OPS.
            st, rpc = call("tok-scoped-new", params={"name": "list_accessible_projects", "arguments": {}})
            assert st == 200
            data = _result(rpc)["data"]
            assert data["organization_key"] == "acme-org"
            assert data["access_scope"] == "PROJECT_SCOPED"
            assert data["project_count"] == 2
            assert data["truncation"]["any_truncated"] is False
            assert "OPS" not in json.dumps(data)
            assert [row["project_key"] for row in data["projects"]] == ["CORE", "NEWPROJ"]
            assert data["projects"][0]["snapshot_count"] == 1
            assert data["projects"][0]["latest_review_label"] == LABEL
            assert data["projects"][0]["unreadable_snapshot_count"] == 0
            assert data["projects"][1] == {
                "project_key": "NEWPROJ",
                "snapshot_count": 0,
                "latest_review_label": None,
                "latest_review_cutoff_at": None,
                "unreadable_snapshot_count": 0,
            }

            # arguments: null works on list_accessible_projects too.
            st, rpc = call("tok-scoped-new", params={"name": "list_accessible_projects", "arguments": None})
            assert st == 200 and _result(rpc)["data"]["project_count"] == 2

            # Cross-org organization_key fails closed with TENANT_MISMATCH.
            st, rpc = call("tok-scoped-new", params={
                "name": "list_accessible_projects",
                "arguments": {"organization_key": "beta-org"},
            })
            assert st == 200 and _result(rpc)["error"]["code"] == "TENANT_MISMATCH"
            assert "beta-org" not in json.dumps(rpc)

            # Empty allowlist returns empty projects cleanly.
            st, rpc = call("tok-empty", params={"name": "list_accessible_projects", "arguments": {}})
            assert st == 200
            empty_data = _result(rpc)["data"]
            assert empty_data["access_scope"] == "PROJECT_SCOPED"
            assert empty_data["project_count"] == 0
            assert empty_data["projects"] == []
            assert "OPS" not in json.dumps(empty_data) and "CORE" not in json.dumps(empty_data)

            # Org-wide principal sees ALL_IN_ORG across disk projects in acme-org only.
            st, rpc = call("tok-org", params={"name": "list_accessible_projects", "arguments": {}})
            assert st == 200
            org_data = _result(rpc)["data"]
            assert org_data["access_scope"] == "ALL_IN_ORG"
            assert [row["project_key"] for row in org_data["projects"]] == ["CORE", "OPS"]
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_principal_role_defaults_and_validation():
    from shadow_orbit.v0_http_server import HttpAuthPrincipal, HttpServerConfig

    legacy = HttpAuthPrincipal("legacy-em", "acme-org", "tok-legacy")
    assert legacy.role == "review_manager"

    env_cfg = HttpServerConfig.from_env({
        "ORBIT_AUTH_PRINCIPALS_JSON": json.dumps([
            {"principal_id": "em", "organization_key": "acme-org", "token": "tok-em"},
            {"principal_id": "adm", "organization_key": "acme-org", "token": "tok-adm", "role": "org_admin"},
            {"principal_id": "vw", "organization_key": "acme-org", "token": "tok-vw", "role": "viewer"},
        ]),
    })
    roles = {p.principal_id: p.role for p in env_cfg.principals}
    assert roles == {"em": "review_manager", "adm": "org_admin", "vw": "viewer"}

    single_cfg = HttpServerConfig.from_env({
        "ORBIT_ORGANIZATION_KEY": "acme-org",
        "ORBIT_AUTH_TOKEN": "tok-single",
    })
    assert single_cfg.principals[0].role == "review_manager"

    with pytest.raises(ValueError, match="role"):
        HttpAuthPrincipal("bad", "acme-org", "tok-bad", role="superuser")


def test_viewer_role_reads_allowed_and_writes_denied(store, tmp_path):
    from shadow_orbit.v0_http_server import (
        HttpAuthPrincipal,
        HttpServerConfig,
        create_server,
    )

    usage_log = tmp_path / "usage.jsonl"
    config = HttpServerConfig(principals=(
        HttpAuthPrincipal("viewer-u", "acme-org", "tok-viewer", frozenset({"CORE"}), role="viewer"),
        HttpAuthPrincipal("mgr-u", "acme-org", "tok-mgr", frozenset({"CORE"}), role="review_manager"),
        HttpAuthPrincipal("adm-u", "acme-org", "tok-adm", frozenset({"CORE"}), role="org_admin"),
    ), usage_log_path=usage_log)
    with create_server(store, config, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def req(method, path="/mcp", *, token="tok-viewer", body=None):
            headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}
            if body is not None:
                headers["Content-Type"] = "application/json"
                body = json.dumps(body)
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=headers)
                res = conn.getresponse()
                return res.status, json.loads(res.read()) if res.getheader("Content-Type", "").startswith("application/json") else res.read()
            finally:
                conn.close()

        try:
            # All 9 tools stay advertised in tools/list for viewer.
            st, rpc = req("POST", body={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            assert st == 200 and len(rpc["result"]["tools"]) == 9

            # Viewer can read summaries and /brief within scope.
            st, rpc = req("POST", body={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "get_review_summary", "arguments": {"project_key": "CORE"}},
            })
            assert st == 200 and _result(rpc)["ok"] is True
            for tok in ("tok-viewer", "tok-mgr", "tok-adm"):
                st_b, _ = req("GET", f"/brief/CORE/{LABEL}", token=tok)
                assert st_b == 200

            # Viewer is denied every write tool server-side with ACCESS_DENIED.
            for tool_name in (
                "record_review_decision",
                "create_commitment",
                "update_commitment_status",
                "record_finding_disposition",
            ):
                st, rpc = req("POST", body={
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": tool_name, "arguments": {"project_key": "CORE"}},
                })
                assert st == 200
                assert rpc["result"]["isError"] is True
                err = _result(rpc)["error"]
                assert err["code"] == "ACCESS_DENIED"
                assert err["message"] == f"Role 'viewer' cannot invoke write tool '{tool_name}'."

            # review_manager and org_admin reach toolkit validation (not role denial).
            for tok in ("tok-mgr", "tok-adm"):
                st, rpc = req("POST", token=tok, body={
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {
                        "name": "record_review_decision",
                        "arguments": {
                            "project_key": "CORE",
                            "review_label": LABEL,
                            "decision_statement": "Keep scope",
                            "confirmed_by_human": False,
                        },
                    },
                })
                assert st == 200 and _result(rpc)["error"]["code"] == "CONFIRMATION_REQUIRED"

            # Denied viewer writes are recorded in usage.jsonl without tokens.
            raw_log = usage_log.read_text(encoding="utf-8")
            assert "tok-viewer" not in raw_log
            events = [json.loads(line) for line in raw_log.splitlines()]
            denied = [e for e in events if e.get("principal_id") == "viewer-u" and e.get("error_code") == "ACCESS_DENIED"]
            assert len(denied) == 4
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_dynamic_store_auth_rescoping_superseding_and_approved_by_preserved(store):
    from shadow_orbit.v0_auth import LocalAuthStore
    from shadow_orbit.v0_http_server import (
        HttpAuthPrincipal,
        HttpServerConfig,
        create_server,
    )

    auth_store = LocalAuthStore(store.root_dir)
    _em, em_tok = auth_store.create_member(
        "acme-org", "shared-em", "review_manager", allowed_project_keys=["CORE"], actor="cli:bootstrap",
    )
    _other_env_tok = "tok-unmigrated-env"
    config = HttpServerConfig(principals=(
        HttpAuthPrincipal("shared-em", "acme-org", "tok-stale-env", frozenset({"CORE", "OPS"})),
        HttpAuthPrincipal("unmigrated-env", "acme-org", _other_env_tok, frozenset({"CORE"})),
    ))
    with create_server(store, config, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def req(method, path="/mcp", *, token=em_tok, body=None, headers=None):
            hdrs = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}
            if body is not None:
                hdrs["Content-Type"] = "application/json"
                body = json.dumps(body)
            hdrs.update(headers or {})
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=hdrs)
                res = conn.getresponse()
                raw = res.read()
                return res.status, {k.lower(): v for k, v in res.getheaders()}, raw
            finally:
                conn.close()

        try:
            # Store supersedes legacy env token for same (org, principal_id).
            st, _, _ = req("GET", f"/brief/CORE/{LABEL}", token="tok-stale-env")
            assert st == 401
            # Unmigrated env principal still works seamlessly.
            st, _, _ = req("GET", f"/brief/CORE/{LABEL}", token=_other_env_tok)
            assert st == 200

            # Record a decision as shared-em while review_manager on CORE.
            st, _, raw = req("POST", body={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {
                    "name": "record_review_decision",
                    "arguments": {
                        "project_key": "CORE",
                        "review_label": LABEL,
                        "decision_statement": "Freeze release scope",
                        "recorded_by": "shared-em",
                        "confirmed_by_human": True,
                        "idempotency_key": "dec-4a-1",
                    },
                },
            })
            assert st == 200 and _result(json.loads(raw))["ok"] is True

            # OPS denied before live grant update.
            st, _, _ = req("GET", f"/brief/OPS/{LABEL}")
            assert st == 403

            # Live grant update: allow OPS only (drop CORE) — takes effect immediately!
            auth_store.update_member(
                "acme-org", "shared-em", allowed_project_keys=["OPS"], actor="cli:admin",
            )
            st, _, _ = req("GET", f"/brief/OPS/{LABEL}")
            assert st == 200
            st, _, _ = req("GET", f"/brief/CORE/{LABEL}")
            assert st == 403

            # Live role demotion: review_manager -> viewer blocks writes immediately.
            auth_store.update_member("acme-org", "shared-em", role="viewer", actor="cli:admin")
            st, _, raw = req("POST", body={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "record_review_decision", "arguments": {"project_key": "OPS"}},
            })
            assert st == 200 and _result(json.loads(raw))["error"]["code"] == "ACCESS_DENIED"

            # Disabling shared-em blocks auth immediately while preserving approved_by attribution.
            auth_store.update_member("acme-org", "shared-em", status="DISABLED", actor="cli:admin")
            st, _, _ = req("GET", f"/brief/OPS/{LABEL}")
            assert st == 401
            st, _, raw = req("POST", token=_other_env_tok, body={
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "get_review_summary", "arguments": {"project_key": "CORE"}},
            })
            assert st == 200
            summary = _result(json.loads(raw))["data"]
            recorded = [
                row for row in summary["decisions"]
                if row.get("decision_statement") == "Freeze release scope"
            ]
            assert len(recorded) == 1
            assert recorded[0]["approved_by"] == "shared-em"
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_rate_limiter_fires_before_scrypt_and_corrupt_sibling_org_is_isolated(store, monkeypatch):
    import hashlib

    from shadow_orbit.v0_auth import (
        FailedAuthLimiter,
        LocalAuthStore,
        parse_store_token,
    )
    from shadow_orbit.v0_http_server import (
        HttpAuthPrincipal,
        HttpServerConfig,
        create_server,
    )

    auth_store = LocalAuthStore(store.root_dir)
    _, acme_tok = auth_store.bootstrap_admin("acme-org", "acme-admin")
    _, beta_tok = auth_store.bootstrap_admin("beta-org", "beta-admin")
    org_b, cred_b, _ = parse_store_token(beta_tok)
    bad_beta_tok = f"orb_v1.{org_b}.{cred_b}.{'x' * 43}"

    # Corrupt beta-org memberships.json; acme-org stays completely healthy.
    beta_file = store.root_dir / "orgs" / "beta-org" / "auth" / "memberships.json"
    beta_data = json.loads(beta_file.read_text(encoding="utf-8"))
    beta_data["members"]["beta-admin"]["role"] = "viewer"
    beta_file.write_text(json.dumps(beta_data), encoding="utf-8")

    # Separate credential bucket test against acme-org.
    org_a, cred_a, _ = parse_store_token(acme_tok)
    bad_acme_tok = f"orb_v1.{org_a}.{cred_a}.{'y' * 43}"

    scrypt_calls = [0]
    real_scrypt = hashlib.scrypt

    def counting_scrypt(*args, **kwargs):
        scrypt_calls[0] += 1
        return real_scrypt(*args, **kwargs)

    monkeypatch.setattr(hashlib, "scrypt", counting_scrypt)

    limiter = FailedAuthLimiter(ip_limit=50, credential_limit=2, clock=lambda: 100.0)
    config = HttpServerConfig(principals=(
        HttpAuthPrincipal("beta-env", "beta-org", "tok-beta-env"),
        HttpAuthPrincipal("acme-env", "acme-org", "tok-acme-env"),
    ))
    with create_server(store, config, port=0, auth_limiter=limiter) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def req(path, token):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request("GET", path, headers={"Authorization": f"Bearer {token}"})
                res = conn.getresponse()
                raw = res.read()
                payload = (
                    json.loads(raw)
                    if res.getheader("Content-Type", "").startswith("application/json")
                    else raw
                )
                return res.status, {k.lower(): v for k, v in res.getheaders()}, payload
            finally:
                conn.close()

        try:
            # Corrupt beta-org fails closed 500 INTEGRITY_ERROR on BOTH store and legacy env paths.
            st, _, body = req(f"/brief/CORE/{LABEL}", beta_tok)
            assert st == 500 and body["error"]["code"] == "INTEGRITY_ERROR"
            st, _, body = req(f"/brief/CORE/{LABEL}", "tok-beta-env")
            assert st == 500 and body["error"]["code"] == "INTEGRITY_ERROR"

            # Healthy sibling org acme-org keeps serving normally (store + unmigrated env).
            st, _, _ = req(f"/brief/CORE/{LABEL}", acme_tok)
            assert st == 200
            st, _, _ = req(f"/brief/CORE/{LABEL}", "tok-acme-env")
            assert st == 200

            # Malformed orb_v1. token fails 401 pre-disk with zero scrypt calls.
            before = scrypt_calls[0]
            st, _, _ = req(f"/brief/CORE/{LABEL}", "orb_v1.bad-token")
            assert st == 401 and scrypt_calls[0] == before

            # Two bad secrets run scrypt; third request is throttled 429 + Retry-After BEFORE scrypt.
            assert req(f"/brief/CORE/{LABEL}", bad_acme_tok)[0] == 401
            assert req(f"/brief/CORE/{LABEL}", bad_acme_tok)[0] == 401
            calls_after_two = scrypt_calls[0]
            assert calls_after_two == before + 2
            st, hdrs, body = req(f"/brief/CORE/{LABEL}", bad_acme_tok)
            assert st == 429 and body["error"]["code"] == "RATE_LIMITED"
            assert int(hdrs["retry-after"]) >= 1
            assert scrypt_calls[0] == calls_after_two

            # Ensure bad_beta_tok wasn't used to skip corruption check.
            st, _, body = req(f"/brief/CORE/{LABEL}", bad_beta_tok)
            assert st == 500 and body["error"]["code"] == "INTEGRITY_ERROR"
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_store_only_startup_in_main(store):
    from shadow_orbit.v0_auth import LocalAuthStore

    auth_store = LocalAuthStore(store.root_dir)
    _, admin_tok = auth_store.bootstrap_admin("acme-org", "boot-admin")
    env = {
        k: v for k, v in os.environ.items()
        if k not in {"ORBIT_AUTH_TOKEN", "ORBIT_AUTH_PRINCIPALS_JSON", "ORBIT_ORGANIZATION_KEY"}
    }
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
    proc = subprocess.Popen(
        [sys.executable, "-m", "shadow_orbit.v0_http_server", "--store-dir", str(store.root_dir), "--port", "0"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stdout.readline().strip()
        port = int(line.split(":")[1].split()[0])
        conn = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {admin_tok}"})
            res = conn.getresponse()
            assert res.status == 200
            res.read()
        finally:
            conn.close()
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)


def test_admin_api_rbac_isolation_session_purge_and_secret_hygiene(store, tmp_path):
    from shadow_orbit.v0_auth import LocalAuthStore
    from shadow_orbit.v0_http_server import HttpServerConfig, create_server

    usage_log = tmp_path / "usage.jsonl"
    auth_store = LocalAuthStore(store.root_dir)
    _, acme_admin_tok = auth_store.bootstrap_admin("acme-org", "acme-admin")
    _, beta_admin_tok = auth_store.bootstrap_admin("beta-org", "beta-admin")
    _, beta_member_tok = auth_store.create_member(
        "beta-org", "beta-user", "viewer", allowed_project_keys=["CORE"], actor="beta-admin",
    )

    config = HttpServerConfig(
        principals=(),
        allow_empty_principals=True,
        allowed_origins=frozenset({"https://app.example.com"}),
        max_body_bytes=1024,
        usage_log_path=usage_log,
    )
    with create_server(store, config, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()

        def req(method, path, *, token=acme_admin_tok, body=None, headers=None):
            hdrs = {"Authorization": f"Bearer {token}"}
            if body is not None:
                hdrs["Content-Type"] = "application/json"
                if isinstance(body, dict):
                    body = json.dumps(body)
            hdrs.update(headers or {})
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(method, path, body=body, headers=hdrs)
                res = conn.getresponse()
                raw = res.read()
                payload = json.loads(raw) if raw and res.getheader("Content-Type", "").startswith("application/json") else raw
                return res.status, {k.lower(): v for k, v in res.getheaders()}, payload
            finally:
                conn.close()

        try:
            # Origin allowlist enforced on /admin/*.
            st, _, body = req("GET", "/admin/members", headers={"Origin": "https://evil.example.com"})
            assert st == 403 and body["error"]["code"] == "ORIGIN_DENIED"

            # Content-Type and body size caps enforced on /admin/*.
            st, _, _ = req("POST", "/admin/members", body="not-json", headers={"Content-Type": "text/plain"})
            assert st == 415
            st, _, _ = req("POST", "/admin/members", body=json.dumps({"pad": "x" * 1200}))
            assert st == 413

            # Create a scoped viewer in acme-org; token returned ONCE with security headers.
            st, hdrs, created = req("POST", "/admin/members", body={
                "principal_id": "guest-1",
                "role": "viewer",
                "allowed_project_keys": ["CORE"],
                "display_name": "Guest One",
            })
            assert st == 201
            assert hdrs["cache-control"] == "no-store"
            assert hdrs["x-content-type-options"] == "nosniff"
            assert hdrs["x-request-id"].startswith("req_")
            guest_tok = created["token"]
            assert guest_tok.startswith("orb_v1.acme-org.")

            # Duplicate create returns 409 CONFLICT.
            st, _, body = req("POST", "/admin/members", body={"principal_id": "guest-1", "role": "viewer"})
            assert st == 409 and body["error"]["code"] == "CONFLICT"

            # Credential embedded in non-token field (display_name) is rejected and not persisted.
            st, _, body = req("POST", "/admin/members", body={
                "principal_id": "leaky-1",
                "role": "viewer",
                "display_name": f"note {acme_admin_tok}",
            })
            assert st == 400 and body["error"]["code"] == "INVALID_INPUT"
            assert auth_store.get_member("acme-org", "leaky-1") is None

            # Non-admin (viewer) denied on every /admin/* endpoint.
            for m, p in (
                ("GET", "/admin/members"),
                ("POST", "/admin/members"),
                ("PATCH", "/admin/members/guest-1"),
                ("POST", "/admin/members/guest-1/rotate-token"),
                ("GET", "/admin/audit"),
            ):
                st, _, body = req(m, p, token=guest_tok)
                assert st == 403 and body["error"]["code"] == "ACCESS_DENIED"

            # Cross-org isolation: acme-admin cannot access or mutate beta-org members or audit.
            st, _, body = req("GET", "/admin/members?organization_key=beta-org")
            assert st == 400 and body["error"]["code"] == "INVALID_INPUT"
            st, _, body = req("GET", "/admin/members?organization_key=acme-org&organization_key=beta-org")
            assert st == 400 and body["error"]["code"] == "INVALID_INPUT"
            st, _, body = req("GET", "/admin/audit?organization_key=beta-org")
            assert st == 400 and body["error"]["code"] == "INVALID_INPUT"
            st, _, body = req("GET", "/admin/audit?organization_key=acme-org&organization_key=beta-org")
            assert st == 400 and body["error"]["code"] == "INVALID_INPUT"
            st, _, body = req("PATCH", "/admin/members/beta-user", body={"status": "DISABLED"})
            assert st == 404 and body["error"]["code"] == "NOT_FOUND"
            st, _, body = req("POST", "/admin/members/beta-user/rotate-token")
            assert st == 404 and body["error"]["code"] == "NOT_FOUND"

            # Raw HTTP/1.0 rotate-token with body and missing Content-Length is rejected (400 INVALID_LENGTH).
            with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as raw_sock:
                raw_sock.sendall(
                    (
                        "POST /admin/members/guest-1/rotate-token HTTP/1.0\r\n"
                        f"Authorization: Bearer {acme_admin_tok}\r\n"
                        "Content-Type: application/json\r\n"
                        "\r\n"
                        '{"organization_key":"beta-org"}'
                    ).encode("ascii")
                )
                raw_chunks = []
                while chunk := raw_sock.recv(4096):
                    raw_chunks.append(chunk)
                raw_resp = b"".join(raw_chunks).decode("ascii", errors="replace")
            assert "400" in raw_resp.splitlines()[0] and "INVALID_LENGTH" in raw_resp

            # Non-admin review_manager is also denied 403 on /admin/*.
            st, _, mgr_created = req("POST", "/admin/members", body={"principal_id": "mgr-1", "role": "review_manager"})
            assert st == 201
            mgr_tok = mgr_created["token"]
            st, _, body = req("GET", "/admin/members", token=mgr_tok)
            assert st == 403 and body["error"]["code"] == "ACCESS_DENIED"
            st, mgr_init_hdrs, _ = req(
                "POST", "/mcp", token=mgr_tok,
                headers={"Accept": "application/json, text/event-stream"},
                body={"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {"protocolVersion": VERSION}},
            )
            assert st == 200 and mgr_init_hdrs["mcp-session-id"] and len(server.sessions) == 1
            # Role demotion purges sessions immediately.
            st, _, _ = req("PATCH", "/admin/members/mgr-1", body={"role": "viewer"})
            assert st == 200 and len(server.sessions) == 0
            st, mgr_init_hdrs2, _ = req(
                "POST", "/mcp", token=mgr_tok,
                headers={"Accept": "application/json, text/event-stream"},
                body={"jsonrpc": "2.0", "id": 11, "method": "initialize", "params": {"protocolVersion": VERSION}},
            )
            assert st == 200 and mgr_init_hdrs2["mcp-session-id"] and len(server.sessions) == 1
            # Scope change purges sessions immediately.
            st, _, _ = req("PATCH", "/admin/members/mgr-1", body={"allowed_project_keys": ["CORE"]})
            assert st == 200 and len(server.sessions) == 0

            st, _, acme_list = req("GET", "/admin/members")
            assert st == 200 and [m["principal_id"] for m in acme_list["members"]] == ["acme-admin", "guest-1", "mgr-1"]
            assert guest_tok not in json.dumps(acme_list)
            assert "scrypt_hash_hex" not in json.dumps(acme_list)
            # Confirm beta-user is untouched and still active.
            assert auth_store.get_member("beta-org", "beta-user").status == "ACTIVE"
            assert beta_member_tok.startswith("orb_v1.beta-org.")

            # Create an MCP session for guest-1, then rotate-token purges session immediately.
            st, init_hdrs, _ = req(
                "POST", "/mcp", token=guest_tok,
                headers={"Accept": "application/json, text/event-stream"},
                body={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": VERSION}},
            )
            assert st == 200
            sid = init_hdrs["mcp-session-id"]
            assert len(server.sessions) == 1

            st, _, rot = req("POST", "/admin/members/guest-1/rotate-token")
            assert st == 200
            rotated_tok = rot["token"]
            assert rotated_tok != guest_tok
            assert len(server.sessions) == 0  # Session purged immediately!
            st, _, _ = req("GET", f"/brief/CORE/{LABEL}", token=guest_tok)
            assert st == 401
            st, _, _ = req(
                "POST", "/mcp", token=rotated_tok,
                headers={"Accept": "application/json, text/event-stream", "Mcp-Session-Id": sid},
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            )
            assert st == 404  # Purged session cannot be reused even with fresh token.

            # New session purged when member is disabled; rotate-token on DISABLED returns 409.
            st, _init_hdrs2, _ = req(
                "POST", "/mcp", token=rotated_tok,
                headers={"Accept": "application/json, text/event-stream"},
                body={"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {"protocolVersion": VERSION}},
            )
            assert st == 200 and len(server.sessions) == 1
            st, _, _ = req("PATCH", "/admin/members/guest-1", body={"status": "DISABLED"})
            assert st == 200 and len(server.sessions) == 0
            st, _, body = req("POST", "/admin/members/guest-1/rotate-token")
            assert st == 409 and body["error"]["code"] == "CONFLICT"

            # Last-admin protection blocks disabling or demoting sole active org_admin in store.
            st, _, body = req("PATCH", "/admin/members/acme-admin", body={"status": "DISABLED"})
            assert st == 409 and body["error"]["code"] == "CONFLICT"
            st, _, body = req("PATCH", "/admin/members/acme-admin", body={"role": "viewer"})
            assert st == 409 and body["error"]["code"] == "CONFLICT"

            # Corrupt beta-org does not disrupt acme-org's /admin/* calls!
            beta_file = store.root_dir / "orgs" / "beta-org" / "auth" / "memberships.json"
            beta_file.write_text("{corrupt", encoding="utf-8")
            st, _, body = req("GET", "/admin/members", token=beta_admin_tok)
            assert st == 500 and body["error"]["code"] == "INTEGRITY_ERROR"
            st, _, _ = req("GET", "/admin/members", token=acme_admin_tok)
            assert st == 200

            # Bounded newest-first audit log & usage.jsonl contain zero raw tokens or hashes.
            st, _, audit = req("GET", "/admin/audit?limit=3&offset=0")
            assert st == 200 and len(audit["events"]) == 3 and audit["truncated"] is True
            assert audit["events"][0]["action"] == "member_disabled"
            raw_usage = usage_log.read_text(encoding="utf-8")
            raw_audit = (store.root_dir / "orgs" / "acme-org" / "auth" / "audit.jsonl").read_text(encoding="utf-8")
            for secret_val in (acme_admin_tok, beta_admin_tok, guest_tok, rotated_tok, mgr_tok, "scrypt_hash_hex"):
                assert secret_val not in raw_usage
                assert secret_val not in raw_audit
                assert secret_val not in json.dumps(audit)
            assert any(json.loads(line).get("endpoint") == "/admin" for line in raw_usage.splitlines())
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_env_org_admin_uninitialized_org_returns_404(store) -> None:
    from shadow_orbit.v0_http_server import (
        HttpAuthPrincipal,
        HttpServerConfig,
        create_server,
    )

    admin_tok = "env-admin-token"
    config = HttpServerConfig(
        principals=(HttpAuthPrincipal("env-admin", "ghost-org", admin_tok, None, role="org_admin"),),
        allowed_origins=frozenset({"https://app.example.com"}),
    )
    with create_server(store, config, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            for method, path, body in (
                ("PATCH", "/admin/members/nobody", json.dumps({"status": "DISABLED"})),
                ("POST", "/admin/members/nobody/rotate-token", None),
            ):
                hdrs = {"Authorization": f"Bearer {admin_tok}"}
                if body is not None:
                    hdrs["Content-Type"] = "application/json"
                conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request(method, path, body=body, headers=hdrs)
                    res = conn.getresponse()
                    payload = json.loads(res.read())
                    assert res.status == 404 and payload["error"]["code"] == "NOT_FOUND"
                finally:
                    conn.close()
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_http_principal_store_shares_verified_snapshot_cache_and_honors_fresh(request_http) -> None:
    cold = _result(_call(request_http, "get_review_summary", {"project_key": "ALL", "review_label": LABEL}, token=OTHER_TOKEN))
    assert cold["data"]["freshness"]["served_from_cache"] is False

    warm = _result(_call(request_http, "get_review_summary", {"project_key": "ALL", "review_label": LABEL}, token=OTHER_TOKEN))
    assert warm["data"]["freshness"]["served_from_cache"] is True
    assert warm["data"]["freshness"]["verified_at"] == cold["data"]["freshness"]["verified_at"]

    # Sibling principal sees cached CORE snapshot as well (shared server.store cache, zero leak across scope).
    core_warm = _result(_call(request_http, "get_review_summary", {"project_key": "CORE", "review_label": LABEL}, token=TOKEN))
    assert core_warm["data"]["freshness"]["served_from_cache"] is True

    # fresh=True forces disk SHA-256 re-verification and advances verified_at.
    bypass = _result(_call(request_http, "get_review_summary", {"project_key": "CORE", "review_label": LABEL, "fresh": True}, token=TOKEN))
    assert bypass["data"]["freshness"]["served_from_cache"] is False
    assert bypass["data"]["freshness"]["verified_at"] > cold["data"]["freshness"]["verified_at"]
