"""Stdlib-only OAuth 2.1 authorization server, durable grants, codes, and browser sessions."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from shadow_orbit.v0_auth import (
    AuthIntegrityError,
    AuthValidationError,
    FailedAuthLimiter,
    _canonical_json_bytes,
    _open_regular_nofollow,
    _reject_json_constant,
    _reject_symlink_component,
    _sha256_canonical,
    validate_allowed_project_keys,
    validate_principal_id,
)
from shadow_orbit.v0_store import TenantIsolationError, validate_tenant_identifier

ACCESS_TOKEN_PREFIX = "orb_at_v1."
REFRESH_TOKEN_PREFIX = "orb_rt_v1."
OAUTH_SCOPES: tuple[str, ...] = ("orbit:read", "orbit:write", "orbit:admin", "offline_access")
OAUTH_SCOPES_SET: frozenset[str] = frozenset(OAUTH_SCOPES)
PERMISSION_SCOPES: tuple[str, ...] = ("orbit:read", "orbit:write", "orbit:admin")

ROLE_MAX_SCOPES: dict[str, frozenset[str]] = {
    "viewer": frozenset({"orbit:read"}),
    "review_manager": frozenset({"orbit:read", "orbit:write"}),
    "org_admin": frozenset({"orbit:read", "orbit:write", "orbit:admin"}),
}
# Omitted scope defaults remain least-privilege; orbit:admin is strictly explicit.
ROLE_DEFAULT_SCOPES: dict[str, frozenset[str]] = {
    "viewer": frozenset({"orbit:read"}),
    "review_manager": frozenset({"orbit:read", "orbit:write"}),
    "org_admin": frozenset({"orbit:read", "orbit:write"}),
}

ACCESS_TOKEN_TTL_SECONDS = 3600
REFRESH_TOKEN_TTL_SECONDS = 2_592_000
REFRESH_FAMILY_MAX_SECONDS = 7_776_000
AUTH_CODE_TTL_SECONDS = 120
MAX_AUTH_CODES = 1024
BROWSER_SESSION_TTL_SECONDS = 43_200
MAX_BROWSER_SESSIONS = 2048
MAX_DYNAMIC_CLIENTS = 256
DCR_IP_LIMIT = 10
DCR_IP_WINDOW_SECONDS = 3600.0
MAX_DCR_BODY_BYTES = 16_384
MAX_REDIRECT_URIS = 10
MAX_REDIRECT_URI_LEN = 2048
MAX_CLIENT_NAME_LEN = 128
PRUNE_GRACE_SECONDS = 86_400
CLIENTS_SCHEMA_VERSION = 1
GRANTS_SCHEMA_VERSION = 1

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_TOKEN_ID_RE = re.compile(r"^[a-f0-9]{16}$")
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,95}$")
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_OAUTH_LOCKS: WeakValueDictionary[Path, threading.RLock] = WeakValueDictionary()
_OAUTH_LOCKS_GUARD = threading.Lock()


class OAuthProtocolError(ValueError):
    """RFC 6749/7591 protocol error with wire code and HTTP status."""

    def __init__(self, error: str, description: str, *, status: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


class OAuthCodeReplayError(OAuthProtocolError):
    """Raised when a redeemed authorization code is replayed within its TTL."""

    def __init__(self, organization_key: str, family_id: str | None) -> None:
        super().__init__("invalid_grant", "Authorization code has already been used.", status=400)
        self.organization_key = organization_key
        self.family_id = family_id


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class OAuthIssuer:
    issuer: str
    resource: str
    origin: str
    is_https: bool
    is_loopback: bool


def _format_authority(scheme: str, host: str, port: int | None) -> str:
    normalized_host = f"[{host}]" if ":" in host else host
    if port is None or (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        return normalized_host
    return f"{normalized_host}:{port}"


def validate_oauth_issuer(raw: str) -> OAuthIssuer:
    """Validate and normalize ORBIT_OAUTH_ISSUER (zero Host/Forwarded-Host trust)."""
    if not isinstance(raw, str) or not raw or not raw.isascii() or any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise AuthValidationError("ORBIT_OAUTH_ISSUER must be a valid URL without whitespace.")
    trimmed = raw.rstrip("/")
    try:
        parts = urlsplit(trimmed)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise AuthValidationError("ORBIT_OAUTH_ISSUER is not a valid URL.") from exc
    if parts.scheme not in {"http", "https"} or not host:
        raise AuthValidationError("ORBIT_OAUTH_ISSUER must use https:// (or http:// on loopback).")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise AuthValidationError("ORBIT_OAUTH_ISSUER must not contain userinfo.")
    if parts.query or parts.fragment or "?" in trimmed or "#" in trimmed:
        raise AuthValidationError("ORBIT_OAUTH_ISSUER must not contain query or fragment components.")
    if parts.path:
        raise AuthValidationError("ORBIT_OAUTH_ISSUER must not contain a path component.")
    if port is not None and not (1 <= port <= 65535):
        raise AuthValidationError("ORBIT_OAUTH_ISSUER port must be between 1 and 65535.")
    is_loopback = host in _LOOPBACK_HOSTS
    is_https = parts.scheme == "https"
    if not is_https and not is_loopback:
        raise AuthValidationError("ORBIT_OAUTH_ISSUER must use https:// outside loopback hosts.")
    authority = _format_authority(parts.scheme, host, port)
    canonical = f"{parts.scheme}://{authority}"
    return OAuthIssuer(
        issuer=canonical,
        resource=f"{canonical}/mcp",
        origin=canonical,
        is_https=is_https,
        is_loopback=is_loopback,
    )


def protected_resource_metadata(issuer: OAuthIssuer) -> dict[str, Any]:
    return {
        "resource": issuer.resource,
        "authorization_servers": [issuer.issuer],
        "scopes_supported": list(OAUTH_SCOPES),
        "bearer_methods_supported": ["header"],
    }


def authorization_server_metadata(issuer: OAuthIssuer) -> dict[str, Any]:
    return {
        "issuer": issuer.issuer,
        "authorization_endpoint": f"{issuer.issuer}/oauth/authorize",
        "token_endpoint": f"{issuer.issuer}/oauth/token",
        "registration_endpoint": f"{issuer.issuer}/oauth/register",
        "revocation_endpoint": f"{issuer.issuer}/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "revocation_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(OAUTH_SCOPES),
        "client_id_metadata_document_supported": False,
    }


def validate_redirect_uri(uri: Any) -> str:
    """Validate an OAuth redirect URI (https:// exact or RFC 8252 http:// loopback)."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_REDIRECT_URI_LEN:
        raise OAuthProtocolError("invalid_redirect_uri", "Invalid redirect_uri length.")
    if not uri.isascii() or any(ord(ch) < 33 or ord(ch) == 127 for ch in uri):
        raise OAuthProtocolError("invalid_redirect_uri", "redirect_uri must be printable ASCII without whitespace.")
    if "#" in uri or "*" in uri:
        raise OAuthProtocolError("invalid_redirect_uri", "redirect_uri must not contain fragments or wildcards.")
    try:
        parts = urlsplit(uri)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise OAuthProtocolError("invalid_redirect_uri", "Malformed redirect_uri.") from exc
    if not host or parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise OAuthProtocolError("invalid_redirect_uri", "redirect_uri must not contain userinfo.")
    if parts.fragment:
        raise OAuthProtocolError("invalid_redirect_uri", "redirect_uri must not contain a fragment.")
    if port is not None and not (1 <= port <= 65535):
        raise OAuthProtocolError("invalid_redirect_uri", "Invalid port in redirect_uri.")
    if parts.scheme == "https":
        return uri
    if parts.scheme == "http" and host in _LOOPBACK_HOSTS:
        return uri
    raise OAuthProtocolError(
        "invalid_redirect_uri",
        "redirect_uri must use https:// or RFC 8252 loopback http://.",
    )


def redirect_uri_origin(uri: str) -> str:
    parts = urlsplit(uri)
    host = parts.hostname or ""
    authority = _format_authority(parts.scheme, host, parts.port)
    return f"{parts.scheme}://{authority}"


def redirect_uri_matches(registered_uris: tuple[str, ...], requested_uri: str) -> bool:
    """Match exact https:// URIs or RFC 8252 loopback URIs ignoring ephemeral port."""
    try:
        clean_req = validate_redirect_uri(requested_uri)
    except OAuthProtocolError:
        return False
    req = urlsplit(clean_req)
    for registered in registered_uris:
        if clean_req == registered:
            return True
        reg = urlsplit(registered)
        if (
            req.scheme == "http"
            and reg.scheme == "http"
            and req.hostname in _LOOPBACK_HOSTS
            and req.hostname == reg.hostname
            and req.path == reg.path
            and req.query == reg.query
        ):
            return True
    return False


def validate_client_id(client_id: Any) -> str:
    if not isinstance(client_id, str) or not _CLIENT_ID_RE.fullmatch(client_id):
        raise OAuthProtocolError("invalid_client", "Invalid client_id.", status=401)
    return client_id


def validate_client_name(client_name: Any) -> str | None:
    if client_name is None:
        return None
    if not isinstance(client_name, str):
        raise OAuthProtocolError("invalid_client_metadata", "client_name must be a string.")
    cleaned = client_name.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_CLIENT_NAME_LEN or not all(ch.isprintable() for ch in cleaned):
        raise OAuthProtocolError("invalid_client_metadata", "client_name must be printable and at most 128 chars.")
    return cleaned


def parse_requested_scopes(raw_scope: str | None) -> tuple[str, ...] | None:
    """Parse space-delimited OAuth scope string; None when omitted/blank."""
    if raw_scope is None:
        return None
    if not isinstance(raw_scope, str):
        raise OAuthProtocolError("invalid_scope", "scope must be a string.")
    tokens = [tok for tok in raw_scope.split(" ") if tok]
    if not tokens:
        return None
    if any(tok not in OAUTH_SCOPES_SET for tok in tokens):
        raise OAuthProtocolError("invalid_scope", "Unsupported scope requested.")
    return tuple(scope for scope in OAUTH_SCOPES if scope in tokens)


def resolve_effective_scopes(
    role: str,
    requested_or_granted: tuple[str, ...] | frozenset[str] | None,
    *,
    include_offline_when_omitted: bool = False,
) -> frozenset[str]:
    max_role = ROLE_MAX_SCOPES.get(role, frozenset())
    if requested_or_granted is None:
        base = set(ROLE_DEFAULT_SCOPES.get(role, frozenset()))
        if include_offline_when_omitted:
            base.add("offline_access")
        return frozenset(base)
    allowed = max_role | {"offline_access"}
    return frozenset(scope for scope in requested_or_granted if scope in allowed)


def scopes_for_consent(role: str, requested: tuple[str, ...] | None) -> tuple[str, ...]:
    """Return non-offline scopes visible on consent (never exceeding live role)."""
    max_role = ROLE_MAX_SCOPES.get(role, frozenset())
    if requested is None:
        candidate = ROLE_DEFAULT_SCOPES.get(role, frozenset())
    else:
        candidate = frozenset(scope for scope in requested if scope != "offline_access")
    return tuple(scope for scope in PERMISSION_SCOPES if scope in candidate and scope in max_role)


def intersect_project_keys(
    live_keys: frozenset[str] | None,
    consented_keys: frozenset[str] | None,
) -> frozenset[str] | None:
    if live_keys is None:
        return consented_keys
    if consented_keys is None:
        return live_keys
    return live_keys & consented_keys


def parse_oauth_token(token: str, *, expected_prefix: str) -> tuple[str, str, str] | None:
    """Parse orb_at_v1./orb_rt_v1. token without touching disk."""
    if not isinstance(token, str) or not token.startswith(expected_prefix):
        return None
    tail = token[len(expected_prefix):]
    parts = tail.rsplit(".", 2)
    if len(parts) != 3:
        raise AuthValidationError("Malformed OAuth token.")
    organization_key, token_id, secret = parts
    try:
        validate_tenant_identifier(organization_key, "organization_key")
    except TenantIsolationError:
        raise AuthValidationError("Malformed OAuth token.") from None
    if not _TOKEN_ID_RE.fullmatch(token_id) or not _SECRET_RE.fullmatch(secret):
        raise AuthValidationError("Malformed OAuth token.")
    return organization_key, token_id, secret


def verify_pkce_s256(code_verifier: Any, code_challenge: str) -> bool:
    if not isinstance(code_verifier, str) or not _PKCE_VERIFIER_RE.fullmatch(code_verifier):
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, code_challenge)


