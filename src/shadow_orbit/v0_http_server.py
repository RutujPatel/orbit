"""Bearer-authenticated MCP Streamable HTTP and a frozen review brief."""

from __future__ import annotations

import argparse
import hmac
import json
import math
import os
import secrets
import signal
import sys
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import parse_qs, parse_qsl, unquote, urlsplit

from shadow_orbit.v0_auth import (
    _UNSET,
    DEFAULT_AUDIT_LIMIT,
    MAX_AUDIT_LIMIT,
    VALID_ROLES,
    AuthConflictError,
    AuthIntegrityError,
    AuthNotFoundError,
    AuthStoreError,
    AuthValidationError,
    FailedAuthLimiter,
    LocalAuthStore,
    parse_store_token,
    validate_principal_id,
)
from shadow_orbit.v0_mcp_server import (
    SUPPORTED_PROTOCOL_VERSIONS,
    _jsonrpc_error,
    _jsonrpc_result,
    handle_jsonrpc_message,
)
from shadow_orbit.v0_oauth import (
    MAX_DCR_BODY_BYTES,
    ROLE_MAX_SCOPES,
    AuthCodeStore,
    BrowserSessionStore,
    LocalOAuthStore,
    OAuthIssuer,
    OAuthProtocolError,
    authorization_server_metadata,
    protected_resource_metadata,
    validate_oauth_issuer,
)
from shadow_orbit.v0_review import render_v0_review_markdown
from shadow_orbit.v0_store import (
    LocalOrbitStore,
    OrbitStoreError,
    SnapshotNotFoundError,
    TenantIsolationError,
    validate_tenant_identifier,
)
from shadow_orbit.v0_telemetry import TelemetryLogger, hash_session_id
from shadow_orbit.v0_tools import (
    TOOL_SCHEMAS,
    OrbitV0Toolkit,
    _is_portfolio_project_key,
)

_WRITE_TOOLS: frozenset[str] = frozenset(
    schema["name"]
    for schema in TOOL_SCHEMAS
    if schema.get("annotations", {}).get("readOnlyHint") is False
)

_DEFAULT_HTTP_VERSION = "2025-03-26"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_PORTFOLIO_READ_TOOLS = frozenset({
    "get_review_summary",
    "compare_review_periods",
    "investigate_delivery_question",
})
_NO_PROJECT_READ_TOOLS = frozenset({"list_accessible_projects"})


def _origin_host(value: str) -> tuple[str, str] | None:
    """Accept only a serialized web origin, with an optional valid port."""
    if not isinstance(value, str) or not value.isascii() or any(char.isspace() for char in value):
        return None
    try:
        origin = urlsplit(value)
        host = origin.hostname
        port = origin.port
    except ValueError:
        return None
    if origin.scheme not in {"http", "https"} or not host:
        return None
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority = f"{authority}:{port}"
    if value != f"{origin.scheme}://{authority}":
        return None
    return origin.scheme, host


def _comma_separated(value: str) -> frozenset[str]:
    return frozenset(part.strip() for part in value.split(",") if part.strip())


@dataclass(frozen=True, slots=True)
class HttpAuthPrincipal:
    principal_id: str
    organization_key: str
    token: str = field(repr=False)
    allowed_project_keys: frozenset[str] | None = None
    role: str = "review_manager"
    scopes: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.principal_id, str) or not self.principal_id.strip():
            raise ValueError("principal_id must be a non-empty string.")
        if not isinstance(self.role, str) or self.role not in VALID_ROLES:
            raise ValueError("role must be one of: org_admin, review_manager, viewer.")
        if (
            not isinstance(self.token, str)
            or not self.token
            or not self.token.isascii()
            or not self.token.isprintable()
            or any(char.isspace() for char in self.token)
        ):
            raise ValueError("Each principal must have a non-empty bearer credential.")
        try:
            validate_tenant_identifier(self.organization_key, "organization_key")
            if self.allowed_project_keys is not None:
                if not isinstance(self.allowed_project_keys, (frozenset, set, list, tuple)):
                    raise ValueError("allowed_project_keys must be a collection.")
                for key in self.allowed_project_keys:
                    validate_tenant_identifier(key, "project_key")
                    if _is_portfolio_project_key(key):
                        raise ValueError("Reserved portfolio key cannot appear in allowed_project_keys.")
                object.__setattr__(self, "allowed_project_keys", frozenset(self.allowed_project_keys))
        except (TypeError, ValueError):
            raise ValueError("Invalid principal organization or project scope.") from None

    @property
    def identity(self) -> tuple[str, str]:
        return self.principal_id, self.organization_key

    def can_access(self, project_key: Any) -> bool:
        return (
            self.allowed_project_keys is None
            or (
                isinstance(project_key, str)
                and not _is_portfolio_project_key(project_key)
                and project_key in self.allowed_project_keys
            )
        )

    def has_scope(self, scope: str) -> bool:
        effective = ROLE_MAX_SCOPES[self.role] if self.scopes is None else self.scopes
        return scope in effective


