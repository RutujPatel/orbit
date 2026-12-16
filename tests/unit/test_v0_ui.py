"""Unit, contract, and static-security tests for Stage 4C v0_ui and MCP Apps resources."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from shadow_orbit.v0_mcp_server import handle_jsonrpc_message
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_telemetry import _field
from shadow_orbit.v0_tools import TOOL_SCHEMAS, OrbitV0Toolkit
from shadow_orbit.v0_ui import (
    APP_STRICT_CSP,
    MCP_APP_MIME_TYPE,
    MCP_UI_EXTENSION_ID,
    build_csp_header,
    list_mcp_ui_resources,
    read_mcp_ui_resource,
)

FORBIDDEN_UI_PATTERNS = (
    r"\binnerHTML\b",
    r"\bouterHTML\b",
    r"\bdocument\.write\b",
    r"\beval\s*\(",
    r"\bnew\s+Function\b",
    r"\blocalStorage\b",
    r"\bsessionStorage\b",
)
FORBIDDEN_MCP_APP_NETWORK = (
    r"\bfetch\s*\(",
    r"\bXMLHttpRequest\b",
    r"\bWebSocket\b",
    r"https?://",
)


def test_mcp_ui_resources_and_tool_meta_bindings(tmp_path: Path) -> None:
    expected_bindings = {
        "get_review_summary": "ui://orbit/brief",
        "compare_review_periods": "ui://orbit/diff",
        "get_finding_evidence": "ui://orbit/evidence",
    }
    # In-process JSON-RPC: tools/list attaches _meta.ui.resourceUri without mutating TOOL_SCHEMAS.
    toolkit = OrbitV0Toolkit(LocalOrbitStore(tmp_path / "store"))
    tools_resp = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 0, "method": "tools/list", "params": {}}, toolkit)
    assert tools_resp is not None
    listed_tools = tools_resp["result"]["tools"]
    assert len(listed_tools) == 9
    for schema in listed_tools:
        name = schema["name"]
        if name in expected_bindings:
            assert schema["_meta"]["ui"]["resourceUri"] == expected_bindings[name]
        else:
            assert "_meta" not in schema
    assert all("_meta" not in s for s in TOOL_SCHEMAS)

    # initialize advertises resources + io.modelcontextprotocol/ui.
    toolkit = OrbitV0Toolkit(LocalOrbitStore(tmp_path / "store"))
    init = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        toolkit,
    )
    assert init is not None
    caps = init["result"]["capabilities"]
    assert caps["resources"] == {"listChanged": False}
    assert caps["extensions"][MCP_UI_EXTENSION_ID] == {"mimeTypes": [MCP_APP_MIME_TYPE]}

    listed = handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}}, toolkit)
    assert listed is not None
    resources = listed["result"]["resources"]
    assert {r["uri"] for r in resources} == set(expected_bindings.values())
    for res in resources:
        assert res["mimeType"] == MCP_APP_MIME_TYPE
        assert res["_meta"]["ui"]["csp"] == {"connectDomains": [], "resourceDomains": []}

    # resources/read returns static template with empty-network _meta.ui.csp.
    for uri in expected_bindings.values():
        read = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": uri}},
            toolkit,
        )
        assert read is not None
        item = read["result"]["contents"][0]
        assert item["uri"] == uri
        assert item["mimeType"] == MCP_APP_MIME_TYPE
        assert item["_meta"]["ui"]["csp"] == {"connectDomains": [], "resourceDomains": []}
        assert "Waiting for review data" in item["text"]
        assert "event.source !== window.parent" in item["text"]
        assert "structuredContent" in item["text"]
        assert "JSON.parse" in item["text"]
        # Zero embedded tenant data or forbidden sinks/network APIs.
        assert "acme-org" not in item["text"] and "beta-org" not in item["text"]
        for pat in FORBIDDEN_UI_PATTERNS + FORBIDDEN_MCP_APP_NETWORK:
            assert re.search(pat, item["text"]) is None, f"Forbidden pattern {pat!r} found in {uri}"

    # Unknown URI -> -32002; invalid params -> -32602.
    missing = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "ui://orbit/unknown"}},
        toolkit,
    )
    assert missing is not None and missing["error"]["code"] == -32002
    bad_params = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": 123}},
        toolkit,
    )
    assert bad_params is not None and bad_params["error"]["code"] == -32602


def test_stdio_resources_list_and_read(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    req_lines = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "resources/list"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "ui://orbit/brief"}}),
    ]) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "shadow_orbit.v0_mcp_server", "--store-dir", str(tmp_path / "stdio")],
        check=False,
        cwd=repo_root,
        env={**os.environ, "PYTHONPATH": str(repo_root / "src")},
        input=req_lines,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    r1, r2 = (json.loads(line) for line in proc.stdout.strip().splitlines())
    assert len(r1["result"]["resources"]) == 3
    assert r2["result"]["contents"][0]["mimeType"] == MCP_APP_MIME_TYPE
    assert len(list_mcp_ui_resources()) == 3
    assert read_mcp_ui_resource("ui://orbit/missing") is None


def test_telemetry_enums_and_strict_csp() -> None:
    from shadow_orbit.v0_ui import APP_JS

    assert _field("endpoint", "/app") == "/app"
    assert _field("rpc_method", "resources/list") == "resources/list"
    assert _field("rpc_method", "resources/read") == "resources/read"
    csp = build_csp_header(strict_app=True)
    assert csp == APP_STRICT_CSP
    assert "'unsafe-inline'" not in csp and "unsafe-eval" not in csp

    # Static scan of the full /app/app.js bundle forbids untrusted DOM sinks, web storage, and external URLs.
    for pat in FORBIDDEN_UI_PATTERNS + (r"https?://",):
        assert re.search(pat, APP_JS) is None, f"Forbidden pattern {pat!r} found in APP_JS"
    assert "X-Orbit-CSRF" in APP_JS
    assert "confirmed_by_human" in APP_JS
    assert "idempotency_key" in APP_JS