def validate_code_challenge(method: Any, challenge: Any) -> str:
    if method != "S256" or not isinstance(challenge, str) or not _PKCE_CHALLENGE_RE.fullmatch(challenge):
        raise OAuthProtocolError("invalid_request", "PKCE S256 code_challenge is required.")
    return challenge


@dataclass(frozen=True, slots=True)
class OAuthClientRecord:
    client_id: str
    client_name: str | None
    redirect_uris: tuple[str, ...]
    grant_types: tuple[str, ...]
    response_types: tuple[str, ...]
    token_endpoint_auth_method: str
    pre_registered: bool
    created_at: int

    def to_registration_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "client_id": self.client_id,
            "redirect_uris": list(self.redirect_uris),
            "grant_types": list(self.grant_types),
            "response_types": list(self.response_types),
            "token_endpoint_auth_method": self.token_endpoint_auth_method,
            "client_id_issued_at": self.created_at,
        }
        if self.client_name is not None:
            payload["client_name"] = self.client_name
        return payload


@dataclass(frozen=True, slots=True)
class VerifiedAccessToken:
    organization_key: str
    principal_id: str
    client_id: str
    family_id: str
    scopes: frozenset[str]
    consented_project_keys: frozenset[str] | None
    resource: str
    expires_at: int


@dataclass(frozen=True, slots=True)
class IssuedTokenPair:
    access_token: str
    refresh_token: str | None
    expires_in: int
    scope: str
    family_id: str