@dataclass(frozen=True, slots=True)
class HttpServerConfig:
    principals: tuple[HttpAuthPrincipal, ...]
    # None enables the port-independent loopback policy. An explicit empty set accepts no Origin.
    allowed_origins: frozenset[str] | None = None
    max_body_bytes: int = 262_144
    max_sessions: int = 256
    session_ttl_seconds: float = 86_400.0
    usage_log_path: Path | None = None
    allow_empty_principals: bool = False
    trust_proxy_headers: bool = False
    oauth_issuer: OAuthIssuer | None = None

    def __post_init__(self) -> None:
        principals = tuple(self.principals)
        if (not principals and not self.allow_empty_principals) or not all(
            isinstance(value, HttpAuthPrincipal) for value in principals
        ):
            raise ValueError("At least one valid authentication principal is required.")
        if len({principal.token for principal in principals}) != len(principals):
            raise ValueError("Authentication credentials must be unique.")
        object.__setattr__(self, "principals", principals)
        if self.allowed_origins is not None:
            origins = frozenset(self.allowed_origins)
            if any(_origin_host(origin) is None for origin in origins):
                raise ValueError("Allowed origins must be exact web origins.")
            object.__setattr__(self, "allowed_origins", origins)
        if type(self.max_body_bytes) is not int or self.max_body_bytes < 1:
            raise ValueError("max_body_bytes must be a positive integer.")
        if type(self.max_sessions) is not int or self.max_sessions < 1:
            raise ValueError("max_sessions must be a positive integer.")
        ttl = self.session_ttl_seconds
        if type(ttl) not in {int, float} or not 0 < ttl < math.inf:
            raise ValueError("session_ttl_seconds must be a finite positive number.")
        if isinstance(self.oauth_issuer, str):
            object.__setattr__(self, "oauth_issuer", validate_oauth_issuer(self.oauth_issuer))
        elif self.oauth_issuer is not None and not isinstance(self.oauth_issuer, OAuthIssuer):
            raise ValueError("oauth_issuer must be an OAuthIssuer or URL string.")

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        allowed_origins: str | None = None,
        allow_empty_principals: bool = False,
        oauth_issuer: str | None = None,
    ) -> HttpServerConfig:
        env = os.environ if environ is None else environ
        try:
            if "ORBIT_AUTH_PRINCIPALS_JSON" in env:
                records = json.loads(env["ORBIT_AUTH_PRINCIPALS_JSON"])
                if not isinstance(records, list):
                    raise ValueError("Expected a list of principals.")
                principals = tuple(HttpAuthPrincipal(**row) for row in records)
            elif "ORBIT_AUTH_TOKEN" in env or not allow_empty_principals:
                projects = env.get("ORBIT_ALLOWED_PROJECTS")
                principals = (HttpAuthPrincipal(
                    env.get("ORBIT_PRINCIPAL_ID", "pilot-operator"),
                    env.get("ORBIT_ORGANIZATION_KEY", ""),
                    env.get("ORBIT_AUTH_TOKEN", ""),
                    _comma_separated(projects) if projects is not None else None,
                ),)
            else:
                principals = ()
        except (TypeError, ValueError):
            raise ValueError("Invalid ORBIT authentication configuration.") from None
        origin_setting = allowed_origins if allowed_origins is not None else env.get("ORBIT_ALLOWED_ORIGINS")
        trust_proxy = env.get("ORBIT_TRUST_PROXY", "").strip() == "1"
        raw_issuer = oauth_issuer if oauth_issuer is not None else env.get("ORBIT_OAUTH_ISSUER")
        parsed_issuer = validate_oauth_issuer(raw_issuer) if raw_issuer and raw_issuer.strip() else None
        return cls(
            principals=principals,
            usage_log_path=Path(env["ORBIT_USAGE_LOG_PATH"]) if env.get("ORBIT_USAGE_LOG_PATH") else None,
            allowed_origins=_comma_separated(origin_setting) if origin_setting is not None else None,
            allow_empty_principals=allow_empty_principals,
            trust_proxy_headers=trust_proxy,
            oauth_issuer=parsed_issuer,
        )

    def permits_origin(self, value: str) -> bool:
        if self.allowed_origins is not None:
            return value in self.allowed_origins
        origin = _origin_host(value)
        return origin is not None and origin[0] == "http" and origin[1] in _LOOPBACK_HOSTS


class _PrincipalStore(LocalOrbitStore):
    """Keep toolkit lookups, including its sibling-project queries, inside the principal's scope."""

    def __init__(self, store: LocalOrbitStore, principal: HttpAuthPrincipal) -> None:
        super().__init__(store.root_dir)
        self._principal = principal

    def _project_dir(self, organization_key: str, project_key: str) -> Path:
        if organization_key != self._principal.organization_key or not self._principal.can_access(project_key):
            raise TenantIsolationError("Access denied.")
        return super()._project_dir(organization_key, project_key)

    def list_projects(self, organization_key: str) -> list[str]:
        if organization_key != self._principal.organization_key:
            raise TenantIsolationError("Access denied.")
        return [
            key for key in super().list_projects(organization_key)
            if self._principal.can_access(key)
        ]

    def accessible_project_scope(self, organization_key: str) -> tuple[str, list[str]]:
        """Expose configured allowlist merged with disk projects solely for list_accessible_projects."""
        if organization_key != self._principal.organization_key:
            raise TenantIsolationError("Access denied.")
        disk = self.list_projects(organization_key)
        if self._principal.allowed_project_keys is None:
            return "ALL_IN_ORG", disk
        return "PROJECT_SCOPED", sorted(set(disk) | self._principal.allowed_project_keys)


@dataclass(slots=True)
class _Session:
    principal_identity: tuple[str, str]
    protocol_version: str
    last_accessed: float


