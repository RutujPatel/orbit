"""Bearer-authenticated MCP Streamable HTTP and a frozen review brief."""

from __future__ import annotations

import argparse
import hmac
import html
import json
import math
import os
import re
import secrets
import signal
import sys
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit

from shadow_orbit.v0_auth import (
    _UNSET,
    DEFAULT_AUDIT_LIMIT,
    MAX_AUDIT_LIMIT,
    TOKEN_PREFIX,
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
    ACCESS_TOKEN_PREFIX,
    MAX_DCR_BODY_BYTES,
    REFRESH_TOKEN_PREFIX,
    ROLE_MAX_SCOPES,
    AuthCodeStore,
    BrowserSession,
    BrowserSessionStore,
    LocalOAuthStore,
    OAuthClientRecord,
    OAuthCodeReplayError,
    OAuthIssuer,
    OAuthProtocolError,
    authorization_server_metadata,
    intersect_project_keys,
    parse_oauth_token,
    parse_requested_scopes,
    protected_resource_metadata,
    redirect_uri_matches,
    redirect_uri_origin,
    resolve_effective_scopes,
    scopes_for_consent,
    validate_code_challenge,
    validate_oauth_issuer,
    validate_redirect_uri,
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
from shadow_orbit.v0_ui import (
    handle_app_get,
    handle_app_patch,
    handle_app_post,
    send_html_response,
)

_TOKEN_LIKE_RE = re.compile(r"\borb_(?:at_|rt_)?v1\.[A-Za-z0-9._-]+\.[A-Za-z0-9_-]{8,}")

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
        if self.oauth_issuer is not None and value == self.oauth_issuer.origin:
            return True
        origin = _origin_host(value)
        return origin is not None and origin[0] == "http" and origin[1] in _LOOPBACK_HOSTS


class _PrincipalStore(LocalOrbitStore):
    """Keep toolkit lookups, including its sibling-project queries, inside the principal's scope."""

    def __init__(self, store: LocalOrbitStore, principal: HttpAuthPrincipal) -> None:
        super().__init__(store.root_dir, snapshot_cache=store.snapshot_cache)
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
            parsed_oauth = parse_oauth_token(candidate, expected_prefix=ACCESS_TOKEN_PREFIX)
        except AuthValidationError:
            limited = self._check_rate_limit(client_key)
            return (None, limited) if limited is not None else self._fail_unauthorized(client_key)

        if parsed_oauth is not None:
            if self.config.oauth_issuer is None:
                return self._fail_unauthorized(client_key)
            org, token_id, _secret = parsed_oauth
            cred_key = f"{org}:{token_id}"
            limited = self._check_rate_limit(client_key, cred_key)
            if limited is not None:
                return None, limited
            try:
                verified = self.oauth_store.verify_access_token(candidate, org, token_id)
                if verified is None or verified.resource != self.config.oauth_issuer.resource:
                    return self._fail_unauthorized(client_key, cred_key)
                member = self.auth_store.load_member_for_env_check(org, verified.principal_id)
            except AuthIntegrityError:
                return self._integrity_auth_error()
            if member is None or member.status != "ACTIVE":
                return self._fail_unauthorized(client_key, cred_key)
            effective_scopes = resolve_effective_scopes(member.role, verified.scopes)
            effective_projects = intersect_project_keys(
                member.allowed_project_keys,
                verified.consented_project_keys,
            )
            return (
                HttpAuthPrincipal(
                    member.principal_id,
                    member.organization_key,
                    candidate,
                    effective_projects,
                    role=member.role,
                    scopes=effective_scopes,
                ),
                None,
            )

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
        self._sensitive_values: list[str] = []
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
        elif endpoint == "/app" or endpoint.startswith("/app/"):
            endpoint = "/app"
        if endpoint not in {"/healthz", "/mcp", "/brief", "/admin", "/.well-known", "/oauth", "/app"}:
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

    def _read_form_body(
        self,
        *,
        max_bytes: int | None = None,
        allow_multi: frozenset[str] = frozenset(),
        oauth_error_format: bool = False,
    ) -> tuple[bool, dict[str, str], dict[str, list[str]]]:
        lengths = self.headers.get_all("Content-Length", [])
        length_text = lengths[0] if len(lengths) == 1 else ""
        if self.headers.get_all("Transfer-Encoding") or not (length_text.isascii() and length_text.isdecimal()):
            if oauth_error_format:
                self._oauth_json_error(HTTPStatus.BAD_REQUEST, "invalid_request", "A single Content-Length is required.")
            else:
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_LENGTH", "A single Content-Length is required.")
            return False, {}, {}
        types = self.headers.get_all("Content-Type", [])
        if len(types) != 1 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
            if oauth_error_format:
                self._oauth_json_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "invalid_request", "Expected application/x-www-form-urlencoded.")
            else:
                self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "UNSUPPORTED_MEDIA_TYPE", "Expected application/x-www-form-urlencoded.")
            return False, {}, {}
        digits = length_text.lstrip("0") or "0"
        maximum = self.server.config.max_body_bytes if max_bytes is None else min(self.server.config.max_body_bytes, max_bytes)
        if len(digits) > len(str(maximum)) or int(digits) > maximum:
            if oauth_error_format:
                self._oauth_json_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "invalid_request", "Request body exceeds the limit.")
            else:
                self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "BODY_TOO_LARGE", "Request body exceeds the limit.")
            return False, {}, {}
        length = int(digits)
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete request body.")
            decoded = raw.decode("utf-8")
            pairs = parse_qsl(decoded, keep_blank_values=True, strict_parsing=True) if decoded else []
        except (OSError, UnicodeDecodeError, ValueError):
            if oauth_error_format:
                self._oauth_json_error(HTTPStatus.BAD_REQUEST, "invalid_request", "Invalid form request body.")
            else:
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Invalid form request body.")
            return False, {}, {}
        form: dict[str, str] = {}
        multi: dict[str, list[str]] = {}
        for key, value in pairs:
            if key in allow_multi:
                multi.setdefault(key, []).append(value)
                continue
            if key in form:
                if oauth_error_format:
                    self._oauth_json_error(HTTPStatus.BAD_REQUEST, "invalid_request", "Duplicate form parameter.")
                else:
                    self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Duplicate form parameter.")
                return False, {}, {}
            form[key] = value
        return True, form, multi

    def _read_request(self) -> tuple[bool, Any]:
        return self._read_json_body(jsonrpc_parse_error=True)

    def _read_admin_json(self, *, allow_empty: bool = False) -> tuple[bool, dict[str, Any]]:
        return self._read_json_body(allow_empty=allow_empty, require_object=True)

    def _oauth_json_error(self, status: HTTPStatus, error: str, description: str, **headers: str) -> None:
        hdrs = {"Pragma": "no-cache", **headers}
        self._send(status, {"error": error, "error_description": description}, headers=hdrs)

    @staticmethod
    def _session_cookie_name(issuer: OAuthIssuer) -> str:
        return "__Host-orbit_session" if issuer.is_https else "orbit_session"

    def _set_session_cookie_header(self, issuer: OAuthIssuer, raw_sid: str) -> str:
        base = f"{self._session_cookie_name(issuer)}={raw_sid}; HttpOnly; SameSite=Lax; Path=/"
        return f"{base}; Secure" if issuer.is_https else base

    def _clear_session_cookie_header(self, issuer: OAuthIssuer) -> str:
        base = f"{self._session_cookie_name(issuer)}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
        return f"{base}; Secure" if issuer.is_https else base

    def _read_session_cookie(self, issuer: OAuthIssuer) -> str | None:
        raw_cookies = self.headers.get_all("Cookie", [])
        if not raw_cookies:
            return None
        target = self._session_cookie_name(issuer)
        for header in raw_cookies:
            jar = SimpleCookie()
            try:
                jar.load(header)
            except CookieError:
                continue
            morsel = jar.get(target)
            if morsel is not None and morsel.value:
                return morsel.value
        return None

    def _check_browser_same_origin(self, issuer: OAuthIssuer) -> bool:
        origins = self.headers.get_all("Origin", [])
        if origins:
            if len(origins) != 1:
                return False
            if origins[0] == issuer.origin:
                return True
            if origins[0] == "null":
                sfs = self.headers.get_all("Sec-Fetch-Site", [])
                return len(sfs) == 1 and sfs[0] == "same-origin"
            return False
        referers = self.headers.get_all("Referer", [])
        if len(referers) == 1:
            parts = urlsplit(referers[0])
            origin_tuple = _origin_host(f"{parts.scheme}://{parts.netloc}")
            return origin_tuple is not None and f"{parts.scheme}://{parts.netloc}" == issuer.origin
        if len(referers) > 1:
            return False
        sfs = self.headers.get_all("Sec-Fetch-Site", [])
        return len(sfs) == 1 and sfs[0] == "same-origin"

    def _send_html(
        self,
        status: HTTPStatus,
        body_html: str,
        *,
        headers: dict[str, str] | None = None,
        form_action_extra: str | None = None,
        error_code: str | None = None,
    ) -> None:
        send_html_response(
            self,
            status,
            body_html,
            headers=headers,
            form_action_extra=form_action_extra,
            error_code=error_code,
        )

    def _render_oauth_error_html(self, status: HTTPStatus, message: str, *, error_code: str) -> None:
        esc = html.escape(message, quote=True)
        page = (
            "<!doctype html><html><head><meta charset='utf-8'><title>ORBIT Authorization Error</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:440px;margin:48px auto;padding:0 16px}</style>"
            f"</head><body><h1>Authorization failed</h1><p>{esc}</p></body></html>"
        )
        self._send_html(status, page, error_code=error_code)

    @staticmethod
    def _hidden_oauth_inputs(params: dict[str, str], csrf_token: str) -> str:
        fields = [
            f"<input type='hidden' name='{html.escape(k, quote=True)}' value='{html.escape(v, quote=True)}'>"
            for k, v in params.items()
        ]
        fields.append(
            f"<input type='hidden' name='csrf_token' value='{html.escape(csrf_token, quote=True)}'>"
        )
        return "".join(fields)

    def _render_login_html(
        self,
        oauth_params: dict[str, str],
        csrf_token: str,
        *,
        status: HTTPStatus = HTTPStatus.OK,
        error_msg: str | None = None,
        set_cookie: str | None = None,
        retry_after: int | None = None,
    ) -> None:
        hidden = self._hidden_oauth_inputs(oauth_params, csrf_token)
        err_html = f"<p role='alert'><strong>{html.escape(error_msg, quote=True)}</strong></p>" if error_msg else ""
        page = (
            "<!doctype html><html><head><meta charset='utf-8'><title>Sign in to ORBIT</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:420px;margin:48px auto;padding:0 16px}"
            "label{display:block;margin-top:12px}input[type=text],input[type=password]{width:100%;padding:8px}"
            "button{margin-top:16px;padding:8px 16px}</style></head><body>"
            f"<h1>Sign in to ORBIT</h1>{err_html}"
            "<form method='post' action='/oauth/authorize'>"
            f"{hidden}<input type='hidden' name='action' value='login'>"
            "<label>Organization <input type='text' name='organization_key' required autocomplete='organization'></label>"
            "<label>Principal ID <input type='text' name='principal_id' required autocomplete='username'></label>"
            "<label>Password <input type='password' name='password' required autocomplete='current-password'></label>"
            "<button type='submit'>Sign in</button></form></body></html>"
        )
        hdrs: dict[str, str] = {}
        if set_cookie:
            hdrs["Set-Cookie"] = set_cookie
        if retry_after is not None:
            hdrs["Retry-After"] = str(retry_after)
        self._send_html(
            status,
            page,
            headers=hdrs,
            error_code="RATE_LIMITED" if status == HTTPStatus.TOO_MANY_REQUESTS else ("UNAUTHORIZED" if error_msg else None),
        )

    def _render_consent_html(
        self,
        client: OAuthClientRecord,
        oauth_params: dict[str, str],
        csrf_token: str,
        *,
        org: str,
        principal_id: str,
        visible_scopes: tuple[str, ...],
        available_projects: list[str],
        set_cookie: str | None = None,
    ) -> None:
        hidden = self._hidden_oauth_inputs(oauth_params, csrf_token)
        esc_client = html.escape(client.client_name or client.client_id, quote=True)
        redir_origin = redirect_uri_origin(oauth_params["redirect_uri"])
        esc_origin = html.escape(redir_origin, quote=True)
        esc_user = html.escape(f"{org}/{principal_id}", quote=True)
        scope_items = "".join(
            "<label><input type='checkbox' name='scope_choice' "
            f"value='{html.escape(scope, quote=True)}' checked> {html.escape(scope, quote=True)}</label>"
            for scope in visible_scopes
        )
        project_items = "".join(
            "<label><input type='checkbox' name='project_choice' "
            f"value='{html.escape(proj, quote=True)}' checked> {html.escape(proj, quote=True)}</label>"
            for proj in available_projects
        )
        project_block = (
            "<fieldset><legend>Projects</legend><input type='hidden' name='project_narrowed' value='1'>"
            f"{project_items}</fieldset>"
            if available_projects
            else ""
        )
        page = (
            "<!doctype html><html><head><meta charset='utf-8'><title>Authorize ORBIT Access</title>"
            "<style>body{font-family:system-ui,sans-serif;max-width:480px;margin:48px auto;padding:0 16px}"
            "fieldset{margin-top:12px}label{display:block;margin:4px 0}button{margin:16px 8px 0 0;padding:8px 16px}</style>"
            f"</head><body><h1>Authorize {esc_client}</h1>"
            f"<p>Signed in as <strong>{esc_user}</strong>. Redirects to <code>{esc_origin}</code>.</p>"
            "<form method='post' action='/oauth/authorize'>"
            f"{hidden}<fieldset><legend>Permissions</legend>{scope_items}</fieldset>{project_block}"
            "<button type='submit' name='action' value='approve'>Allow</button>"
            "<button type='submit' name='action' value='deny'>Deny</button></form>"
            "<form method='post' action='/oauth/logout'>"
            f"<input type='hidden' name='csrf_token' value='{html.escape(csrf_token, quote=True)}'>"
            "<button type='submit'>Sign out</button></form></body></html>"
        )
        hdrs = {"Set-Cookie": set_cookie} if set_cookie else None
        self._send_html(HTTPStatus.OK, page, headers=hdrs, form_action_extra=redir_origin)

    def _verify_csrf_and_origin(self, issuer: OAuthIssuer, form: dict[str, str]) -> tuple[str | None, BrowserSession | None]:
        if not self._check_browser_same_origin(issuer):
            self._render_oauth_error_html(HTTPStatus.FORBIDDEN, "Origin verification failed.", error_code="ORIGIN_DENIED")
            return None, None
        raw_sid = self._read_session_cookie(issuer)
        sess = self.server.browser_sessions.get(raw_sid)
        supplied_csrf = form.get("csrf_token", "")
        if (
            sess is None
            or not supplied_csrf
            or not hmac.compare_digest(supplied_csrf.encode("utf-8"), sess.csrf_token.encode("utf-8"))
        ):
            self._render_oauth_error_html(HTTPStatus.FORBIDDEN, "Invalid or missing CSRF token.", error_code="CSRF_FAILED")
            return None, None
        self._sensitive_values.append(sess.csrf_token)
        return raw_sid, sess

    def _validate_authorize_params(
        self,
        issuer: OAuthIssuer,
        params: dict[str, str],
    ) -> tuple[OAuthClientRecord, dict[str, str], tuple[str, ...] | None, str] | None:
        client_id = params.get("client_id", "")
        client = self.server.oauth_store.get_client(client_id)
        if client is None:
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Unknown or invalid client_id.", error_code="INVALID_CLIENT")
            return None
        redirect_uri = params.get("redirect_uri", "")
        try:
            clean_redir = validate_redirect_uri(redirect_uri)
        except OAuthProtocolError:
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Invalid redirect_uri.", error_code="INVALID_REDIRECT_URI")
            return None
        if not redirect_uri_matches(client.redirect_uris, clean_redir):
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Unregistered redirect_uri.", error_code="INVALID_REDIRECT_URI")
            return None
        if params.get("response_type") != "code":
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Only response_type=code is supported.", error_code="INVALID_REQUEST")
            return None
        try:
            challenge = validate_code_challenge(params.get("code_challenge_method"), params.get("code_challenge"))
        except OAuthProtocolError as exc:
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, exc.description, error_code="INVALID_REQUEST")
            return None
        if "resource" in params and params["resource"] != issuer.resource:
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Resource indicator does not match this server.", error_code="INVALID_TARGET")
            return None
        try:
            requested_scopes = parse_requested_scopes(params.get("scope"))
        except OAuthProtocolError as exc:
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, exc.description, error_code="INVALID_SCOPE")
            return None
        state = params.get("state")
        if state is not None and (len(state) > 1024 or any(ord(ch) < 32 for ch in state)):
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Invalid state parameter.", error_code="INVALID_REQUEST")
            return None
        kept = {
            "client_id": client.client_id,
            "redirect_uri": clean_redir,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": issuer.resource,
        }
        if params.get("scope"):
            kept["scope"] = params["scope"]
        if state is not None:
            kept["state"] = state
        return client, kept, requested_scopes, challenge

    def _redirect_oauth_callback(self, redirect_uri: str, query_params: dict[str, str]) -> None:
        sep = "&" if "?" in redirect_uri else "?"
        location = f"{redirect_uri}{sep}{urlencode(query_params)}"
        origin = redirect_uri_origin(redirect_uri)
        csp = (
            "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            f"form-action 'self' {origin}"
        )
        self.close_connection = True
        self._log_response(HTTPStatus.SEE_OTHER, None)
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("X-Request-Id", self.request_id)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", csp)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _available_projects_for_member(self, org: str, allowed_keys: frozenset[str] | None) -> list[str]:
        if allowed_keys is not None:
            return sorted(allowed_keys)
        try:
            return sorted(self.server.store.list_projects(org))
        except (OSError, OrbitStoreError):
            return []

    def _oauth_authorize_get(self, query: str) -> None:
        issuer = self.server.config.oauth_issuer
        if issuer is None:
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        raw_params = parse_qs(query, keep_blank_values=True)
        if any(len(vals) != 1 for vals in raw_params.values()):
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Duplicate authorization parameter.", error_code="INVALID_REQUEST")
            return
        params = {k: v[0] for k, v in raw_params.items()}
        try:
            validated = self._validate_authorize_params(issuer, params)
        except AuthIntegrityError:
            self._render_oauth_error_html(HTTPStatus.INTERNAL_SERVER_ERROR, "OAuth store could not be verified.", error_code="INTEGRITY_ERROR")
            return
        if validated is None:
            return
        client, kept, requested_scopes, _challenge = validated
        raw_sid = self._read_session_cookie(issuer)
        sess = self.server.browser_sessions.get(raw_sid)
        if sess is not None and sess.authenticated and sess.organization_key and sess.principal_id:
            try:
                member = self.server.auth_store.load_member_for_env_check(sess.organization_key, sess.principal_id)
            except AuthIntegrityError:
                self._render_oauth_error_html(HTTPStatus.INTERNAL_SERVER_ERROR, "Authentication store could not be verified.", error_code="INTEGRITY_ERROR")
                return
            if member is not None and member.status == "ACTIVE":
                visible = scopes_for_consent(member.role, requested_scopes)
                projects = self._available_projects_for_member(member.organization_key, member.allowed_project_keys)
                self._render_consent_html(
                    client,
                    kept,
                    sess.csrf_token,
                    org=member.organization_key,
                    principal_id=member.principal_id,
                    visible_scopes=visible,
                    available_projects=projects,
                )
                return
            self.server.browser_sessions.delete(raw_sid)
            sess = None
        if sess is None:
            raw_sid, sess = self.server.browser_sessions.create_pre_login()
            cookie_hdr = self._set_session_cookie_header(issuer, raw_sid)
        else:
            cookie_hdr = None
        self._render_login_html(kept, sess.csrf_token, set_cookie=cookie_hdr)

    def _oauth_authorize_post(self) -> None:
        issuer = self.server.config.oauth_issuer
        if issuer is None:
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        ok, form, multi = self._read_form_body(
            max_bytes=MAX_DCR_BODY_BYTES,
            allow_multi=frozenset({"scope_choice", "project_choice"}),
        )
        if not ok:
            return
        raw_sid, sess = self._verify_csrf_and_origin(issuer, form)
        if sess is None:
            return
        try:
            validated = self._validate_authorize_params(issuer, form)
        except AuthIntegrityError:
            self._render_oauth_error_html(HTTPStatus.INTERNAL_SERVER_ERROR, "OAuth store could not be verified.", error_code="INTEGRITY_ERROR")
            return
        if validated is None:
            return
        client, kept, requested_scopes, challenge = validated
        action = form.get("action", "")
        if action == "login":
            org = form.get("organization_key", "")
            pid = form.get("principal_id", "")
            password = form.get("password", "")
            if password:
                self._sensitive_values.append(password)
            client_key = self._client_key()
            cred_key = f"{org}:{pid}" if org and pid else None
            wait = self.server.auth_limiter.retry_after(client_key, cred_key)
            if wait is not None:
                self._render_login_html(
                    kept,
                    sess.csrf_token,
                    status=HTTPStatus.TOO_MANY_REQUESTS,
                    error_msg="Too many login attempts. Please wait and try again.",
                    retry_after=wait,
                )
                return
            try:
                member = self.server.auth_store.verify_member_password(org, pid, password)
            except AuthIntegrityError:
                self._render_oauth_error_html(HTTPStatus.INTERNAL_SERVER_ERROR, "Authentication store could not be verified.", error_code="INTEGRITY_ERROR")
                return
            if member is None:
                self.server.auth_limiter.record_failure(client_key, cred_key)
                self._render_login_html(
                    kept,
                    sess.csrf_token,
                    status=HTTPStatus.UNAUTHORIZED,
                    error_msg="Invalid credentials.",
                )
                return
            # Rotate session ID on login success (session fixation defense).
            new_sid, new_sess = self.server.browser_sessions.promote_after_login(
                raw_sid,
                member.organization_key,
                member.principal_id,
            )
            visible = scopes_for_consent(member.role, requested_scopes)
            projects = self._available_projects_for_member(member.organization_key, member.allowed_project_keys)
            self._render_consent_html(
                client,
                kept,
                new_sess.csrf_token,
                org=member.organization_key,
                principal_id=member.principal_id,
                visible_scopes=visible,
                available_projects=projects,
                set_cookie=self._set_session_cookie_header(issuer, new_sid),
            )
            return

        if not sess.authenticated or not sess.organization_key or not sess.principal_id:
            self._render_login_html(
                kept,
                sess.csrf_token,
                status=HTTPStatus.UNAUTHORIZED,
                error_msg="Please sign in to continue.",
            )
            return
        try:
            member = self.server.auth_store.load_member_for_env_check(sess.organization_key, sess.principal_id)
        except AuthIntegrityError:
            self._render_oauth_error_html(HTTPStatus.INTERNAL_SERVER_ERROR, "Authentication store could not be verified.", error_code="INTEGRITY_ERROR")
            return
        if member is None or member.status != "ACTIVE":
            self.server.browser_sessions.delete(raw_sid)
            self._render_oauth_error_html(HTTPStatus.UNAUTHORIZED, "Session is no longer active.", error_code="UNAUTHORIZED")
            return
        if action == "deny":
            cb = {"error": "access_denied"}
            if "state" in kept:
                cb["state"] = kept["state"]
            self._redirect_oauth_callback(kept["redirect_uri"], cb)
            return
        if action != "approve":
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Unsupported consent action.", error_code="INVALID_REQUEST")
            return

        visible = scopes_for_consent(member.role, requested_scopes)
        chosen_scopes = [s for s in multi.get("scope_choice", []) if s in visible]
        if not chosen_scopes:
            self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Select at least one permission.", error_code="INVALID_SCOPE")
            return
        issue_refresh = (
            "refresh_token" in client.grant_types
            and ((requested_scopes is None) or ("offline_access" in requested_scopes))
        )
        granted = set(chosen_scopes)
        if issue_refresh:
            granted.add("offline_access")
        consented_projects: frozenset[str] | None = member.allowed_project_keys
        if form.get("project_narrowed") == "1":
            available = set(self._available_projects_for_member(member.organization_key, member.allowed_project_keys))
            selected = set(multi.get("project_choice", []))
            if not selected.issubset(available):
                self._render_oauth_error_html(HTTPStatus.BAD_REQUEST, "Invalid project selection.", error_code="INVALID_INPUT")
                return
            if member.allowed_project_keys is None and selected == available:
                consented_projects = None
            else:
                consented_projects = frozenset(selected)
        code = self.server.auth_codes.issue(
            client_id=client.client_id,
            redirect_uri=kept["redirect_uri"],
            code_challenge=challenge,
            resource=issuer.resource,
            organization_key=member.organization_key,
            principal_id=member.principal_id,
            scopes=frozenset(granted),
            consented_project_keys=consented_projects,
            issue_refresh=issue_refresh,
        )
        cb = {"code": code}
        if "state" in kept:
            cb["state"] = kept["state"]
        self._redirect_oauth_callback(kept["redirect_uri"], cb)

    def _oauth_logout(self) -> None:
        issuer = self.server.config.oauth_issuer
        if issuer is None:
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        ok, form, _ = self._read_form_body(max_bytes=MAX_DCR_BODY_BYTES)
        if not ok:
            return
        raw_sid, sess = self._verify_csrf_and_origin(issuer, form)
        if sess is None:
            return
        self.server.browser_sessions.delete(raw_sid)
        self._send_html(
            HTTPStatus.OK,
            "<!doctype html><html><head><meta charset='utf-8'><title>Signed out</title></head>"
            "<body><h1>Signed out</h1><p>Your ORBIT browser session has been ended.</p></body></html>",
            headers={"Set-Cookie": self._clear_session_cookie_header(issuer)},
        )

    def _oauth_token(self) -> None:
        issuer = self.server.config.oauth_issuer
        if issuer is None:
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        ok, form, _ = self._read_form_body(max_bytes=MAX_DCR_BODY_BYTES, oauth_error_format=True)
        if not ok:
            return
        client_key = self._client_key()
        client_id = form.get("client_id", "")
        try:
            client = self.server.oauth_store.get_client(client_id)
        except AuthIntegrityError:
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTEGRITY_ERROR", "OAuth store could not be verified.", Pragma="no-cache")
            return
        if client is None:
            limited = self.server._check_rate_limit(client_key)
            if limited is not None:
                self._oauth_json_error(limited[0], "invalid_request", limited[2], **limited[3])
                return
            self.server.auth_limiter.record_failure(client_key)
            self._oauth_json_error(HTTPStatus.UNAUTHORIZED, "invalid_client", "Unknown client_id.")
            return
        grant_type = form.get("grant_type", "")
        if "resource" in form and form["resource"] != issuer.resource:
            self._oauth_json_error(HTTPStatus.BAD_REQUEST, "invalid_target", "Resource indicator mismatch.")
            return
        resource = form.get("resource")
        if grant_type == "authorization_code":
            limited = self.server._check_rate_limit(client_key)
            if limited is not None:
                self._oauth_json_error(limited[0], "invalid_request", limited[2], **limited[3])
                return
            code = form.get("code", "")
            redirect_uri = form.get("redirect_uri", "")
            verifier = form.get("code_verifier", "")
            if code:
                self._sensitive_values.append(code)
            try:
                rec = self.server.auth_codes.redeem(
                    code,
                    client_id=client.client_id,
                    redirect_uri=redirect_uri,
                    code_verifier=verifier,
                    resource=resource,
                )
            except OAuthCodeReplayError as replay:
                if replay.family_id:
                    try:
                        self.server.oauth_store.revoke_family(replay.organization_key, replay.family_id)
                    except AuthIntegrityError:
                        self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTEGRITY_ERROR", "OAuth store could not be verified.", Pragma="no-cache")
                        return
                self.server.auth_limiter.record_failure(client_key)
                self._oauth_json_error(HTTPStatus.BAD_REQUEST, replay.error, replay.description)
                return
            except OAuthProtocolError as exc:
                self.server.auth_limiter.record_failure(client_key)
                self._oauth_json_error(HTTPStatus(exc.status), exc.error, exc.description)
                return
            try:
                member = self.server.auth_store.load_member_for_env_check(rec.organization_key, rec.principal_id)
                if member is None or member.status != "ACTIVE":
                    self._oauth_json_error(HTTPStatus.BAD_REQUEST, "invalid_grant", "Member is no longer active.")
                    return
                effective_scopes = resolve_effective_scopes(member.role, rec.scopes)
                pair = self.server.oauth_store.issue_grant_pair(
                    organization_key=rec.organization_key,
                    principal_id=rec.principal_id,
                    client_id=client.client_id,
                    scopes=effective_scopes,
                    consented_project_keys=rec.consented_project_keys,
                    resource=rec.resource,
                    issue_refresh=rec.issue_refresh and ("refresh_token" in client.grant_types),
                    family_id=rec.family_id,
                )
                raced_replay = self.server.auth_codes.attach_family(rec.code_hash, pair.family_id)
                if raced_replay:
                    self.server.oauth_store.revoke_family(rec.organization_key, pair.family_id)
                    self._oauth_json_error(HTTPStatus.BAD_REQUEST, "invalid_grant", "Authorization code has already been used.")
                    return
            except AuthIntegrityError:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTEGRITY_ERROR", "OAuth store could not be verified.", Pragma="no-cache")
                return
            self.usage["principal_id"] = rec.principal_id
            self.usage["organization_key"] = rec.organization_key
            payload: dict[str, Any] = {
                "access_token": pair.access_token,
                "token_type": "Bearer",
                "expires_in": pair.expires_in,
                "scope": pair.scope,
            }
            if pair.refresh_token is not None:
                payload["refresh_token"] = pair.refresh_token
            self._send(HTTPStatus.OK, payload, headers={"Pragma": "no-cache"})
            return

        if grant_type == "refresh_token":
            if "refresh_token" not in client.grant_types:
                self._oauth_json_error(HTTPStatus.BAD_REQUEST, "unsupported_grant_type", "Client is not authorized for refresh_token.")
                return
            raw_rt = form.get("refresh_token", "")
            try:
                parsed_rt = parse_oauth_token(raw_rt, expected_prefix=REFRESH_TOKEN_PREFIX)
            except AuthValidationError:
                parsed_rt = None
            if parsed_rt is None:
                limited = self.server._check_rate_limit(client_key)
                if limited is not None:
                    self._oauth_json_error(limited[0], "invalid_request", limited[2], **limited[3])
                    return
                self.server.auth_limiter.record_failure(client_key)
                self._oauth_json_error(HTTPStatus.BAD_REQUEST, "invalid_grant", "Invalid refresh token.")
                return
            org, token_id, _secret = parsed_rt
            cred_key = f"{org}:{token_id}"
            limited = self.server._check_rate_limit(client_key, cred_key)
            if limited is not None:
                self._oauth_json_error(limited[0], "invalid_request", limited[2], **limited[3])
                return

            def _live_scopes(o: str, p: str, granted: frozenset[str]) -> frozenset[str] | None:
                member = self.server.auth_store.load_member_for_env_check(o, p)
                if member is None or member.status != "ACTIVE":
                    return None
                return resolve_effective_scopes(member.role, granted)

            try:
                pair = self.server.oauth_store.rotate_refresh_token(
                    raw_rt,
                    org,
                    token_id,
                    client_id=client.client_id,
                    resource=resource,
                    live_scopes_fn=_live_scopes,
                )
            except AuthIntegrityError:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTEGRITY_ERROR", "OAuth store could not be verified.", Pragma="no-cache")
                return
            except OAuthProtocolError as exc:
                self.server.auth_limiter.record_failure(client_key, cred_key)
                self._oauth_json_error(HTTPStatus(exc.status), exc.error, exc.description)
                return
            self.usage["organization_key"] = org
            payload = {
                "access_token": pair.access_token,
                "refresh_token": pair.refresh_token,
                "token_type": "Bearer",
                "expires_in": pair.expires_in,
                "scope": pair.scope,
            }
            self._send(HTTPStatus.OK, payload, headers={"Pragma": "no-cache"})
            return

        self._oauth_json_error(HTTPStatus.BAD_REQUEST, "unsupported_grant_type", "Unsupported grant_type.")

    def _oauth_revoke(self) -> None:
        if self.server.config.oauth_issuer is None:
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        ok, form, _ = self._read_form_body(max_bytes=MAX_DCR_BODY_BYTES, oauth_error_format=True)
        if not ok:
            return
        raw_token = form.get("token", "")
        client_id = form.get("client_id", "")
        parsed = None
        for prefix in (ACCESS_TOKEN_PREFIX, REFRESH_TOKEN_PREFIX):
            try:
                parsed = parse_oauth_token(raw_token, expected_prefix=prefix)
            except AuthValidationError:
                parsed = None
            if parsed is not None:
                break
        if parsed is not None and client_id:
            org, token_id, _secret = parsed
            try:
                self.server.oauth_store.revoke_token(raw_token, org, token_id, client_id=client_id)
            except AuthIntegrityError:
                self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTEGRITY_ERROR", "OAuth store could not be verified.")
                return
        self._send(HTTPStatus.OK, {}, headers={"Pragma": "no-cache"})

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
        if principal.scopes is not None and not principal.has_scope("orbit:admin"):
            self._error(
                HTTPStatus.FORBIDDEN,
                "ACCESS_DENIED",
                "Insufficient scope.",
                **{"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="orbit:admin"'},
            )
            return None
        if principal.role != "org_admin":
            self._error(HTTPStatus.FORBIDDEN, "ACCESS_DENIED", "Admin role required.")
            return None
        return principal

    def _payload_contains_credential(
        self,
        value: Any,
        *,
        skip_keys: frozenset[str] = frozenset(),
        check_prefixes: bool = True,
    ) -> bool:
        if isinstance(value, str):
            return self._contains_credential(value, check_prefixes=check_prefixes)
        if isinstance(value, dict):
            return any(
                key not in skip_keys
                and self._payload_contains_credential(
                    item, skip_keys=skip_keys, check_prefixes=check_prefixes
                )
                for key, item in value.items()
            )
        if isinstance(value, (list, tuple)):
            return any(
                self._payload_contains_credential(
                    item, skip_keys=skip_keys, check_prefixes=check_prefixes
                )
                for item in value
            )
        return False

    def _send_admin_json(
        self,
        status: HTTPStatus,
        payload: dict[str, Any],
        *,
        skip_keys: frozenset[str] = frozenset(),
        check_prefixes: bool = True,
    ) -> None:
        if self._payload_contains_credential(
            payload, skip_keys=skip_keys, check_prefixes=check_prefixes
        ):
            self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "INTERNAL_ERROR", "Response rejected.")
            return
        self._send(status, payload)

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

    def _serve_admin_members_list(self, org: str) -> None:
        try:
            members = self.server.auth_store.list_members(org)
        except AuthStoreError as exc:
            self._admin_error(exc)
            return
        self._send_admin_json(HTTPStatus.OK, {
            "organization_key": org,
            "members": [member.to_public_dict() for member in members],
        })

    def _serve_admin_audit(self, org: str, params: Mapping[str, str]) -> None:
        try:
            limit = int(params["limit"]) if "limit" in params else DEFAULT_AUDIT_LIMIT
            offset = int(params["offset"]) if "offset" in params else 0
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

    def _serve_admin_create_member(self, org: str, actor: str, data: dict[str, Any]) -> None:
        allowed = {"principal_id", "role", "allowed_project_keys", "display_name", "organization_key"}
        if set(data) - allowed:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unexpected field in member payload.")
            return
        if "organization_key" in data and data["organization_key"] != org:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Organization key does not match authenticated tenant.")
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
                actor=actor,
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

    def _serve_admin_set_password(self, org: str, actor: str, target_pid: str, data: dict[str, Any]) -> None:
        if set(data) - {"password", "organization_key"} or "password" not in data:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "password is required.")
            return
        if "organization_key" in data and data["organization_key"] != org:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Organization key does not match authenticated tenant.")
            return
        if isinstance(data["password"], str) and data["password"]:
            self._sensitive_values.append(data["password"])
        try:
            member = self.server.auth_store.set_member_password(
                org,
                target_pid,
                data["password"],
                actor=actor,
            )
        except AuthStoreError as exc:
            self._admin_error(exc)
            return
        self.server.purge_principal_sessions(org, target_pid)
        try:
            self.server.oauth_store.revoke_member_grants(org, target_pid)
        except AuthIntegrityError as exc:
            self._admin_error(exc)
            return
        self._send_admin_json(HTTPStatus.OK, {"member": member.to_public_dict(), "password_updated": True})

    def _serve_admin_rotate_token(self, org: str, actor: str, target_pid: str, data: dict[str, Any]) -> None:
        if set(data) - {"organization_key"}:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unexpected field in rotate-token payload.")
            return
        if "organization_key" in data and data["organization_key"] != org:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Organization key does not match authenticated tenant.")
            return
        try:
            member, raw_token = self.server.auth_store.rotate_token(
                org,
                target_pid,
                actor=actor,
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

    def _serve_admin_update_member(self, org: str, actor: str, target_pid: str, data: dict[str, Any]) -> None:
        allowed = {"role", "allowed_project_keys", "status", "display_name", "organization_key"}
        if set(data) - allowed:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unexpected field in update payload.")
            return
        if "organization_key" in data and data["organization_key"] != org:
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Organization key does not match authenticated tenant.")
            return
        if self._payload_contains_credential(data):
            self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Request rejected.")
            return
        try:
            member, changes = self.server.auth_store.update_member(
                org,
                target_pid,
                role=data.get("role", _UNSET),
                allowed_project_keys=data.get("allowed_project_keys", _UNSET),
                status=data.get("status", _UNSET),
                display_name=data.get("display_name", _UNSET),
                actor=actor,
            )
        except AuthStoreError as exc:
            self._admin_error(exc)
            return
        if {"status", "role", "allowed_project_keys"} & set(changes):
            self.server.purge_principal_sessions(org, target_pid)
        if changes.get("status", {}).get("to") == "DISABLED":
            try:
                self.server.oauth_store.revoke_member_grants(org, target_pid)
            except AuthIntegrityError as exc:
                self._admin_error(exc)
                return
        self._send_admin_json(HTTPStatus.OK, {"member": member.to_public_dict(), "changes": changes})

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
            self._serve_admin_members_list(org)
            return
        if path == "/admin/audit":
            if any(k not in {"limit", "offset", "organization_key"} for k in params):
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Unsupported query parameter.")
                return
            if not self._check_admin_query_org(principal, params):
                return
            if any(len(vals) != 1 for vals in params.values()):
                self._error(HTTPStatus.BAD_REQUEST, "INVALID_INPUT", "Duplicate query parameter.")
                return
            self._serve_admin_audit(org, {k: v[0] for k, v in params.items()})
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
            self._serve_admin_create_member(org, principal.principal_id, data)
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
            self._serve_admin_set_password(org, principal.principal_id, target_pid, data)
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
            self._serve_admin_rotate_token(org, principal.principal_id, target_pid, data)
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
        self._serve_admin_update_member(principal.organization_key, principal.principal_id, target_pid, data)

    def do_PATCH(self) -> None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/admin/"):
            self._admin_patch(path)
            return
        if path.startswith("/app/"):
            handle_app_patch(self, path)
            return
        self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/admin/"):
            self._admin_post(path)
            return
        if path == "/app" or path.startswith("/app/"):
            handle_app_post(self, path)
            return
        if path == "/oauth/register":
            self._oauth_register()
            return
        if path == "/oauth/authorize":
            self._oauth_authorize_post()
            return
        if path == "/oauth/logout":
            self._oauth_logout()
            return
        if path == "/oauth/token":
            self._oauth_token()
            return
        if path == "/oauth/revoke":
            self._oauth_revoke()
            return
        if path != "/mcp":
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        principal = self._principal()
        if principal is None:
            return
        if not principal.has_scope("orbit:read"):
            self._error(
                HTTPStatus.FORBIDDEN,
                "ACCESS_DENIED",
                "Insufficient scope.",
                **{"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="orbit:read"'},
            )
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
                if tool_name in _WRITE_TOOLS and (principal.role == "viewer" or not principal.has_scope("orbit:write")):
                    msg = (
                        f"Role 'viewer' cannot invoke write tool '{tool_name}'."
                        if principal.role == "viewer"
                        else f"Token lacks 'orbit:write' scope for write tool '{tool_name}'."
                    )
                    return _tool_access_error(message["id"], "ACCESS_DENIED", msg)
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

    def _contains_credential(self, value: str, *, check_prefixes: bool = True) -> bool:
        if check_prefixes:
            if TOKEN_PREFIX in value or ACCESS_TOKEN_PREFIX in value or REFRESH_TOKEN_PREFIX in value:
                return True
        elif _TOKEN_LIKE_RE.search(value):
            return True
        if self._request_token and self._request_token in value:
            return True
        if any(secret and secret in value for secret in self._sensitive_values):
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
        if path == "/app" or path.startswith("/app/"):
            handle_app_get(self, path, query)
            return
        if path == "/oauth/authorize":
            self._oauth_authorize_get(query)
            return
        if path != "/mcp" and not path.startswith("/brief/"):
            self._error(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Endpoint not found.")
            return
        principal = self._principal()
        if principal is None:
            return
        if not principal.has_scope("orbit:read"):
            self._error(
                HTTPStatus.FORBIDDEN,
                "ACCESS_DENIED",
                "Insufficient scope.",
                **{"WWW-Authenticate": 'Bearer error="insufficient_scope", scope="orbit:read"'},
            )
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
