"""Zero-dependency JSON-RPC 2.0 MCP stdio server wrapping OrbitV0Toolkit.

Supports `initialize`, `notifications/initialized`, `ping`, `tools/list`,
and `tools/call` strictly over stdin/stdout JSON-RPC lines. Diagnostics are
emitted only to `stderr`; non-JSON-RPC text is never written to `stdout`.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from typing import Any, TextIO

from shadow_orbit import __version__
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import TOOL_SCHEMAS, OrbitV0Toolkit
from shadow_orbit.v0_ui import (
    MCP_APP_MIME_TYPE,
    MCP_UI_EXTENSION_ID,
    attach_tool_ui_meta,
    list_mcp_ui_resources,
    read_mcp_ui_resource,
)

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = (
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
    "2025-11-25",
    "2026-07-28",
)
SERVER_INFO = {"name": "shadow-orbit-v0", "version": __version__}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": err,
    }


def _jsonrpc_result(req_id: Any, result: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": result,
    }


_READ_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "list_accessible_projects",
        "get_review_summary",
        "get_finding_evidence",
        "compare_review_periods",
        "investigate_delivery_question",
    }
)


def _append_freshness_line(lines: list[str], data: dict[str, Any]) -> None:
    fresh = data.get("freshness") or {}
    if fresh:
        lines.append(
            f"Freshness: cutoff={fresh.get('source_cutoff_at')} | verified={fresh.get('verified_at')} | "
            f"cache={'cached' if fresh.get('served_from_cache') else 'fresh'}"
        )


def _format_mcp_tool_text(tool_name: str, payload: dict[str, Any]) -> str:
    """Render a compact text summary for read tools while keeping JSON for errors and writes."""
    if not payload.get("ok") or tool_name not in _READ_TOOL_NAMES:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    data = payload.get("data")
    if not isinstance(data, dict):
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    lines: list[str] = []
    if tool_name == "list_accessible_projects":
        org = data.get("organization_key") or ""
        scope = data.get("access_scope") or ""
        projects = data.get("projects") or []
        lines.append(f"ORBIT {tool_name} ({org}, scope={scope}, count={data.get('project_count', len(projects))})")
        for row in projects[:20]:
            lines.append(
                f"- {row.get('project_key')}: snapshots={row.get('snapshot_count')}, "
                f"latest={row.get('latest_review_label')}, cutoff={row.get('latest_review_cutoff_at')}"
            )
    elif tool_name == "get_review_summary":
        rev = data.get("review") or {}
        projs = data.get("projects_included") or ([rev.get("project_key")] if rev.get("project_key") else [])
        lines.append(f"ORBIT {tool_name} ({', '.join(str(p) for p in projs)} · {rev.get('label')})")
        _append_freshness_line(lines, data)
        findings = data.get("finding_summaries") or []
        lines.append(f"Findings ({len(findings)}):")
        for f in findings[:20]:
            url_part = f" | {f['source_url']}" if f.get("source_url") else ""
            lines.append(
                f"- [{f.get('rule')}] {f.get('finding_id')} | {f.get('subject')} | "
                f"{str(f.get('one_line_summary') or '')[:140]}{url_part}"
            )
        if len(findings) > 20:
            lines.append(f"  (+{len(findings) - 20} more in structuredContent)")
        obs = data.get("observational_summary") or {}
        if obs:
            lines.append(
                f"Observational rollup: counts={obs.get('counts_by_rule')} "
                f"(omitted_by_default={obs.get('omitted_by_default')})"
            )
        if data.get("digests_omitted_by_default"):
            lines.append(
                f"Portfolio digests omitted by default (work_items_total={data.get('work_item_digest_total')}; pass include_digests=true)."
            )
        open_comms = [c for c in (data.get("commitments") or []) if str(c.get("status", "")).lower() == "open"]
        if open_comms:
            lines.append(f"Open commitments ({len(open_comms)}):")
            for c in open_comms[:10]:
                cid = c.get("commitment_id") or c.get("external_key")
                lines.append(f"- {cid} (open): {str(c.get('summary') or '')[:120]}")
    elif tool_name == "compare_review_periods":
        projs = data.get("projects_included") or ([data.get("project_key")] if data.get("project_key") else [])
        lines.append(
            f"ORBIT {tool_name} ({', '.join(str(p) for p in projs)} · "
            f"{data.get('prior_review_label')} -> {data.get('current_review_label')})"
        )
        _append_freshness_line(lines, data)
        new_f = data.get("newly_appeared_findings") or []
        res_f = data.get("resolved_findings") or []
        per_f = data.get("persisting_findings") or []
        un_f = data.get("unable_to_reassess_findings") or []
        lines.append(
            f"Transitions: new={len(new_f)}, resolved={len(res_f)}, persisting={len(per_f)}, unable_to_reassess={len(un_f)}"
        )
        for bucket, rows in (("new", new_f), ("resolved", res_f), ("unable", un_f), ("persisting", per_f)):
            for f in rows[:5]:
                fid = f.get("finding_id") or f.get("current_finding_id") or f.get("prior_finding_id")
                url_part = f" | {f['source_url']}" if f.get("source_url") else ""
                lines.append(f"- [{bucket}] {fid} ({','.join(f.get('rules') or [])}) | {f.get('subject')}{url_part}")
            if len(rows) > 5:
                lines.append(f"  (+{len(rows) - 5} more {bucket} in structuredContent)")
        obs = data.get("observational_summary") or {}
        if obs:
            lines.append(f"Observational rollup: counts={obs.get('counts_by_rule')} (omitted_by_default={obs.get('omitted_by_default')})")
    elif tool_name == "get_finding_evidence":
        f = data.get("finding") or {}
        fid = f.get("finding_id") or ""
        subj = f.get("subject_key") or (f.get("subject_ref") or {}).get("entity_id") or ""
        rule = f.get("rule_id") or ", ".join(f.get("rule_keys") or [])
        lines.append(f"ORBIT {tool_name} (track={data.get('track')}, finding_id={fid}, rule={rule}, subject={subj})")
        _append_freshness_line(lines, data)
        for r in (data.get("live_dereference") or [])[:15]:
            url_part = f" | {r['source_url']}" if r.get("source_url") else ""
            lines.append(f"- {r.get('status')} {r.get('record_locator')}{url_part}")
    elif tool_name == "investigate_delivery_question":
        projs = data.get("projects_included") or []
        pg = data.get("pagination") or {}
        lines.append(f"ORBIT {tool_name} ({', '.join(str(p) for p in projs) or data.get('review_label')} · offset={pg.get('offset')}, limit={pg.get('limit')}, has_more={pg.get('has_more')})")
        _append_freshness_line(lines, data)
        for fa in (data.get("track_a_findings") or [])[:10]:
            url_part = f" | {fa['source_url']}" if fa.get("source_url") else ""
            rules = ", ".join(fa.get("rule_keys") or [])
            lines.append(f"- [{rules}] {fa.get('finding_id')} | {fa.get('subject_key')} | {str(fa.get('condition_summary') or '')[:120]}{url_part}")
        for fb in (data.get("track_b_findings") or [])[:10]:
            url_part = f" | {fb['source_url']}" if fb.get("source_url") else ""
            subj = (fb.get("subject_ref") or {}).get("entity_id") or ""
            lines.append(f"- [{fb.get('rule_id')}] {fb.get('finding_id')} | {subj} | {str(fb.get('deterministic_explanation') or '')[:120]}{url_part}")
        for wi in (data.get("work_items") or [])[:10]:
            url_part = f" | {wi['source_url']}" if wi.get("source_url") else ""
            wi_status = wi.get("source_status") or wi.get("status_category") or "unknown"
            lines.append(f"- WI {wi.get('key')} ({wi_status}){url_part}")
        for ce in (data.get("code_entities") or [])[:10]:
            url_part = f" | {ce['source_url']}" if ce.get("source_url") else ""
            lines.append(f"- Code {ce.get('entity_id')}{url_part}")

    if data.get("scope_warning"):
        lines.append(f"Scope note: {data['scope_warning']}")
    if data.get("omitted_projects"):
        lines.append(f"Omitted projects: {data['omitted_projects']}")
    lines.append("Full structured fields are available in structuredContent.")
    return "\n".join(lines)


def handle_jsonrpc_message(
    message: Any,
    toolkit: OrbitV0Toolkit,
) -> dict[str, Any] | None:
    """Handle one parsed JSON-RPC 2.0 request/notification message in-process."""
    if not isinstance(message, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: message must be an object.")

    req_id = message.get("id")
    if message.get("jsonrpc") != "2.0":
        return _jsonrpc_error(req_id, -32600, "Invalid Request: jsonrpc must be '2.0'.")

    method = message.get("method")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id, -32600, "Invalid Request: method must be a non-empty string.")

    params = message.get("params")

    # Notification (no id, or notifications/* with no id)
    if "id" not in message:
        return None

    if method == "notifications/initialized":
        return _jsonrpc_result(req_id, {})

    if method == "initialize":
        requested_version = (
            params.get("protocolVersion") if isinstance(params, dict) else None
        )
        negotiated_version = (
            requested_version
            if isinstance(requested_version, str)
            and requested_version in SUPPORTED_PROTOCOL_VERSIONS
            else PROTOCOL_VERSION
        )
        return _jsonrpc_result(
            req_id,
            {
                "protocolVersion": negotiated_version,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False},
                    "extensions": {
                        MCP_UI_EXTENSION_ID: {"mimeTypes": [MCP_APP_MIME_TYPE]},
                    },
                },
                "serverInfo": SERVER_INFO,
            },
        )

    if method == "ping":
        return _jsonrpc_result(req_id, {})

    if method == "tools/list":
        return _jsonrpc_result(req_id, {"tools": attach_tool_ui_meta(TOOL_SCHEMAS)})

    if method == "resources/list":
        return _jsonrpc_result(req_id, {"resources": list_mcp_ui_resources()})

    if method == "resources/read":
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object.")
        uri = params.get("uri")
        if not isinstance(uri, str) or not uri:
            return _jsonrpc_error(req_id, -32602, "Invalid params: resource 'uri' must be a non-empty string.")
        item = read_mcp_ui_resource(uri)
        if item is None:
            return _jsonrpc_error(req_id, -32002, f"Resource not found: {uri!r}.")
        return _jsonrpc_result(req_id, {"contents": [item]})

    if method == "tools/call":
        if not isinstance(params, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: expected object.")

        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return _jsonrpc_error(req_id, -32602, "Invalid params: tool 'name' must be a non-empty string.")

        arguments = params.get("arguments", {})
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _jsonrpc_error(req_id, -32602, "Invalid params: 'arguments' must be an object.")

        known_names = {schema["name"] for schema in TOOL_SCHEMAS}
        if tool_name not in known_names or not hasattr(toolkit, tool_name):
            return _jsonrpc_error(req_id, -32601, f"Unknown tool: {tool_name!r}.")

        fn = getattr(toolkit, tool_name)
        sig = inspect.signature(fn)
        try:
            sig.bind(**arguments)
        except TypeError as exc:
            return _jsonrpc_error(req_id, -32602, f"Invalid tool arguments: {exc}")

        try:
            response_payload = fn(**arguments)
        except Exception:  # noqa: BLE001
            return _jsonrpc_error(req_id, -32603, "Internal error.")

        return _jsonrpc_result(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": _format_mcp_tool_text(tool_name, response_payload),
                    }
                ],
                "structuredContent": response_payload,
                "isError": not bool(response_payload.get("ok")),
            },
        )

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method!r}.")


def serve_stdio(
    toolkit: OrbitV0Toolkit,
    *,
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
    stderr: TextIO = sys.stderr,
) -> int:
    """Run synchronous line-delimited JSON-RPC 2.0 loop over stdin/stdout."""
    del stderr  # Reserved for operator diagnostics; never log secrets or write to stdout.
    for raw_line in stdin:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            message = json.loads(stripped)
        except json.JSONDecodeError as exc:
            resp = _jsonrpc_error(None, -32700, f"Parse error: {exc}")
            stdout.write(json.dumps(resp, separators=(",", ":"), ensure_ascii=False) + "\n")
            stdout.flush()
            continue

        try:
            reply = handle_jsonrpc_message(message, toolkit)
        except Exception:  # noqa: BLE001
            req_id = message.get("id") if isinstance(message, dict) else None
            reply = _jsonrpc_error(req_id, -32603, "Internal error.")

        if reply is not None:
            stdout.write(json.dumps(reply, separators=(",", ":"), ensure_ascii=False) + "\n")
            stdout.flush()
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="shadow-orbit-v0-mcp",
        description="Shadow ORBIT V0 read/governed-write MCP stdio server.",
    )
    parser.add_argument(
        "--store-dir",
        default=None,
        help="Path to LocalOrbitStore root directory (overrides ORBIT_STORE_DIR).",
    )
    parser.add_argument(
        "--default-organization-key",
        default=None,
        help=(
            "Optional default tenant organization_key used when callers omit "
            "organization_key in multi-organization stores."
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    store_dir = args.store_dir or os.environ.get("ORBIT_STORE_DIR")
    if not store_dir:
        sys.stderr.write(
            "Error: --store-dir or ORBIT_STORE_DIR environment variable is required.\n"
        )
        return 2
    try:
        store = LocalOrbitStore(store_dir)
    except OSError as exc:
        sys.stderr.write(f"Error initializing store directory {store_dir!r}: {exc}\n")
        return 2
    try:
        toolkit = OrbitV0Toolkit(
            store,
            default_organization_key=args.default_organization_key,
        )
    except ValueError as exc:
        sys.stderr.write(f"Error validating --default-organization-key: {exc}\n")
        return 2
    return serve_stdio(toolkit)


if __name__ == "__main__":
    raise SystemExit(main())