@dataclass(slots=True)
class AuthCodeRecord:
    code_hash: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    resource: str
    organization_key: str
    principal_id: str
    scopes: frozenset[str]
    consented_project_keys: frozenset[str] | None
    issue_refresh: bool
    expires_at: float
    used: bool = False
    family_id: str | None = None
    replayed: bool = False


class AuthCodeStore:
    """Bounded in-memory authorization code store retaining redeemed codes for replay detection."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        ttl_seconds: int = AUTH_CODE_TTL_SECONDS,
        max_entries: int = MAX_AUTH_CODES,
    ) -> None:
        self._clock = clock
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._codes: OrderedDict[str, AuthCodeRecord] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        expired = [key for key, rec in self._codes.items() if rec.expires_at <= now]
        for key in expired:
            del self._codes[key]

    def issue(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        resource: str,
        organization_key: str,
        principal_id: str,
        scopes: frozenset[str],
        consented_project_keys: frozenset[str] | None,
        issue_refresh: bool,
    ) -> str:
        raw_code = secrets.token_urlsafe(32)
        code_hash = sha256_text(raw_code)
        with self._lock:
            now = self._clock()
            self._prune(now)
            while len(self._codes) >= self._max_entries:
                self._codes.popitem(last=False)
            self._codes[code_hash] = AuthCodeRecord(
                code_hash=code_hash,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                resource=resource,
                organization_key=organization_key,
                principal_id=principal_id,
                scopes=scopes,
                consented_project_keys=consented_project_keys,
                issue_refresh=issue_refresh,
                expires_at=now + self._ttl,
            )
        return raw_code

    def redeem(
        self,
        raw_code: Any,
        *,
        client_id: str,
        redirect_uri: str,
        code_verifier: Any,
        resource: str | None,
    ) -> AuthCodeRecord:
        if not isinstance(raw_code, str) or not raw_code:
            raise OAuthProtocolError("invalid_grant", "Authorization code is invalid.")
        code_hash = sha256_text(raw_code)
        with self._lock:
            now = self._clock()
            self._prune(now)
            rec = self._codes.get(code_hash)
            if rec is None:
                raise OAuthProtocolError("invalid_grant", "Authorization code is invalid or expired.")
            if rec.used:
                rec.replayed = True
                raise OAuthCodeReplayError(rec.organization_key, rec.family_id)
            if rec.client_id != client_id:
                raise OAuthProtocolError("invalid_grant", "Authorization code client mismatch.")
            if rec.redirect_uri != redirect_uri:
                raise OAuthProtocolError("invalid_grant", "Authorization code redirect_uri mismatch.")
            if resource is not None and resource != rec.resource:
                raise OAuthProtocolError("invalid_target", "Authorization code resource mismatch.")
            if not verify_pkce_s256(code_verifier, rec.code_challenge):
                raise OAuthProtocolError("invalid_grant", "PKCE verification failed.")
            rec.used = True
            rec.family_id = "fam_" + secrets.token_hex(8)
            return rec

    def attach_family(self, code_hash: str, family_id: str) -> bool:
        """Attach family_id and return True if a concurrent replay already raced redemption."""
        with self._lock:
            rec = self._codes.get(code_hash)
            if rec is None:
                return False
            rec.family_id = family_id
            return rec.replayed


@dataclass(slots=True)
class BrowserSession:
    csrf_token: str
    created_at: float
    expires_at: float
    organization_key: str | None = None
    principal_id: str | None = None

    @property
    def authenticated(self) -> bool:
        return self.organization_key is not None and self.principal_id is not None


class BrowserSessionStore:
    """Bounded in-memory hashed session cookie store (Stage 4C /app seam)."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        ttl_seconds: int = BROWSER_SESSION_TTL_SECONDS,
        max_entries: int = MAX_BROWSER_SESSIONS,
    ) -> None:
        self._clock = clock
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._sessions: OrderedDict[str, BrowserSession] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        expired = [key for key, sess in self._sessions.items() if sess.expires_at <= now]
        for key in expired:
            del self._sessions[key]

    def _insert_locked(self, now: float, *, org: str | None, pid: str | None) -> tuple[str, BrowserSession]:
        self._prune(now)
        while len(self._sessions) >= self._max_entries:
            self._sessions.popitem(last=False)
        raw_id = secrets.token_urlsafe(32)
        sess = BrowserSession(
            csrf_token=secrets.token_urlsafe(24),
            created_at=now,
            expires_at=now + self._ttl,
            organization_key=org,
            principal_id=pid,
        )
        self._sessions[sha256_text(raw_id)] = sess
        return raw_id, sess

    def create_pre_login(self) -> tuple[str, BrowserSession]:
        with self._lock:
            return self._insert_locked(self._clock(), org=None, pid=None)

    def get(self, raw_session_id: str | None) -> BrowserSession | None:
        if not raw_session_id or not isinstance(raw_session_id, str):
            return None
        key = sha256_text(raw_session_id)
        with self._lock:
            now = self._clock()
            self._prune(now)
            return self._sessions.get(key)

    def promote_after_login(
        self,
        old_raw_session_id: str | None,
        organization_key: str,
        principal_id: str,
    ) -> tuple[str, BrowserSession]:
        """Rotate to a brand-new session ID on login success (session fixation defense)."""
        with self._lock:
            if old_raw_session_id:
                self._sessions.pop(sha256_text(old_raw_session_id), None)
            return self._insert_locked(self._clock(), org=organization_key, pid=principal_id)

    def delete(self, raw_session_id: str | None) -> None:
        if not raw_session_id:
            return
        with self._lock:
            self._sessions.pop(sha256_text(raw_session_id), None)

    def purge_principal(self, organization_key: str, principal_id: str) -> int:
        with self._lock:
            stale = [
                key
                for key, sess in self._sessions.items()
                if sess.organization_key == organization_key and sess.principal_id == principal_id
            ]
            for key in stale:
                del self._sessions[key]
            return len(stale)


