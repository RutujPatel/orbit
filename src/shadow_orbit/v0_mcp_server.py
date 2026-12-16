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
                        "text": json.dumps(
                            response_payload,
                            sort_keys=True,
                            separators=(",", ":"),
                            ensure_ascii=False,
                        ),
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
