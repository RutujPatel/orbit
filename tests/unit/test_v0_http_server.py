"""Synthetic tests using a real loopback HTTP listener."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Barrier, Thread

import pytest

from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit

from test_audit_part1_cutoff_and_coverage import _github, _ingest, _jira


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
    from shadow_orbit.v0_http_server import HttpAuthPrincipal, HttpServerConfig, create_server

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


@pytest.mark.parametrize("project", ["OPS", "ALL", "*", None, ["CORE"]])
def test_project_scope_denies_portfolio_unspecified_or_outside_scope(request_http, project):
    args = {"review_label": LABEL}
    if project is not None:
        args["project_key"] = project
    result = _call(request_http, "get_review_summary", args)
    assert _result(result)["error"]["code"] == "ACCESS_DENIED"
    assert "OPS" not in json.dumps(result)
    assert request_http("GET", f"/brief/OPS/{LABEL}")[0] == 403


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