def _dir_fsync(path: Path) -> None:
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | os.O_NONBLOCK
    dir_fd = os.open(path, dir_flags)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _write_verified_envelope(target_path: Path, directory: Path, envelope: dict[str, Any]) -> None:
    payload = _canonical_json_bytes(envelope)
    tmp_path = directory / f".{target_path.stem}.{secrets.token_hex(8)}.tmp"
    fd = _open_regular_nofollow(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(payload)
            handle.flush()
        os.fsync(fd)
    except Exception:
        os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    os.replace(tmp_path, target_path)
    _dir_fsync(directory)


def _read_json_nofollow(path: Path) -> Any | None:
    if not path.exists():
        return None
    fd = _open_regular_nofollow(path, os.O_RDONLY)
    try:
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read()
    finally:
        os.close(fd)
    try:
        return json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError) as exc:
        raise AuthIntegrityError(f"Corrupt JSON in {path.name}.") from exc


class LocalOAuthStore:
    """Durable SHA-256-verified OAuth clients and tenant-isolated token grants."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        clock: Callable[[], float] = time.time,
        dcr_limiter: FailedAuthLimiter | None = None,
    ) -> None:
        raw_root = Path(root_dir)
        if raw_root.is_symlink():
            raise AuthIntegrityError("Store root must not be a symlink.")
        self._root = raw_root.resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._dcr_limiter = dcr_limiter or FailedAuthLimiter(
            ip_limit=DCR_IP_LIMIT,
            ip_window_seconds=DCR_IP_WINDOW_SECONDS,
            credential_limit=DCR_IP_LIMIT,
            credential_window_seconds=DCR_IP_WINDOW_SECONDS,
            clock=clock,
        )

    def _checked_dir(self, components: tuple[tuple[Path, str], ...], *, create: bool) -> Path:
        for component, label in components:
            _reject_symlink_component(component, label)
            if component.exists() and not component.is_dir():
                raise AuthIntegrityError(f"OAuth directory component is not a directory: {label}.")
            if component.exists() and not component.resolve().is_relative_to(self._root):
                raise AuthIntegrityError("OAuth path escapes store root.")
        target = components[-1][0]
        if create:
            target.mkdir(parents=True, exist_ok=True)
            resolved = target.resolve()
            if not resolved.is_relative_to(self._root):
                raise AuthIntegrityError("OAuth path escapes store root.")
            return resolved
        return target

    def _clients_dir(self, *, create: bool) -> Path:
        return self._checked_dir(((self._root / "oauth", "oauth"),), create=create)

    def _org_oauth_dir(self, organization_key: str, *, create: bool) -> Path:
        org = validate_tenant_identifier(organization_key, "organization_key")
        orgs_dir = self._root / "orgs"
        org_dir = orgs_dir / org
        oauth_dir = org_dir / "oauth"
        return self._checked_dir(
            (
                (orgs_dir, "orgs"),
                (org_dir, f"orgs/{org}"),
                (oauth_dir, f"orgs/{org}/oauth"),
            ),
            create=create,
        )

    def _checked_file(self, directory: Path, filename: str, label: str) -> Path:
        target = directory / filename
        _reject_symlink_component(target, label)
        if target.exists() and not target.resolve().is_relative_to(self._root):
            raise AuthIntegrityError("OAuth file escapes store root.")
        return target

    @contextmanager
    def _dir_lock(self, directory: Path, label: str, *, create: bool):
        if not create and not directory.exists():
            yield None
            return
        key = directory.resolve()
        with _OAUTH_LOCKS_GUARD:
            thread_lock = _OAUTH_LOCKS.get(key)
            if thread_lock is None:
                thread_lock = threading.RLock()
                _OAUTH_LOCKS[key] = thread_lock
        with thread_lock:
            lock_path = self._checked_file(directory, ".lock", f"{label}/.lock")
            fd = _open_regular_nofollow(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield directory
            finally:
                os.close(fd)

    def _validate_clients_envelope(self, envelope: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(envelope, dict):
            raise AuthIntegrityError("clients.json must be a JSON object.")
        version = envelope.get("schema_version")
        if type(version) is not int or version != CLIENTS_SCHEMA_VERSION:
            raise AuthIntegrityError("Unsupported clients.json schema_version.")
        clients = envelope.get("clients")
        recorded_sha = envelope.get("content_sha256")
        if not isinstance(clients, dict) or not isinstance(recorded_sha, str):
            raise AuthIntegrityError("clients.json missing integrity fields.")
        body = {"schema_version": version, "clients": clients}
        if recorded_sha != _sha256_canonical(body):
            raise AuthIntegrityError("clients.json SHA-256 verification failed.")
        for cid, row in clients.items():
            if not isinstance(row, dict) or row.get("client_id") != cid or not _CLIENT_ID_RE.fullmatch(cid):
                raise AuthIntegrityError("Malformed client entry in clients.json.")
            uris = row.get("redirect_uris")
            if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECT_URIS:
                raise AuthIntegrityError("Invalid redirect_uris in clients.json.")
            try:
                for uri in uris:
                    validate_redirect_uri(uri)
            except OAuthProtocolError as exc:
                raise AuthIntegrityError("Invalid redirect_uri in clients.json.") from exc
            if row.get("token_endpoint_auth_method") != "none":
                raise AuthIntegrityError("Invalid token_endpoint_auth_method in clients.json.")
            if type(row.get("pre_registered")) is not bool or type(row.get("created_at")) is not int:
                raise AuthIntegrityError("Invalid client metadata in clients.json.")
            if not isinstance(row.get("grant_types"), list) or not isinstance(row.get("response_types"), list):
                raise AuthIntegrityError("Invalid client grant/response types in clients.json.")
        return clients

    def _read_clients_unlocked(self, clients_dir: Path) -> dict[str, dict[str, Any]]:
        path = self._checked_file(clients_dir, "clients.json", "oauth/clients.json")
        envelope = _read_json_nofollow(path)
        if envelope is None:
            return {}
        return self._validate_clients_envelope(envelope)

    def _write_clients_unlocked(self, clients_dir: Path, clients: dict[str, dict[str, Any]]) -> None:
        path = self._checked_file(clients_dir, "clients.json", "oauth/clients.json")
        body = {"schema_version": CLIENTS_SCHEMA_VERSION, "clients": clients}
        envelope = {**body, "content_sha256": _sha256_canonical(body)}
        _write_verified_envelope(path, clients_dir, envelope)

    @staticmethod
    def _to_client_record(row: dict[str, Any]) -> OAuthClientRecord:
        return OAuthClientRecord(
            client_id=row["client_id"],
            client_name=row.get("client_name"),
            redirect_uris=tuple(row["redirect_uris"]),
            grant_types=tuple(row["grant_types"]),
            response_types=tuple(row["response_types"]),
            token_endpoint_auth_method=row["token_endpoint_auth_method"],
            pre_registered=row["pre_registered"],
            created_at=row["created_at"],
        )

    def get_client(self, client_id: Any) -> OAuthClientRecord | None:
        try:
            cid = validate_client_id(client_id)
        except OAuthProtocolError:
            return None
        clients_dir = self._clients_dir(create=False)
        with self._dir_lock(clients_dir, "oauth", create=False) as locked:
            if locked is None:
                return None
            clients = self._read_clients_unlocked(locked)
            row = clients.get(cid)
            return self._to_client_record(row) if row is not None else None

    def _validate_client_registration(
        self,
        payload: dict[str, Any],
    ) -> tuple[str | None, list[str], list[str], list[str]]:
        if "token_endpoint_auth_method" in payload and payload["token_endpoint_auth_method"] != "none":
            raise OAuthProtocolError("invalid_client_metadata", "Only public clients ('none') are supported.")
        grant_types = payload.get("grant_types", ["authorization_code", "refresh_token"])
        if (
            not isinstance(grant_types, list)
            or not grant_types
            or any(not isinstance(g, str) or g not in {"authorization_code", "refresh_token"} for g in grant_types)
            or "authorization_code" not in grant_types
        ):
            raise OAuthProtocolError("invalid_client_metadata", "Invalid grant_types.")
        response_types = payload.get("response_types", ["code"])
        if (
            not isinstance(response_types, list)
            or response_types != ["code"]
        ):
            raise OAuthProtocolError("invalid_client_metadata", "Only response_types=['code'] is supported.")
        raw_uris = payload.get("redirect_uris")
        if not isinstance(raw_uris, list) or not raw_uris or len(raw_uris) > MAX_REDIRECT_URIS:
            raise OAuthProtocolError(
                "invalid_redirect_uri",
                f"redirect_uris must be a list of 1 to {MAX_REDIRECT_URIS} URIs.",
            )
        deduped: list[str] = []
        for uri in raw_uris:
            clean = validate_redirect_uri(uri)
            if clean not in deduped:
                deduped.append(clean)
        client_name = validate_client_name(payload.get("client_name"))
        return client_name, deduped, sorted(set(grant_types)), ["code"]

    def register_client(
        self,
        payload: dict[str, Any],
        *,
        client_ip: str = "unknown",
    ) -> tuple[OAuthClientRecord | None, int | None]:
        """Register a dynamic public client with IP rate limiting and cap enforcement."""
        wait = self._dcr_limiter.retry_after(client_ip)
        if wait is not None:
            return None, wait
        self._dcr_limiter.record_failure(client_ip)
        client_name, redirect_uris, grant_types, response_types = self._validate_client_registration(payload)
        clients_dir = self._clients_dir(create=True)
        now = int(self._clock())
        with self._dir_lock(clients_dir, "oauth", create=True) as locked:
            clients = self._read_clients_unlocked(locked)
            dynamic_count = sum(1 for row in clients.values() if not row["pre_registered"])
            if dynamic_count >= MAX_DYNAMIC_CLIENTS:
                raise OAuthProtocolError(
                    "invalid_client_metadata",
                    "Dynamic client registration limit reached.",
                    status=429,
                )
            cid = f"orb_cli_{secrets.token_hex(8)}"
            row = {
                "client_id": cid,
                "client_name": client_name,
                "redirect_uris": redirect_uris,
                "grant_types": grant_types,
                "response_types": response_types,
                "token_endpoint_auth_method": "none",
                "pre_registered": False,
                "created_at": now,
            }
            clients[cid] = row
            self._write_clients_unlocked(locked, clients)
            return self._to_client_record(row), None

    def register_pre_registered_client(
        self,
        client_name: str,
        redirect_uris: list[str],
        *,
        client_id: str | None = None,
    ) -> OAuthClientRecord:
        clean_name, clean_uris, grant_types, response_types = self._validate_client_registration({
            "client_name": client_name,
            "redirect_uris": redirect_uris,
        })
        cid = validate_client_id(client_id) if client_id is not None else f"orb_pre_{secrets.token_hex(8)}"
        clients_dir = self._clients_dir(create=True)
        now = int(self._clock())
        with self._dir_lock(clients_dir, "oauth", create=True) as locked:
            clients = self._read_clients_unlocked(locked)
            if cid in clients:
                raise OAuthProtocolError("invalid_client_metadata", f"Client '{cid}' already exists.", status=409)
            row = {
                "client_id": cid,
                "client_name": clean_name,
                "redirect_uris": clean_uris,
                "grant_types": grant_types,
                "response_types": response_types,
                "token_endpoint_auth_method": "none",
                "pre_registered": True,
                "created_at": now,
            }
            clients[cid] = row
            self._write_clients_unlocked(locked, clients)
            return self._to_client_record(row)

    def _validate_grants_envelope(self, org: str, envelope: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(envelope, dict):
            raise AuthIntegrityError("grants.json must be a JSON object.")
        version = envelope.get("schema_version")
        if type(version) is not int or version != GRANTS_SCHEMA_VERSION:
            raise AuthIntegrityError("Unsupported grants.json schema_version.")
        if envelope.get("organization_key") != org:
            raise AuthIntegrityError("grants.json organization_key mismatch.")
        tokens = envelope.get("tokens")
        recorded_sha = envelope.get("content_sha256")
        if not isinstance(tokens, dict) or not isinstance(recorded_sha, str):
            raise AuthIntegrityError("grants.json missing integrity fields.")
        body = {"schema_version": version, "organization_key": org, "tokens": tokens}
        if recorded_sha != _sha256_canonical(body):
            raise AuthIntegrityError("grants.json SHA-256 verification failed.")
        for tid, row in tokens.items():
            if not isinstance(row, dict) or row.get("token_id") != tid or not _TOKEN_ID_RE.fullmatch(tid):
                raise AuthIntegrityError("Malformed token entry in grants.json.")
            if row.get("organization_key") != org or row.get("token_kind") not in {"access", "refresh"}:
                raise AuthIntegrityError("Invalid token tenant or kind in grants.json.")
            if not isinstance(row.get("token_hash_sha256"), str) or len(row["token_hash_sha256"]) != 64:
                raise AuthIntegrityError("Invalid token hash in grants.json.")
            for str_field in ("family_id", "client_id", "principal_id", "resource"):
                if not isinstance(row.get(str_field), str) or not row[str_field]:
                    raise AuthIntegrityError(f"Invalid {str_field} in grants.json.")
            scopes = row.get("scopes")
            if not isinstance(scopes, list) or any(not isinstance(s, str) or s not in OAUTH_SCOPES_SET for s in scopes):
                raise AuthIntegrityError("Invalid scopes in grants.json.")
            raw_keys = row.get("consented_project_keys")
            if raw_keys is not None:
                try:
                    validate_allowed_project_keys(raw_keys)
                except AuthValidationError as exc:
                    raise AuthIntegrityError("Invalid consented_project_keys in grants.json.") from exc
            for int_field in ("created_at", "expires_at", "family_created_at"):
                if type(row.get(int_field)) is not int:
                    raise AuthIntegrityError(f"Invalid {int_field} in grants.json.")
            for opt_int in ("used_at", "revoked_at"):
                if row.get(opt_int) is not None and type(row.get(opt_int)) is not int:
                    raise AuthIntegrityError(f"Invalid {opt_int} in grants.json.")
        return tokens

    def _read_grants_unlocked(self, org: str, oauth_dir: Path) -> dict[str, dict[str, Any]]:
        path = self._checked_file(oauth_dir, "grants.json", f"orgs/{org}/oauth/grants.json")
        envelope = _read_json_nofollow(path)
        if envelope is None:
            return {}
        return self._validate_grants_envelope(org, envelope)

    def _write_grants_unlocked(self, org: str, oauth_dir: Path, tokens: dict[str, dict[str, Any]]) -> None:
        self._prune_tokens_unlocked(tokens, int(self._clock()))
        path = self._checked_file(oauth_dir, "grants.json", f"orgs/{org}/oauth/grants.json")
        body = {"schema_version": GRANTS_SCHEMA_VERSION, "organization_key": org, "tokens": tokens}
        envelope = {**body, "content_sha256": _sha256_canonical(body)}
        _write_verified_envelope(path, oauth_dir, envelope)

    @staticmethod
    def _prune_tokens_unlocked(tokens: dict[str, dict[str, Any]], now: int) -> None:
        stale: list[str] = []
        for tid, row in tokens.items():
            expires_at = row["expires_at"]
            revoked_at = row["revoked_at"]
            used_at = row["used_at"]
            family_cap = row["family_created_at"] + REFRESH_FAMILY_MAX_SECONDS
            if row["token_kind"] == "access":
                if (revoked_at is not None and now - revoked_at > PRUNE_GRACE_SECONDS) or (
                    now - expires_at > PRUNE_GRACE_SECONDS
                ):
                    stale.append(tid)
            else:
                if used_at is not None and revoked_at is None:
                    # Retain used refresh-token hashes through family cap for reuse detection.
                    if now - family_cap > PRUNE_GRACE_SECONDS:
                        stale.append(tid)
                elif revoked_at is not None:
                    if now - max(revoked_at, expires_at) > PRUNE_GRACE_SECONDS and now > family_cap:
                        stale.append(tid)
                elif now - expires_at > PRUNE_GRACE_SECONDS:
                    stale.append(tid)
        for tid in stale:
            del tokens[tid]

    @staticmethod
    def _revoke_family_unlocked(tokens: dict[str, dict[str, Any]], family_id: str, now: int) -> int:
        changed = 0
        for row in tokens.values():
            if row["family_id"] == family_id and row["revoked_at"] is None:
                row["revoked_at"] = now
                changed += 1
        return changed

    @staticmethod
    def _mint_token_row(
        *,
        organization_key: str,
        token_kind: str,
        prefix: str,
        family_id: str,
        client_id: str,
        principal_id: str,
        scopes: frozenset[str],
        consented_project_keys: frozenset[str] | None,
        resource: str,
        now: int,
        expires_at: int,
        family_created_at: int,
    ) -> tuple[str, str, dict[str, Any]]:
        token_id = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        raw = f"{prefix}{organization_key}.{token_id}.{secret}"
        row = {
            "token_id": token_id,
            "token_hash_sha256": sha256_text(raw),
            "token_kind": token_kind,
            "family_id": family_id,
            "client_id": client_id,
            "principal_id": principal_id,
            "organization_key": organization_key,
            "scopes": sorted(scopes),
            "consented_project_keys": (
                sorted(consented_project_keys) if consented_project_keys is not None else None
            ),
            "resource": resource,
            "created_at": now,
            "expires_at": expires_at,
            "family_created_at": family_created_at,
            "used_at": None,
            "revoked_at": None,
        }
        return token_id, raw, row

    def issue_grant_pair(
        self,
        *,
        organization_key: str,
        principal_id: str,
        client_id: str,
        scopes: frozenset[str],
        consented_project_keys: frozenset[str] | None,
        resource: str,
        issue_refresh: bool,
        family_id: str | None = None,
    ) -> IssuedTokenPair:
        org = validate_tenant_identifier(organization_key, "organization_key")
        pid = validate_principal_id(principal_id)
        cid = validate_client_id(client_id)
        now = int(self._clock())
        fam_id = family_id if family_id is not None else ("fam_" + secrets.token_hex(8))
        oauth_dir = self._org_oauth_dir(org, create=True)
        with self._dir_lock(oauth_dir, f"orgs/{org}/oauth", create=True) as locked:
            tokens = self._read_grants_unlocked(org, locked)
            at_id, at_raw, at_row = self._mint_token_row(
                organization_key=org,
                token_kind="access",
                prefix=ACCESS_TOKEN_PREFIX,
                family_id=fam_id,
                client_id=cid,
                principal_id=pid,
                scopes=scopes,
                consented_project_keys=consented_project_keys,
                resource=resource,
                now=now,
                expires_at=now + ACCESS_TOKEN_TTL_SECONDS,
                family_created_at=now,
            )
            tokens[at_id] = at_row
            rt_raw: str | None = None
            if issue_refresh:
                rt_id, rt_raw, rt_row = self._mint_token_row(
                    organization_key=org,
                    token_kind="refresh",
                    prefix=REFRESH_TOKEN_PREFIX,
                    family_id=fam_id,
                    client_id=cid,
                    principal_id=pid,
                    scopes=scopes,
                    consented_project_keys=consented_project_keys,
                    resource=resource,
                    now=now,
                    expires_at=now + REFRESH_TOKEN_TTL_SECONDS,
                    family_created_at=now,
                )
                tokens[rt_id] = rt_row
            self._write_grants_unlocked(org, locked, tokens)
        return IssuedTokenPair(
            access_token=at_raw,
            refresh_token=rt_raw,
            expires_in=ACCESS_TOKEN_TTL_SECONDS,
            scope=" ".join(scope for scope in OAUTH_SCOPES if scope in scopes),
            family_id=fam_id,
        )

    def verify_access_token(self, raw_token: str, organization_key: str, token_id: str) -> VerifiedAccessToken | None:
        org = validate_tenant_identifier(organization_key, "organization_key")
        oauth_dir = self._org_oauth_dir(org, create=False)
        with self._dir_lock(oauth_dir, f"orgs/{org}/oauth", create=False) as locked:
            if locked is None:
                return None
            tokens = self._read_grants_unlocked(org, locked)
            row = tokens.get(token_id)
            if row is None or row["token_kind"] != "access":
                return None
            if not hmac.compare_digest(sha256_text(raw_token), row["token_hash_sha256"]):
                return None
            now = int(self._clock())
            if row["revoked_at"] is not None or row["expires_at"] <= now:
                return None
            raw_keys = row["consented_project_keys"]
            return VerifiedAccessToken(
                organization_key=row["organization_key"],
                principal_id=row["principal_id"],
                client_id=row["client_id"],
                family_id=row["family_id"],
                scopes=frozenset(row["scopes"]),
                consented_project_keys=frozenset(raw_keys) if raw_keys is not None else None,
                resource=row["resource"],
                expires_at=row["expires_at"],
            )

    def rotate_refresh_token(
        self,
        raw_token: str,
        organization_key: str,
        token_id: str,
        *,
        client_id: str,
        resource: str | None,
        live_scopes_fn: Callable[[str, str, frozenset[str]], frozenset[str] | None],
    ) -> IssuedTokenPair:
        org = validate_tenant_identifier(organization_key, "organization_key")
        oauth_dir = self._org_oauth_dir(org, create=False)
        now = int(self._clock())
        with self._dir_lock(oauth_dir, f"orgs/{org}/oauth", create=False) as locked:
            if locked is None:
                raise OAuthProtocolError("invalid_grant", "Refresh token is invalid.")
            tokens = self._read_grants_unlocked(org, locked)
            row = tokens.get(token_id)
            if row is None or row["token_kind"] != "refresh":
                raise OAuthProtocolError("invalid_grant", "Refresh token is invalid.")
            if not hmac.compare_digest(sha256_text(raw_token), row["token_hash_sha256"]):
                raise OAuthProtocolError("invalid_grant", "Refresh token is invalid.")
            if row["client_id"] != client_id:
                raise OAuthProtocolError("invalid_grant", "Refresh token client mismatch.")
            if row["used_at"] is not None or row["revoked_at"] is not None:
                self._revoke_family_unlocked(tokens, row["family_id"], now)
                self._write_grants_unlocked(org, locked, tokens)
                raise OAuthProtocolError("invalid_grant", "Refresh token has been revoked or reused.")
            family_cap = row["family_created_at"] + REFRESH_FAMILY_MAX_SECONDS
            if row["expires_at"] <= now or family_cap <= now:
                self._revoke_family_unlocked(tokens, row["family_id"], now)
                self._write_grants_unlocked(org, locked, tokens)
                raise OAuthProtocolError("invalid_grant", "Refresh token expired.")
            if resource is not None and resource != row["resource"]:
                raise OAuthProtocolError("invalid_target", "Resource mismatch.")
            effective = live_scopes_fn(org, row["principal_id"], frozenset(row["scopes"]))
            if effective is None:
                self._revoke_family_unlocked(tokens, row["family_id"], now)
                self._write_grants_unlocked(org, locked, tokens)
                raise OAuthProtocolError("invalid_grant", "Member is no longer active.")
            row["used_at"] = now
            raw_keys = row["consented_project_keys"]
            consented_keys = frozenset(raw_keys) if raw_keys is not None else None
            at_exp = min(now + ACCESS_TOKEN_TTL_SECONDS, family_cap)
            rt_exp = min(now + REFRESH_TOKEN_TTL_SECONDS, family_cap)
            at_id, at_raw, at_row = self._mint_token_row(
                organization_key=org,
                token_kind="access",
                prefix=ACCESS_TOKEN_PREFIX,
                family_id=row["family_id"],
                client_id=row["client_id"],
                principal_id=row["principal_id"],
                scopes=effective,
                consented_project_keys=consented_keys,
                resource=row["resource"],
                now=now,
                expires_at=at_exp,
                family_created_at=row["family_created_at"],
            )
            rt_id, rt_raw, rt_row = self._mint_token_row(
                organization_key=org,
                token_kind="refresh",
                prefix=REFRESH_TOKEN_PREFIX,
                family_id=row["family_id"],
                client_id=row["client_id"],
                principal_id=row["principal_id"],
                scopes=effective,
                consented_project_keys=consented_keys,
                resource=row["resource"],
                now=now,
                expires_at=rt_exp,
                family_created_at=row["family_created_at"],
            )
            tokens[at_id] = at_row
            tokens[rt_id] = rt_row
            self._write_grants_unlocked(org, locked, tokens)
            return IssuedTokenPair(
                access_token=at_raw,
                refresh_token=rt_raw,
                expires_in=max(1, at_exp - now),
                scope=" ".join(scope for scope in OAUTH_SCOPES if scope in effective),
                family_id=row["family_id"],
            )

    def revoke_family(self, organization_key: str, family_id: str) -> int:
        org = validate_tenant_identifier(organization_key, "organization_key")
        oauth_dir = self._org_oauth_dir(org, create=False)
        now = int(self._clock())
        with self._dir_lock(oauth_dir, f"orgs/{org}/oauth", create=False) as locked:
            if locked is None:
                return 0
            tokens = self._read_grants_unlocked(org, locked)
            changed = self._revoke_family_unlocked(tokens, family_id, now)
            if changed:
                self._write_grants_unlocked(org, locked, tokens)
            return changed

    def revoke_token(self, raw_token: str, organization_key: str, token_id: str, *, client_id: str) -> str | None:
        """Revoke grant family only if owned by client_id; returns principal_id or None."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        oauth_dir = self._org_oauth_dir(org, create=False)
        now = int(self._clock())
        with self._dir_lock(oauth_dir, f"orgs/{org}/oauth", create=False) as locked:
            if locked is None:
                return None
            tokens = self._read_grants_unlocked(org, locked)
            row = tokens.get(token_id)
            if row is None or not hmac.compare_digest(sha256_text(raw_token), row["token_hash_sha256"]):
                return None
            if row["client_id"] != client_id:
                return None
            changed = self._revoke_family_unlocked(tokens, row["family_id"], now)
            if changed:
                self._write_grants_unlocked(org, locked, tokens)
            return row["principal_id"]

    def revoke_member_grants(self, organization_key: str, principal_id: str) -> int:
        """Revoke all active OAuth grant families for a member and return family count."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        pid = validate_principal_id(principal_id)
        oauth_dir = self._org_oauth_dir(org, create=False)
        now = int(self._clock())
        with self._dir_lock(oauth_dir, f"orgs/{org}/oauth", create=False) as locked:
            if locked is None:
                return 0
            tokens = self._read_grants_unlocked(org, locked)
            revoked_families: set[str] = set()
            for row in tokens.values():
                if row["principal_id"] == pid and row["revoked_at"] is None:
                    row["revoked_at"] = now
                    revoked_families.add(row["family_id"])
            if revoked_families:
                self._write_grants_unlocked(org, locked, tokens)
            return len(revoked_families)