class _OrbitHTTPServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(
        self,
        address: tuple[str, int],
        store: LocalOrbitStore,
        config: HttpServerConfig,
        clock: Callable[[], float],
        usage_log_path: Path | None,
        auth_limiter: FailedAuthLimiter | None = None,
        oauth_clock: Callable[[], float] | None = None,
        dcr_limiter: FailedAuthLimiter | None = None,
    ) -> None:
        self.telemetry = TelemetryLogger(usage_log_path if usage_log_path is not None else config.usage_log_path)
        self.store = store
        self.auth_store = LocalAuthStore(store.root_dir)
        self.oauth_clock: Callable[[], float] = oauth_clock or time.time
        self.oauth_store = LocalOAuthStore(
            store.root_dir,
            clock=self.oauth_clock,
            dcr_limiter=dcr_limiter,
        )
        self.auth_codes = AuthCodeStore(clock=self.oauth_clock)
        self.browser_sessions = BrowserSessionStore(clock=self.oauth_clock)
        self.config = config
        self.clock = clock
        self.auth_limiter = auth_limiter or FailedAuthLimiter(
            clock=clock,
            trust_proxy_headers=config.trust_proxy_headers,
        )
        self.credentials = tuple((principal.token.encode("ascii"), principal)
                                 for principal in config.principals)
        self.sessions: OrderedDict[str, _Session] = OrderedDict()
        self.session_lock = Lock()
        super().__init__(address, _OrbitHandler)

    def purge_principal_sessions(self, organization_key: str, principal_id: str) -> None:
        target = (principal_id, organization_key)
        with self.session_lock:
            stale = [sid for sid, sess in self.sessions.items() if sess.principal_identity == target]
            for sid in stale:
                del self.sessions[sid]
        self.browser_sessions.purge_principal(organization_key, principal_id)

    def _unauthorized_header(self) -> dict[str, str]:
        if self.config.oauth_issuer is not None:
            meta_url = f"{self.config.oauth_issuer.issuer}/.well-known/oauth-protected-resource/mcp"
            return {"WWW-Authenticate": f'Bearer resource_metadata="{meta_url}"'}
        return {"WWW-Authenticate": "Bearer"}

    @staticmethod
    def _auth_error(
        status: HTTPStatus,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> tuple[HTTPStatus, str, str, dict[str, str]]:
        return (status, code, message, headers or {})

    def _check_rate_limit(
        self,
        client_key: str,
        credential_key: str | None = None,
    ) -> tuple[HTTPStatus, str, str, dict[str, str]] | None:
        wait = self.auth_limiter.retry_after(client_key, credential_key)
        if wait is None:
            return None
        return self._auth_error(
            HTTPStatus.TOO_MANY_REQUESTS,
            "RATE_LIMITED",
            "Too many failed authentication attempts.",
            {"Retry-After": str(wait)},
        )

    def _fail_unauthorized(
        self,
        client_key: str,
        credential_key: str | None = None,
    ) -> tuple[None, tuple[HTTPStatus, str, str, dict[str, str]]]:
        self.auth_limiter.record_failure(client_key, credential_key)
        return None, self._auth_error(
            HTTPStatus.UNAUTHORIZED,
            "UNAUTHORIZED",
            "Authentication required.",
            self._unauthorized_header(),
        )

    def _integrity_auth_error(self) -> tuple[None, tuple[HTTPStatus, str, str, dict[str, str]]]:
        return None, self._auth_error(
            HTTPStatus.INTERNAL_SERVER_ERROR,
            "INTEGRITY_ERROR",
            "Authentication store could not be verified.",
        )

    def _purge_expired_sessions(self, now: float) -> None:
        # Caller holds session_lock. Least recently used sessions are first.
        while self.sessions:
            oldest = next(iter(self.sessions.values()))
            if now - oldest.last_accessed < self.config.session_ttl_seconds:
                break
            self.sessions.popitem(last=False)

    def create_session(self, principal: HttpAuthPrincipal, protocol: str) -> str:
        with self.session_lock:
            now = self.clock()
            self._purge_expired_sessions(now)
            if len(self.sessions) >= self.config.max_sessions:
                self.sessions.popitem(last=False)
            session_id = secrets.token_hex(16)
            self.sessions[session_id] = _Session(principal.identity, protocol, now)
            return session_id

    def authenticate(
        self,
        authorization: list[str],
        client_key: str = "unknown",
    ) -> tuple[HttpAuthPrincipal | None, tuple[HTTPStatus, str, str, dict[str, str]] | None]:
        scheme, _, supplied = (authorization[0] if len(authorization) == 1 else "").partition(" ")
        candidate = supplied if scheme.lower() == "bearer" else ""
        if not candidate:
            limited = self._check_rate_limit(client_key)
            return (None, limited) if limited is not None else self._fail_unauthorized(client_key)

        try:
            parsed = parse_store_token(candidate)
        except AuthValidationError:
            limited = self._check_rate_limit(client_key)
            return (None, limited) if limited is not None else self._fail_unauthorized(client_key)

        if parsed is not None:
            org, cred_id, secret = parsed
            cred_key = f"{org}:{cred_id}"
            limited = self._check_rate_limit(client_key, cred_key)
            if limited is not None:
                return None, limited
            try:
                member = self.auth_store.authenticate_store_token(org, cred_id, secret)
            except AuthIntegrityError:
                return self._integrity_auth_error()
            if member is None:
                return self._fail_unauthorized(client_key, cred_key)
            return (
                HttpAuthPrincipal(
                    member.principal_id,
                    member.organization_key,
                    candidate,
                    member.allowed_project_keys,
                    role=member.role,
                ),
                None,
            )

        limited = self._check_rate_limit(client_key)
        if limited is not None:
            return None, limited
        candidate_bytes = candidate.encode("utf-8")
        authenticated = None
        for token, principal in self.credentials:
            if hmac.compare_digest(candidate_bytes, token):
                authenticated = principal
        if authenticated is None:
            return self._fail_unauthorized(client_key)
        try:
            stored_member = self.auth_store.load_member_for_env_check(
                authenticated.organization_key,
                authenticated.principal_id,
            )
        except AuthIntegrityError:
            return self._integrity_auth_error()
        if stored_member is not None:
            return self._fail_unauthorized(client_key)
        return authenticated, None

    def handle_error(self, request, client_address) -> None:
        # Avoid echoing request details, credentials, and caller-controlled data.
        sys.stderr.write("ORBIT HTTP request failed.\n")


def _tool_access_error(request_id: Any, code: str, message: str) -> dict[str, Any]:
    payload = {"ok": False, "error": {"code": code, "message": message}}
    return _jsonrpc_result(request_id, {
        "content": [{"type": "text", "text": json.dumps(payload, separators=(",", ":"))}],
        "structuredContent": payload,
        "isError": True,
    })


def _reject_json_constant(value: str) -> None:
    raise ValueError("Non-finite JSON constant.")


class _OrbitHandler(BaseHTTPRequestHandler):
    server: _OrbitHTTPServer
    timeout = 10

    def handle_one_request(self) -> None:
        self.started = time.monotonic()
        self.request_id = "req_" + secrets.token_hex(8)
        self._request_token: str | None = None
        self.usage = {"event_type": "http_request", "request_id": self.request_id}
        super().handle_one_request()

    def _usage_project(self, principal: HttpAuthPrincipal, project: Any) -> None:
        if self.server.telemetry.path is None or not isinstance(project, str) or self._contains_credential(project):
            return
        try:
            validate_tenant_identifier(project, "project_key")
            known = principal.allowed_project_keys
            if known is None:
                known = _PrincipalStore(self.server.store, principal).list_projects(principal.organization_key)
            if project in known:
                self.usage["project_key"] = project
        except (ValueError, OSError):
            pass

    def _log_response(self, status: HTTPStatus, payload: Any) -> None:
        if self.server.telemetry.path is None:
            return
        path = getattr(self, "path", "").partition("?")[0]
        endpoint = "/brief" if path.startswith("/brief/") else path
        if endpoint == "/admin" or endpoint.startswith("/admin/"):
            endpoint = "/admin"
        elif endpoint.startswith("/.well-known/"):
            endpoint = "/.well-known"
        elif endpoint == "/oauth" or endpoint.startswith("/oauth/"):
            endpoint = "/oauth"
        if endpoint not in {"/healthz", "/mcp", "/brief", "/admin", "/.well-known", "/oauth"}:
            endpoint = "/other"
        code: Any = None
        if isinstance(payload, dict):
            error = payload.get("error")
            result = payload.get("result")
            if isinstance(result, dict) and result.get("isError"):
                error = result["structuredContent"]["error"]
            if isinstance(error, dict):
                code = error.get("code")
            elif isinstance(error, str):
                code = error.upper()
        if isinstance(code, int):
            code = {-32700: "PARSE_ERROR", -32600: "INVALID_REQUEST", -32601: "METHOD_NOT_FOUND",
                    -32602: "INVALID_PARAMS", -32603: "INTERNAL_ERROR"}.get(code, "INTERNAL_ERROR")
        self.server.telemetry.write({
            **self.usage, "method": getattr(self, "command", None), "endpoint": endpoint,
            "http_status": int(status), "error_code": code, "ok": status < 400 and code is None,
            "latency_ms": round((time.monotonic() - self.started) * 1000),
        })

    def version_string(self) -> str:
        return "orbit-v0-mcp"

    def log_message(self, format, *args) -> None:
        pass

    def send_error(self, code, message=None, explain=None) -> None:
        # BaseHTTPRequestHandler includes parts of invalid requests in its default error body.
        self._error(HTTPStatus(code), "HTTP_ERROR", "HTTP request rejected.")

    def _send(
        self,
        status: HTTPStatus,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
        markdown: str | None = None,
    ) -> None:
        content_type = None
        if markdown is not None:
            content = markdown.encode("utf-8")
            content_type = "text/markdown; charset=utf-8"
        elif payload is not None:
            content = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
            content_type = "application/json"
        else:
            content = b""
        self.close_connection = True
        self._log_response(status, payload)
        self.send_response(status)
        self.send_header("X-Request-Id", self.request_id)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if content_type:
            self.send_header("Content-Type", content_type)
        if status != HTTPStatus.NO_CONTENT:
            self.send_header("Content-Length", str(len(content)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if content:
            self.wfile.write(content)

    def _error(self, status: HTTPStatus, code: str, message: str, **headers: str) -> None:
        self._send(status, {"error": {"code": code, "message": message}}, headers=headers)

    def _client_key(self) -> str:
        peer_ip = self.client_address[0] if self.client_address else "unknown"
        return self.server.auth_limiter.client_ip(
            peer_ip,
            self.headers.get_all("X-Forwarded-For", []),
        )

    def _principal(self) -> HttpAuthPrincipal | None:
        principal, err = self.server.authenticate(
            self.headers.get_all("Authorization", []),
            client_key=self._client_key(),
        )
        if principal is None:
            status, code, message, headers = err or (
                HTTPStatus.UNAUTHORIZED,
                "UNAUTHORIZED",
                "Authentication required.",
                self.server._unauthorized_header(),
            )
            self._error(status, code, message, **headers)
            return None
        self._request_token = principal.token
        for key in ("principal_id", "organization_key"):
            value = getattr(principal, key)
            if not self._contains_credential(value):
                self.usage[key] = value
        return principal if self._check_origin() else None

    def _check_origin(self) -> bool:
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or not self.server.config.permits_origin(origins[0])):
            self._error(HTTPStatus.FORBIDDEN, "ORIGIN_DENIED", "Origin is not allowed.")
            return False
        return True

    def _session(self, principal: HttpAuthPrincipal, *, revoke: bool = False) -> tuple[bool, _Session | None]:
        ids = self.headers.get_all("Mcp-Session-Id", [])
        if not ids and not revoke:
            return True, None
        session_id = ids[0] if len(ids) == 1 else ""
        with self.server.session_lock:
            now = self.server.clock()
            self.server._purge_expired_sessions(now)
            session = self.server.sessions.get(session_id)
            if session is not None and session.principal_identity == principal.identity:
                self.usage["session_id_hash"] = hash_session_id(session_id)
                if revoke:
                    del self.server.sessions[session_id]
                else:
                    session.last_accessed = now
                    self.server.sessions.move_to_end(session_id)
                return True, session
        if session is None:
            self._error(HTTPStatus.NOT_FOUND, "SESSION_NOT_FOUND", "MCP session not found.")
        else:
            self._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "MCP session access denied.")
        return False, None

    def _read_raw_body(self, *, expected_type: str, allow_empty: bool = False, max_bytes: int | None = None) -> tuple[bool, bytes]:
        lengths = self.headers.get_all("Content-Length", [])
        length_text = lengths[0] if len(lengths) == 1 else ""
        if self.headers.get_all("Transfer-Encoding") or not (length_text.isascii() and length_text.isdecimal()):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_LENGTH", "A single Content-Length is required.")
            return False, b""
        digits = length_text.lstrip("0") or "0"
        types = self.headers.get_all("Content-Type", [])
        if allow_empty and digits == "0":
            if types and (len(types) != 1 or self.headers.get_content_type() != expected_type):
                self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "UNSUPPORTED_MEDIA_TYPE", f"Expected {expected_type}.")
                return False, b""
            return True, b""
        if len(types) != 1 or self.headers.get_content_type() != expected_type:
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "UNSUPPORTED_MEDIA_TYPE", f"Expected {expected_type}.")
            return False, b""
        maximum = self.server.config.max_body_bytes if max_bytes is None else min(self.server.config.max_body_bytes, max_bytes)
        if len(digits) > len(str(maximum)) or int(digits) > maximum:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "BODY_TOO_LARGE", "Request body exceeds the limit.")
            return False, b""
        length = int(digits)
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete request body.")
        except (OSError, ValueError):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid request body.")
            return False, b""
        return True, body

    def _read_json_body(
        self,
        *,
        allow_empty: bool = False,
        max_bytes: int | None = None,
        require_object: bool = False,
        jsonrpc_parse_error: bool = False,
    ) -> tuple[bool, Any]:
        ok, raw = self._read_raw_body(expected_type="application/json", allow_empty=allow_empty, max_bytes=max_bytes)
        if not ok:
            return False, {} if require_object else None
        if allow_empty and not raw:
            return True, {}
        try:
            parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            if jsonrpc_parse_error:
                self._send(HTTPStatus.BAD_REQUEST, _jsonrpc_error(None, -32700, "Invalid JSON request body."))
            else:
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid JSON request body.")
            return False, {} if require_object else None
        if require_object and not isinstance(parsed, dict):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Request body must be a JSON object.")
            return False, {}
        return True, parsed

    def _read_form_body(self, *, max_bytes: int | None = None) -> tuple[bool, dict[str, str]]:
        ok, raw = self._read_raw_body(expected_type="application/x-www-form-urlencoded", max_bytes=max_bytes)
        if not ok:
            return False, {}
        try:
            decoded = raw.decode("utf-8")
            pairs = parse_qsl(decoded, keep_blank_values=True, strict_parsing=False)
        except (UnicodeDecodeError, ValueError):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid form request body.")
            return False, {}
        form: dict[str, str] = {}
        for key, value in pairs:
            if key in form:
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Duplicate form parameter.")
                return False, {}
            form[key] = value
        return True, form

    def _read_request(self) -> tuple[bool, Any]:
        return self._read_json_body(jsonrpc_parse_error=True)

    def _read_admin_json(self, *, allow_empty: bool = False) -> tuple[bool, dict[str, Any]]:
        return self._read_json_body(allow_empty=allow_empty, require_object=True)

    def _oauth_json_error(self, status: HTTPStatus, error: str, description: str, **headers: str) -> None:
        hdrs = {"Pragma": "no-cache", **headers}
        self._send(status, {"error": error, "error_description": description}, headers=hdrs)

    def _oauth_register(self) -> None:
        if self.server.config.oauth_issuer is None:
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        ok, data = self._read_json_body(max_bytes=MAX_DCR_BODY_BYTES, require_object=True)
        if not ok:
            return
        try:
            client, wait = self.server.oauth_store.register_client(data, client_ip=self._client_key())
        except AuthIntegrityError:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTEGRITY_ERROR", "OAuth store could not be verified.")
            return
        except OAuthProtocolError as exc:
            self._oauth_json_error(HTTPStatus(exc.status), exc.error, exc.description)
            return
        if wait is not None:
            self._oauth_json_error(
                HTTPStatus.TOO_MANY_REQUESTS,
                "invalid_client_metadata",
                "Too many client registration requests.",
                **{"Retry-After": str(wait)},
            )
            return
        self._send(HTTPStatus.CREATED, client.to_registration_dict(), headers={"Pragma": "no-cache"})

    def _admin_principal(self) -> HttpAuthPrincipal | None:
        principal = self._principal()
        if principal is None:
            return None
        if principal.role != "org_admin":
            self._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Admin role required.")
            return None
        return principal

    def _payload_contains_credential(self, value: Any, *, skip_keys: frozenset[str] = frozenset()) -> bool:
        if isinstance(value, str):
            return self._contains_credential(value)
        if isinstance(value, dict):
            return any(
                key not in skip_keys and self._payload_contains_credential(item, skip_keys=skip_keys)
                for key, item in value.items()
            )
        if isinstance(value, (list, tuple)):
            return any(self._payload_contains_credential(item, skip_keys=skip_keys) for item in value)
        return False

    def _send_admin_json(
        self,
        status: HTTPStatus,
        payload: dict[str, Any],
        *,
        skip_keys: frozenset[str] = frozenset(),
    ) -> None:
        if self._payload_contains_credential(payload, skip_keys=skip_keys):
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTERNAL_ERROR", "Response rejected.")
            return
        self._send(status, payload)

    def _read_admin_json(self, *, allow_empty: bool = False) -> tuple[bool, dict[str, Any]]:
        lengths = self.headers.get_all("Content-Length", [])
        length_text = lengths[0] if len(lengths) == 1 else ""
        if self.headers.get_all("Transfer-Encoding") or not (length_text.isascii() and length_text.isdecimal()):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_LENGTH", "A single Content-Length is required.")
            return False, {}
        digits = length_text.lstrip("0") or "0"
        types = self.headers.get_all("Content-Type", [])
        if allow_empty and digits == "0":
            if types and (len(types) != 1 or self.headers.get_content_type() != "application/json"):
                self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "UNSUPPORTED_MEDIA_TYPE", "Expected application/json.")
                return False, {}
            return True, {}
        if len(types) != 1 or self.headers.get_content_type() != "application/json":
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "UNSUPPORTED_MEDIA_TYPE", "Expected application/json.")
            return False, {}
        maximum = self.server.config.max_body_bytes
        if len(digits) > len(str(maximum)) or int(digits) > maximum:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "BODY_TOO_LARGE", "Request body exceeds the limit.")
            return False, {}
        length = int(digits)
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError("Incomplete JSON body.")
            parsed = json.loads(body.decode("utf-8"), parse_constant=_reject_json_constant)
        except (OSError, ValueError, RecursionError):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid JSON request body.")
            return False, {}
        if not isinstance(parsed, dict):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Request body must be a JSON object.")
            return False, {}
        return True, parsed

    def _admin_error(self, exc: AuthStoreError) -> None:
        if isinstance(exc, AuthIntegrityError):
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTEGRITY_ERROR", "Authentication store could not be verified.")
        elif isinstance(exc, AuthNotFoundError):
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Member not found.")
        elif isinstance(exc, AuthConflictError):
            msg = "Request rejected." if self._contains_credential(str(exc)) else str(exc)
            self._error(HTTPStatus.CONFLICT, "CONFLICT", msg)
        else:
            msg = "Request rejected." if self._contains_credential(str(exc)) else str(exc)
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", msg)

    def _check_admin_org(self, principal: HttpAuthPrincipal, supplied: Any) -> bool:
        if supplied != principal.organization_key:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Organization key does not match authenticated tenant.")
            return False
        return True

    def _check_admin_query_org(self, principal: HttpAuthPrincipal, params: dict[str, list[str]]) -> bool:
        if "organization_key" not in params:
            return True
        vals = params["organization_key"]
        if len(vals) != 1:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Duplicate organization_key query parameter.")
            return False
        return self._check_admin_org(principal, vals[0])

    def _admin_get(self, path: str, query: str) -> None:
        principal = self._admin_principal()
        if principal is None:
            return
        org = principal.organization_key
        params = parse_qs(query, keep_blank_values=True)
        if path == "/admin/members":
            if any(k != "organization_key" for k in params):
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unsupported query parameter.")
                return
            if not self._check_admin_query_org(principal, params):
                return
            try:
                members = self.server.auth_store.list_members(org)
            except AuthStoreError as exc:
                self._admin_error(exc)
                return
            self._send_admin_json(HTTPStatus.OK, {
                "organization_key": org,
                "members": [member.to_public_dict() for member in members],
            })
            return
        if path == "/admin/audit":
            if any(k not in {"limit", "offset", "organization_key"} for k in params):
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unsupported query parameter.")
                return
            if not self._check_admin_query_org(principal, params):
                return
            try:
                limit_vals = params.get("limit")
                offset_vals = params.get("offset")
                if (limit_vals is not None and len(limit_vals) != 1) or (offset_vals is not None and len(offset_vals) != 1):
                    raise AuthValidationError("Duplicate query parameter.")
                limit = int(limit_vals[0]) if limit_vals is not None else DEFAULT_AUDIT_LIMIT
                offset = int(offset_vals[0]) if offset_vals is not None else 0
                if limit < 1 or limit > MAX_AUDIT_LIMIT or offset < 0:
                    raise AuthValidationError(f"limit must be 1..{MAX_AUDIT_LIMIT} and offset >= 0.")
                page = self.server.auth_store.list_audit(org, limit=limit, offset=offset)
            except ValueError as exc:
                if isinstance(exc, AuthStoreError):
                    self._admin_error(exc)
                else:
                    self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "limit and offset must be integers.")
                return
            self._send_admin_json(HTTPStatus.OK, page)
            return
        self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")

    def _admin_post(self, path: str) -> None:
        principal = self._admin_principal()
        if principal is None:
            return
        org = principal.organization_key
        if path == "/admin/members":
            ok, data = self._read_admin_json()
            if not ok:
                return
            allowed = {"principal_id", "role", "allowed_project_keys", "display_name", "organization_key"}
            if set(data) - allowed:
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unexpected field in member payload.")
                return
            if "organization_key" in data and not self._check_admin_org(principal, data["organization_key"]):
                return
            if "principal_id" not in data or "role" not in data:
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "principal_id and role are required.")
                return
            if self._payload_contains_credential(data):
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Request rejected.")
                return
            try:
                member, raw_token = self.server.auth_store.create_member(
                    org,
                    data["principal_id"],
                    data["role"],
                    allowed_project_keys=data.get("allowed_project_keys"),
                    display_name=data.get("display_name"),
                    actor=principal.principal_id,
                )
            except AuthStoreError as exc:
                self._admin_error(exc)
                return
            # Intentional one-time raw token response; never logged to usage.jsonl or audit.jsonl.
            self._send_admin_json(
                HTTPStatus.CREATED,
                {"member": member.to_public_dict(), "token": raw_token},
                skip_keys=frozenset({"token"}),
            )
            return

        parts = path.split("/")
        if len(parts) == 5 and parts[1] == "admin" and parts[2] == "members" and parts[4] == "password":
            try:
                target_pid = validate_principal_id(unquote(parts[3], errors="strict"))
            except (UnicodeDecodeError, AuthValidationError):
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid principal_id.")
                return
            ok, data = self._read_admin_json()
            if not ok:
                return
            if set(data) - {"password", "organization_key"} or "password" not in data:
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "password is required.")
                return
            if "organization_key" in data and not self._check_admin_org(principal, data["organization_key"]):
                return
            try:
                member = self.server.auth_store.set_member_password(
                    org,
                    target_pid,
                    data["password"],
                    actor=principal.principal_id,
                )
                self.server.oauth_store.revoke_member_grants(org, target_pid)
            except AuthStoreError as exc:
                self._admin_error(exc)
                return
            self.server.purge_principal_sessions(org, target_pid)
            self._send_admin_json(HTTPStatus.OK, {"member": member.to_public_dict(), "password_updated": True})
            return
        if len(parts) == 5 and parts[1] == "admin" and parts[2] == "members" and parts[4] == "rotate-token":
            try:
                target_pid = validate_principal_id(unquote(parts[3], errors="strict"))
            except (UnicodeDecodeError, AuthValidationError):
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid principal_id.")
                return
            ok, data = self._read_admin_json(allow_empty=True)
            if not ok:
                return
            if set(data) - {"organization_key"}:
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unexpected field in rotate-token payload.")
                return
            if "organization_key" in data and not self._check_admin_org(principal, data["organization_key"]):
                return
            try:
                member, raw_token = self.server.auth_store.rotate_token(
                    org,
                    target_pid,
                    actor=principal.principal_id,
                )
            except AuthStoreError as exc:
                self._admin_error(exc)
                return
            self.server.purge_principal_sessions(org, target_pid)
            self._send_admin_json(
                HTTPStatus.OK,
                {"member": member.to_public_dict(), "token": raw_token},
                skip_keys=frozenset({"token"}),
            )
            return
        self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")

    def _admin_patch(self, path: str) -> None:
        principal = self._admin_principal()
        if principal is None:
            return
        parts = path.split("/")
        if not (len(parts) == 4 and parts[1] == "admin" and parts[2] == "members"):
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        try:
            target_pid = validate_principal_id(unquote(parts[3], errors="strict"))
        except (UnicodeDecodeError, AuthValidationError):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid principal_id.")
            return
        ok, data = self._read_admin_json()
        if not ok:
            return
        allowed = {"role", "allowed_project_keys", "status", "display_name", "organization_key"}
        if set(data) - allowed:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unexpected field in update payload.")
            return
        if "organization_key" in data and not self._check_admin_org(principal, data["organization_key"]):
            return
        if self._payload_contains_credential(data):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Request rejected.")
            return
        try:
            member, changes = self.server.auth_store.update_member(
                principal.organization_key,
                target_pid,
                role=data.get("role", _UNSET),
                allowed_project_keys=data.get("allowed_project_keys", _UNSET),
                status=data.get("status", _UNSET),
                display_name=data.get("display_name", _UNSET),
                actor=principal.principal_id,
            )
        except AuthStoreError as exc:
            self._admin_error(exc)
            return
        if {"status", "role", "allowed_project_keys"} & set(changes):
            self.server.purge_principal_sessions(principal.organization_key, target_pid)
        if changes.get("status", {}).get("to") == "DISABLED":
            try:
                self.server.oauth_store.revoke_member_grants(principal.organization_key, target_pid)
            except AuthIntegrityError as exc:
                self._admin_error(exc)
                return
        self._send_admin_json(HTTPStatus.OK, {"member": member.to_public_dict(), "changes": changes})

    def do_PATCH(self) -> None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/admin/"):
            self._admin_patch(path)
            return
        self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/admin/"):
            self._admin_post(path)
            return
        if path == "/oauth/register":
            self._oauth_register()
            return
        if path != "/mcp":
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        principal = self._principal()
        if principal is None:
            return
        valid, session = self._session(principal)
        if not valid:
            return
        versions = self.headers.get_all("MCP-Protocol-Version", [])
        if versions and (
            len(versions) != 1
            or versions[0] not in SUPPORTED_PROTOCOL_VERSIONS
            or (session is not None and versions[0] != session.protocol_version)
        ):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_PROTOCOL_VERSION", "Invalid MCP protocol version.")
            return
        protocol = session.protocol_version if session else (versions[0] if versions else _DEFAULT_HTTP_VERSION)
        read, message = self._read_request()
        if not read:
            return

        response = self._dispatch(message, principal)
        headers = {"MCP-Protocol-Version": protocol}
        if response is None:
            self._send(HTTPStatus.ACCEPTED, headers=headers)
            return

        if isinstance(message, dict) and message.get("method") == "initialize" and "result" in response:
            protocol = response["result"]["protocolVersion"]
            session_id = self.server.create_session(principal, protocol)
            self.usage["session_id_hash"] = hash_session_id(session_id)
            headers.update({"MCP-Protocol-Version": protocol, "Mcp-Session-Id": session_id})
        self._send(HTTPStatus.OK, response, headers=headers)

    def _dispatch(self, message: Any, principal: HttpAuthPrincipal) -> dict[str, Any] | None:
        params = message.get("params") if isinstance(message, dict) else None
        tool_name = params.get("name") if isinstance(params, dict) else None
        if isinstance(message, dict):
            method = message.get("method")
            self.usage["rpc_method"] = method
            if method == "tools/call":
                self.usage["tool_name"] = tool_name if isinstance(tool_name, str) else "unknown"
        if isinstance(message, dict) and "id" in message:
            request_id = message["id"]
            if (
                type(request_id) not in {str, int, float, type(None)}
                or (isinstance(request_id, float) and not math.isfinite(request_id))
                or (isinstance(request_id, str) and self._contains_credential(request_id))
            ):
                return _jsonrpc_error(None, -32600, "Invalid request ID.")
            if message.get("jsonrpc") == "2.0" and message.get("method") == "tools/call":
                args = params.get("arguments", {}) if isinstance(params, dict) else None
                allow_no_project = tool_name in _NO_PROJECT_READ_TOOLS
                if isinstance(args, dict):
                    if "organization_key" in args and args["organization_key"] != principal.organization_key:
                        return _tool_access_error(
                            message["id"], "TENANT_MISMATCH", "Tool call does not match the authenticated tenant.",
                        )
                    project_key = args.get("project_key")
                    allow_portfolio = (
                        tool_name in _PORTFOLIO_READ_TOOLS
                        and (project_key is None or _is_portfolio_project_key(project_key))
                    )
                    if not allow_no_project and not allow_portfolio and not principal.can_access(project_key):
                        return _tool_access_error(message["id"], "ACCESS_DENIED", "Project access denied.")
                    if not allow_no_project:
                        self._usage_project(principal, project_key)
                elif (
                    args is None
                    and not allow_no_project
                    and tool_name not in _PORTFOLIO_READ_TOOLS
                    and not principal.can_access(None)
                ):
                    return _tool_access_error(message["id"], "ACCESS_DENIED", "Project access denied.")
                if tool_name in _WRITE_TOOLS and principal.role == "viewer":
                    return _tool_access_error(
                        message["id"],
                        "ACCESS_DENIED",
                        f"Role 'viewer' cannot invoke write tool '{tool_name}'.",
                    )
        toolkit = OrbitV0Toolkit(
            _PrincipalStore(self.server.store, principal),
            default_organization_key=principal.organization_key,
            authenticated_principal=principal.principal_id,
        )
        response = handle_jsonrpc_message(message, toolkit)
        if response is not None:
            error = response.get("error")
            if error and self._contains_credential(error["message"]):
                return _jsonrpc_error(response["id"], error["code"], "Request rejected.")
            result = response.get("result", {})
            if result.get("isError"):
                error = result["structuredContent"]["error"]
                if self._contains_credential(error["message"]):
                    return _tool_access_error(response["id"], error["code"], "Request rejected.")
        return response

    def _contains_credential(self, value: str) -> bool:
        if self._request_token and self._request_token in value:
            return True
        return any(principal.token in value for principal in self.server.config.principals)

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        if path == "/healthz":
            if self._check_origin():
                self._send(HTTPStatus.OK, {"status": "ok", "service": "orbit-v0-mcp"})
            return
        if path in {
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        }:
            if self.server.config.oauth_issuer is None:
                self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
                return
            self._send(HTTPStatus.OK, protected_resource_metadata(self.server.config.oauth_issuer))
            return
        if path == "/.well-known/oauth-authorization-server":
            if self.server.config.oauth_issuer is None:
                self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
                return
            self._send(HTTPStatus.OK, authorization_server_metadata(self.server.config.oauth_issuer))
            return
        if path.startswith("/admin/"):
            self._admin_get(path, query)
            return
        if path != "/mcp" and not path.startswith("/brief/"):
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        principal = self._principal()
        if principal is None:
            return
        if path == "/mcp":
            valid, _ = self._session(principal)
            if valid:
                self._error(HTTPStatus.METHOD_NOT_ALLOWED, "METHOD_NOT_ALLOWED",
                            "Use POST for MCP requests.", Allow="POST, DELETE")
            return
        self._brief(path, principal)

    def _brief(self, path: str, principal: HttpAuthPrincipal) -> None:
        try:
            project, label = (unquote(part, errors="strict") for part in path.split("/")[2:])
            validate_tenant_identifier(project, "project_key")
            validate_tenant_identifier(label, "review_label")
        except ValueError:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid project or review label.")
            return
        if not principal.can_access(project):
            self._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Project access denied.")
            return
        self._usage_project(principal, project)
        store = _PrincipalStore(self.server.store, principal)
        org = principal.organization_key
        try:
            snapshot = store.load_review_snapshot(org, project, label)
            store.list_decisions(org, project)
            store.list_commitments(org, project)
            store.list_finding_dispositions(org, project)
            markdown = render_v0_review_markdown(snapshot["projection"])
        except SnapshotNotFoundError:
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Review not found.")
            return
        except (OSError, OrbitStoreError, KeyError, TypeError):
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTEGRITY_ERROR", "Review history could not be verified.")
            return
        self._send(HTTPStatus.OK, markdown=markdown)

    def do_DELETE(self) -> None:
        if self.path.split("?", 1)[0] != "/mcp":
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        principal = self._principal()
        if principal is not None:
            valid, _ = self._session(principal, revoke=True)
            if valid:
                self._send(HTTPStatus.NO_CONTENT)


