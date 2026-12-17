"""Unit, contract, and static-security tests for Stage 4C v0_ui and MCP Apps resources."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from shadow_orbit.v0_mcp_server import handle_jsonrpc_message
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_telemetry import _field
from shadow_orbit.v0_tools import (
    _VALID_COMMITMENT_TRANSITION_INPUTS,
    TOOL_SCHEMAS,
    VALID_FINDING_DISPOSITIONS,
    OrbitV0Toolkit,
)
from shadow_orbit.v0_ui import (
    _MCP_APP_SCRIPT_COMMON,
    _SHARED_RENDER_JS,
    APP_JS,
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
    r"//",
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

    # Unknown URI -> -32002; invalid params (non-str, empty, non-dict) -> -32602.
    missing = handle_jsonrpc_message(
        {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "ui://orbit/unknown"}},
        toolkit,
    )
    assert missing is not None and missing["error"]["code"] == -32002
    for bad in ({"uri": 123}, {"uri": ""}, "not-a-dict"):
        bad_params = handle_jsonrpc_message(
            {"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": bad},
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


def test_telemetry_enums_strict_csp_and_ui_enum_parity() -> None:
    assert _field("endpoint", "/app") == "/app"
    assert _field("rpc_method", "resources/list") == "resources/list"
    assert _field("rpc_method", "resources/read") == "resources/read"
    csp = build_csp_header(strict_app=True)
    assert csp == APP_STRICT_CSP
    assert "'unsafe-inline'" not in csp and "unsafe-eval" not in csp

    # Static scan of APP_JS forbids untrusted DOM sinks, web storage, XHR/WS, and external/protocol-relative URLs.
    for pat in FORBIDDEN_UI_PATTERNS + (r"\bXMLHttpRequest\b", r"\bWebSocket\b", r"https?://", r"//"):
        assert re.search(pat, APP_JS) is None, f"Forbidden pattern {pat!r} found in APP_JS"
    assert "X-Orbit-CSRF" in APP_JS
    assert "confirmed_by_human" in APP_JS
    assert "idempotency_key" in APP_JS

    # Disposition and commitment transition <select> options match authoritative v0_tools enums exactly.
    disp_block = re.search(r"const dispSel = el\(\"select\", null,(.*?)\);", APP_JS, re.DOTALL)
    assert disp_block is not None
    disp_vals = set(re.findall(r'value:\s*"([A-Z_]+)"', disp_block.group(1)))
    assert disp_vals == set(VALID_FINDING_DISPOSITIONS)

    upd_block = re.search(r"const updStatus = el\(\"select\", null,(.*?)\);", APP_JS, re.DOTALL)
    assert upd_block is not None
    upd_vals = set(re.findall(r'value:\s*"([A-Z_]+)"', upd_block.group(1)))
    assert upd_vals == set(_VALID_COMMITMENT_TRANSITION_INPUTS)


def test_shared_js_renderers_match_real_toolkit_payloads(tmp_path: Path) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")

    from test_audit_part1_cutoff_and_coverage import _github, _ingest, _jira

    store = LocalOrbitStore(tmp_path / "store")
    for proj, label in (("CORE", "2026-W05"), ("CORE", "2026-W06"), ("OPS", "2026-W05")):
        doc = _jira(label, project=proj)
        doc["organization"]["external_key"] = "acme-org"
        _ingest(store, doc, _github())

    toolkit = OrbitV0Toolkit(store, default_organization_key="acme-org")
    brief_single = toolkit.get_review_summary(project_key="CORE", review_label="2026-W06")["data"]
    brief_port = toolkit.get_review_summary(project_key="ALL", review_label="2026-W05")["data"]
    diff_port = toolkit.compare_review_periods(
        project_key="ALL",
        prior_review_label="2026-W05",
        current_review_label="2026-W06",
    )["data"]
    first_fid = brief_single["finding_summaries"][0]["finding_id"] if brief_single["finding_summaries"] else None
    ev_payload = (
        toolkit.get_finding_evidence(project_key="CORE", review_label="2026-W06", finding_id=first_fid)["data"]
        if first_fid
        else None
    )

    # Syntax-check both JS bundles first.
    for js_code in (APP_JS, _MCP_APP_SCRIPT_COMMON):
        chk = subprocess.run([node, "--check"], input=js_code, text=True, capture_output=True, check=False, timeout=10)
        assert chk.returncode == 0, chk.stderr

    # Run shared renderer against REAL OrbitV0Toolkit payloads plus synthetic rule-tag coverage.
    driver = (
        "const payloads = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
        "function mkNode(tag) {\n"
        "  return {tag, attrs:{}, children:[], firstChild:null, text:'', className:'', handlers:{},\n"
        "    setAttribute(k,v){this.attrs[k]=v;},\n"
        "    addEventListener(ev,fn){this.handlers[ev]=fn;},\n"
        "    appendChild(c){this.children.push(c); this.firstChild=this.children[0]||null;},\n"
        "    removeChild(c){this.children=this.children.filter(x=>x!==c); this.firstChild=this.children[0]||null;}\n"
        "  };\n"
        "}\n"
        "const document = {\n"
        "  createElement(t){return mkNode(t);},\n"
        "  createTextNode(t){return {text:String(t)};}\n"
        "};\n"
        "function dump(n){ if(!n) return ''; if(typeof n.text==='string' && !n.children) return n.text; return (n.children||[]).map(dump).join(' '); }\n"
        "function clickButtons(n, label){ if(!n || !n.children) return; if(n.tag==='button' && dump(n).trim()===label && n.handlers.click) n.handlers.click(); for(const c of n.children) clickButtons(c, label); }\n"
        + _SHARED_RENDER_JS
        + "\n"
        "const evCalls = [];\n"
        "const bSingle = mkNode('div');\n"
        "renderBriefContent(bSingle, payloads.briefSingle, {onEvidence:(p,l,f)=>evCalls.push([p,l,f])});\n"
        "clickButtons(bSingle, 'Evidence');\n"
        "const bPort = mkNode('div');\n"
        "renderBriefContent(bPort, payloads.briefPort, {});\n"
        "const dPort = mkNode('div');\n"
        "renderDiffContent(dPort, payloads.diffPort, {});\n"
        "const dSynth = mkNode('div');\n"
        "renderDiffContent(dSynth, {project_key:'CORE', prior_review_label:'W1', current_review_label:'W2', "
        "omitted_projects:[{project_key:'OPS', reason:'only_in_prior'}], "
        "persisting_findings:[{track:'A', prior_finding_id:'p1', current_finding_id:'c1', subject:'CORE-1', rules:['BLOCKED_HIGH_PRIORITY']}], "
        "unable_to_reassess_findings:[{track:'B', prior_finding_id:'p2', subject:'PR-7', rules:['ORBIT-XB-03'], reason:'source_unavailable'}]}, {});\n"
        "const eReal = mkNode('div');\n"
        "if (payloads.ev) renderEvidenceContent(eReal, payloads.ev, {});\n"
        "const tags = {\n"
        "  blocked: tagLabel({rule:'BLOCKED_HIGH_PRIORITY'}),\n"
        "  overdue: tagLabel({rule:'OVERDUE_HIGH_PRIORITY'}),\n"
        "  stalled: tagLabel({rule:'STALLED_WORK'}),\n"
        "  xb1: tagLabel({rule:'ORBIT-XB-01'}),\n"
        "  xb2: tagLabel({rule:'ORBIT-XB-02'}),\n"
        "  xb3: tagLabel({rule:'ORBIT-XB-03'}),\n"
        "  insuff: tagLabel({rule:'ORBIT-XB-01', sufficiency:'INSUFFICIENT_EVIDENCE'}),\n"
        "  arr: tagLabel({rules:['BLOCKED_HIGH_PRIORITY']}),\n"
        "  combo: tagLabel({rule:'OVERDUE_HIGH_PRIORITY, STALLED_WORK'})\n"
        "};\n"
        "console.log(JSON.stringify({\n"
        "  bSingle: dump(bSingle), evCalls: evCalls.length, bPort: dump(bPort),\n"
        "  dPort: dump(dPort), dSynth: dump(dSynth), eReal: dump(eReal), tags\n"
        "}));\n"
    )
    res = subprocess.run(
        [node, "-e", driver],
        input=json.dumps({
            "briefSingle": brief_single,
            "briefPort": brief_port,
            "diffPort": diff_port,
            "ev": ev_payload,
        }),
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    for key in ("bSingle", "bPort", "dPort", "dSynth", "eReal"):
        assert "[object Object]" not in out[key], f"{key}: {out[key]}"
    assert "CORE" in out["bSingle"] and "2026-W06" in out["bSingle"]
    assert "Partial source coverage" not in out["bSingle"]
    if brief_single["finding_summaries"]:
        assert "No open findings" not in out["bSingle"]
        assert out["evCalls"] == len(brief_single["finding_summaries"][:100])
        assert "No linked supporting records returned." not in out["eReal"] or not ev_payload["live_dereference"]
        if ev_payload["live_dereference"]:
            assert ev_payload["live_dereference"][0]["status"].lower().replace("_", " ") in out["eReal"]
    assert "OPS (only in prior)" in out["dPort"]
    assert "OPS (only in prior)" in out["dSynth"]
    assert "CORE-1" in out["dSynth"] and "Blocked" in out["dSynth"]
    assert "PR-7" in out["dSynth"] and "source unavailable" in out["dSynth"]
    assert out["tags"] == {
        "blocked": "Blocked",
        "overdue": "Past due",
        "stalled": "Stuck",
        "xb1": "Mismatch",
        "xb2": "Mismatch",
        "xb3": "Note",
        "insuff": "Unverified",
        "arr": "Blocked",
        "combo": "Past due",
    }


def test_shared_renderer_links_freshness_observational_and_safe_fallback() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")

    # Syntax-check updated JS bundles
    for js_code in (APP_JS, _MCP_APP_SCRIPT_COMMON):
        chk = subprocess.run([node, "--check"], input=js_code, text=True, capture_output=True, check=False, timeout=10)
        assert chk.returncode == 0, chk.stderr

    assert "Re-verify fresh" in APP_JS
    assert "Include post-resolution notes" in APP_JS

    driver = (
        "function mkNode(tag) {\n"
        "  return {tag, attrs:{}, children:[], firstChild:null, text:'', className:'', handlers:{},\n"
        "    setAttribute(k,v){this.attrs[k]=v;},\n"
        "    addEventListener(ev,fn){this.handlers[ev]=fn;},\n"
        "    appendChild(c){this.children.push(c); this.firstChild=this.children[0]||null;},\n"
        "    removeChild(c){this.children=this.children.filter(x=>x!==c); this.firstChild=this.children[0]||null;}\n"
        "  };\n"
        "}\n"
        "const listeners = [];\n"
        "const window = { parent: {}, addEventListener(t, fn){ listeners.push(fn); } };\n"
        "window.parent.postMessage = function(){};\n"
        "const rootNode = mkNode('div');\n"
        "const document = {\n"
        "  body: { dataset: { view: 'brief' } },\n"
        "  getElementById(){ return rootNode; },\n"
        "  createElement(t){return mkNode(t);},\n"
        "  createTextNode(t){return {text:String(t)};}\n"
        "};\n"
        "function collectAnchors(n, out){ if(!n) return; if(n.tag==='a' && n.attrs.href) out.push({href:n.attrs.href, rel:n.attrs.rel, target:n.attrs.target}); for(const c of (n.children||[])) collectAnchors(c, out); }\n"
        "function dump(n){ if(!n) return ''; if(typeof n.text==='string' && !n.children) return n.text; return (n.children||[]).map(dump).join(' '); }\n"
        + _SHARED_RENDER_JS
        + "\n"
        "const bRoot = mkNode('div');\n"
        "renderBriefContent(bRoot, {\n"
        "  review: {label:'2020-W35', project_key:'WINDUP', source_cutoff_at:'2020-08-31T00:00:00Z'},\n"
        "  freshness: {source_cutoff_at:'2020-08-31T00:00:00Z', verified_at:'2026-12-17T10:00:00Z', served_from_cache:true},\n"
        "  observational_summary: {omitted_by_default:true, total_omitted:59, counts_by_rule:{'ORBIT-XB-03':59}},\n"
        "  finding_summaries: [\n"
        "    {finding_id:'f1', rule:'ORBIT-XB-02', subject:'WINDUP-2705', one_line_summary:'PR merged while open', source_url:'https://issues.redhat.com/browse/WINDUP-2705', related_urls:[{label:'PR #68', url:'https://github.com/windup/windup/pull/68'}]},\n"
        "    {finding_id:'f2', rule:'STALLED_WORK', subject:'WINDUP-2706', one_line_summary:'Unsafe link test', source_url:'http://insecure.example.com/browse/1', related_urls:[{label:'bad', url:'javascript:alert(1)'}]}\n"
        "  ]\n"
        "}, {});\n"
        "const bLinks = []; collectAnchors(bRoot, bLinks);\n"
        "const dRoot = mkNode('div');\n"
        "renderDiffContent(dRoot, {\n"
        "  project_key:'WINDUP', prior_review_label:'2020-W34', current_review_label:'2020-W35',\n"
        "  freshness: {source_cutoff_at:'2020-08-31T00:00:00Z', verified_at:'2026-12-17T10:01:00Z', served_from_cache:false},\n"
        "  observational_summary: {omitted_by_default:true, total_omitted:12, counts_by_rule:{'ORBIT-XB-03':12}},\n"
        "  persisting_findings: [{subject:'WINDUP-2705', rules:['ORBIT-XB-02'], source_url:'https://issues.redhat.com/browse/WINDUP-2705', related_urls:[{label:'PR #68', url:'https://github.com/windup/windup/pull/68'}]}]\n"
        "}, {});\n"
        "const dLinks = []; collectAnchors(dRoot, dLinks);\n"
        "const eRoot = mkNode('div');\n"
        "renderEvidenceContent(eRoot, {\n"
        "  finding: {subject_key:'WINDUP-2705', rule_id:'ORBIT-XB-02', source_url:'https://issues.redhat.com/browse/WINDUP-2705'},\n"
        "  live_dereference: [{record_locator:'pr:windup/windup#68', status:'RESOLVED', source_url:'https://github.com/windup/windup/pull/68', source_field_paths:['pull_requests[0].state','pull_requests[0].merged']}],\n"
        "  freshness: {source_cutoff_at:'2020-08-31T00:00:00Z', verified_at:'2026-12-17T10:01:00Z', served_from_cache:false}\n"
        "}, {skipHeading:true});\n"
        "const eLinks = []; collectAnchors(eRoot, eLinks);\n"
        "const internalLink = el('a', {href: '/app/login'}, 'Sign in');\n"
        + "\n"
        "console.log(JSON.stringify({\n"
        "  bText: dump(bRoot), bLinks, dText: dump(dRoot), dLinks, eText: dump(eRoot), eLinks,\n"
        "  internalHref: internalLink.attrs.href\n"
        "}));\n"
    )
    res = subprocess.run([node, "-e", driver], text=True, capture_output=True, check=False, timeout=10)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    assert out["internalHref"] == "/app/login"
    assert {x["href"] for x in out["bLinks"]} == {
        "https://issues.redhat.com/browse/WINDUP-2705",
        "https://github.com/windup/windup/pull/68",
    }
    assert len(out["bLinks"]) == 2
    assert all(x["target"] == "_blank" and x["rel"] == "noopener noreferrer" for x in out["bLinks"])
    assert "Data as of 2020-08-31T00:00:00Z" in out["bText"] and "(cached)" in out["bText"]
    assert "59 post-resolution timing note(s) rolled up (pass include_observational=true to expand)." in out["bText"]
    assert [x["href"] for x in out["dLinks"]] == [
        "https://issues.redhat.com/browse/WINDUP-2705",
        "https://github.com/windup/windup/pull/68",
    ]
    assert "Verified 2026-12-17T10:01:00Z (fresh)" in out["dText"]
    assert "12 post-resolution timing note(s) rolled up" in out["dText"]
    assert [x["href"] for x in out["eLinks"]] == [
        "https://issues.redhat.com/browse/WINDUP-2705",
        "https://github.com/windup/windup/pull/68",
    ]
    assert "pull_requests[0].state, pull_requests[0].merged" in out["eText"]

    # Verify SEP-1865 ui:// host bridge gracefully falls back when content[0].text is plain text
    bridge_driver = (
        "function mkNode(tag){return{tag,attrs:{},children:[],firstChild:null,text:'',className:'',handlers:{},setAttribute(k,v){this.attrs[k]=v;},addEventListener(){},appendChild(c){this.children.push(c);this.firstChild=this.children[0]||null;},removeChild(c){this.children=this.children.filter(x=>x!==c);}};}\n"
        "const listeners=[];\n"
        "const window={parent:{postMessage(){}},addEventListener(t,fn){if(t==='message')listeners.push(fn);}};\n"
        "const rootNode=mkNode('div');\n"
        "const document={body:{dataset:{view:'brief'}},getElementById(){return rootNode;},createElement(t){return mkNode(t);},createTextNode(t){return{text:String(t)};}};\n"
        "function dump(n){if(!n)return'';if(typeof n.text==='string'&&!n.children)return n.text;return(n.children||[]).map(dump).join(' ');}\n"
        + _MCP_APP_SCRIPT_COMMON
        + "\nlisteners[0]({source:window.parent,data:{jsonrpc:'2.0',method:'ui/notifications/tool-result',params:{content:[{type:'text',text:'ORBIT get_review_summary (CORE · 2026-W06)'}]}}});\n"
        "console.log(dump(rootNode));\n"
    )
    res2 = subprocess.run([node, "-e", bridge_driver], text=True, capture_output=True, check=False, timeout=10)
    assert res2.returncode == 0, res2.stderr
    assert "Tool returned an unreadable payload." in res2.stdout
