"""Synthetic tests using a real loopback HTTP listener."""

import json
import os
import signal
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
