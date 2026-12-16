"""Stage 4C Dual-Surface Deterministic UI: shared HTML/CSP helper, MCP Apps ui:// cards, and /app."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any

MCP_APP_MIME_TYPE = "text/html;profile=mcp-app"
MCP_UI_EXTENSION_ID = "io.modelcontextprotocol/ui"
MCP_UI_CSP: dict[str, list[str]] = {"connectDomains": [], "resourceDomains": []}
APP_STRICT_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
    "img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
)


def build_csp_header(*, strict_app: bool = False, form_action_extra: str | None = None) -> str:
    if strict_app:
        return APP_STRICT_CSP
    form_action = f"'self' {form_action_extra}" if form_action_extra else "'self'"
    return (
        "default-src 'none'; style-src 'unsafe-inline'; "
        f"base-uri 'none'; frame-ancestors 'none'; form-action {form_action}"
    )


def send_html_response(
    handler: Any,
    status: HTTPStatus,
    body_html: str,
    *,
    headers: dict[str, str] | None = None,
    form_action_extra: str | None = None,
    strict_app: bool = False,
    error_code: str | None = None,
) -> None:
    """Shared security-header HTML responder reused by OAuth pages and /app."""
    content = body_html.encode("utf-8")
    csp = build_csp_header(strict_app=strict_app, form_action_extra=form_action_extra)
    handler.close_connection = True
    handler._log_response(status, {"error": error_code} if error_code else None)
    handler.send_response(status)
    handler.send_header("X-Request-Id", handler.request_id)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Pragma", "no-cache")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Content-Security-Policy", csp)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(content)))
    for key, value in (headers or {}).items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(content)


_MCP_APP_CSS = (
    ":root{color-scheme:light dark;--bg:#ffffff;--fg:#111827;--muted:#4b5563;"
    "--border:#e5e7eb;--card:#f9fafb;--warn-bg:#fef3c7;--warn-fg:#92400e;"
    "--err-bg:#fee2e2;--err-fg:#991b1b;--accent:#1d4ed8}"
    "@media(prefers-color-scheme:dark){:root{--bg:#111827;--fg:#f9fafb;--muted:#9ca3af;"
    "--border:#374151;--card:#1f2937;--warn-bg:#451a03;--warn-fg:#fde68a;"
    "--err-bg:#450a0a;--err-fg:#fecaca;--accent:#60a5fa}}"
    "body{margin:0;padding:12px 14px;background:var(--bg);color:var(--fg);"
    "font:14px/1.45 system-ui,-apple-system,sans-serif}"
    "h1{font-size:16px;margin:0 0 6px}h2{font-size:13px;margin:14px 0 6px;color:var(--muted)}"
    ".banner{padding:8px 10px;border-radius:6px;margin:8px 0;font-size:13px}"
    ".warn{background:var(--warn-bg);color:var(--warn-fg)}"
    ".err{background:var(--err-bg);color:var(--err-fg)}"
    ".meta{color:var(--muted);font-size:12px;margin:6px 0}"
    ".tag{font-weight:700;margin-right:6px}"
    "table{width:100%;border-collapse:collapse;font-size:13px;margin:6px 0}"
    "th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--border);vertical-align:top}"
    "ul{margin:6px 0;padding-left:18px}li{margin:4px 0}"
    "a{color:var(--accent)}"
    ".empty{color:var(--muted);padding:10px 0}"
)

_MCP_APP_SCRIPT_COMMON = r"""
(function(){
  const KIND = document.body.dataset.view;
  const root = document.getElementById("root");
  const TAG_MAP = {
    OVERDUE_HIGH_PRIORITY: "Past due",
    BLOCKED_WORK: "Blocked",
    STALLED_WORK: "Stuck",
    CROSS_SOURCE_MISMATCH: "Mismatch",
    INSUFFICIENT_EVIDENCE: "Unverified",
    CLOSED_WITH_LATER_CODE_ACTIVITY: "Note"
  };
  function el(tag, attrs, ...children){
    const node = document.createElement(tag);
    if(attrs){
      for(const [k, v] of Object.entries(attrs)){
        if(v === null || v === undefined || v === false) continue;
        if(k === "className") node.className = String(v);
        else if(k === "href"){
          try {
            const u = new URL(String(v));
            if(u.protocol === "https:" || u.protocol === "http:"){
              node.setAttribute("href", u.toString());
              node.setAttribute("rel", "noopener noreferrer");
              node.setAttribute("target", "_blank");
            }
          } catch(_e) {}
        } else node.setAttribute(k, String(v));
      }
    }
    for(const c of children){
      if(c === null || c === undefined || c === false) continue;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return node;
  }
  function clear(){
    while(root.firstChild) root.removeChild(root.firstChild);
  }
  function tagLabel(f){
    const code = f.finding_type || f.rule_id || f.category || "";
    return TAG_MAP[code] || (f.status_label ? String(f.status_label) : "Warning");
  }
  function showBanner(cls, text){
    root.appendChild(el("div", {className: "banner " + cls, role: "status"}, text));
  }
  function renderWarnings(d){
    if(d.scope_warning) showBanner("warn", String(d.scope_warning));
    if(Array.isArray(d.omitted_projects) && d.omitted_projects.length){
      showBanner("warn", "Omitted projects: " + d.omitted_projects.join(", "));
    }
    const cov = d.source_coverage || {};
    const gaps = [];
    for(const k of ["jira_status", "github_status"]){
      if(cov[k] && cov[k] !== "COMPLETE") gaps.push(k.replace("_status", "") + ": " + String(cov[k]).toLowerCase());
    }
    if(gaps.length) showBanner("warn", "Partial source coverage (" + gaps.join("; ") + ").");
    const tr = d.truncation || {};
    if(tr.any_truncated) showBanner("warn", "Results were shortened to fit display limits.");
    if(typeof d.unreadable_snapshot_count === "number" && d.unreadable_snapshot_count > 0){
      showBanner("warn", String(d.unreadable_snapshot_count) + " snapshot(s) could not be read.");
    }
  }
  function renderBrief(d){
    const scope = (Array.isArray(d.projects_included) && d.projects_included.length === 1)
      ? d.projects_included[0]
      : (d.project_key || "Portfolio");
    const label = d.review_label || (d.review && d.review.review_label) || "Latest review";
    root.appendChild(el("h1", null, scope + " \u00b7 " + label));
    renderWarnings(d);
    const findings = Array.isArray(d.findings) ? d.findings : [];
    const comms = Array.isArray(d.commitments) ? d.commitments : [];
    const lead = findings.length
      ? String(findings.length) + " attention item(s) and " + String(comms.length) + " commitment(s) in this review."
      : "No open findings in this review.";
    root.appendChild(el("p", null, el("strong", null, "Bottom line: "), lead));
    if(findings.length === 1){
      const f = findings[0];
      const item = el("li", null, el("span", {className: "tag"}, tagLabel(f)), f.title || f.summary || f.finding_id || "Item");
      root.appendChild(el("h2", null, "Attention needed"));
      root.appendChild(el("ul", null, item));
    } else if(findings.length > 1){
      root.appendChild(el("h2", null, "Attention needed"));
      const tbody = el("tbody", null);
      for(const f of findings.slice(0, 50)){
        const row = el("tr", null,
          el("td", null, el("strong", null, tagLabel(f))),
          el("td", null, f.title || f.summary || f.finding_id || "Item"),
          el("td", null, f.owner || f.assignee || ""),
          el("td", null, f.days_stuck !== undefined && f.days_stuck !== null ? String(f.days_stuck) + "d" : "")
        );
        tbody.appendChild(row);
      }
      root.appendChild(el("table", null,
        el("thead", null, el("tr", null, el("th", null, "Status"), el("th", null, "Item"), el("th", null, "Owner"), el("th", null, "Age"))),
        tbody
      ));
    } else {
      root.appendChild(el("p", {className: "empty"}, "No open findings in this review."));
    }
    const cutoff = (d.source_coverage && d.source_coverage.source_cutoff_at) || (d.review && d.review.source_cutoff_at) || "";
    if(cutoff) root.appendChild(el("p", {className: "meta"}, "Snapshot cutoff: " + cutoff + " (chat, email, and CI/CD outside Jira/GitHub are not included)."));
  }
  function renderDiff(d){
    const scope = d.project_key || "Portfolio";
    const span = (d.prior_review_label || "prior") + " \u2192 " + (d.current_review_label || "current");
    root.appendChild(el("h1", null, scope + " \u00b7 " + span));
    renderWarnings(d);
    const groups = [
      ["New items", d.new_findings || d.newly_appeared_findings],
      ["Still open", d.persisting_findings],
      ["Resolved", d.resolved_findings],
      ["Unverified", d.unable_to_reassess_findings]
    ];
    let any = false;
    for(const [title, list] of groups){
      if(!Array.isArray(list) || !list.length) continue;
      any = true;
      root.appendChild(el("h2", null, title + " (" + String(list.length) + ")"));
      const ul = el("ul", null);
      for(const f of list.slice(0, 50)){
        ul.appendChild(el("li", null, el("span", {className: "tag"}, title === "Resolved" ? "Resolved" : (title === "Unverified" ? "Unverified" : tagLabel(f))), f.title || f.summary || f.finding_id || String(f)));
      }
      root.appendChild(ul);
    }
    if(!any) root.appendChild(el("p", {className: "empty"}, "No finding changes between these reviews."));
  }
  function renderEvidence(d){
    const title = d.title || d.summary || d.finding_id || "Evidence";
    root.appendChild(el("h1", null, title));
    renderWarnings(d);
    if(d.explanation || d.plain_summary){
      root.appendChild(el("p", null, String(d.explanation || d.plain_summary)));
    }
    const items = Array.isArray(d.evidence) ? d.evidence : (Array.isArray(d.records) ? d.records : []);
    if(items.length){
      root.appendChild(el("h2", null, "Supporting records"));
      const ul = el("ul", null);
      for(const rec of items.slice(0, 50)){
        const label = rec.label || rec.record_locator || rec.summary || rec.entity_id || "Record";
        const url = rec.source_url || rec.url;
        const status = rec.resolution_status ? " (" + String(rec.resolution_status).toLowerCase() + ")" : "";
        ul.appendChild(el("li", null, url ? el("a", {href: url}, label) : el("span", null, label), status));
      }
      root.appendChild(ul);
    } else {
      root.appendChild(el("p", {className: "empty"}, "No linked supporting records returned."));
    }
  }
  function renderPayload(payload){
    clear();
    if(!payload || typeof payload !== "object"){
      showBanner("err", "Tool returned an unreadable payload.");
      return;
    }
    if(payload.ok === false){
      const msg = (payload.error && payload.error.message) ? String(payload.error.message) : "Unable to load review data.";
      showBanner("err", msg);
      return;
    }
    const data = payload.data && typeof payload.data === "object" ? payload.data : payload;
    if(KIND === "diff") renderDiff(data);
    else if(KIND === "evidence") renderEvidence(data);
    else renderBrief(data);
  }
  function extractPayload(params){
    if(!params || typeof params !== "object") return null;
    if(params.structuredContent && typeof params.structuredContent === "object") return params.structuredContent;
    if(Array.isArray(params.content) && params.content[0] && typeof params.content[0].text === "string"){
      try { return JSON.parse(params.content[0].text); } catch(_e) { return null; }
    }
    return null;
  }
  window.addEventListener("message", function(event){
    if(event.source !== window.parent) return;
    const msg = event.data;
    if(!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;
    if(msg.method === "ui/notifications/tool-result"){
      renderPayload(extractPayload(msg.params));
    }
  });
  try {
    if(window.parent && window.parent !== window){
      window.parent.postMessage({
        jsonrpc: "2.0",
        id: 1,
        method: "ui/initialize",
        params: {
          protocolVersion: "2026-01-26",
          appInfo: {name: "orbit-ui", version: "0.2.0"},
          appCapabilities: {}
        }
      }, "*");
    }
  } catch(_e) {}
})();
"""


def _build_mcp_app_html(view: str, title: str) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{title}</title><style>{_MCP_APP_CSS}</style></head>"
        f"<body data-view='{view}'><main id='root' aria-live='polite'>"
        "<p class='empty'>Waiting for review data from host...</p></main>"
        f"<script>{_MCP_APP_SCRIPT_COMMON}</script></body></html>"
    )


MCP_UI_RESOURCES: tuple[dict[str, Any], ...] = (
    {
        "uri": "ui://orbit/brief",
        "name": "orbit-brief-card",
        "title": "ORBIT Review Brief Card",
        "description": "Read-only executive brief card for get_review_summary.",
        "mimeType": MCP_APP_MIME_TYPE,
        "_meta": {"ui": {"csp": MCP_UI_CSP}},
    },
    {
        "uri": "ui://orbit/diff",
        "name": "orbit-diff-card",
        "title": "ORBIT Period Diff Card",
        "description": "Read-only period comparison card for compare_review_periods.",
        "mimeType": MCP_APP_MIME_TYPE,
        "_meta": {"ui": {"csp": MCP_UI_CSP}},
    },
    {
        "uri": "ui://orbit/evidence",
        "name": "orbit-evidence-card",
        "title": "ORBIT Finding Evidence Card",
        "description": "Read-only provenance card for get_finding_evidence.",
        "mimeType": MCP_APP_MIME_TYPE,
        "_meta": {"ui": {"csp": MCP_UI_CSP}},
    },
)

_MCP_UI_HTML_BY_URI: dict[str, str] = {
    "ui://orbit/brief": _build_mcp_app_html("brief", "ORBIT Brief"),
    "ui://orbit/diff": _build_mcp_app_html("diff", "ORBIT Period Diff"),
    "ui://orbit/evidence": _build_mcp_app_html("evidence", "ORBIT Evidence"),
}


TOOL_UI_RESOURCE_URIS: dict[str, str] = {
    "get_review_summary": "ui://orbit/brief",
    "compare_review_periods": "ui://orbit/diff",
    "get_finding_evidence": "ui://orbit/evidence",
}


def attach_tool_ui_meta(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach SEP-1865 _meta.ui.resourceUri to tool descriptors without mutating TOOL_SCHEMAS."""
    enriched: list[dict[str, Any]] = []
    for schema in schemas:
        uri = TOOL_UI_RESOURCE_URIS.get(schema["name"])
        if uri is None:
            enriched.append(schema)
        else:
            existing_meta = schema.get("_meta")
            meta = dict(existing_meta) if isinstance(existing_meta, dict) else {}
            meta["ui"] = {"resourceUri": uri}
            enriched.append({**schema, "_meta": meta})
    return enriched


def list_mcp_ui_resources() -> list[dict[str, Any]]:
    return [
        {**entry, "_meta": {"ui": {"csp": {"connectDomains": [], "resourceDomains": []}}}}
        for entry in MCP_UI_RESOURCES
    ]


def read_mcp_ui_resource(uri: str) -> dict[str, Any] | None:
    html = _MCP_UI_HTML_BY_URI.get(uri)
    if html is None:
        return None
    return {
        "uri": uri,
        "mimeType": MCP_APP_MIME_TYPE,
        "text": html,
        "_meta": {"ui": {"csp": {"connectDomains": [], "resourceDomains": []}}},
    }
