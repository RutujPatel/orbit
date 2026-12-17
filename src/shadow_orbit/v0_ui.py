"""Stage 4C Dual-Surface Deterministic UI: shared HTML/CSP helper, MCP Apps ui:// cards, and /app."""

from __future__ import annotations

import hmac
import html
from http import HTTPStatus
from typing import Any
from urllib.parse import parse_qs, unquote

from shadow_orbit.v0_auth import (
    AuthIntegrityError,
    AuthValidationError,
    validate_principal_id,
)
from shadow_orbit.v0_oauth import OAuthIssuer
from shadow_orbit.v0_tools import OrbitV0Toolkit, _is_portfolio_project_key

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


def _send_security_headers(
    handler: Any,
    status: HTTPStatus,
    csp: str,
    *,
    error_code: str | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    handler.close_connection = True
    handler._log_response(status, {"error": error_code} if error_code else None)
    handler.send_response(status)
    handler.send_header("X-Request-Id", handler.request_id)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Pragma", "no-cache")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("X-Frame-Options", "DENY")
    handler.send_header("Referrer-Policy", "same-origin")
    handler.send_header("Content-Security-Policy", csp)
    for key, value in (headers or {}).items():
        handler.send_header(key, value)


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
    merged = {
        "Content-Type": "text/html; charset=utf-8",
        "Content-Length": str(len(content)),
        **(headers or {}),
    }
    _send_security_headers(handler, status, csp, error_code=error_code, headers=merged)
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

_SHARED_RENDER_JS = r"""
  const TAG_MAP = {
    OVERDUE_HIGH_PRIORITY: "Past due",
    BLOCKED_HIGH_PRIORITY: "Blocked",
    STALLED_WORK: "Stuck",
    "ORBIT-XB-01": "Mismatch",
    "ORBIT-XB-02": "Mismatch",
    "ORBIT-XB-03": "Note",
    INSUFFICIENT_EVIDENCE: "Unverified"
  };
  function isSafeExternalUrl(raw){
    if(typeof raw !== "string" || !raw) return false;
    try {
      const u = new URL(raw);
      return u.protocol === "https:";
    } catch(_e) {
      return false;
    }
  }
  function el(tag, attrs, ...children){
    const node = document.createElement(tag);
    if(attrs){
      for(const [k, v] of Object.entries(attrs)){
        if(v === null || v === undefined || v === false) continue;
        if(k === "className") node.className = String(v);
        else if(k === "checked") node.checked = Boolean(v);
        else if(k === "disabled") node.disabled = Boolean(v);
        else if(k === "value") node.value = String(v);
        else if(k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
        else if(k === "href"){
          const rawHref = String(v);
          if(rawHref.startsWith("/app/") || rawHref === "/app"){
            node.setAttribute("href", rawHref);
          } else if(isSafeExternalUrl(rawHref)){
            node.setAttribute("href", new URL(rawHref).toString());
            node.setAttribute("rel", "noopener noreferrer");
            node.setAttribute("target", "_blank");
          }
        } else node.setAttribute(k, String(v));
      }
    }
    for(const c of children){
      if(c === null || c === undefined || c === false) continue;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return node;
  }
  function appendSafeRelatedLinks(parent, relatedUrls){
    if(!Array.isArray(relatedUrls) || !relatedUrls.length) return;
    const links = relatedUrls.filter(function(r){ return r && isSafeExternalUrl(r.url); }).slice(0, 6);
    if(!links.length) return;
    parent.appendChild(document.createTextNode(" ("));
    links.forEach(function(r, idx){
      if(idx > 0) parent.appendChild(document.createTextNode(", "));
      const lbl = String(r.label || r.url);
      parent.appendChild(el("a", {href: r.url}, lbl));
    });
    parent.appendChild(document.createTextNode(")"));
  }
  function makeSubjectNode(text, sourceUrl){
    const s = String(text || "");
    return isSafeExternalUrl(sourceUrl) ? el("a", {href: sourceUrl}, s) : el("span", null, s);
  }
  function renderFreshnessFooter(target, d, o){
    const fresh = (d.freshness && typeof d.freshness === "object") ? d.freshness : {};
    const cutoff = fresh.source_cutoff_at || (d.source_coverage && d.source_coverage.source_cutoff_at) || (d.review && d.review.source_cutoff_at) || "";
    const ver = fresh.verified_at || "";
    const cacheWord = (typeof fresh.served_from_cache === "boolean") ? (fresh.served_from_cache ? "cached" : "fresh") : "";
    if(cutoff || ver){
      const parts = ["Data as of " + (cutoff || "unknown")];
      if(ver) parts.push("Verified " + ver + (cacheWord ? " (" + cacheWord + ")" : ""));
      parts.push("Jira & GitHub only (excludes chat, email, meetings, CI/CD).");
      target.appendChild(el("p", {className: o.metaClass || "meta"}, parts.join(" \u00b7 ")));
    }
  }
  function renderObservationalSummary(target, d, o){
    const obs = d.observational_summary;
    if(obs && typeof obs === "object" && obs.omitted_by_default){
      const cnt = typeof obs.total_omitted === "number" ? obs.total_omitted : 0;
      const hint = (o && o.hasObservationalToggle)
        ? "use toggle to expand"
        : "pass include_observational=true to expand";
      target.appendChild(el("p", {className: o.metaClass || "meta"}, String(cnt) + " post-resolution timing note(s) rolled up (" + hint + ")."));
    }
  }
  function clear(node){
    while(node.firstChild) node.removeChild(node.firstChild);
  }
  function tagLabel(f){
    if(!f || typeof f !== "object") return "Warning";
    if(f.sufficiency === "INSUFFICIENT_EVIDENCE") return TAG_MAP.INSUFFICIENT_EVIDENCE;
    const cands = [];
    if(typeof f.rule === "string" && f.rule){
      for(const part of f.rule.split(",")) cands.push(part.trim());
    }
    if(typeof f.rule_id === "string" && f.rule_id) cands.push(f.rule_id.trim());
    if(Array.isArray(f.rules)){
      for(const r of f.rules) if(typeof r === "string") cands.push(r.trim());
    }
    if(Array.isArray(f.rule_keys)){
      for(const r of f.rule_keys) if(typeof r === "string") cands.push(r.trim());
    }
    for(const code of cands){
      if(TAG_MAP[code]) return TAG_MAP[code];
    }
    return "Warning";
  }
  function formatOmittedProject(item){
    if(item && typeof item === "object"){
      const pk = item.project_key ? String(item.project_key) : "Unknown";
      const reason = item.reason ? " (" + String(item.reason).replace(/_/g, " ") + ")" : "";
      return pk + reason;
    }
    return String(item);
  }
  function coverageLabel(val){
    const s = String(val || "").toUpperCase();
    if(s === "PARTIAL") return "partial";
    if(s === "UNAVAILABLE") return "unavailable";
    if(s === "NOT_REQUESTED") return "not requested";
    if(s === "EMPTY") return "no records observed";
    return String(val || "").toLowerCase().replace(/_/g, " ");
  }
  function renderWarnings(target, d, opts){
    if(d.scope_warning) target.appendChild(el("div", {className: "banner warn", role: "status"}, String(d.scope_warning)));
    if(Array.isArray(d.omitted_projects) && d.omitted_projects.length){
      target.appendChild(el("div", {className: "banner warn", role: "status"}, "Omitted projects: " + d.omitted_projects.map(formatOmittedProject).join(", ")));
    }
    const cov = d.source_coverage || {};
    const gaps = [];
    for(const [k, label] of [["jira_status", "Jira"], ["github_status", "GitHub"]]){
      if(cov[k] && String(cov[k]).toUpperCase() !== "OBSERVED"){
        gaps.push(label + ": " + coverageLabel(cov[k]));
      }
    }
    if(gaps.length){
      target.appendChild(el("div", {className: "banner warn", role: "status"}, "Partial source coverage (" + gaps.join("; ") + ")."));
    }
    if(typeof d.post_cutoff_excluded_count === "number" && d.post_cutoff_excluded_count > 0 && d.post_cutoff_excluded_note){
      target.appendChild(el("div", {className: "banner warn", role: "status"}, String(d.post_cutoff_excluded_note)));
    }
    if(d.truncation && d.truncation.any_truncated){
      target.appendChild(el("div", {className: "banner warn", role: "status"}, "Results were shortened to fit display limits."));
    }
    const unreadable = (opts && typeof opts.unreadableCount === "number")
      ? opts.unreadableCount
      : ((typeof d.unreadable_snapshot_count === "number") ? d.unreadable_snapshot_count : 0);
    if(unreadable > 0){
      target.appendChild(el("div", {className: "banner warn", role: "status"}, String(unreadable) + " snapshot(s) could not be read."));
    }
  }
  function resolveBriefScope(d, opts){
    if(Array.isArray(d.projects_included)){
      if(d.projects_included.length === 1) return String(d.projects_included[0]);
      if(d.projects_included.length > 1) return (opts && opts.scopeFallback) || "Portfolio";
    }
    if(d.review && d.review.project_key) return String(d.review.project_key);
    return (opts && opts.scopeFallback) || (d.project_key ? String(d.project_key) : "Portfolio");
  }
  function resolveBriefLabel(d){
    if(d.review && d.review.label) return String(d.review.label);
    return d.review_label ? String(d.review_label) : "Latest review";
  }
  function renderBriefContent(target, d, opts){
    const o = opts || {};
    const isMulti = Array.isArray(d.projects_included) && d.projects_included.length > 1;
    const singleProj = (Array.isArray(d.projects_included) && d.projects_included.length === 1)
      ? String(d.projects_included[0])
      : ((d.review && d.review.project_key) ? String(d.review.project_key) : "");
    const label = resolveBriefLabel(d);
    target.appendChild(el("h1", null, resolveBriefScope(d, o) + " \u00b7 " + label));
    renderWarnings(target, d, o);
    const findings = Array.isArray(d.finding_summaries) ? d.finding_summaries : [];
    const comms = Array.isArray(d.commitments) ? d.commitments : [];
    let lead;
    if(findings.length){
      lead = String(findings.length) + " attention item(s)" + (comms.length ? " and " + String(comms.length) + " commitment(s)" : "") + " in this review.";
    } else if(comms.length){
      lead = "No open findings; " + String(comms.length) + " commitment(s) tracked.";
    } else {
      lead = "No open findings in this review.";
    }
    target.appendChild(el("p", null, el("strong", null, "Bottom line: "), lead));
    if(findings.length === 1){
      const f = findings[0];
      const pk = f.project_key || singleProj;
      const fid = f.finding_id || "";
      const subj = f.subject || fid || "Item";
      const summary = f.one_line_summary || "";
      const evBtn = (o.onEvidence && pk && fid && label)
        ? el("button", {type: "button", onClick: function(){ o.onEvidence(pk, label, fid); }}, "Evidence")
        : null;
      const li = el("li", null, el("span", {className: "tag"}, tagLabel(f)), " ", makeSubjectNode(subj, f.source_url));
      if(summary && summary !== subj) li.appendChild(document.createTextNode(" \u2014 " + summary));
      appendSafeRelatedLinks(li, f.related_urls);
      if(isMulti && pk) li.appendChild(document.createTextNode(" (" + pk + ")"));
      if(f.disposition) li.appendChild(document.createTextNode(" [" + String(f.disposition).toLowerCase() + "]"));
      if(evBtn) li.appendChild(el("span", null, " ", evBtn));
      target.appendChild(el("h2", null, "Attention needed"));
      target.appendChild(el("ul", null, li));
    } else if(findings.length > 1){
      const showDisp = findings.some(function(f){ return Boolean(f && f.disposition); });
      const showProjOrSubj = isMulti || findings.some(function(f){ return Boolean(f && f.subject); });
      const showDetails = Boolean(o.onEvidence) || showDisp;
      const headRow = el("tr", null, el("th", null, "Status"), el("th", null, "Item"));
      if(showProjOrSubj) headRow.appendChild(el("th", null, isMulti ? "Project" : "Subject"));
      if(showDetails) headRow.appendChild(el("th", null, o.onEvidence ? "Details" : "Disposition"));
      const tbody = el("tbody", null);
      for(const f of findings.slice(0, 100)){
        const pk = f.project_key || singleProj;
        const fid = f.finding_id || "";
        const subj = f.subject || fid || "Item";
        const itemCell = el("td", null);
        if(isMulti && f.subject){
          itemCell.appendChild(makeSubjectNode(f.subject, f.source_url));
          if(f.one_line_summary) itemCell.appendChild(document.createTextNode(" \u2014 " + f.one_line_summary));
        } else {
          itemCell.appendChild(document.createTextNode(f.one_line_summary || subj));
        }
        appendSafeRelatedLinks(itemCell, f.related_urls);
        const tr = el("tr", null, el("td", null, el("span", {className: "tag"}, tagLabel(f))), itemCell);
        if(showProjOrSubj){
          const secondCell = el("td", null);
          if(isMulti) secondCell.appendChild(document.createTextNode(pk || ""));
          else secondCell.appendChild(makeSubjectNode(subj, f.source_url));
          tr.appendChild(secondCell);
        }
        if(showDetails){
          const cell = el("td", null);
          if(f.disposition) cell.appendChild(el("span", {className: o.onEvidence ? "muted" : ""}, String(f.disposition).toLowerCase() + (o.onEvidence ? " " : "")));
          if(o.onEvidence && pk && fid && label){
            cell.appendChild(el("button", {type: "button", onClick: function(){ o.onEvidence(pk, label, fid); }}, "Evidence"));
          }
          tr.appendChild(cell);
        }
        tbody.appendChild(tr);
      }
      target.appendChild(el("h2", null, "Attention needed"));
      const tbl = el("table", null, el("thead", null, headRow), tbody);
      target.appendChild(o.wrapTable ? el("div", {className: "table-wrap"}, tbl) : tbl);
    } else {
      target.appendChild(el("p", {className: o.emptyClass || "empty"}, "No open findings in this review."));
    }
    renderObservationalSummary(target, d, o);
    renderFreshnessFooter(target, d, o);
  }
  function appendDiffItemContent(li, f, isMulti){
    if(!f || typeof f !== "object"){
      li.appendChild(document.createTextNode(String(f)));
      return;
    }
    if(isMulti && f.project_key) li.appendChild(document.createTextNode(String(f.project_key) + " \u00b7 "));
    const fid = f.current_finding_id || f.prior_finding_id || f.finding_id || "";
    const subj = f.subject || fid || "Item";
    li.appendChild(makeSubjectNode(subj, f.source_url));
    if(f.reason) li.appendChild(document.createTextNode(" \u2014 " + String(f.reason).replace(/_/g, " ")));
    const disp = f.current_disposition || f.prior_disposition;
    if(disp) li.appendChild(document.createTextNode(" (" + String(disp).toLowerCase() + ")"));
    appendSafeRelatedLinks(li, f.related_urls);
  }
  function renderDiffContent(target, d, opts){
    const o = opts || {};
    const isMulti = Array.isArray(d.projects_included) && d.projects_included.length > 1;
    const scope = resolveBriefScope(d, o);
    const span = (d.prior_review_label || "prior") + " \u2192 " + (d.current_review_label || "current");
    if(!o.skipHeading) target.appendChild(el("h1", null, scope + " \u00b7 " + span));
    renderWarnings(target, d, o);
    const groups = [
      ["New items", d.newly_appeared_findings],
      ["Still open", d.persisting_findings],
      ["Resolved", d.resolved_findings],
      ["Unverified", d.unable_to_reassess_findings]
    ];
    let any = false;
    for(const [title, list] of groups){
      if(!Array.isArray(list) || !list.length) continue;
      any = true;
      target.appendChild(el("h2", null, title + " (" + String(list.length) + ")"));
      const ul = el("ul", null);
      for(const f of list.slice(0, 50)){
        const badge = title === "Resolved" ? "Resolved" : (title === "Unverified" ? "Unverified" : tagLabel(f));
        const li = el("li", null, el("span", {className: "tag"}, badge), " ");
        appendDiffItemContent(li, f, isMulti);
        ul.appendChild(li);
      }
      target.appendChild(ul);
    }
    const cprog = Array.isArray(d.commitment_progression) ? d.commitment_progression : [];
    if(cprog.length){
      any = true;
      target.appendChild(el("h2", null, "Commitments (" + String(cprog.length) + ")"));
      const ul = el("ul", null);
      for(const c of cprog.slice(0, 50)){
        const label = (isMulti && c.project_key ? String(c.project_key) + " \u00b7 " : "") + (c.summary || c.external_key || "Commitment");
        const statusStr = (c.prior_status || "new") + " \u2192 " + (c.current_status || "removed");
        ul.appendChild(el("li", null, el("span", {className: "tag"}, c.overdue_in_current ? "Past due" : "Open"), " ", label + " (" + statusStr + ")"));
      }
      target.appendChild(ul);
    }
    if(!any){
      target.appendChild(el("p", {className: o.emptyClass || "empty"}, "No finding changes between these reviews."));
    }
    renderObservationalSummary(target, d, o);
    renderFreshnessFooter(target, d, o);
  }
  function renderEvidenceContent(target, d, opts){
    const o = opts || {};
    const f = (d.finding && typeof d.finding === "object") ? d.finding : d;
    const title = f.subject_key || (f.subject_ref && f.subject_ref.entity_id) || f.finding_id || d.finding_id || "Evidence";
    const summary = f.condition_summary || f.deterministic_explanation || d.explanation || "";
    if(!o.skipHeading) target.appendChild(el("h1", null, makeSubjectNode(title, f.source_url)));
    renderWarnings(target, d, o);
    const intro = el("p", null, el("span", {className: "tag"}, tagLabel(f)), " ");
    if(o.skipHeading && isSafeExternalUrl(f.source_url)){
      intro.appendChild(el("a", {href: f.source_url}, String(title)));
      if(summary && summary !== title) intro.appendChild(document.createTextNode(" \u2014 " + String(summary)));
    } else {
      intro.appendChild(document.createTextNode(summary ? String(summary) : String(title)));
    }
    appendSafeRelatedLinks(intro, f.related_urls);
    target.appendChild(intro);
    const items = Array.isArray(d.live_dereference) ? d.live_dereference : [];
    if(items.length){
      target.appendChild(el("h2", null, "Supporting records"));
      const ul = el("ul", null);
      for(const rec of items.slice(0, 50)){
        const base = rec.record_locator || rec.fixture_id || "Record";
        const fp = (Array.isArray(rec.source_field_paths) && rec.source_field_paths.length)
          ? rec.source_field_paths.join(", ")
          : rec.source_field_path;
        const label = fp ? (String(base) + " (" + String(fp) + ")") : String(base);
        const status = rec.status ? " \u2014 " + String(rec.status).toLowerCase().replace(/_/g, " ") : "";
        const errNote = (rec.error_message && rec.status !== "RESOLVED") ? " (" + String(rec.error_message) + ")" : "";
        ul.appendChild(el("li", null, isSafeExternalUrl(rec.source_url) ? el("a", {href: rec.source_url}, label) : el("span", null, label), status + errNote));
      }
      target.appendChild(ul);
    } else {
      target.appendChild(el("p", {className: o.emptyClass || "empty"}, "No linked supporting records returned."));
    }
    renderFreshnessFooter(target, d, o);
  }
"""

_MCP_APP_SCRIPT_COMMON = (
    "(function(){\n"
    '  const KIND = document.body.dataset.view;\n'
    '  const root = document.getElementById("root");\n'
    + _SHARED_RENDER_JS
    + r"""
  function showBanner(cls, text){
    root.appendChild(el("div", {className: "banner " + cls, role: "status"}, text));
  }
  function renderPayload(payload){
    clear(root);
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
    if(KIND === "diff") renderDiffContent(root, data, {});
    else if(KIND === "evidence") renderEvidenceContent(root, data, {});
    else renderBriefContent(root, data, {});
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
)


def _build_mcp_app_html(view: str, title: str) -> str:
    esc_view = html.escape(view, quote=True)
    esc_title = html.escape(title, quote=True)
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{esc_title}</title><style>{_MCP_APP_CSS}</style></head>"
        f"<body data-view='{esc_view}'><main id='root' aria-live='polite'>"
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
    html_text = _MCP_UI_HTML_BY_URI.get(uri)
    if html_text is None:
        return None
    return {
        "uri": uri,
        "mimeType": MCP_APP_MIME_TYPE,
        "text": html_text,
        "_meta": {"ui": {"csp": {"connectDomains": [], "resourceDomains": []}}},
    }


APP_CSS = (
    ":root{color-scheme:light dark;--bg:#f8fafc;--surface:#ffffff;--fg:#0f172a;--muted:#475569;"
    "--border:#cbd5e1;--accent:#1d4ed8;--accent-fg:#ffffff;--warn-bg:#fef3c7;--warn-fg:#92400e;"
    "--err-bg:#fee2e2;--err-fg:#991b1b;--ok-bg:#dcfce7;--ok-fg:#166534;--chip:#e2e8f0}"
    "@media(prefers-color-scheme:dark){:root{--bg:#0f172a;--surface:#1e293b;--fg:#f1f5f9;"
    "--muted:#94a3b8;--border:#334155;--accent:#60a5fa;--accent-fg:#0f172a;--warn-bg:#451a03;"
    "--warn-fg:#fde68a;--err-bg:#450a0a;--err-fg:#fecaca;--ok-bg:#052e16;--ok-fg:#bbf7d0;--chip:#334155}}"
    "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);"
    "font:14px/1.5 system-ui,-apple-system,sans-serif}"
    "header.topbar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;"
    "padding:12px 20px;background:var(--surface);border-bottom:1px solid var(--border)}"
    ".brand{font-weight:700;font-size:15px}.user-meta{color:var(--muted);font-size:13px;display:flex;align-items:center;gap:10px}"
    "nav.tabs{display:flex;flex-wrap:wrap;gap:6px;padding:10px 20px;background:var(--surface);border-bottom:1px solid var(--border)}"
    "nav.tabs button[aria-selected='true']{background:var(--accent);color:var(--accent-fg);border-color:var(--accent)}"
    "main{max-width:1120px;margin:0 auto;padding:18px 16px}"
    ".card{background:var(--surface);border:1px solid var(--border);border-radius:10px;padding:16px;margin:12px 0}"
    ".row{display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end}.row>*{flex:1 1 180px}.row>button{flex:0 0 auto}"
    ".login-wrap{max-width:420px;margin:56px auto;padding:0 16px}"
    "label{display:block;margin-top:10px;font-weight:600;font-size:13px}"
    "label.inline{display:flex;align-items:center;gap:8px;font-weight:500}"
    "label.inline input[type='checkbox']{width:auto;margin:0}"
    "input,select,textarea{width:100%;padding:8px 10px;border:1px solid var(--border);border-radius:6px;"
    "background:var(--surface);color:var(--fg);font:inherit;margin-top:4px}"
    "textarea{min-height:76px;resize:vertical}"
    "button{cursor:pointer;padding:7px 13px;border-radius:6px;border:1px solid var(--border);"
    "background:var(--surface);color:var(--fg);font:inherit;font-weight:600;font-size:13px}"
    "button.primary{background:var(--accent);color:var(--accent-fg);border-color:var(--accent)}"
    "button.danger{color:var(--err-fg);border-color:var(--err-fg)}"
    "button:disabled{opacity:.55;cursor:not-allowed}"
    ".banner{padding:10px 12px;border-radius:8px;margin:10px 0;font-size:13px}"
    ".banner.warn{background:var(--warn-bg);color:var(--warn-fg)}"
    ".banner.err{background:var(--err-bg);color:var(--err-fg)}"
    ".banner.ok{background:var(--ok-bg);color:var(--ok-fg)}"
    ".table-wrap{overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:13px;margin:8px 0}"
    "th,td{text-align:left;padding:8px;border-bottom:1px solid var(--border);vertical-align:top}"
    "th{color:var(--muted);font-weight:600}.tag{display:inline-block;padding:2px 7px;border-radius:999px;"
    "background:var(--chip);font-weight:700;font-size:12px}.muted{color:var(--muted);font-size:12px}"
    ".actions{display:flex;flex-wrap:wrap;gap:6px}a{color:var(--accent)}"
    ".modal-backdrop{position:fixed;inset:0;background:rgba(15,23,42,.55);display:flex;"
    "align-items:center;justify-content:center;padding:16px;z-index:50}"
    ".modal{background:var(--surface);border:1px solid var(--border);border-radius:12px;"
    "max-width:560px;width:100%;max-height:88vh;overflow-y:auto;padding:18px}"
    "pre.preview{background:var(--bg);border:1px solid var(--border);border-radius:8px;padding:10px;"
    "font-size:12px;white-space:pre-wrap;word-break:break-word;margin:10px 0}"
    "code.token-box{display:block;padding:10px;border-radius:8px;background:var(--bg);"
    "border:1px solid var(--border);word-break:break-all;font-size:12px;margin:10px 0}"
    "@media(max-width:720px){header.topbar,nav.tabs{padding:10px 12px}.row>*{flex:1 1 100%}}"
)

APP_JS = (
    "(function(){\n"
    '  "use strict";\n'
    '  const csrfMeta = document.querySelector("meta[name=\'orbit-csrf\']");\n'
    '  const CSRF = csrfMeta ? csrfMeta.getAttribute("content") || "" : "";\n'
    '  const appRoot = document.getElementById("app-root");\n'
    '  const state = {\n'
    '    me: null,\n'
    '    projects: [],\n'
    '    projectKey: "ALL",\n'
    '    reviewLabel: "",\n'
    '    includeObservational: false,\n'
    '    tab: "brief",\n'
    '    auditOffset: 0,\n'
    '    flash: null\n'
    '  };\n'
    + _SHARED_RENDER_JS
    + r"""
  function randomKey(){
    if(window.crypto && typeof window.crypto.randomUUID === "function"){
      return "ui_" + window.crypto.randomUUID();
    }
    return "ui_" + String(Date.now()) + "_" + String(Math.floor(Math.random() * 1e9));
  }

  function canWrite(){
    return Boolean(state.me && state.me.role !== "viewer");
  }

  function isAdmin(){
    return Boolean(state.me && state.me.role === "org_admin");
  }

  function unreadableCountForScope(projectKey){
    if(projectKey === "ALL"){
      return state.projects.reduce(function(acc, p){
        return acc + (typeof p.unreadable_snapshot_count === "number" ? p.unreadable_snapshot_count : 0);
      }, 0);
    }
    const found = state.projects.find(function(p){ return p.project_key === projectKey; });
    return (found && typeof found.unreadable_snapshot_count === "number") ? found.unreadable_snapshot_count : 0;
  }

  function hasSeededSnapshot(projectKey){
    if(projectKey === "ALL"){
      return state.projects.some(function(p){ return typeof p.snapshot_count === "number" && p.snapshot_count > 0; });
    }
    const found = state.projects.find(function(p){ return p.project_key === projectKey; });
    return !found || found.snapshot_count !== 0;
  }

  async function api(method, url, body){
    const opts = {method: method, credentials: "same-origin", headers: {}};
    if(method !== "GET"){
      opts.headers["X-Orbit-CSRF"] = CSRF;
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body === undefined ? {} : body);
    }
    let resp;
    try {
      resp = await window.fetch(url, opts);
    } catch(_e) {
      return {ok: false, status: 0, code: "NETWORK_ERROR", message: "Unable to reach ORBIT server."};
    }
    let data = null;
    try {
      data = await resp.json();
    } catch(_e) {
      data = null;
    }
    if(resp.ok){
      return {ok: true, status: resp.status, data: data};
    }
    const errObj = data && data.error ? data.error : {};
    return {
      ok: false,
      status: resp.status,
      code: errObj.code || "HTTP_ERROR",
      message: errObj.message || ("Request failed (" + String(resp.status) + ").")
    };
  }

  function renderErrorBanner(target, res){
    if(res.status === 401){
      target.appendChild(el("div", {className: "banner err", role: "alert"},
        el("strong", null, "Session expired. "),
        "Please ",
        el("a", {href: "/app/login"}, "sign in again"),
        "."
      ));
      return;
    }
    if(res.status === 403){
      target.appendChild(el("div", {className: "banner err", role: "alert"},
        el("strong", null, "Access denied: "),
        res.message
      ));
      return;
    }
    target.appendChild(el("div", {className: "banner err", role: "alert"}, res.message));
  }

  function openModal(title, bodyBuilder, onClose){
    const backdrop = el("div", {className: "modal-backdrop", role: "dialog", "aria-modal": "true"});
    let closed = false;
    function close(){
      if(closed) return;
      closed = true;
      if(backdrop.parentNode) backdrop.parentNode.removeChild(backdrop);
      if(typeof onClose === "function") onClose();
    }
    const card = el("div", {className: "modal"}, el("h2", null, title));
    bodyBuilder(card, close);
    backdrop.appendChild(card);
    backdrop.addEventListener("click", function(ev){ if(ev.target === backdrop) close(); });
    document.body.appendChild(backdrop);
    return close;
  }

  function openConfirmWriteModal(title, method, url, basePayload, onSuccess){
    const idemKey = randomKey();
    const payload = Object.assign({}, basePayload, {
      idempotency_key: idemKey,
      confirmed_by_human: true
    });
    openModal(title, function(card, close){
      const errSlot = el("div", null);
      const box = el("input", {type: "checkbox"});
      const btn = el("button", {type: "button", className: "primary", disabled: true}, "Confirm & Record");
      box.addEventListener("change", function(){ btn.disabled = !box.checked; });
      btn.addEventListener("click", async function(){
        btn.disabled = true;
        clear(errSlot);
        const res = await api(method, url, payload);
        if(!res.ok){
          renderErrorBanner(errSlot, res);
          btn.disabled = !box.checked;
          return;
        }
        state.flash = {cls: "ok", text: "Recorded successfully."};
        close();
        if(onSuccess) onSuccess(res.data);
      });
      card.appendChild(el("p", {className: "muted"}, "Review the exact change below before recording."));
      card.appendChild(el("pre", {className: "preview"}, JSON.stringify(payload, null, 2)));
      card.appendChild(el("label", {className: "inline"}, box, "I confirm this human-reviewed change."));
      card.appendChild(errSlot);
      card.appendChild(el("div", {className: "actions"}, btn, el("button", {type: "button", onClick: close}, "Cancel")));
    });
  }

  function openTokenModal(tokenValue){
    let ephemeral = tokenValue;
    let box = null;
    function wipe(){
      ephemeral = "";
      if(box) box.textContent = "";
    }
    openModal("One-Time Bearer Token", function(card, close){
      const note = el("p", {className: "muted"}, "Copy this token now. It is shown only once and is not stored in the browser.");
      box = el("code", {className: "token-box"}, ephemeral);
      const copyBtn = el("button", {type: "button", className: "primary", onClick: async function(){
        try {
          if(navigator.clipboard && navigator.clipboard.writeText){
            await navigator.clipboard.writeText(ephemeral);
            copyBtn.textContent = "Copied";
          }
        } catch(_e) {}
      }}, "Copy token");
      const doneBtn = el("button", {type: "button", onClick: close}, "Done");
      card.appendChild(note);
      card.appendChild(box);
      card.appendChild(el("div", {className: "actions"}, copyBtn, doneBtn));
    }, wipe);
  }

  function openEvidenceModal(projectKey, reviewLabel, findingId){
    openModal("Finding Evidence", function(card, close){
      const slot = el("div", null, el("p", {className: "muted"}, "Loading evidence..."));
      const refreshBtn = el("button", {type: "button", onClick: function(){ loadEvidence(true); }}, "Re-verify fresh");
      card.appendChild(slot);
      card.appendChild(el("div", {className: "actions"}, refreshBtn, el("button", {type: "button", onClick: close}, "Close")));
      function loadEvidence(forceFresh){
        refreshBtn.disabled = true;
        clear(slot);
        slot.appendChild(el("p", {className: "muted"}, forceFresh ? "Re-verifying evidence..." : "Loading evidence..."));
        const qs = new URLSearchParams({project_key: projectKey, review_label: reviewLabel, finding_id: findingId});
        if(forceFresh) qs.set("fresh", "1");
        api("GET", "/app/api/evidence?" + qs.toString()).then(function(res){
          refreshBtn.disabled = false;
          clear(slot);
          if(!res.ok){ renderErrorBanner(slot, res); return; }
          const d = res.data && res.data.data ? res.data.data : {};
          renderEvidenceContent(slot, d, {skipHeading: true, emptyClass: "muted", metaClass: "muted"});
          if(canWrite()){
            const dispSel = el("select", null,
              el("option", {value: "ACKNOWLEDGED"}, "Acknowledged"),
              el("option", {value: "DISCUSSED"}, "Discussed"),
              el("option", {value: "DEFERRED"}, "Deferred"),
              el("option", {value: "RESOLVED"}, "Resolved")
            );
            const ratInput = el("textarea", {placeholder: "Short rationale"});
            slot.appendChild(el("label", null, "Record disposition", dispSel));
            slot.appendChild(el("label", null, "Rationale", ratInput));
            slot.appendChild(el("button", {type: "button", className: "primary", onClick: function(){
              openConfirmWriteModal("Confirm Finding Disposition", "POST", "/app/api/dispositions", {
                project_key: projectKey,
                review_label: reviewLabel,
                finding_id: findingId,
                disposition: dispSel.value,
                rationale: ratInput.value.trim() || null,
                recorded_by: state.me.principal_id
              }, function(){ close(); renderCurrentTab(); });
            }}, "Preview disposition"));
          }
        });
      }
      loadEvidence(false);
    });
  }

  function renderHeaderAndNav(){
    const top = el("header", {className: "topbar"},
      el("div", {className: "brand"}, "ORBIT Executive Workspace"),
      el("div", {className: "user-meta"},
        el("span", null, state.me.organization_key + " / " + state.me.principal_id + " (" + state.me.role + ")"),
        el("form", {method: "post", action: "/app/logout"},
          el("input", {type: "hidden", name: "csrf_token", value: CSRF}),
          el("button", {type: "submit"}, "Sign out")
        )
      )
    );
    const tabs = [["brief", "Brief"], ["diff", "Period Diff"], ["actions", "Commitments & Decisions"]];
    if(isAdmin()) tabs.push(["admin", "Team & Sharing"]);
    const nav = el("nav", {className: "tabs", role: "tablist"});
    for(const [id, label] of tabs){
      nav.appendChild(el("button", {
        type: "button",
        role: "tab",
        "aria-selected": state.tab === id ? "true" : "false",
        onClick: function(){ state.tab = id; state.flash = null; renderShell(); }
      }, label));
    }
    return [top, nav];
  }

  async function renderBriefView(main, forceFresh){
    const controls = el("section", {className: "card"});
    const projSel = el("select", null, el("option", {value: "ALL"}, "All accessible projects"));
    for(const p of state.projects){
      projSel.appendChild(el("option", {value: p.project_key}, p.project_key + (p.snapshot_count === 0 ? " (no reviews synced)" : "")));
    }
    projSel.value = state.projectKey;
    const labelIn = el("input", {type: "text", value: state.reviewLabel, placeholder: "Latest review"});
    const obsToggle = el("input", {
      type: "checkbox",
      checked: state.includeObservational,
      onChange: function(){
        state.projectKey = projSel.value;
        state.reviewLabel = labelIn.value.trim();
        state.includeObservational = obsToggle.checked;
        renderBriefView(main, false);
      }
    });
    const goBtn = el("button", {type: "button", className: "primary", onClick: function(){
      state.projectKey = projSel.value;
      state.reviewLabel = labelIn.value.trim();
      renderBriefView(main, false);
    }}, "Load brief");
    const freshBtn = el("button", {type: "button", onClick: function(){
      state.projectKey = projSel.value;
      state.reviewLabel = labelIn.value.trim();
      renderBriefView(main, true);
    }}, "Re-verify fresh");
    controls.appendChild(el("div", {className: "row"},
      el("label", null, "Project scope", projSel),
      el("label", null, "Review label (optional)", labelIn),
      el("label", {className: "inline"}, obsToggle, "Include post-resolution notes"),
      goBtn,
      freshBtn
    ));
    clear(main);
    main.appendChild(controls);
    const body = el("section", {className: "card"}, el("p", {className: "muted"}, "Loading review brief..."));
    main.appendChild(body);
    if(!state.projects.length){
      clear(body);
      body.appendChild(el("p", null, "No accessible projects assigned yet."));
      return;
    }
    const unreadable = unreadableCountForScope(state.projectKey);
    if(!hasSeededSnapshot(state.projectKey)){
      clear(body);
      body.appendChild(el("h1", null, (state.projectKey === "ALL" ? "Portfolio" : state.projectKey)));
      if(unreadable > 0){
        body.appendChild(el("div", {className: "banner warn", role: "status"}, String(unreadable) + " snapshot(s) could not be read."));
      }
      body.appendChild(el("p", null, "Authorized, no reviews synced yet."));
      return;
    }
    const qs = new URLSearchParams({project_key: state.projectKey});
    if(state.reviewLabel) qs.set("review_label", state.reviewLabel);
    if(forceFresh) qs.set("fresh", "1");
    if(state.includeObservational) qs.set("include_observational", "1");
    const res = await api("GET", "/app/api/brief?" + qs.toString());
    clear(body);
    if(!res.ok){ renderErrorBanner(body, res); return; }
    const d = res.data && res.data.data ? res.data.data : {};
    renderBriefContent(body, d, {
      scopeFallback: state.projectKey === "ALL" ? "Portfolio" : state.projectKey,
      unreadableCount: unreadable,
      wrapTable: true,
      hasObservationalToggle: true,
      emptyClass: "muted",
      metaClass: "muted",
      onEvidence: openEvidenceModal
    });
  }

  function renderDiffView(main){
    clear(main);
    const projSel = el("select", null, el("option", {value: "ALL"}, "All accessible projects"));
    for(const p of state.projects) projSel.appendChild(el("option", {value: p.project_key}, p.project_key));
    const priorIn = el("input", {type: "text", placeholder: "e.g. 2026-W05"});
    const currIn = el("input", {type: "text", placeholder: "e.g. 2026-W06"});
    const obsToggle = el("input", {type: "checkbox", checked: state.includeObservational});
    const out = el("section", {className: "card"}, el("p", {className: "muted"}, "Enter two review labels to compare changes."));
    async function runDiff(forceFresh){
      if(!priorIn.value.trim() || !currIn.value.trim()){
        clear(out);
        out.appendChild(el("div", {className: "banner warn"}, "Both prior and current review labels are required."));
        return;
      }
      clear(out);
      out.appendChild(el("p", {className: "muted"}, "Loading diff..."));
      state.includeObservational = obsToggle.checked;
      const qs = new URLSearchParams({
        project_key: projSel.value,
        prior_review_label: priorIn.value.trim(),
        current_review_label: currIn.value.trim()
      });
      if(forceFresh) qs.set("fresh", "1");
      if(state.includeObservational) qs.set("include_observational", "1");
      const res = await api("GET", "/app/api/diff?" + qs.toString());
      clear(out);
      if(!res.ok){ renderErrorBanner(out, res); return; }
      const d = res.data && res.data.data ? res.data.data : {};
      renderDiffContent(out, d, {
        scopeFallback: projSel.value === "ALL" ? "Portfolio" : projSel.value,
        hasObservationalToggle: true,
        emptyClass: "muted",
        metaClass: "muted"
      });
    }
    const goBtn = el("button", {type: "button", className: "primary", onClick: function(){ runDiff(false); }}, "Compare");
    const freshBtn = el("button", {type: "button", onClick: function(){ runDiff(true); }}, "Re-verify fresh");
    main.appendChild(el("section", {className: "card"},
      el("div", {className: "row"},
        el("label", null, "Project", projSel),
        el("label", null, "Prior review", priorIn),
        el("label", null, "Current review", currIn),
        el("label", {className: "inline"}, obsToggle, "Include post-resolution notes"),
        goBtn,
        freshBtn
      )
    ));
    main.appendChild(out);
  }

  async function renderActionsView(main){
    clear(main);
    const listSlot = el("section", {className: "card"}, el("p", {className: "muted"}, "Loading commitments and decisions..."));
    main.appendChild(listSlot);
    let updProj = null;
    let updId = null;

    if(!canWrite()){
      main.appendChild(el("section", {className: "card"},
        el("p", {className: "muted"}, "Read-only viewer role: write actions are disabled.")
      ));
    } else {
      const projOpts = function(){
        const s = el("select", null);
        for(const p of state.projects) s.appendChild(el("option", {value: p.project_key}, p.project_key));
        return s;
      };
      const decProj = projOpts();
      const decLabel = el("input", {type: "text", placeholder: "e.g. 2026-W06"});
      const decStmt = el("textarea", {placeholder: "Decision statement"});
      main.appendChild(el("section", {className: "card"},
        el("h2", null, "Record Review Decision"),
        el("div", {className: "row"}, el("label", null, "Project", decProj), el("label", null, "Review label", decLabel)),
        el("label", null, "Decision statement", decStmt),
        el("p", null, el("button", {type: "button", className: "primary", onClick: function(){
          openConfirmWriteModal("Confirm Decision", "POST", "/app/api/decisions", {
            project_key: decProj.value,
            review_label: decLabel.value.trim(),
            decision_statement: decStmt.value.trim(),
            recorded_by: state.me.principal_id
          }, function(){ renderShell(); });
        }}, "Preview decision"))
      ));

      const comProj = projOpts();
      const comLabel = el("input", {type: "text", placeholder: "e.g. 2026-W06"});
      const comSum = el("input", {type: "text", placeholder: "Commitment summary"});
      const comOwner = el("input", {type: "text", placeholder: "Owner"});
      const comDue = el("input", {type: "text", placeholder: "2026-04-01T00:00:00Z"});
      main.appendChild(el("section", {className: "card"},
        el("h2", null, "Create Commitment"),
        el("div", {className: "row"}, el("label", null, "Project", comProj), el("label", null, "Review label", comLabel)),
        el("label", null, "Summary", comSum),
        el("div", {className: "row"}, el("label", null, "Owner", comOwner), el("label", null, "Due (ISO UTC)", comDue)),
        el("p", null, el("button", {type: "button", className: "primary", onClick: function(){
          openConfirmWriteModal("Confirm Commitment", "POST", "/app/api/commitments", {
            project_key: comProj.value,
            origin_review_label: comLabel.value.trim(),
            summary: comSum.value.trim(),
            owner: comOwner.value.trim(),
            due_at: comDue.value.trim(),
            recorded_by: state.me.principal_id
          }, function(){ renderShell(); });
        }}, "Preview commitment"))
      ));

      updProj = projOpts();
      updId = el("input", {type: "text", placeholder: "Commitment ID"});
      const updStatus = el("select", null,
        el("option", {value: "COMPLETED"}, "Completed"),
        el("option", {value: "CANCELLED"}, "Cancelled"),
        el("option", {value: "SUPERSEDED"}, "Superseded")
      );
      const updSup = el("input", {type: "text", placeholder: "Replacement commitment ID (if superseded)"});
      main.appendChild(el("section", {className: "card"},
        el("h2", null, "Update Commitment Status"),
        el("div", {className: "row"}, el("label", null, "Project", updProj), el("label", null, "Commitment ID", updId), el("label", null, "New status", updStatus)),
        el("label", null, "Superseded by (optional)", updSup),
        el("p", null, el("button", {type: "button", className: "primary", onClick: function(){
          const cid = encodeURIComponent(updId.value.trim());
          const body = {
            project_key: updProj.value,
            new_status: updStatus.value,
            recorded_by: state.me.principal_id
          };
          if(updSup.value.trim()) body.superseded_by_commitment_id = updSup.value.trim();
          openConfirmWriteModal("Confirm Status Update", "PATCH", "/app/api/commitments/" + cid, body, function(){ renderShell(); });
        }}, "Preview status update"))
      ));
    }

    if(!state.projects.length || !hasSeededSnapshot(state.projectKey)){
      clear(listSlot);
      listSlot.appendChild(el("h2", null, "Current Commitments & Decisions"));
      listSlot.appendChild(el("p", {className: "muted"}, "Authorized, no reviews synced yet."));
      return;
    }
    const qs = new URLSearchParams({project_key: state.projectKey});
    if(state.reviewLabel) qs.set("review_label", state.reviewLabel);
    const res = await api("GET", "/app/api/brief?" + qs.toString());
    clear(listSlot);
    if(!res.ok){ renderErrorBanner(listSlot, res); return; }
    const d = res.data && res.data.data ? res.data.data : {};
    const comms = Array.isArray(d.commitments) ? d.commitments : [];
    const decs = Array.isArray(d.decisions) ? d.decisions : [];
    listSlot.appendChild(el("h2", null, "Current Commitments (" + String(comms.length) + ")"));
    if(!comms.length){
      listSlot.appendChild(el("p", {className: "muted"}, "No commitments recorded for this review."));
    } else {
      const tbody = el("tbody", null);
      for(const c of comms.slice(0, 50)){
        const cid = c.commitment_id || c.external_key || "";
        const cproj = c.project_key || (d.review && d.review.project_key) || "";
        const stLabel = c.overdue ? "Past due" : String(c.status || "open");
        const actCell = el("td", null);
        if(canWrite() && updProj && updId && cid){
          actCell.appendChild(el("button", {type: "button", onClick: function(){
            if(cproj) updProj.value = cproj;
            updId.value = cid;
          }}, "Select"));
        }
        const tr = el("tr", null,
          el("td", null, el("span", {className: "tag"}, stLabel)),
          el("td", null, c.summary || cid || "Commitment"),
          el("td", null, c.owner || ""),
          el("td", null, c.due_at || "")
        );
        if(canWrite()) tr.appendChild(actCell);
        tbody.appendChild(tr);
      }
      const head = el("tr", null, el("th", null, "Status"), el("th", null, "Summary"), el("th", null, "Owner"), el("th", null, "Due"));
      if(canWrite()) head.appendChild(el("th", null, "Action"));
      listSlot.appendChild(el("div", {className: "table-wrap"}, el("table", null, el("thead", null, head), tbody)));
    }
    listSlot.appendChild(el("h2", null, "Recent Decisions (" + String(decs.length) + ")"));
    if(!decs.length){
      listSlot.appendChild(el("p", {className: "muted"}, "No decisions recorded for this review."));
    } else {
      const ul = el("ul", null);
      for(const dec of decs.slice(0, 50)){
        const meta = [dec.review_label, dec.recorded_by].filter(Boolean).join(" \u00b7 ");
        ul.appendChild(el("li", null, String(dec.decision_statement || dec.decision_id || "Decision"), meta ? " (" + meta + ")" : ""));
      }
      listSlot.appendChild(ul);
    }
  }

  function openEditMemberModal(m, main){
    openModal("Edit Member: " + m.principal_id, function(card, close){
      const roleSel = el("select", null,
        el("option", {value: "viewer"}, "viewer"),
        el("option", {value: "review_manager"}, "review_manager"),
        el("option", {value: "org_admin"}, "org_admin")
      );
      roleSel.value = m.role;
      const projIn = el("input", {
        type: "text",
        value: m.allowed_project_keys === null ? "" : m.allowed_project_keys.join(", "),
        placeholder: "Comma-separated or blank for ALL"
      });
      const dispIn = el("input", {type: "text", value: m.display_name || "", placeholder: "Display name"});
      const err = el("div", null);
      const saveBtn = el("button", {type: "button", className: "primary", onClick: async function(){
        saveBtn.disabled = true;
        clear(err);
        const rawP = projIn.value.trim();
        const keys = rawP ? rawP.split(",").map(function(s){ return s.trim(); }).filter(Boolean) : null;
        const body = {role: roleSel.value, allowed_project_keys: keys};
        body.display_name = dispIn.value.trim() ? dispIn.value.trim() : null;
        const r = await api("PATCH", "/app/api/admin/members/" + encodeURIComponent(m.principal_id), body);
        if(!r.ok){ renderErrorBanner(err, r); saveBtn.disabled = false; return; }
        state.flash = {cls: "ok", text: "Updated " + m.principal_id + "."};
        close();
        renderShell();
      }}, "Save changes");
      card.appendChild(el("label", null, "Role", roleSel));
      card.appendChild(el("label", null, "Projects (blank for ALL_IN_ORG)", projIn));
      card.appendChild(el("label", null, "Display name", dispIn));
      card.appendChild(err);
      card.appendChild(el("div", {className: "actions"}, saveBtn, el("button", {type: "button", onClick: close}, "Cancel")));
    });
  }

  async function renderAdminView(main){
    clear(main);
    const slot = el("section", {className: "card"}, el("p", {className: "muted"}, "Loading members..."));
    main.appendChild(slot);
    const res = await api("GET", "/app/api/admin/members");
    clear(slot);
    if(!res.ok){ renderErrorBanner(slot, res); return; }
    const members = res.data && Array.isArray(res.data.members) ? res.data.members : [];
    const tbody = el("tbody", null);
    for(const m of members){
      const scope = m.allowed_project_keys === null ? "ALL_IN_ORG" : (m.allowed_project_keys.join(", ") || "(none)");
      const actions = el("div", {className: "actions"},
        el("button", {type: "button", onClick: function(){ openEditMemberModal(m, main); }}, "Edit"),
        el("button", {type: "button", onClick: function(){
          openModal("Rotate Token: " + m.principal_id, function(card, close){
            const err = el("div", null);
            const btn = el("button", {type: "button", className: "primary", onClick: async function(){
              btn.disabled = true;
              const r = await api("POST", "/app/api/admin/members/" + encodeURIComponent(m.principal_id) + "/rotate-token", {});
              if(!r.ok){ renderErrorBanner(err, r); btn.disabled = false; return; }
              close();
              if(r.data && r.data.token) openTokenModal(r.data.token);
            }}, "Rotate now");
            card.appendChild(el("p", {className: "muted"}, "Revokes prior Bearer tokens immediately."));
            card.appendChild(err);
            card.appendChild(el("div", {className: "actions"}, btn, el("button", {type: "button", onClick: close}, "Cancel")));
          });
        }}, "Rotate token"),
        el("button", {type: "button", onClick: function(){
          openModal("Set Password: " + m.principal_id, function(card, close){
            const pwIn = el("input", {type: "password", placeholder: "12 to 256 printable characters"});
            const err = el("div", null);
            const btn = el("button", {type: "button", className: "primary", onClick: async function(){
              btn.disabled = true;
              const r = await api("POST", "/app/api/admin/members/" + encodeURIComponent(m.principal_id) + "/password", {password: pwIn.value});
              if(!r.ok){ renderErrorBanner(err, r); btn.disabled = false; return; }
              pwIn.value = "";
              state.flash = {cls: "ok", text: "Password updated."};
              close();
              renderAdminView(main);
            }}, "Save password");
            card.appendChild(el("label", null, "New password", pwIn));
            card.appendChild(err);
            card.appendChild(el("div", {className: "actions"}, btn, el("button", {type: "button", onClick: close}, "Cancel")));
          });
        }}, "Set password"),
        el("button", {type: "button", className: m.status === "ACTIVE" ? "danger" : "primary", onClick: async function(){
          const next = m.status === "ACTIVE" ? "DISABLED" : "ACTIVE";
          const r = await api("PATCH", "/app/api/admin/members/" + encodeURIComponent(m.principal_id), {status: next});
          if(!r.ok){ state.flash = {cls: "err", text: r.message}; renderShell(); return; }
          state.flash = {cls: "ok", text: m.principal_id + " set to " + next + "."};
          renderShell();
        }}, m.status === "ACTIVE" ? "Disable" : "Enable")
      );
      tbody.appendChild(el("tr", null,
        el("td", null, m.display_name ? (m.principal_id + " (" + m.display_name + ")") : m.principal_id),
        el("td", null, m.role),
        el("td", null, scope),
        el("td", null, m.status),
        el("td", null, m.has_password ? "Set" : "None"),
        el("td", null, actions)
      ));
    }
    slot.appendChild(el("h2", null, "Team & Project Sharing"));
    slot.appendChild(el("div", {className: "table-wrap"}, el("table", null,
      el("thead", null, el("tr", null, el("th", null, "Member"), el("th", null, "Role"), el("th", null, "Projects"), el("th", null, "Status"), el("th", null, "Password"), el("th", null, "Actions"))),
      tbody
    )));

    const newPid = el("input", {type: "text", placeholder: "principal-id"});
    const newDisp = el("input", {type: "text", placeholder: "Optional display name"});
    const newRole = el("select", null, el("option", {value: "viewer"}, "viewer"), el("option", {value: "review_manager"}, "review_manager"), el("option", {value: "org_admin"}, "org_admin"));
    const newProj = el("input", {type: "text", placeholder: "Comma-separated or blank for ALL"});
    const createBtn = el("button", {type: "button", className: "primary", onClick: async function(){
      const rawP = newProj.value.trim();
      const keys = rawP ? rawP.split(",").map(function(s){ return s.trim(); }).filter(Boolean) : null;
      const body = {principal_id: newPid.value.trim(), role: newRole.value, allowed_project_keys: keys};
      if(newDisp.value.trim()) body.display_name = newDisp.value.trim();
      const r = await api("POST", "/app/api/admin/members", body);
      if(!r.ok){ state.flash = {cls: "err", text: r.message}; renderShell(); return; }
      if(r.data && r.data.token) openTokenModal(r.data.token);
      renderAdminView(main);
    }}, "Add member");
    main.appendChild(el("section", {className: "card"},
      el("h2", null, "Add Member"),
      el("div", {className: "row"}, el("label", null, "Principal ID", newPid), el("label", null, "Display name", newDisp), el("label", null, "Role", newRole), el("label", null, "Projects", newProj), createBtn)
    ));

    const auditSlot = el("section", {className: "card"}, el("p", {className: "muted"}, "Loading audit log..."));
    main.appendChild(auditSlot);
    const pageLimit = 20;
    const ares = await api("GET", "/app/api/admin/audit?limit=" + String(pageLimit) + "&offset=" + String(state.auditOffset));
    clear(auditSlot);
    if(!ares.ok){ renderErrorBanner(auditSlot, ares); return; }
    const ad = ares.data || {};
    const events = Array.isArray(ad.events) ? ad.events : [];
    const total = typeof ad.total_count === "number" ? ad.total_count : events.length;
    auditSlot.appendChild(el("h2", null, "Recent Auth Audit (" + String(total) + " total)"));
    if(!events.length){
      auditSlot.appendChild(el("p", {className: "muted"}, "No audit events recorded."));
    } else {
      const ul = el("ul", null);
      for(const ev of events){
        ul.appendChild(el("li", null, (ev.timestamp || "") + " \u00b7 " + (ev.action || "") + " \u00b7 " + (ev.target_principal_id || "") + " (by " + (ev.actor_principal_id || "") + ")"));
      }
      auditSlot.appendChild(ul);
    }
    const prevBtn = el("button", {
      type: "button",
      disabled: state.auditOffset <= 0,
      onClick: function(){ state.auditOffset = Math.max(0, state.auditOffset - pageLimit); renderAdminView(main); }
    }, "Previous");
    const nextBtn = el("button", {
      type: "button",
      disabled: state.auditOffset + events.length >= total,
      onClick: function(){ state.auditOffset += pageLimit; renderAdminView(main); }
    }, "Next");
    if(total > pageLimit || state.auditOffset > 0){
      auditSlot.appendChild(el("div", {className: "actions"}, prevBtn, nextBtn));
    }
  }

  function renderCurrentTab(){
    const main = document.getElementById("main-view");
    if(!main) return;
    if(state.tab === "diff") renderDiffView(main);
    else if(state.tab === "actions") renderActionsView(main);
    else if(state.tab === "admin" && isAdmin()) renderAdminView(main);
    else renderBriefView(main);
  }

  function renderShell(){
    clear(appRoot);
    for(const part of renderHeaderAndNav()) appRoot.appendChild(part);
    const main = el("main", {id: "main-view"});
    if(state.flash){
      appRoot.appendChild(el("div", {className: "banner " + state.flash.cls, role: "status"}, state.flash.text));
    }
    appRoot.appendChild(main);
    renderCurrentTab();
  }

  async function boot(){
    const meRes = await api("GET", "/app/api/me");
    if(!meRes.ok){
      clear(appRoot);
      const m = el("main", null);
      renderErrorBanner(m, meRes);
      appRoot.appendChild(m);
      return;
    }
    state.me = meRes.data && meRes.data.data ? meRes.data.data : null;
    const pRes = await api("GET", "/app/api/projects");
    if(!pRes.ok){
      clear(appRoot);
      const m = el("main", null);
      renderErrorBanner(m, pRes);
      appRoot.appendChild(m);
      return;
    }
    state.projects = (pRes.data && pRes.data.data && Array.isArray(pRes.data.data.projects)) ? pRes.data.data.projects : [];
    renderShell();
  }

  boot();
})();
"""
)


def _send_static_asset(handler: Any, content_type: str, text: str) -> None:
    content = text.encode("utf-8")
    _send_security_headers(
        handler,
        HTTPStatus.OK,
        APP_STRICT_CSP,
        headers={"Content-Type": content_type, "Content-Length": str(len(content))},
    )
    handler.end_headers()
    handler.wfile.write(content)


def _redirect(
    handler: Any,
    status: HTTPStatus,
    location: str,
    *,
    headers: dict[str, str] | None = None,
) -> None:
    merged = {"Location": location, "Content-Length": "0", **(headers or {})}
    _send_security_headers(handler, status, APP_STRICT_CSP, headers=merged)
    handler.end_headers()


def _render_app_login_html(
    csrf_token: str,
    *,
    error_msg: str | None = None,
) -> str:
    err_block = (
        f"<div class='banner err' role='alert'><strong>{html.escape(error_msg, quote=True)}</strong></div>"
        if error_msg
        else ""
    )
    esc_csrf = html.escape(csrf_token, quote=True)
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Sign in · ORBIT Workspace</title>"
        "<link rel='stylesheet' href='/app/app.css'></head><body>"
        "<main class='login-wrap'><section class='card'>"
        f"<h1>Sign in to ORBIT</h1>{err_block}"
        "<form method='post' action='/app/login'>"
        f"<input type='hidden' name='csrf_token' value='{esc_csrf}'>"
        "<label>Organization<input type='text' name='organization_key' required autocomplete='organization'></label>"
        "<label>Principal ID<input type='text' name='principal_id' required autocomplete='username'></label>"
        "<label>Password<input type='password' name='password' required autocomplete='current-password'></label>"
        "<p><button type='submit' class='primary'>Sign in</button></p>"
        "</form></section></main></body></html>"
    )


def _render_app_shell_html(csrf_token: str) -> str:
    esc_csrf = html.escape(csrf_token, quote=True)
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<meta name='orbit-csrf' content='{esc_csrf}'>"
        "<title>ORBIT Executive Workspace</title>"
        "<link rel='stylesheet' href='/app/app.css'>"
        "<script src='/app/app.js' defer></script></head>"
        "<body><div id='app-root'><main><p>Loading ORBIT workspace...</p></main></div></body></html>"
    )


def _check_api_same_origin(handler: Any, issuer: OAuthIssuer) -> bool:
    return bool(handler._check_browser_same_origin(issuer))


def _verify_header_csrf(handler: Any, sess: Any) -> bool:
    supplied = handler.headers.get_all("X-Orbit-CSRF", [])
    if len(supplied) != 1 or not supplied[0]:
        return False
    return hmac.compare_digest(supplied[0].encode("utf-8"), sess.csrf_token.encode("utf-8"))


def _resolve_live_app_session(
    handler: Any,
    issuer: OAuthIssuer,
    *,
    is_api: bool,
) -> tuple[str | None, Any | None, Any | None]:
    """Re-resolve browser session member live from LocalAuthStore on every /app request."""
    raw_sid = handler._read_session_cookie(issuer)
    sess = handler.server.browser_sessions.get(raw_sid)
    if sess is None or not sess.authenticated or not sess.organization_key or not sess.principal_id:
        if is_api:
            handler._error(HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED", "Authentication required.")
        else:
            _redirect(handler, HTTPStatus.FOUND, "/app/login")
        return None, None, None
    try:
        member = handler.server.auth_store.load_member_for_env_check(
            sess.organization_key,
            sess.principal_id,
        )
    except AuthIntegrityError:
        handler._error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "INTEGRITY_ERROR",
            "Authentication store could not be verified.",
        )
        return None, None, None
    if member is None or member.status != "ACTIVE":
        handler.server.browser_sessions.delete(raw_sid)
        clear_hdr = {"Set-Cookie": handler._clear_session_cookie_header(issuer)}
        if is_api:
            handler._error(HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED", "Session is no longer active.", **clear_hdr)
        else:
            _redirect(handler, HTTPStatus.FOUND, "/app/login", headers=clear_hdr)
        return None, None, None
    handler._sensitive_values.append(sess.csrf_token)
    for key in ("principal_id", "organization_key"):
        val = getattr(member, key)
        if not handler._contains_credential(val):
            handler.usage[key] = val
    return raw_sid, sess, member


def _require_app_issuer(handler: Any) -> OAuthIssuer | None:
    issuer: OAuthIssuer | None = handler.server.config.oauth_issuer
    if issuer is None:
        handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
        return None
    return issuer


def handle_app_get(handler: Any, path: str, query: str) -> None:
    issuer = _require_app_issuer(handler)
    if issuer is None:
        return
    if path == "/app/app.css":
        _send_static_asset(handler, "text/css; charset=utf-8", APP_CSS)
        return
    if path == "/app/app.js":
        _send_static_asset(handler, "application/javascript; charset=utf-8", APP_JS)
        return
    if path == "/app/login":
        raw_sid = handler._read_session_cookie(issuer)
        sess = handler.server.browser_sessions.get(raw_sid)
        if sess is not None and sess.authenticated and sess.organization_key and sess.principal_id:
            try:
                member = handler.server.auth_store.load_member_for_env_check(
                    sess.organization_key,
                    sess.principal_id,
                )
            except AuthIntegrityError:
                handler._error(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "INTEGRITY_ERROR",
                    "Authentication store could not be verified.",
                )
                return
            if member is not None and member.status == "ACTIVE":
                _redirect(handler, HTTPStatus.FOUND, "/app")
                return
            handler.server.browser_sessions.delete(raw_sid)
            sess = None
        hdrs = None
        if sess is None:
            raw_sid, sess = handler.server.browser_sessions.create_pre_login()
            hdrs = {"Set-Cookie": handler._set_session_cookie_header(issuer, raw_sid)}
        send_html_response(
            handler,
            HTTPStatus.OK,
            _render_app_login_html(sess.csrf_token),
            headers=hdrs,
            strict_app=True,
        )
        return
    if path == "/app":
        _raw_sid, sess, _member = _resolve_live_app_session(handler, issuer, is_api=False)
        if sess is None:
            return
        send_html_response(
            handler,
            HTTPStatus.OK,
            _render_app_shell_html(sess.csrf_token),
            strict_app=True,
        )
        return
    if path.startswith("/app/api/"):
        _handle_app_api_get(handler, issuer, path, query)
        return
    handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")


def handle_app_post(handler: Any, path: str) -> None:
    issuer = _require_app_issuer(handler)
    if issuer is None:
        return
    if path == "/app/login":
        ok, form, _ = handler._read_form_body(max_bytes=16_384)
        if not ok:
            return
        raw_sid, sess = handler._verify_csrf_and_origin(issuer, form)
        if sess is None:
            return
        org = form.get("organization_key", "")
        pid = form.get("principal_id", "")
        password = form.get("password", "")
        if password:
            handler._sensitive_values.append(password)
        client_key = handler._client_key()
        cred_key = f"{org}:{pid}" if org and pid else None
        wait = handler.server.auth_limiter.retry_after(client_key, cred_key)
        if wait is not None:
            send_html_response(
                handler,
                HTTPStatus.TOO_MANY_REQUESTS,
                _render_app_login_html(sess.csrf_token, error_msg="Too many login attempts. Please wait and try again."),
                headers={"Retry-After": str(wait)},
                strict_app=True,
                error_code="RATE_LIMITED",
            )
            return
        try:
            member = handler.server.auth_store.verify_member_password(org, pid, password)
        except AuthIntegrityError:
            handler._error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "INTEGRITY_ERROR",
                "Authentication store could not be verified.",
            )
            return
        if member is None:
            handler.server.auth_limiter.record_failure(client_key, cred_key)
            send_html_response(
                handler,
                HTTPStatus.UNAUTHORIZED,
                _render_app_login_html(sess.csrf_token, error_msg="Invalid credentials."),
                strict_app=True,
                error_code="UNAUTHORIZED",
            )
            return
        new_sid, _new_sess = handler.server.browser_sessions.promote_after_login(
            raw_sid,
            member.organization_key,
            member.principal_id,
        )
        # Strict redirect to /app only (never trust any next= redirect param).
        _redirect(
            handler,
            HTTPStatus.SEE_OTHER,
            "/app",
            headers={"Set-Cookie": handler._set_session_cookie_header(issuer, new_sid)},
        )
        return
    if path == "/app/logout":
        ok, form, _ = handler._read_form_body(max_bytes=16_384)
        if not ok:
            return
        raw_sid, sess = handler._verify_csrf_and_origin(issuer, form)
        if sess is None:
            return
        handler.server.browser_sessions.delete(raw_sid)
        _redirect(
            handler,
            HTTPStatus.SEE_OTHER,
            "/app/login",
            headers={"Set-Cookie": handler._clear_session_cookie_header(issuer)},
        )
        return
    if path.startswith("/app/api/"):
        _handle_app_api_post(handler, issuer, path)
        return
    handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")


def handle_app_patch(handler: Any, path: str) -> None:
    issuer = _require_app_issuer(handler)
    if issuer is None:
        return
    if path.startswith("/app/api/"):
        _handle_app_api_patch(handler, issuer, path)
        return
    handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")


def _parse_single_query(
    handler: Any,
    query: str,
    allowed: frozenset[str],
) -> dict[str, str] | None:
    raw = parse_qs(query, keep_blank_values=True)
    if any(key not in allowed for key in raw):
        handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unsupported query parameter.")
        return None
    if any(len(vals) != 1 for vals in raw.values()):
        handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Duplicate query parameter.")
        return None
    return {k: v[0] for k, v in raw.items()}


def _check_api_org(handler: Any, member: Any, supplied: Any) -> bool:
    if supplied != member.organization_key:
        handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Organization key does not match authenticated tenant.")
        return False
    return True


def _require_api_csrf_and_origin(handler: Any, issuer: OAuthIssuer, sess: Any) -> bool:
    if not _check_api_same_origin(handler, issuer):
        handler._error(HTTPStatus.FORBIDDEN, "ORIGIN_DENIED", "Origin verification failed.")
        return False
    if not _verify_header_csrf(handler, sess):
        handler._error(HTTPStatus.FORBIDDEN, "CSRF_FAILED", "Invalid or missing CSRF token.")
        return False
    return True


def _make_live_toolkit(handler: Any, member: Any) -> OrbitV0Toolkit:
    from shadow_orbit.v0_http_server import HttpAuthPrincipal, _PrincipalStore

    principal = HttpAuthPrincipal(
        member.principal_id,
        member.organization_key,
        "app-session",
        member.allowed_project_keys,
        role=member.role,
    )
    return OrbitV0Toolkit(
        _PrincipalStore(handler.server.store, principal),
        default_organization_key=member.organization_key,
        authenticated_principal=member.principal_id,
    )


def _toolkit_error_status(code: str) -> HTTPStatus:
    if code in {"ACCESS_DENIED", "TENANT_MISMATCH"}:
        return HTTPStatus.FORBIDDEN
    if code in {"SNAPSHOT_NOT_FOUND", "NOT_FOUND"}:
        return HTTPStatus.NOT_FOUND
    if code == "CONFLICT":
        return HTTPStatus.CONFLICT
    if code == "INTEGRITY_ERROR":
        return HTTPStatus.INTERNAL_SERVER_ERROR
    return HTTPStatus.BAD_REQUEST


def _send_toolkit_result(
    handler: Any,
    result: dict[str, Any],
    *,
    success_status: HTTPStatus = HTTPStatus.OK,
) -> None:
    if result.get("ok"):
        handler._send_admin_json(success_status, result, check_prefixes=False)
        return
    err = result.get("error") or {}
    code = str(err.get("code") or "INTERNAL_ERROR")
    msg = str(err.get("message") or "Request failed.")
    if handler._contains_credential(msg, check_prefixes=False):
        msg = "Request rejected."
    handler._error(_toolkit_error_status(code), code, msg)


def _can_access_project(member: Any, project_key: Any) -> bool:
    return member.allowed_project_keys is None or (
        isinstance(project_key, str) and project_key in member.allowed_project_keys
    )


def _parse_bool_query(
    handler: Any,
    params: dict[str, str],
    name: str,
) -> tuple[bool, bool]:
    if name not in params or params[name] == "":
        return True, False
    val = params[name].strip().lower()
    if val in {"1", "true"}:
        return True, True
    if val in {"0", "false"}:
        return True, False
    handler._error(
        HTTPStatus.BAD_REQUEST,
        "INVALID_INPUT",
        f"Query parameter '{name}' must be a boolean ('1', '0', 'true', or 'false').",
    )
    return False, False


def _parse_brief_diff_flags(
    handler: Any,
    params: dict[str, str],
) -> tuple[bool, bool, bool]:
    ok_f, fresh = _parse_bool_query(handler, params, "fresh")
    if not ok_f:
        return False, False, False
    ok_obs, include_obs = _parse_bool_query(handler, params, "include_observational")
    if not ok_obs:
        return False, False, False
    return True, fresh, include_obs


def _handle_app_api_get(handler: Any, issuer: OAuthIssuer, path: str, query: str) -> None:
    _raw_sid, _sess, member = _resolve_live_app_session(handler, issuer, is_api=True)
    if member is None:
        return
    if path.startswith("/app/api/admin/"):
        _handle_app_admin_get(handler, member, path, query)
        return
    org = member.organization_key
    if path == "/app/api/me":
        params = _parse_single_query(handler, query, frozenset({"organization_key"}))
        if params is None:
            return
        if "organization_key" in params and not _check_api_org(handler, member, params["organization_key"]):
            return
        handler._send_admin_json(HTTPStatus.OK, {"ok": True, "data": member.to_public_dict()})
        return
    if path == "/app/api/projects":
        params = _parse_single_query(handler, query, frozenset({"organization_key"}))
        if params is None:
            return
        if "organization_key" in params and not _check_api_org(handler, member, params["organization_key"]):
            return
        toolkit = _make_live_toolkit(handler, member)
        _send_toolkit_result(handler, toolkit.list_accessible_projects(organization_key=org))
        return
    if path == "/app/api/brief":
        params = _parse_single_query(
            handler,
            query,
            frozenset({"organization_key", "project_key", "review_label", "fresh", "include_observational"}),
        )
        if params is None:
            return
        if "organization_key" in params and not _check_api_org(handler, member, params["organization_key"]):
            return
        ok_flags, fresh, include_obs = _parse_brief_diff_flags(handler, params)
        if not ok_flags:
            return
        project_key = params.get("project_key") or "ALL"
        review_label = params.get("review_label") or None
        if not _is_portfolio_project_key(project_key) and not _can_access_project(member, project_key):
            handler._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Project access denied.")
            return
        toolkit = _make_live_toolkit(handler, member)
        _send_toolkit_result(
            handler,
            toolkit.get_review_summary(
                organization_key=org,
                project_key=project_key,
                review_label=review_label,
                fresh=fresh,
                include_observational=include_obs,
            ),
        )
        return
    if path == "/app/api/diff":
        params = _parse_single_query(
            handler,
            query,
            frozenset(
                {
                    "organization_key",
                    "project_key",
                    "prior_review_label",
                    "current_review_label",
                    "fresh",
                    "include_observational",
                }
            ),
        )
        if params is None:
            return
        if "organization_key" in params and not _check_api_org(handler, member, params["organization_key"]):
            return
        ok_flags, fresh, include_obs = _parse_brief_diff_flags(handler, params)
        if not ok_flags:
            return
        prior = params.get("prior_review_label", "")
        current = params.get("current_review_label", "")
        if not prior or not current:
            handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "prior_review_label and current_review_label are required.")
            return
        project_key = params.get("project_key") or "ALL"
        if not _is_portfolio_project_key(project_key) and not _can_access_project(member, project_key):
            handler._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Project access denied.")
            return
        toolkit = _make_live_toolkit(handler, member)
        _send_toolkit_result(
            handler,
            toolkit.compare_review_periods(
                organization_key=org,
                project_key=project_key,
                prior_review_label=prior,
                current_review_label=current,
                fresh=fresh,
                include_observational=include_obs,
            ),
        )
        return
    if path == "/app/api/evidence":
        params = _parse_single_query(
            handler,
            query,
            frozenset({"organization_key", "project_key", "review_label", "finding_id", "fresh"}),
        )
        if params is None:
            return
        if "organization_key" in params and not _check_api_org(handler, member, params["organization_key"]):
            return
        ok_f, fresh = _parse_bool_query(handler, params, "fresh")
        if not ok_f:
            return
        project_key = params.get("project_key", "")
        review_label = params.get("review_label", "")
        finding_id = params.get("finding_id", "")
        if not project_key or not review_label or not finding_id:
            handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "project_key, review_label, and finding_id are required.")
            return
        if not _can_access_project(member, project_key):
            handler._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Project access denied.")
            return
        toolkit = _make_live_toolkit(handler, member)
        _send_toolkit_result(
            handler,
            toolkit.get_finding_evidence(
                organization_key=org,
                project_key=project_key,
                review_label=review_label,
                finding_id=finding_id,
                fresh=fresh,
            ),
        )
        return
    handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")


def _validate_api_write_payload(
    handler: Any,
    member: Any,
    data: dict[str, Any],
    allowed: frozenset[str],
    required: frozenset[str],
) -> bool:
    if set(data) - allowed:
        handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unexpected field in request body.")
        return False
    if "organization_key" in data and not _check_api_org(handler, member, data["organization_key"]):
        return False
    missing = required - set(data)
    if missing:
        handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Missing required field.")
        return False
    if "project_key" in data and not _can_access_project(member, data["project_key"]):
        handler._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Project access denied.")
        return False
    return True


def _handle_app_api_post(handler: Any, issuer: OAuthIssuer, path: str) -> None:
    _raw_sid, sess, member = _resolve_live_app_session(handler, issuer, is_api=True)
    if member is None:
        return
    if not _require_api_csrf_and_origin(handler, issuer, sess):
        return
    if path.startswith("/app/api/admin/"):
        _handle_app_admin_post(handler, member, path)
        return
    if member.role == "viewer":
        handler._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Viewer role cannot perform write actions.")
        return
    ok, data = handler._read_json_body(require_object=True)
    if not ok:
        return
    org = member.organization_key
    toolkit = _make_live_toolkit(handler, member)
    if path == "/app/api/decisions":
        allowed = frozenset({
            "organization_key",
            "project_key",
            "review_label",
            "decision_statement",
            "recorded_by",
            "confirmed_by_human",
            "idempotency_key",
            "linked_entity_ids",
        })
        required = frozenset({"project_key", "review_label", "decision_statement", "recorded_by"})
        if not _validate_api_write_payload(handler, member, data, allowed, required):
            return
        res = toolkit.record_review_decision(
            organization_key=org,
            project_key=data["project_key"],
            review_label=data["review_label"],
            decision_statement=data["decision_statement"],
            recorded_by=data["recorded_by"],
            confirmed_by_human=data.get("confirmed_by_human") is True,
            idempotency_key=data.get("idempotency_key"),
            linked_entity_ids=data.get("linked_entity_ids"),
        )
        _send_toolkit_result(handler, res, success_status=HTTPStatus.CREATED)
        return
    if path == "/app/api/commitments":
        allowed = frozenset({
            "organization_key",
            "project_key",
            "origin_review_label",
            "summary",
            "owner",
            "due_at",
            "recorded_by",
            "confirmed_by_human",
            "idempotency_key",
            "origin_decision_id",
            "verification_criteria",
        })
        required = frozenset({"project_key", "origin_review_label", "summary", "owner", "due_at", "recorded_by"})
        if not _validate_api_write_payload(handler, member, data, allowed, required):
            return
        res = toolkit.create_commitment(
            organization_key=org,
            project_key=data["project_key"],
            origin_review_label=data["origin_review_label"],
            summary=data["summary"],
            owner=data["owner"],
            due_at=data["due_at"],
            recorded_by=data["recorded_by"],
            confirmed_by_human=data.get("confirmed_by_human") is True,
            idempotency_key=data.get("idempotency_key"),
            origin_decision_id=data.get("origin_decision_id"),
            verification_criteria=data.get("verification_criteria"),
        )
        _send_toolkit_result(handler, res, success_status=HTTPStatus.CREATED)
        return
    if path == "/app/api/dispositions":
        allowed = frozenset({
            "organization_key",
            "project_key",
            "review_label",
            "finding_id",
            "disposition",
            "confirmed_by_human",
            "rationale",
            "recorded_by",
            "idempotency_key",
        })
        required = frozenset({"project_key", "review_label", "finding_id", "disposition"})
        if not _validate_api_write_payload(handler, member, data, allowed, required):
            return
        res = toolkit.record_finding_disposition(
            organization_key=org,
            project_key=data["project_key"],
            review_label=data["review_label"],
            finding_id=data["finding_id"],
            disposition=data["disposition"],
            confirmed_by_human=data.get("confirmed_by_human") is True,
            rationale=data.get("rationale"),
            recorded_by=(
                member.principal_id
                if "recorded_by" not in data or data["recorded_by"] is None
                else data["recorded_by"]
            ),
            idempotency_key=data.get("idempotency_key"),
        )
        _send_toolkit_result(handler, res, success_status=HTTPStatus.CREATED)
        return
    handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")


def _handle_app_api_patch(handler: Any, issuer: OAuthIssuer, path: str) -> None:
    _raw_sid, sess, member = _resolve_live_app_session(handler, issuer, is_api=True)
    if member is None:
        return
    if not _require_api_csrf_and_origin(handler, issuer, sess):
        return
    if path.startswith("/app/api/admin/"):
        _handle_app_admin_patch(handler, member, path)
        return
    if member.role == "viewer":
        handler._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Viewer role cannot perform write actions.")
        return
    parts = path.split("/")
    if len(parts) == 5 and parts[1:4] == ["app", "api", "commitments"]:
        try:
            commitment_id = unquote(parts[4], errors="strict")
        except UnicodeDecodeError:
            handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid commitment_id.")
            return
        ok, data = handler._read_json_body(require_object=True)
        if not ok:
            return
        allowed = frozenset({
            "organization_key",
            "project_key",
            "new_status",
            "confirmed_by_human",
            "review_label",
            "note",
            "superseded_by_commitment_id",
            "recorded_by",
            "idempotency_key",
        })
        required = frozenset({"project_key", "new_status"})
        if not _validate_api_write_payload(handler, member, data, allowed, required):
            return
        toolkit = _make_live_toolkit(handler, member)
        res = toolkit.update_commitment_status(
            organization_key=member.organization_key,
            project_key=data["project_key"],
            commitment_id=commitment_id,
            new_status=data["new_status"],
            confirmed_by_human=data.get("confirmed_by_human") is True,
            review_label=data.get("review_label"),
            note=data.get("note"),
            superseded_by_commitment_id=data.get("superseded_by_commitment_id"),
            recorded_by=(
                member.principal_id
                if "recorded_by" not in data or data["recorded_by"] is None
                else data["recorded_by"]
            ),
            idempotency_key=data.get("idempotency_key"),
        )
        _send_toolkit_result(handler, res)
        return
    handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")


def _require_admin_member(handler: Any, member: Any) -> bool:
    if member.role != "org_admin":
        handler._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Admin role required.")
        return False
    return True


def _handle_app_admin_get(handler: Any, member: Any, path: str, query: str) -> None:
    if not _require_admin_member(handler, member):
        return
    org = member.organization_key
    if path == "/app/api/admin/members":
        params = _parse_single_query(handler, query, frozenset({"organization_key"}))
        if params is None:
            return
        if "organization_key" in params and not _check_api_org(handler, member, params["organization_key"]):
            return
        handler._serve_admin_members_list(org)
        return
    if path == "/app/api/admin/audit":
        params = _parse_single_query(handler, query, frozenset({"limit", "offset", "organization_key"}))
        if params is None:
            return
        if "organization_key" in params and not _check_api_org(handler, member, params["organization_key"]):
            return
        handler._serve_admin_audit(org, params)
        return
    handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")


def _handle_app_admin_post(handler: Any, member: Any, path: str) -> None:
    if not _require_admin_member(handler, member):
        return
    org = member.organization_key
    if path == "/app/api/admin/members":
        ok, data = handler._read_json_body(require_object=True)
        if not ok:
            return
        handler._serve_admin_create_member(org, member.principal_id, data)
        return

    parts = path.split("/")
    if len(parts) == 7 and parts[1:5] == ["app", "api", "admin", "members"] and parts[6] == "password":
        try:
            target_pid = validate_principal_id(unquote(parts[5], errors="strict"))
        except (UnicodeDecodeError, AuthValidationError):
            handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid principal_id.")
            return
        ok, data = handler._read_json_body(require_object=True)
        if not ok:
            return
        handler._serve_admin_set_password(org, member.principal_id, target_pid, data)
        return

    if len(parts) == 7 and parts[1:5] == ["app", "api", "admin", "members"] and parts[6] == "rotate-token":
        try:
            target_pid = validate_principal_id(unquote(parts[5], errors="strict"))
        except (UnicodeDecodeError, AuthValidationError):
            handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid principal_id.")
            return
        ok, data = handler._read_json_body(allow_empty=True, require_object=True)
        if not ok:
            return
        handler._serve_admin_rotate_token(org, member.principal_id, target_pid, data)
        return

    handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")


def _handle_app_admin_patch(handler: Any, member: Any, path: str) -> None:
    if not _require_admin_member(handler, member):
        return
    parts = path.split("/")
    if not (len(parts) == 6 and parts[1:5] == ["app", "api", "admin", "members"]):
        handler._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
        return
    try:
        target_pid = validate_principal_id(unquote(parts[5], errors="strict"))
    except (UnicodeDecodeError, AuthValidationError):
        handler._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid principal_id.")
        return
    ok, data = handler._read_json_body(require_object=True)
    if not ok:
        return
    handler._serve_admin_update_member(member.organization_key, member.principal_id, target_pid, data)
