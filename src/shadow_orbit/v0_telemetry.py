"""Opt-in operational events for the local pilot. No request or fixture payloads."""

import fcntl
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

from shadow_orbit.v0_review import VALID_SOURCE_COVERAGE_STATUSES
from shadow_orbit.v0_tools import TOOL_SCHEMAS

_HTTP_FIELDS = (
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
)
_SYNC_FIELDS = (
    "sync_run_id",
    "organization_key",
    "project_key",
    "review_label",
    "status",
    "jira_status",
    "github_status",
)
_COMMON = ("ok", "error_code", "latency_ms")
_ENUMS = {
    "method": ({"GET", "POST", "DELETE", "PUT", "PATCH", "OPTIONS", "HEAD"}, "unknown"),
    "endpoint": ({"/healthz", "/mcp", "/brief", "/admin", "/.well-known", "/oauth", "/app"}, "/other"),
    "rpc_method": (
        {
            "initialize",
            "ping",
            "tools/list",
            "tools/call",
            "resources/list",
            "resources/read",
            "notifications/initialized",
        },
        "unknown",
    ),
    "tool_name": ({tool["name"] for tool in TOOL_SCHEMAS}, "unknown"),
    "status": ({"success", "failed", "skipped_locked", "skipped_existing", "dry_run"}, "failed"),
    "error_code": (
        {
            "ACCESS_DENIED",
            "BODY_TOO_LARGE",
            "CONFIRMATION_REQUIRED",
            "CONFLICT",
            "CSRF_FAILED",
            "FINDING_NOT_FOUND",
            "HTTP_ERROR",
            "INTEGRITY_ERROR",
            "INTERNAL_ERROR",
            "INVALID_CLIENT",
            "INVALID_CLIENT_METADATA",
            "INVALID_GRANT",
            "INVALID_INPUT",
            "INVALID_LENGTH",
            "INVALID_PARAMS",
            "INVALID_PROTOCOL_VERSION",
            "INVALID_REDIRECT_URI",
            "INVALID_REQUEST",
            "INVALID_SCOPE",
            "INVALID_TARGET",
            "METHOD_NOT_ALLOWED",
            "METHOD_NOT_FOUND",
            "NOT_FOUND",
            "ORIGIN_DENIED",
            "PARSE_ERROR",
            "RATE_LIMITED",
            "SESSION_NOT_FOUND",
            "SNAPSHOT_NOT_FOUND",
            "SYNC_FAILED",
            "TENANT_MISMATCH",
            "UNAUTHORIZED",
            "UNSUPPORTED_GRANT_TYPE",
            "UNSUPPORTED_MEDIA_TYPE",
        },
        "INTERNAL_ERROR",
    ),
}
_PATTERNS = {
    "request_id": r"req_[0-9a-f]{16}",
    "sync_run_id": r"sync_[0-9a-f]{16}",
    "session_id_hash": r"[0-9a-f]{12}",
}


def hash_session_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode()).hexdigest()[:12]


def _field(key: str, value: Any) -> Any:
    if value is None:
        return None
    if key in _ENUMS:
        choices, default = _ENUMS[key]
        return value if isinstance(value, str) and value in choices else default
    if key in {"jira_status", "github_status"}:
        return value if isinstance(value, str) and value in VALID_SOURCE_COVERAGE_STATUSES else None
    if key == "ok":
        return value if type(value) is bool else None
    if key in {"http_status", "latency_ms"}:
        return value if type(value) is int and value >= 0 else None
    pattern = _PATTERNS.get(key, r"[A-Za-z0-9][A-Za-z0-9._@-]{0,254}")
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


class TelemetryLogger:
    def __init__(self, path: Path | None):
        self.path = path
        self._lock = Lock()
        self._warned = False

    def write(self, event: dict[str, Any]) -> None:
        kind = event.get("event_type")
        if self.path is None or kind not in ("http_request", "sync_run"):
            return
        row = {"event_type": kind, "timestamp": datetime.now(UTC).isoformat()}
        fields = _HTTP_FIELDS if kind == "http_request" else _SYNC_FIELDS
        row.update({k: _field(k, event.get(k)) for k in fields + _COMMON})
        data = (json.dumps(row, separators=(",", ":")) + "\n").encode()
        with self._lock:
            try:
                with os.fdopen(
                    os.open(
                        self.path,
                        os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
                        0o600,
                    ),
                    "ab",
                ) as stream:
                    fcntl.flock(stream, fcntl.LOCK_EX)
                    stream.write(data)
                    stream.flush()
            except (OSError, ValueError):
                if not self._warned:
                    self._warned = True
                    try:
                        print("ORBIT usage log unavailable.", file=sys.stderr)
                    except (OSError, ValueError):
                        pass


def summarize_usage_log(path: Path) -> dict[str, Any]:
    days: dict[str, set[str]] = defaultdict(set)
    sessions: set[str] = set()
    tools, errors, sync = Counter(), Counter(), Counter()
    latencies: list[int] = []
    requests = 0
    # Readers share the writer's lock so an in-flight append cannot look like a torn row.
    with path.open(encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            kind = row["event_type"]
            if kind not in ("http_request", "sync_run"):
                continue
            if row.get("ok") is False and row.get("error_code"):
                errors[row["error_code"]] += 1
            if kind == "sync_run":
                sync[row["status"]] += 1
                continue
            requests += 1
            if row.get("principal_id") and row.get("organization_key"):
                when = datetime.fromisoformat(row["timestamp"])
                if when.utcoffset() is None:
                    raise ValueError("Missing timestamp offset.")
                principal = f"{row['organization_key']}/{row['principal_id']}"
                days[principal].add(when.astimezone(UTC).date().isoformat())
            if row.get("session_id_hash"):
                sessions.add(row["session_id_hash"])
            if row.get("rpc_method") == "tools/call" and row.get("tool_name"):
                tools[row["tool_name"]] += 1
            if type(row.get("latency_ms")) is int:
                latencies.append(row["latency_ms"])
    latencies.sort()

    def percentile(p: float) -> int | None:
        return latencies[math.ceil(p * len(latencies)) - 1] if latencies else None

    return {
        "http_requests": requests,
        "active_principals": len(days),
        "active_days_per_principal": {p: len(days[p]) for p in sorted(days)},
        "repeat_principals": sum(len(d) > 1 for d in days.values()),
        "unique_sessions": len(sessions),
        "tool_calls": dict(sorted(tools.items())),
        "errors": dict(sorted(errors.items())),
        "sync_runs": dict(sorted(sync.items())),
        "http_latency_ms": {"p50": percentile(0.50), "p95": percentile(0.95)},
    }


def render_usage_report_text(summary: dict[str, Any]) -> str:
    lines = []
    for key, value in summary.items():
        title = key.replace("_", " ").capitalize()
        if isinstance(value, dict):
            lines.append(title)
            lines.extend(
                f"  {name}  {count if count is not None else 'n/a'}" for name, count in value.items()
            )
            if not value:
                lines.append("  (none)")
        else:
            lines.append(f"{title}  {value}")
    return "\n".join(lines)