def create_server(
    store: LocalOrbitStore,
    config: HttpServerConfig,
    *,
    host: str = "127.0.0.1",
    port: int = 8080,
    clock: Callable[[], float] = time.monotonic,
    usage_log_path: Path | None = None,
    auth_limiter: FailedAuthLimiter | None = None,
    oauth_clock: Callable[[], float] | None = None,
    dcr_limiter: FailedAuthLimiter | None = None,
) -> ThreadingHTTPServer:
    return _OrbitHTTPServer(
        (host, port),
        store,
        config,
        clock,
        usage_log_path,
        auth_limiter=auth_limiter,
        oauth_clock=oauth_clock,
        dcr_limiter=dcr_limiter,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Authenticated ORBIT MCP Streamable HTTP server.")
    parser.add_argument("--store-dir", default=os.environ.get("ORBIT_STORE_DIR"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8080, type=int)
    parser.add_argument("--allowed-origins")
    parser.add_argument("--oauth-issuer")
    parser.add_argument("--usage-log-path", type=Path)
    args = parser.parse_args(argv)
    if not args.store_dir:
        parser.error("--store-dir or ORBIT_STORE_DIR is required.")
    try:
        store = LocalOrbitStore(args.store_dir)
        allow_empty = LocalAuthStore(store.root_dir).has_any_durable_auth()
        config = HttpServerConfig.from_env(
            allowed_origins=args.allowed_origins,
            allow_empty_principals=allow_empty,
            oauth_issuer=args.oauth_issuer,
        )
        server = create_server(
            store,
            config,
            host=args.host,
            port=args.port,
            usage_log_path=args.usage_log_path,
        )
    except (OSError, ValueError, OverflowError):
        sys.stderr.write("Could not start ORBIT HTTP server. Check configuration and bind address.\n")
        return 2

    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    with server:
        previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
        try:
            print(f"{args.host}:{server.server_port} ({len(config.principals)} principals)", flush=True)
            server.timeout = 0.25
            while not stopping:
                server.handle_request()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
