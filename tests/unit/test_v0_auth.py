"""Unit, security, concurrency, and CLI tests for shadow_orbit.v0_auth."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from shadow_orbit.v0_auth import (
    AuthConflictError,
    AuthIntegrityError,
    AuthNotFoundError,
    AuthValidationError,
    FailedAuthLimiter,
    LocalAuthStore,
    _sha256_canonical,
    parse_store_token,
)


def test_membership_lifecycle_tokens_scrypt_and_audit(tmp_path: Path) -> None:
    store = LocalAuthStore(tmp_path / "store")
    admin, admin_tok = store.bootstrap_admin("acme.org", "alice", display_name="Alice Admin")
    assert admin.role == "org_admin"
    assert admin.allowed_project_keys is None
    assert admin_tok.startswith("orb_v1.acme.org.")

    # Dotted organization_key parses unambiguously.
    parsed = parse_store_token(admin_tok)
    assert parsed is not None
    org, cred_id, secret = parsed
    assert org == "acme.org" and len(cred_id) == 16 and secret

    # Single-lookup auth succeeds and raw token/hashes are never persisted in public view or audit.
    authed = store.authenticate_store_token(org, cred_id, secret)
    assert authed is not None and authed.principal_id == "alice"
    assert store.authenticate_store_token(org, cred_id, secret + "x") is None

    memberships_path = tmp_path / "store" / "orgs" / "acme.org" / "auth" / "memberships.json"
    audit_path = tmp_path / "store" / "orgs" / "acme.org" / "auth" / "audit.jsonl"
    assert stat.S_IMODE(memberships_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600
    assert admin_tok not in memberships_path.read_text(encoding="utf-8")
    assert admin_tok not in audit_path.read_text(encoding="utf-8")
    assert "scrypt_hash_hex" not in json.dumps(admin.to_public_dict())

    # Create duplicate fails with conflict.
    with pytest.raises(AuthConflictError, match="already exists"):
        store.create_member("acme.org", "alice", "viewer", actor="alice")

    # Create scoped viewer (including unseeded project key) and empty-scope viewer.
    guest, guest_tok = store.create_member(
        "acme.org",
        "guest-1",
        "viewer",
        allowed_project_keys=["NEWPROJ", "CORE"],
        actor="alice",
    )
    assert guest.allowed_project_keys == frozenset({"CORE", "NEWPROJ"})
    empty_member, _ = store.create_member(
        "acme.org",
        "empty-1",
        "viewer",
        allowed_project_keys=[],
        actor="alice",
    )
    assert empty_member.allowed_project_keys == frozenset()

    # Rotate revokes prior credential immediately.
    rotated, rotated_tok = store.rotate_token("acme.org", "guest-1", actor="alice")
    assert rotated.active_credential_count == 1
    assert guest_tok != rotated_tok
    assert store.authenticate_store_token(*parse_store_token(guest_tok)) is None
    assert store.authenticate_store_token(*parse_store_token(rotated_tok)) is not None

    # Disable blocks auth and blocks rotate-token until re-enabled.
    disabled, changes = store.update_member("acme.org", "guest-1", status="DISABLED", actor="alice")
    assert disabled.status == "DISABLED" and changes["status"] == {"from": "ACTIVE", "to": "DISABLED"}
    assert store.authenticate_store_token(*parse_store_token(rotated_tok)) is None
    with pytest.raises(AuthConflictError, match="DISABLED"):
        store.rotate_token("acme.org", "guest-1", actor="alice")

    # Re-enable and promote to ALL_IN_ORG (explicit None via _UNSET sentinel).
    enabled, _ = store.update_member(
        "acme.org",
        "guest-1",
        status="ACTIVE",
        allowed_project_keys=None,
        actor="alice",
    )
    assert enabled.status == "ACTIVE" and enabled.allowed_project_keys is None

    # Last-admin guard blocks HTTP-style disable/demote; CLI override allowed.
    with pytest.raises(AuthConflictError, match="last active org_admin"):
        store.update_member("acme.org", "alice", status="DISABLED", actor="alice")
    with pytest.raises(AuthConflictError, match="last active org_admin"):
        store.update_member("acme.org", "alice", role="viewer", actor="alice")
    overridden, _ = store.update_member(
        "acme.org",
        "alice",
        role="viewer",
        actor="cli:break-glass",
        allow_last_admin_override=True,
    )
    assert overridden.role == "viewer"

    # Bounded newest-first audit log contains zero tokens or hashes.
    audit_page = store.list_audit("acme.org", limit=2, offset=0)
    assert audit_page["total_count"] >= 6
    assert len(audit_page["events"]) == 2
    assert audit_page["truncated"] is True
    assert audit_page["events"][0]["action"] == "member_updated"
    audit_dump = json.dumps(audit_page)
    for secret_val in (admin_tok, guest_tok, rotated_tok, "scrypt_hash_hex", "scrypt_salt_hex"):
        assert secret_val not in audit_dump


def test_token_pre_disk_validation_and_malformed_rejection() -> None:
    assert parse_store_token("legacy-env-token") is None
    for bad in (
        "orb_v1.",
        "orb_v1.acme-org.short.secret",
        "orb_v1.../../../etc.0123456789abcdef." + ("a" * 43),
        "orb_v1.acme-org.0123456789abcdef.too-short",
        "orb_v1.acme-org.0123456789abcdef." + ("a" * 20) + "." + ("b" * 20),
        "orb_v1.acme-org.0123456789ABCDEF." + ("a" * 43),
    ):
        with pytest.raises(AuthValidationError):
            parse_store_token(bad)


def test_symlink_rejection_and_tamper_detection(tmp_path: Path) -> None:
    root = tmp_path / "store"
    store = LocalAuthStore(root)
    _, _tok = store.bootstrap_admin("acme-org", "alice")

    # Tampering memberships.json fails SHA-256 verification.
    mpath = root / "orgs" / "acme-org" / "auth" / "memberships.json"
    data = json.loads(mpath.read_text(encoding="utf-8"))
    data["members"]["alice"]["role"] = "viewer"
    mpath.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AuthIntegrityError, match="SHA-256"):
        store.list_members("acme-org")

    # Tampering audit.jsonl fails SHA-256 verification.
    apath = root / "orgs" / "acme-org" / "auth" / "audit.jsonl"
    apath.write_text(apath.read_text(encoding="utf-8").replace("bootstrap_admin", "forged"), encoding="utf-8")
    with pytest.raises(AuthIntegrityError, match="SHA-256"):
        store.list_audit("acme-org")

    # Ancestor symlink is rejected before reading/creating.
    sym_root = tmp_path / "sym-store"
    sym_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, sym_root / "orgs")
    sym_store = LocalAuthStore(sym_root)
    with pytest.raises(AuthIntegrityError, match="Symlink"):
        sym_store.has_memberships_file("acme-org")

    # has_any_durable_auth ignores symlinked orgs/<org>/auth directories.
    auth_sym_root = tmp_path / "auth-sym-store"
    (auth_sym_root / "orgs" / "sym-org").mkdir(parents=True)
    outside_auth = tmp_path / "outside-auth"
    outside_auth.mkdir()
    (outside_auth / "memberships.json").write_text("{}", encoding="utf-8")
    os.symlink(outside_auth, auth_sym_root / "orgs" / "sym-org" / "auth")
    assert LocalAuthStore(auth_sym_root).has_any_durable_auth() is False

    # Schema validation rejects bool schema_version, missing required fields, and non-dict credentials.
    schema_store = LocalAuthStore(tmp_path / "schema-store")
    schema_store.bootstrap_admin("acme-org", "alice")
    schema_path = tmp_path / "schema-store" / "orgs" / "acme-org" / "auth" / "memberships.json"
    base = json.loads(schema_path.read_text(encoding="utf-8"))
    for mutate in (
        lambda env: env.update({"schema_version": True}),
        lambda env: env["members"]["alice"].pop("created_at"),
        lambda env: env["members"]["alice"].update({"credentials": ["not-a-dict"]}),
    ):
        cand = json.loads(json.dumps(base))
        mutate(cand)
        body = {k: cand[k] for k in ("schema_version", "organization_key", "members")}
        cand["content_sha256"] = _sha256_canonical(body)
        schema_path.write_text(json.dumps(cand), encoding="utf-8")
        with pytest.raises(AuthIntegrityError):
            schema_store.list_members("acme-org")

    # Uninitialized org returns AuthNotFoundError / empty audit rather than AuthIntegrityError.
    empty_store = LocalAuthStore(tmp_path / "empty-store")
    with pytest.raises(AuthNotFoundError):
        empty_store.update_member("ghost-org", "alice", status="DISABLED", actor="admin")
    with pytest.raises(AuthNotFoundError):
        empty_store.rotate_token("ghost-org", "alice", actor="admin")
    assert empty_store.list_audit("ghost-org")["total_count"] == 0

    # Duplicate create fails with AuthConflictError even when existing member is DISABLED.
    dup_store = LocalAuthStore(tmp_path / "dup-store")
    dup_store.bootstrap_admin("acme-org", "alice")
    dup_store.create_member("acme-org", "bob", "viewer", actor="alice")
    dup_store.update_member("acme-org", "bob", status="DISABLED", actor="alice")
    with pytest.raises(AuthConflictError, match="already exists"):
        dup_store.create_member("acme-org", "bob", "viewer", actor="alice")


def test_parallel_membership_writes_under_flock_preserve_all_updates(tmp_path: Path) -> None:
    store = LocalAuthStore(tmp_path / "store")
    store.bootstrap_admin("acme-org", "alice")

    def add_member(idx: int) -> str:
        pid = f"user-{idx:02d}"
        store.create_member("acme-org", pid, "viewer", allowed_project_keys=["CORE"], actor="alice")
        return pid

    with ThreadPoolExecutor(max_workers=8) as pool:
        created = list(pool.map(add_member, range(24)))

    members = store.list_members("acme-org")
    assert {m.principal_id for m in members} == {"alice", *created}
    audit = store.list_audit("acme-org", limit=100)
    assert audit["total_count"] == 25  # 1 bootstrap + 24 creates, zero lost updates or hash errors.


def test_failed_auth_limiter_bounds_clock_and_proxy_opt_in() -> None:
    now = [100.0]
    limiter = FailedAuthLimiter(
        ip_limit=4,
        ip_window_seconds=60.0,
        credential_limit=2,
        credential_window_seconds=60.0,
        max_keys=3,
        clock=lambda: now[0],
        trust_proxy_headers=False,
    )
    # Without opt-in, spoofed X-Forwarded-For is ignored.
    assert limiter.client_ip("127.0.0.1", ["203.0.113.9"]) == "127.0.0.1"
    trust_limiter = FailedAuthLimiter(trust_proxy_headers=True)
    assert trust_limiter.client_ip("127.0.0.1", ["198.51.100.1, 203.0.113.9"]) == "203.0.113.9"

    # Per-credential limit trips after 2 failures before IP limit (4).
    assert limiter.retry_after("10.0.0.1", "acme:cred1") is None
    limiter.record_failure("10.0.0.1", "acme:cred1")
    limiter.record_failure("10.0.0.1", "acme:cred1")
    wait = limiter.retry_after("10.0.0.1", "acme:cred1")
    assert wait is not None and wait >= 1

    # Advancing past the window clears the throttle.
    now[0] += 61.0
    assert limiter.retry_after("10.0.0.1", "acme:cred1") is None

    # Bounded LRU eviction prevents unbounded growth.
    for i in range(10):
        limiter.record_failure(f"10.0.0.{i}")
    assert len(limiter._ip_buckets) <= 3


def test_orbit_users_cli_end_to_end(tmp_path: Path) -> None:
    store_dir = tmp_path / "store"
    repo_root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}

    def run_cli(*args: str, expect_ok: bool = True) -> dict:
        proc = subprocess.run(
            [sys.executable, str(repo_root / "scripts" / "orbit_users.py"), "--store-dir", str(store_dir), *args],
            check=False,
            env=env,
            capture_output=True,
            text=True,
        )
        if expect_ok:
            assert proc.returncode == 0, proc.stderr
        else:
            assert proc.returncode != 0
        return json.loads(proc.stdout) if proc.stdout.strip() else {}

    boot = run_cli("bootstrap-admin", "--org", "acme-org", "--principal-id", "admin1")
    assert boot["member"]["role"] == "org_admin" and boot["token"].startswith("orb_v1.acme-org.")

    added = run_cli(
        "add", "--org", "acme-org", "--principal-id", "guest1",
        "--role", "viewer", "--projects", "CORE,OPS", "--actor", "admin1",
    )
    assert added["member"]["allowed_project_keys"] == ["CORE", "OPS"]
    assert "scrypt_hash_hex" not in json.dumps(added)

    listed = run_cli("list", "--org", "acme-org")
    assert [m["principal_id"] for m in listed["members"]] == ["admin1", "guest1"]
    assert added["token"] not in json.dumps(listed)

    updated = run_cli(
        "update", "--org", "acme-org", "--principal-id", "guest1",
        "--role", "review_manager", "--all-projects", "--actor", "admin1",
    )
    assert updated["member"]["role"] == "review_manager"
    assert updated["member"]["allowed_project_keys"] is None

    rotated = run_cli("rotate-token", "--org", "acme-org", "--principal-id", "guest1", "--actor", "admin1")
    assert rotated["token"] != added["token"]

    run_cli("disable", "--org", "acme-org", "--principal-id", "guest1", "--actor", "admin1")
    run_cli("rotate-token", "--org", "acme-org", "--principal-id", "guest1", "--actor", "admin1", expect_ok=False)
    run_cli("enable", "--org", "acme-org", "--principal-id", "guest1", "--actor", "admin1")

    # Last-admin override works only when explicitly passed to local CLI.
    run_cli("disable", "--org", "acme-org", "--principal-id", "admin1", "--actor", "ops", expect_ok=False)
    run_cli(
        "disable", "--org", "acme-org", "--principal-id", "admin1",
        "--actor", "ops", "--allow-last-admin-override",
    )

    audit = run_cli("audit", "--org", "acme-org", "--limit", "20")
    assert audit["total_count"] >= 7
    assert added["token"] not in json.dumps(audit)
    assert rotated["token"] not in json.dumps(audit)
    assert "scrypt_hash_hex" not in json.dumps(audit)


def test_optional_member_passwords_and_telemetry_enums(tmp_path: Path) -> None:
    from shadow_orbit.v0_telemetry import _field

    store = LocalAuthStore(tmp_path / "pw-store")
    admin, _ = store.bootstrap_admin("acme-org", "alice")
    # Existing members without password_auth stay valid and report has_password=False.
    assert admin.has_password is False
    assert admin.to_public_dict()["has_password"] is False
    assert store.verify_member_password("acme-org", "alice", "long-enough-secret") is None

    # Password policy: 12..256 printable UTF-8 chars, no control chars, no silent trim.
    for bad in ("short", "x" * 257, "good-pass\nwith-nl", "good-pass\twith-tab", 12345):
        with pytest.raises(AuthValidationError):
            store.set_member_password("acme-org", "alice", bad, actor="alice")  # type: ignore[arg-type]

    pw = "  café-passphrase-123  "
    updated = store.set_member_password("acme-org", "alice", pw, actor="alice")
    assert updated.has_password is True
    assert updated.to_public_dict()["has_password"] is True
    assert store.verify_member_password("acme-org", "alice", pw.strip()) is None
    authed = store.verify_member_password("acme-org", "alice", pw)
    assert authed is not None and authed.principal_id == "alice"
    assert store.verify_member_password("other-org", "alice", pw) is None
    assert store.verify_member_password("acme-org", "nobody", pw) is None
    assert store.verify_member_password("acme-org", "alice", "wrong-password-123") is None

    # Zero plaintext/salt/hash in public view or audit log.
    audit = store.list_audit("acme-org", limit=10)
    audit_dump = json.dumps(audit)
    assert pw not in audit_dump
    assert "salt_hex" not in audit_dump and "hash_hex" not in audit_dump
    assert audit["events"][0]["action"] == "password_updated"
    assert audit["events"][0]["changes"] == {"password_updated": True}
    assert "hash_hex" not in json.dumps(updated.to_public_dict())

    # Disabled member fails password verification immediately.
    store.create_member("acme-org", "bob", "viewer", actor="alice")
    store.set_member_password("acme-org", "bob", "bob-passphrase-123", actor="alice")
    store.update_member("acme-org", "bob", status="DISABLED", actor="alice")
    assert store.verify_member_password("acme-org", "bob", "bob-passphrase-123") is None

    # Malformed password_auth fails schema validation with AuthIntegrityError even with valid SHA-256.
    mpath = tmp_path / "pw-store" / "orgs" / "acme-org" / "auth" / "memberships.json"
    env = json.loads(mpath.read_text(encoding="utf-8"))
    env["members"]["alice"]["password_auth"]["scrypt_n"] = 3  # not power of 2
    body = {k: env[k] for k in ("schema_version", "organization_key", "members")}
    env["content_sha256"] = _sha256_canonical(body)
    mpath.write_text(json.dumps(env), encoding="utf-8")
    with pytest.raises(AuthIntegrityError, match="password_auth"):
        store.list_members("acme-org")

    # v0_telemetry.py _ENUMS accept OAuth endpoints and uppercase error codes.
    assert _field("endpoint", "/.well-known") == "/.well-known"
    assert _field("endpoint", "/oauth") == "/oauth"
    for code in (
        "CSRF_FAILED",
        "INVALID_CLIENT",
        "INVALID_GRANT",
        "INVALID_REDIRECT_URI",
        "INVALID_SCOPE",
        "INVALID_TARGET",
        "UNSUPPORTED_GRANT_TYPE",
    ):
        assert _field("error_code", code) == code
