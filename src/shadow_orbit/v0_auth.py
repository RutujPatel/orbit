"""Stdlib-only tenant-scoped auth/membership store, structured tokens, and rate limiter."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from shadow_orbit.v0_store import TenantIsolationError, validate_tenant_identifier
from shadow_orbit.v0_tools import _is_portfolio_project_key

VALID_ROLES: frozenset[str] = frozenset({"org_admin", "review_manager", "viewer"})
VALID_MEMBER_STATUSES: frozenset[str] = frozenset({"ACTIVE", "DISABLED"})
TOKEN_PREFIX = "orb_v1."
MEMBERSHIP_SCHEMA_VERSION = 1
DEFAULT_AUDIT_LIMIT = 100
MAX_AUDIT_LIMIT = 500
MAX_DISPLAY_NAME_LEN = 128
MIN_PASSWORD_LEN = 12
MAX_PASSWORD_LEN = 256

_CREDENTIAL_ID_RE = re.compile(r"^[a-f0-9]{16}$")
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_SALT_BYTES = 16
_MAX_SCRYPT_N = 2**20
_AUTH_LOCKS: WeakValueDictionary[Path, threading.RLock] = WeakValueDictionary()
_AUTH_LOCKS_GUARD = threading.Lock()
_UNSET: Any = object()


class AuthStoreError(ValueError):
    """Base error for LocalAuthStore operations."""


class AuthValidationError(AuthStoreError):
    """Raised on invalid role, scope, token, or member fields."""


class AuthNotFoundError(AuthStoreError):
    """Raised when a target membership record does not exist."""


class AuthConflictError(AuthStoreError):
    """Raised on duplicate principal, disabled rotate, or last-admin lockout."""


class AuthIntegrityError(AuthStoreError):
    """Raised when persisted auth state fails symlink, schema, or SHA-256 checks."""


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _sha256_canonical(value: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"Non-finite JSON constant: {value!r}.")


def validate_role(role: Any) -> str:
    if not isinstance(role, str) or role not in VALID_ROLES:
        raise AuthValidationError("role must be one of: org_admin, review_manager, viewer.")
    return role


def validate_status(status: Any) -> str:
    if not isinstance(status, str) or status not in VALID_MEMBER_STATUSES:
        raise AuthValidationError("status must be one of: ACTIVE, DISABLED.")
    return status


def validate_principal_id(principal_id: Any) -> str:
    try:
        return validate_tenant_identifier(principal_id, "principal_id")
    except TenantIsolationError as exc:
        raise AuthValidationError(str(exc)) from None


def validate_display_name(display_name: Any) -> str | None:
    if display_name is None:
        return None
    if not isinstance(display_name, str):
        raise AuthValidationError("display_name must be a string or null.")
    cleaned = display_name.strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_DISPLAY_NAME_LEN or any(ord(ch) < 32 for ch in cleaned):
        raise AuthValidationError("display_name must be printable and at most 128 characters.")
    return cleaned


def validate_allowed_project_keys(keys: Any) -> tuple[str, ...] | None:
    if keys is None:
        return None
    if not isinstance(keys, (list, tuple, set, frozenset)):
        raise AuthValidationError("allowed_project_keys must be a list of project keys or null.")
    validated: set[str] = set()
    for key in keys:
        try:
            clean = validate_tenant_identifier(key, "project_key")
        except TenantIsolationError as exc:
            raise AuthValidationError(str(exc)) from None
        if _is_portfolio_project_key(clean):
            raise AuthValidationError("Reserved portfolio key cannot appear in allowed_project_keys.")
        validated.add(clean)
    return tuple(sorted(validated))


def parse_store_token(token: str) -> tuple[str, str, str] | None:
    """Parse orb_v1.<org>.<credential_id>.<secret> without touching disk.

    Returns None when the candidate is not an orb_v1. token (legacy env path),
    or raises AuthValidationError when an orb_v1. token is malformed.
    """
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        return None
    tail = token[len(TOKEN_PREFIX):]
    parts = tail.rsplit(".", 2)
    if len(parts) != 3:
        raise AuthValidationError("Malformed store token.")
    organization_key, credential_id, secret = parts
    try:
        validate_tenant_identifier(organization_key, "organization_key")
    except TenantIsolationError:
        raise AuthValidationError("Malformed store token.") from None
    if not _CREDENTIAL_ID_RE.fullmatch(credential_id) or not _SECRET_RE.fullmatch(secret):
        raise AuthValidationError("Malformed store token.")
    return organization_key, credential_id, secret


def validate_password(password: Any) -> str:
    if not isinstance(password, str):
        raise AuthValidationError("password must be a string.")
    if len(password) < MIN_PASSWORD_LEN or len(password) > MAX_PASSWORD_LEN:
        raise AuthValidationError(f"password must be between {MIN_PASSWORD_LEN} and {MAX_PASSWORD_LEN} characters.")
    if not all(ch.isprintable() for ch in password):
        raise AuthValidationError("password must contain only printable characters.")
    return password


def _hash_secret(secret: str, salt: bytes, *, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(secret.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=_SCRYPT_DKLEN)


def _mint_password_auth(password: str, updated_at: str, updated_by: str) -> dict[str, Any]:
    salt = secrets.token_bytes(_SCRYPT_SALT_BYTES)
    digest = _hash_secret(password, salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return {
        "scrypt_n": _SCRYPT_N,
        "scrypt_r": _SCRYPT_R,
        "scrypt_p": _SCRYPT_P,
        "salt_hex": salt.hex(),
        "hash_hex": digest.hex(),
        "updated_at": updated_at,
        "updated_by": updated_by,
    }


def _verify_scrypt_fields(
    secret: str,
    record: dict[str, Any],
    *,
    salt_key: str,
    hash_key: str,
) -> bool:
    try:
        n = record["scrypt_n"]
        r = record["scrypt_r"]
        p = record["scrypt_p"]
        if (
            type(n) is not int or type(r) is not int or type(p) is not int
            or n < 2 or n > _MAX_SCRYPT_N or (n & (n - 1)) != 0
            or r < 1 or p < 1
        ):
            raise AuthIntegrityError("Invalid scrypt parameters in membership store.")
        salt = bytes.fromhex(record[salt_key])
        expected = bytes.fromhex(record[hash_key])
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthIntegrityError("Corrupt credential hash metadata in membership store.") from exc
    if not salt or len(expected) != _SCRYPT_DKLEN:
        raise AuthIntegrityError("Corrupt credential hash metadata in membership store.")
    actual = _hash_secret(secret, salt, n=n, r=r, p=p)
    return hmac.compare_digest(actual, expected)


def _validate_password_auth(value: Any) -> None:
    if value is None:
        return
    if not isinstance(value, dict):
        raise AuthIntegrityError("Invalid password_auth in memberships.json.")
    n, r, p = value.get("scrypt_n"), value.get("scrypt_r"), value.get("scrypt_p")
    if (
        type(n) is not int or type(r) is not int or type(p) is not int
        or n < 2 or n > _MAX_SCRYPT_N or (n & (n - 1)) != 0
        or r < 1 or p < 1
    ):
        raise AuthIntegrityError("Invalid password_auth scrypt parameters in memberships.json.")
    try:
        salt = bytes.fromhex(value["salt_hex"])
        digest = bytes.fromhex(value["hash_hex"])
    except (KeyError, TypeError, ValueError) as exc:
        raise AuthIntegrityError("Invalid password_auth hex fields in memberships.json.") from exc
    if not salt or len(digest) != _SCRYPT_DKLEN:
        raise AuthIntegrityError("Invalid password_auth length in memberships.json.")
    for field in ("updated_at", "updated_by"):
        item = value.get(field)
        if not isinstance(item, str) or not item:
            raise AuthIntegrityError(f"Invalid password_auth.{field} in memberships.json.")


def _mint_credential(organization_key: str, created_at: str) -> tuple[str, dict[str, Any]]:
    credential_id = secrets.token_hex(8)
    secret = secrets.token_urlsafe(32)
    salt = secrets.token_bytes(_SCRYPT_SALT_BYTES)
    digest = _hash_secret(secret, salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    record = {
        "credential_id": credential_id,
        "scrypt_salt_hex": salt.hex(),
        "scrypt_hash_hex": digest.hex(),
        "scrypt_n": _SCRYPT_N,
        "scrypt_r": _SCRYPT_R,
        "scrypt_p": _SCRYPT_P,
        "created_at": created_at,
        "revoked_at": None,
    }
    return f"{TOKEN_PREFIX}{organization_key}.{credential_id}.{secret}", record


def _verify_credential_secret(secret: str, cred: dict[str, Any]) -> bool:
    return _verify_scrypt_fields(
        secret,
        cred,
        salt_key="scrypt_salt_hex",
        hash_key="scrypt_hash_hex",
    )


@dataclass(frozen=True, slots=True)
class MemberRecord:
    """Safe public view of an org membership record (never contains hashes or tokens)."""

    principal_id: str
    organization_key: str
    role: str
    allowed_project_keys: frozenset[str] | None
    status: str
    display_name: str | None
    created_at: str
    updated_at: str
    updated_by: str
    disabled_at: str | None
    disabled_by: str | None
    active_credential_count: int
    has_password: bool = False

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "principal_id": self.principal_id,
            "organization_key": self.organization_key,
            "role": self.role,
            "allowed_project_keys": (
                sorted(self.allowed_project_keys)
                if self.allowed_project_keys is not None
                else None
            ),
            "status": self.status,
            "display_name": self.display_name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "updated_by": self.updated_by,
            "disabled_at": self.disabled_at,
            "disabled_by": self.disabled_by,
            "active_credential_count": self.active_credential_count,
            "has_password": self.has_password,
        }


def _to_member_record(row: dict[str, Any]) -> MemberRecord:
    raw_keys = row.get("allowed_project_keys")
    keys = frozenset(raw_keys) if raw_keys is not None else None
    creds = row.get("credentials", [])
    active_count = sum(1 for cred in creds if cred.get("revoked_at") is None)
    return MemberRecord(
        principal_id=row["principal_id"],
        organization_key=row["organization_key"],
        role=row["role"],
        allowed_project_keys=keys,
        status=row["status"],
        display_name=row.get("display_name"),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        updated_by=row["updated_by"],
        disabled_at=row.get("disabled_at"),
        disabled_by=row.get("disabled_by"),
        active_credential_count=active_count,
        has_password=row.get("password_auth") is not None,
    )


def _reject_symlink_component(path: Path, label: str) -> None:
    if path.is_symlink():
        raise AuthIntegrityError(f"Symlink rejected for {label}.")


def _open_regular_nofollow(path: Path, flags: int, mode: int = 0o600) -> int:
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
    except OSError as exc:
        raise AuthIntegrityError(f"Unsafe or unreadable auth file: {path.name}.") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AuthIntegrityError(f"Auth file must be a regular file: {path.name}.")
    except Exception:
        os.close(fd)
        raise
    return fd


class LocalAuthStore:
    """Tenant-scoped, SHA-256-verified durable membership and audit store."""

    def __init__(self, root_dir: Path | str) -> None:
        raw_root = Path(root_dir)
        if raw_root.is_symlink():
            raise AuthIntegrityError("Store root must not be a symlink.")
        self._root = raw_root.resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root_dir(self) -> Path:
        return self._root

    def _auth_dir(self, organization_key: str, *, create: bool = False) -> Path:
        org = validate_tenant_identifier(organization_key, "organization_key")
        orgs_dir = self._root / "orgs"
        org_dir = orgs_dir / org
        auth_dir = org_dir / "auth"
        for component, label in (
            (orgs_dir, "orgs"),
            (org_dir, f"orgs/{org}"),
            (auth_dir, f"orgs/{org}/auth"),
        ):
            _reject_symlink_component(component, label)
            if component.exists() and not component.is_dir():
                raise AuthIntegrityError(f"Auth directory component is not a directory: {label}.")
            if component.exists() and not component.resolve().is_relative_to(self._root):
                raise AuthIntegrityError("Auth path escapes store root.")
        if create:
            auth_dir.mkdir(parents=True, exist_ok=True)
            resolved = auth_dir.resolve()
            if not resolved.is_relative_to(self._root):
                raise AuthIntegrityError("Auth path escapes store root.")
            return resolved
        return auth_dir

    def _auth_file(self, organization_key: str, filename: str, *, create_dir: bool = False) -> Path:
        auth_dir = self._auth_dir(organization_key, create=create_dir)
        target = auth_dir / filename
        _reject_symlink_component(target, f"orgs/{organization_key}/auth/{filename}")
        if target.exists() and not target.resolve().is_relative_to(self._root):
            raise AuthIntegrityError("Auth file escapes store root.")
        return target

    @contextmanager
    def _org_lock(self, organization_key: str, *, create_dir: bool = True):
        auth_dir = self._auth_dir(organization_key, create=create_dir)
        if not create_dir and not auth_dir.exists():
            yield None
            return
        key = auth_dir.resolve()
        with _AUTH_LOCKS_GUARD:
            thread_lock = _AUTH_LOCKS.get(key)
            if thread_lock is None:
                thread_lock = threading.RLock()
                _AUTH_LOCKS[key] = thread_lock
        with thread_lock:
            lock_path = auth_dir / ".lock"
            _reject_symlink_component(lock_path, f"orgs/{organization_key}/auth/.lock")
            fd = _open_regular_nofollow(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield auth_dir
            finally:
                os.close(fd)

    def _validate_members_map(self, organization_key: str, envelope: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(envelope, dict):
            raise AuthIntegrityError("memberships.json must be a JSON object.")
        version = envelope.get("schema_version")
        if type(version) is not int or version != MEMBERSHIP_SCHEMA_VERSION:
            raise AuthIntegrityError("Unsupported memberships.json schema_version.")
        if envelope.get("organization_key") != organization_key:
            raise AuthIntegrityError("memberships.json organization_key mismatch.")
        recorded_sha = envelope.get("content_sha256")
        members = envelope.get("members")
        if not isinstance(recorded_sha, str) or not isinstance(members, dict):
            raise AuthIntegrityError("memberships.json missing integrity fields.")
        body = {
            "schema_version": version,
            "organization_key": envelope["organization_key"],
            "members": members,
        }
        if recorded_sha != _sha256_canonical(body):
            raise AuthIntegrityError("memberships.json SHA-256 verification failed.")
        for pid, row in members.items():
            if not isinstance(row, dict) or row.get("principal_id") != pid:
                raise AuthIntegrityError("Malformed member entry in memberships.json.")
            if row.get("organization_key") != organization_key:
                raise AuthIntegrityError("Cross-tenant member entry in memberships.json.")
            if row.get("role") not in VALID_ROLES or row.get("status") not in VALID_MEMBER_STATUSES:
                raise AuthIntegrityError("Invalid role or status in memberships.json.")
            for field in ("created_at", "updated_at", "updated_by"):
                value = row.get(field)
                if not isinstance(value, str) or not value:
                    raise AuthIntegrityError(f"Invalid {field} in memberships.json.")
            for opt_field in ("display_name", "disabled_at", "disabled_by"):
                opt_val = row.get(opt_field)
                if opt_val is not None and not isinstance(opt_val, str):
                    raise AuthIntegrityError(f"Invalid {opt_field} in memberships.json.")
            raw_keys = row.get("allowed_project_keys")
            if raw_keys is not None:
                try:
                    validate_allowed_project_keys(raw_keys)
                except AuthValidationError as exc:
                    raise AuthIntegrityError("Invalid allowed_project_keys in memberships.json.") from exc
            creds = row.get("credentials")
            if not isinstance(creds, list) or not all(
                isinstance(cred, dict) and (cred.get("revoked_at") is None or isinstance(cred.get("revoked_at"), str))
                for cred in creds
            ):
                raise AuthIntegrityError("Invalid credentials list in memberships.json.")
            if "password_auth" in row:
                _validate_password_auth(row["password_auth"])
        return members

    def _read_members_unlocked(self, organization_key: str) -> dict[str, dict[str, Any]] | None:
        path = self._auth_file(organization_key, "memberships.json", create_dir=False)
        if not path.exists():
            return None
        fd = _open_regular_nofollow(path, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            with os.fdopen(fd, "rb", closefd=False) as handle:
                raw = handle.read()
        finally:
            os.close(fd)
        try:
            envelope = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError) as exc:
            raise AuthIntegrityError("Corrupt JSON in memberships.json.") from exc
        return self._validate_members_map(organization_key, envelope)

    def _write_members_unlocked(
        self,
        organization_key: str,
        auth_dir: Path,
        members: dict[str, dict[str, Any]],
    ) -> None:
        body = {
            "schema_version": MEMBERSHIP_SCHEMA_VERSION,
            "organization_key": organization_key,
            "members": members,
        }
        envelope = {**body, "content_sha256": _sha256_canonical(body)}
        payload = _canonical_json_bytes(envelope)
        tmp_name = f".memberships.{secrets.token_hex(8)}.tmp"
        tmp_path = auth_dir / tmp_name
        target_path = self._auth_file(organization_key, "memberships.json", create_dir=False)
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
        dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | os.O_NONBLOCK
        dir_fd = os.open(auth_dir, dir_flags)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _append_audit_unlocked(
        self,
        organization_key: str,
        action: str,
        target_principal_id: str,
        actor_principal_id: str,
        changes: dict[str, Any],
        timestamp: str,
    ) -> None:
        audit_path = self._auth_file(organization_key, "audit.jsonl", create_dir=False)
        body = {
            "event_id": "aud_" + secrets.token_hex(8),
            "organization_key": organization_key,
            "action": action,
            "target_principal_id": target_principal_id,
            "actor_principal_id": actor_principal_id,
            "timestamp": timestamp,
            "changes": changes,
        }
        row = {**body, "content_sha256": _sha256_canonical(body)}
        line = _canonical_json_bytes(row) + b"\n"
        fd = _open_regular_nofollow(audit_path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "ab", closefd=False) as handle:
                handle.write(line)
                handle.flush()
            os.fsync(fd)
        finally:
            os.close(fd)

    def has_memberships_file(self, organization_key: str) -> bool:
        path = self._auth_file(organization_key, "memberships.json", create_dir=False)
        return path.exists()

    def has_any_durable_auth(self) -> bool:
        orgs_dir = self._root / "orgs"
        _reject_symlink_component(orgs_dir, "orgs")
        if not orgs_dir.is_dir():
            return False
        for org_entry in sorted(orgs_dir.iterdir()):
            if org_entry.is_symlink() or not org_entry.is_dir():
                continue
            try:
                validate_tenant_identifier(org_entry.name, "organization_key")
            except TenantIsolationError:
                continue
            auth_dir = org_entry / "auth"
            if auth_dir.is_symlink() or not auth_dir.is_dir():
                continue
            auth_file = auth_dir / "memberships.json"
            if auth_file.is_symlink() or not auth_file.is_file():
                continue
            if auth_file.resolve().is_relative_to(self._root):
                return True
        return False

    def load_member_for_env_check(
        self,
        organization_key: str,
        principal_id: str,
    ) -> MemberRecord | None:
        """Verify memberships.json if present and return matching member (or None)."""
        members = self._read_members_unlocked(organization_key)
        if members is None:
            return None
        row = members.get(principal_id)
        return _to_member_record(row) if row is not None else None

    def authenticate_store_token(
        self,
        organization_key: str,
        credential_id: str,
        secret: str,
    ) -> MemberRecord | None:
        """Authenticate a pre-validated orb_v1. token with at most one scrypt call."""
        members = self._read_members_unlocked(organization_key)
        if members is None:
            return None
        matched_row: dict[str, Any] | None = None
        matched_cred: dict[str, Any] | None = None
        for row in members.values():
            for cred in row["credentials"]:
                if isinstance(cred, dict) and cred.get("credential_id") == credential_id:
                    matched_row = row
                    matched_cred = cred
                    break
            if matched_cred is not None:
                break
        if matched_row is None or matched_cred is None:
            return None
        if not _verify_credential_secret(secret, matched_cred):
            return None
        if matched_row["status"] != "ACTIVE" or matched_cred.get("revoked_at") is not None:
            return None
        return _to_member_record(matched_row)

    def list_members(self, organization_key: str) -> list[MemberRecord]:
        members = self._read_members_unlocked(organization_key)
        if not members:
            return []
        return [_to_member_record(members[pid]) for pid in sorted(members)]

    def get_member(self, organization_key: str, principal_id: str) -> MemberRecord | None:
        validate_principal_id(principal_id)
        members = self._read_members_unlocked(organization_key)
        if members is None:
            return None
        row = members.get(principal_id)
        return _to_member_record(row) if row is not None else None

    def _create_member_locked(
        self,
        organization_key: str,
        principal_id: str,
        role: str,
        *,
        allowed_project_keys: Any,
        display_name: Any,
        actor: str,
        action: str,
    ) -> tuple[MemberRecord, str]:
        org = validate_tenant_identifier(organization_key, "organization_key")
        pid = validate_principal_id(principal_id)
        clean_role = validate_role(role)
        clean_keys = validate_allowed_project_keys(allowed_project_keys)
        clean_name = validate_display_name(display_name)
        now = _utc_now_iso()
        with self._org_lock(org, create_dir=True) as auth_dir:
            members = self._read_members_unlocked(org) or {}
            if pid in members:
                raise AuthConflictError(f"Member '{pid}' already exists in organization.")
            raw_token, cred = _mint_credential(org, now)
            row = {
                "principal_id": pid,
                "organization_key": org,
                "role": clean_role,
                "allowed_project_keys": list(clean_keys) if clean_keys is not None else None,
                "status": "ACTIVE",
                "display_name": clean_name,
                "credentials": [cred],
                "created_at": now,
                "updated_at": now,
                "updated_by": actor,
                "disabled_at": None,
                "disabled_by": None,
            }
            members[pid] = row
            self._write_members_unlocked(org, auth_dir, members)
            self._append_audit_unlocked(
                org,
                action,
                pid,
                actor,
                {
                    "role": clean_role,
                    "allowed_project_keys": row["allowed_project_keys"],
                    "status": "ACTIVE",
                    "display_name": clean_name,
                },
                now,
            )
            return _to_member_record(row), raw_token

    def bootstrap_admin(
        self,
        organization_key: str,
        principal_id: str,
        *,
        allowed_project_keys: Any = None,
        display_name: Any = None,
        actor: str = "cli:bootstrap",
    ) -> tuple[MemberRecord, str]:
        return self._create_member_locked(
            organization_key,
            principal_id,
            "org_admin",
            allowed_project_keys=allowed_project_keys,
            display_name=display_name,
            actor=actor,
            action="bootstrap_admin",
        )

    def create_member(
        self,
        organization_key: str,
        principal_id: str,
        role: str,
        *,
        allowed_project_keys: Any = None,
        display_name: Any = None,
        actor: str,
    ) -> tuple[MemberRecord, str]:
        return self._create_member_locked(
            organization_key,
            principal_id,
            role,
            allowed_project_keys=allowed_project_keys,
            display_name=display_name,
            actor=actor,
            action="member_created",
        )

    def update_member(
        self,
        organization_key: str,
        principal_id: str,
        *,
        role: Any = _UNSET,
        allowed_project_keys: Any = _UNSET,
        status: Any = _UNSET,
        display_name: Any = _UNSET,
        actor: str,
        allow_last_admin_override: bool = False,
    ) -> tuple[MemberRecord, dict[str, Any]]:
        org = validate_tenant_identifier(organization_key, "organization_key")
        pid = validate_principal_id(principal_id)
        changes: dict[str, Any] = {}
        new_role = validate_role(role) if role is not _UNSET else _UNSET
        new_keys = validate_allowed_project_keys(allowed_project_keys) if allowed_project_keys is not _UNSET else _UNSET
        new_status = validate_status(status) if status is not _UNSET else _UNSET
        new_name = validate_display_name(display_name) if display_name is not _UNSET else _UNSET

        now = _utc_now_iso()
        with self._org_lock(org, create_dir=False) as auth_dir:
            if auth_dir is None:
                raise AuthNotFoundError(f"Member '{pid}' not found.")
            members = self._read_members_unlocked(org)
            if members is None or pid not in members:
                raise AuthNotFoundError(f"Member '{pid}' not found.")
            row = dict(members[pid])
            old_role = row["role"]
            old_status = row["status"]
            target_role = old_role if new_role is _UNSET else new_role
            target_status = old_status if new_status is _UNSET else new_status

            if (
                old_role == "org_admin"
                and old_status == "ACTIVE"
                and (target_role != "org_admin" or target_status != "ACTIVE")
                and not allow_last_admin_override
            ):
                active_admins = sum(
                    1
                    for member in members.values()
                    if member["role"] == "org_admin" and member["status"] == "ACTIVE"
                )
                if active_admins <= 1:
                    raise AuthConflictError(
                        "Cannot disable or demote the last active org_admin in the organization."
                    )

            if new_role is not _UNSET and new_role != row["role"]:
                changes["role"] = {"from": row["role"], "to": new_role}
                row["role"] = new_role
            if new_keys is not _UNSET:
                serialized = list(new_keys) if new_keys is not None else None
                if serialized != row["allowed_project_keys"]:
                    changes["allowed_project_keys"] = {
                        "from": row["allowed_project_keys"],
                        "to": serialized,
                    }
                    row["allowed_project_keys"] = serialized
            if new_name is not _UNSET and new_name != row.get("display_name"):
                changes["display_name"] = {"from": row.get("display_name"), "to": new_name}
                row["display_name"] = new_name
            action = "member_updated"
            if new_status is not _UNSET and new_status != row["status"]:
                changes["status"] = {"from": row["status"], "to": new_status}
                row["status"] = new_status
                if new_status == "DISABLED":
                    row["disabled_at"] = now
                    row["disabled_by"] = actor
                    action = "member_disabled"
                else:
                    row["disabled_at"] = None
                    row["disabled_by"] = None
                    action = "member_enabled"

            if changes:
                row["updated_at"] = now
                row["updated_by"] = actor
                members[pid] = row
                self._write_members_unlocked(org, auth_dir, members)
                self._append_audit_unlocked(org, action, pid, actor, changes, now)
            return _to_member_record(row), changes

    def rotate_token(
        self,
        organization_key: str,
        principal_id: str,
        *,
        actor: str,
    ) -> tuple[MemberRecord, str]:
        org = validate_tenant_identifier(organization_key, "organization_key")
        pid = validate_principal_id(principal_id)
        now = _utc_now_iso()
        with self._org_lock(org, create_dir=False) as auth_dir:
            if auth_dir is None:
                raise AuthNotFoundError(f"Member '{pid}' not found.")
            members = self._read_members_unlocked(org)
            if members is None or pid not in members:
                raise AuthNotFoundError(f"Member '{pid}' not found.")
            row = dict(members[pid])
            if row["status"] != "ACTIVE":
                raise AuthConflictError("Cannot rotate token for a DISABLED member; re-enable first.")
            revoked = 0
            new_creds: list[dict[str, Any]] = []
            for cred in row["credentials"]:
                copied = dict(cred)
                if copied.get("revoked_at") is None:
                    copied["revoked_at"] = now
                    revoked += 1
                new_creds.append(copied)
            raw_token, fresh = _mint_credential(org, now)
            new_creds.append(fresh)
            row["credentials"] = new_creds
            row["updated_at"] = now
            row["updated_by"] = actor
            members[pid] = row
            self._write_members_unlocked(org, auth_dir, members)
            self._append_audit_unlocked(
                org,
                "token_rotated",
                pid,
                actor,
                {"revoked_credential_count": revoked},
                now,
            )
            return _to_member_record(row), raw_token

    def set_member_password(
        self,
        organization_key: str,
        principal_id: str,
        password: str,
        *,
        actor: str,
    ) -> MemberRecord:
        org = validate_tenant_identifier(organization_key, "organization_key")
        pid = validate_principal_id(principal_id)
        clean_password = validate_password(password)
        now = _utc_now_iso()
        pw_record = _mint_password_auth(clean_password, now, actor)
        with self._org_lock(org, create_dir=False) as auth_dir:
            if auth_dir is None:
                raise AuthNotFoundError(f"Member '{pid}' not found.")
            members = self._read_members_unlocked(org)
            if members is None or pid not in members:
                raise AuthNotFoundError(f"Member '{pid}' not found.")
            row = dict(members[pid])
            row["password_auth"] = pw_record
            row["updated_at"] = now
            row["updated_by"] = actor
            members[pid] = row
            self._write_members_unlocked(org, auth_dir, members)
            self._append_audit_unlocked(
                org,
                "password_updated",
                pid,
                actor,
                {"password_updated": True},
                now,
            )
            return _to_member_record(row)

    def verify_member_password(
        self,
        organization_key: str,
        principal_id: str,
        password: str,
    ) -> MemberRecord | None:
        """Verify org + principal_id + password with at most one scrypt check."""
        try:
            org = validate_tenant_identifier(organization_key, "organization_key")
            pid = validate_principal_id(principal_id)
            clean_password = validate_password(password)
        except (TenantIsolationError, AuthValidationError):
            return None
        members = self._read_members_unlocked(org)
        if members is None:
            return None
        row = members.get(pid)
        if row is None or row["status"] != "ACTIVE":
            return None
        pw_record = row.get("password_auth")
        if pw_record is None:
            return None
        if not _verify_scrypt_fields(
            clean_password,
            pw_record,
            salt_key="salt_hex",
            hash_key="hash_hex",
        ):
            return None
        return _to_member_record(row)

    def list_audit(
        self,
        organization_key: str,
        *,
        limit: int = DEFAULT_AUDIT_LIMIT,
        offset: int = 0,
    ) -> dict[str, Any]:
        org = validate_tenant_identifier(organization_key, "organization_key")
        if type(limit) is not int or limit < 1 or limit > MAX_AUDIT_LIMIT:
            raise AuthValidationError(f"limit must be an integer between 1 and {MAX_AUDIT_LIMIT}.")
        if type(offset) is not int or offset < 0:
            raise AuthValidationError("offset must be a non-negative integer.")
        with self._org_lock(org, create_dir=False) as auth_dir:
            if auth_dir is None:
                return {
                    "organization_key": org,
                    "events": [],
                    "total_count": 0,
                    "truncated": False,
                }
            audit_path = self._auth_file(org, "audit.jsonl", create_dir=False)
            if not audit_path.exists():
                return {
                    "organization_key": org,
                    "events": [],
                    "total_count": 0,
                    "truncated": False,
                }
            fd = _open_regular_nofollow(audit_path, os.O_RDONLY)
            try:
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    lines = handle.readlines()
            finally:
                os.close(fd)
        events: list[dict[str, Any]] = []
        for idx, raw_line in enumerate(lines, start=1):
            try:
                if not raw_line.endswith(b"\n"):
                    raise ValueError("Missing trailing newline.")
                row = json.loads(raw_line.decode("utf-8"), parse_constant=_reject_json_constant)
            except (UnicodeDecodeError, ValueError) as exc:
                raise AuthIntegrityError(f"Corrupt JSONL row in audit.jsonl:{idx}.") from exc
            if not isinstance(row, dict) or row.get("organization_key") != org:
                raise AuthIntegrityError(f"Invalid or cross-tenant row in audit.jsonl:{idx}.")
            digest = row.pop("content_sha256", None)
            if digest != _sha256_canonical(row):
                raise AuthIntegrityError(f"SHA-256 verification failed in audit.jsonl:{idx}.")
            events.append(row)
        events.reverse()
        total = len(events)
        page = events[offset:offset + limit]
        return {
            "organization_key": org,
            "events": page,
            "total_count": total,
            "truncated": offset + len(page) < total,
        }


class FailedAuthLimiter:
    """Bounded in-memory sliding-window failed-auth rate limiter (reusable in Stage 4B)."""

    def __init__(
        self,
        *,
        ip_limit: int = 60,
        ip_window_seconds: float = 60.0,
        credential_limit: int = 10,
        credential_window_seconds: float = 60.0,
        max_keys: int = 4096,
        clock: Any = time.monotonic,
        trust_proxy_headers: bool = False,
    ) -> None:
        self._ip_limit = ip_limit
        self._ip_window = ip_window_seconds
        self._cred_limit = credential_limit
        self._cred_window = credential_window_seconds
        self._max_keys = max_keys
        self._clock = clock
        self._trust_proxy_headers = trust_proxy_headers
        self._ip_buckets: OrderedDict[str, list[float]] = OrderedDict()
        self._cred_buckets: OrderedDict[str, list[float]] = OrderedDict()
        self._lock = threading.Lock()

    def client_ip(self, peer_ip: str, forwarded_for: list[str] | None = None) -> str:
        if self._trust_proxy_headers and forwarded_for:
            candidate = forwarded_for[-1].split(",")[-1].strip()
            if candidate and candidate.isascii() and len(candidate) <= 64:
                return candidate
        return peer_ip or "unknown"

    @staticmethod
    def _prune(bucket: list[float], now: float, window: float) -> list[float]:
        cutoff = now - window
        return [ts for ts in bucket if ts > cutoff]

    def _bucket_retry(
        self,
        buckets: OrderedDict[str, list[float]],
        key: str,
        limit: int,
        window: float,
        now: float,
    ) -> int:
        existing = buckets.get(key)
        if not existing:
            return 0
        pruned = self._prune(existing, now, window)
        if pruned:
            buckets[key] = pruned
            buckets.move_to_end(key)
        else:
            buckets.pop(key, None)
            return 0
        if len(pruned) >= limit:
            remaining = window - (now - pruned[0])
            return max(1, math.ceil(remaining))
        return 0

    def _record(
        self,
        buckets: OrderedDict[str, list[float]],
        key: str,
        window: float,
        now: float,
    ) -> None:
        pruned = self._prune(buckets.get(key, []), now, window)
        pruned.append(now)
        buckets[key] = pruned
        buckets.move_to_end(key)
        while len(buckets) > self._max_keys:
            buckets.popitem(last=False)

    def retry_after(self, client_key: str, credential_key: str | None = None) -> int | None:
        with self._lock:
            now = self._clock()
            wait = self._bucket_retry(self._ip_buckets, client_key, self._ip_limit, self._ip_window, now)
            if credential_key is not None:
                wait = max(
                    wait,
                    self._bucket_retry(
                        self._cred_buckets,
                        credential_key,
                        self._cred_limit,
                        self._cred_window,
                        now,
                    ),
                )
            return wait if wait > 0 else None

    def record_failure(self, client_key: str, credential_key: str | None = None) -> None:
        with self._lock:
            now = self._clock()
            self._record(self._ip_buckets, client_key, self._ip_window, now)
            if credential_key is not None:
                self._record(self._cred_buckets, credential_key, self._cred_window, now)
