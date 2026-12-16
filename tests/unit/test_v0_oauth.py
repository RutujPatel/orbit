"""Unit, security, concurrency, and CLI tests for shadow_orbit.v0_oauth."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from shadow_orbit.v0_auth import (
    AuthIntegrityError,
    AuthValidationError,
    FailedAuthLimiter,
)
from shadow_orbit.v0_oauth import (
    ACCESS_TOKEN_PREFIX,
    ACCESS_TOKEN_TTL_SECONDS,
    MAX_DYNAMIC_CLIENTS,
    REFRESH_FAMILY_MAX_SECONDS,
    REFRESH_TOKEN_PREFIX,
    REFRESH_TOKEN_TTL_SECONDS,
    AuthCodeStore,
    BrowserSessionStore,
    LocalOAuthStore,
    OAuthCodeReplayError,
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
    validate_oauth_issuer,
    validate_redirect_uri,
)


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def test_issuer_validation_and_metadata() -> None:
    https_iss = validate_oauth_issuer("https://orbit.example.com:443/")
    assert https_iss.issuer == "https://orbit.example.com"
    assert https_iss.resource == "https://orbit.example.com/mcp"
    assert https_iss.is_https is True and https_iss.is_loopback is False

    loop_iss = validate_oauth_issuer("http://[::1]:8080/")
    assert loop_iss.issuer == "http://[::1]:8080"
    assert loop_iss.is_https is False and loop_iss.is_loopback is True

    for bad in (
        "",
        "http://orbit.example.com",
        "https://user:pass@orbit.example.com",
        "https://orbit.example.com?a=1",
        "https://orbit.example.com#frag",
        "https://orbit.example.com/subpath",
        "ftp://orbit.example.com",
        "https://orbit.example.com/ trailing",
    ):
        with pytest.raises(AuthValidationError):
            validate_oauth_issuer(bad)

    prm = protected_resource_metadata(https_iss)
    assert prm["resource"] == "https://orbit.example.com/mcp"
    assert prm["authorization_servers"] == ["https://orbit.example.com"]
    assert prm["scopes_supported"] == ["orbit:read", "orbit:write", "orbit:admin", "offline_access"]

    asm = authorization_server_metadata(https_iss)
    assert asm["client_id_metadata_document_supported"] is False
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert asm["token_endpoint_auth_methods_supported"] == ["none"]
    assert asm["registration_endpoint"] == "https://orbit.example.com/oauth/register"


def test_redirect_uri_validation_and_rfc8252_matching() -> None:
    assert validate_redirect_uri("https://claude.ai/api/mcp/auth_callback")
    assert validate_redirect_uri("http://127.0.0.1/callback")
    assert validate_redirect_uri("http://[::1]:54321/cb")
    assert redirect_uri_origin("https://claude.ai:8443/api/cb") == "https://claude.ai:8443"

    for bad in (
        "http://example.com/cb",
        "https://example.com/cb#frag",
        "https://*.example.com/cb",
        "https://user@example.com/cb",
        "javascript:alert(1)",
        "https://example.com/" + ("a" * 2050),
    ):
        with pytest.raises(OAuthProtocolError):
            validate_redirect_uri(bad)

    assert redirect_uri_matches(("http://127.0.0.1/cb",), "http://127.0.0.1:49152/cb") is True
    assert redirect_uri_matches(("http://127.0.0.1/cb",), "http://localhost:49152/cb") is False
    assert redirect_uri_matches(("http://127.0.0.1/cb",), "http://127.0.0.1:49152/other") is False
    assert redirect_uri_matches(("https://app.example.com/cb",), "https://app.example.com:8443/cb") is False
    assert redirect_uri_matches(("https://app.example.com/cb",), "https://app.example.com/cb") is True


def test_scopes_and_pre_disk_token_parsing() -> None:
    assert parse_requested_scopes(None) is None
    assert parse_requested_scopes("  ") is None
    assert parse_requested_scopes("orbit:write orbit:read orbit:write") == ("orbit:read", "orbit:write")
    with pytest.raises(OAuthProtocolError) as exc:
        parse_requested_scopes("orbit:read unknown:scope")
    assert exc.value.error == "invalid_scope"

    # Least-privilege omitted scopes never include orbit:admin.
    assert resolve_effective_scopes("viewer", None, include_offline_when_omitted=True) == frozenset(
        {"orbit:read", "offline_access"}
    )
    assert resolve_effective_scopes("org_admin", None, include_offline_when_omitted=True) == frozenset(
        {"orbit:read", "orbit:write", "offline_access"}
    )
    assert scopes_for_consent("viewer", ("orbit:read", "orbit:write", "orbit:admin")) == ("orbit:read",)
    assert scopes_for_consent("org_admin", ("orbit:read", "orbit:admin")) == ("orbit:read", "orbit:admin")

    assert intersect_project_keys(None, frozenset({"CORE"})) == frozenset({"CORE"})
    assert intersect_project_keys(frozenset({"CORE", "OPS"}), frozenset({"CORE"})) == frozenset({"CORE"})

    good_at = f"{ACCESS_TOKEN_PREFIX}acme.org.0123456789abcdef." + ("a" * 43)
    assert parse_oauth_token(good_at, expected_prefix=ACCESS_TOKEN_PREFIX) == (
        "acme.org",
        "0123456789abcdef",
        "a" * 43,
    )
    assert parse_oauth_token("orb_v1.acme.0123456789abcdef." + ("a" * 43), expected_prefix=ACCESS_TOKEN_PREFIX) is None
    for bad in (
        ACCESS_TOKEN_PREFIX,
        f"{ACCESS_TOKEN_PREFIX}acme.short." + ("a" * 43),
        f"{ACCESS_TOKEN_PREFIX}../escape.0123456789abcdef." + ("a" * 43),
        f"{ACCESS_TOKEN_PREFIX}acme.0123456789abcdef." + ("a" * 20) + "." + ("b" * 20),
    ):
        with pytest.raises(AuthValidationError):
            parse_oauth_token(bad, expected_prefix=ACCESS_TOKEN_PREFIX)


def test_clients_grants_replay_caps_and_lazy_pruning(tmp_path: Path) -> None:
    now = [1_700_000_000.0]
    dcr_limiter = FailedAuthLimiter(
        ip_limit=2,
        ip_window_seconds=3600.0,
        credential_limit=2,
        credential_window_seconds=3600.0,
        clock=lambda: now[0],
    )
    store = LocalOAuthStore(tmp_path / "store", clock=lambda: now[0], dcr_limiter=dcr_limiter)

    # DCR works up to IP rate limit and rejects third call with Retry-After.
    c1, wait1 = store.register_client(
        {"client_name": "Codex", "redirect_uris": ["http://127.0.0.1/cb"]},
        client_ip="10.0.0.1",
    )
    c2, wait2 = store.register_client(
        {"client_name": "VS Code", "redirect_uris": ["https://vscode.example.com/cb"]},
        client_ip="10.0.0.1",
    )
    assert wait1 is None and wait2 is None and c1 is not None and c2 is not None
    c3, wait3 = store.register_client(
        {"client_name": "Blocked", "redirect_uris": ["http://127.0.0.1/cb"]},
        client_ip="10.0.0.1",
    )
    assert c3 is None and wait3 is not None and wait3 >= 1

    # Pre-registered client bypasses DCR cap & IP rate limit.
    pre = store.register_pre_registered_client("Partner", ["https://partner.example.com/cb"], client_id="partner-app")
    assert pre.pre_registered is True and store.get_client("partner-app") == pre

    clients_path = tmp_path / "store" / "oauth" / "clients.json"
    assert stat.S_IMODE(clients_path.stat().st_mode) == 0o600

    # Dynamic cap rejects new dynamic registrations at MAX_DYNAMIC_CLIENTS while pre-registered still works.
    env = json.loads(clients_path.read_text(encoding="utf-8"))
    for idx in range(MAX_DYNAMIC_CLIENTS - 2):
        cid = f"orb_cli_pad{idx:05d}"
        env["clients"][cid] = {
            "client_id": cid,
            "client_name": "pad",
            "redirect_uris": ["https://pad.example.com/cb"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "pre_registered": False,
            "created_at": int(now[0]),
        }
    body = {"schema_version": env["schema_version"], "clients": env["clients"]}
    from shadow_orbit import v0_auth
    env["content_sha256"] = v0_auth._sha256_canonical(body)
    clients_path.write_text(json.dumps(env), encoding="utf-8")
    with pytest.raises(OAuthProtocolError) as cap_exc:
        store.register_client({"redirect_uris": ["https://over.example.com/cb"]}, client_ip="10.0.0.2")
    assert cap_exc.value.status == 429
    assert store.register_pre_registered_client("Exempt", ["https://exempt.example.com/cb"]).pre_registered is True

    # Issue access + refresh pair, verify hashes only on disk.
    pair = store.issue_grant_pair(
        organization_key="acme-org",
        principal_id="alice",
        client_id=c1.client_id,
        scopes=frozenset({"orbit:read", "orbit:write", "offline_access"}),
        consented_project_keys=frozenset({"CORE"}),
        resource="https://orbit.example.com/mcp",
        issue_refresh=True,
    )
    assert pair.refresh_token is not None
    grants_path = tmp_path / "store" / "orgs" / "acme-org" / "oauth" / "grants.json"
    assert stat.S_IMODE(grants_path.stat().st_mode) == 0o600
    raw_grants = grants_path.read_text(encoding="utf-8")
    assert pair.access_token not in raw_grants and pair.refresh_token not in raw_grants

    parsed_at = parse_oauth_token(pair.access_token, expected_prefix=ACCESS_TOKEN_PREFIX)
    assert parsed_at is not None
    verified = store.verify_access_token(pair.access_token, parsed_at[0], parsed_at[1])
    assert verified is not None and verified.consented_project_keys == frozenset({"CORE"})

    # Rotate refresh token after 10 days; new pair succeeds, reusing old RT revokes entire family.
    now[0] += 10 * 86_400
    assert store.verify_access_token(pair.access_token, parsed_at[0], parsed_at[1]) is None  # expired 1h AT
    parsed_rt = parse_oauth_token(pair.refresh_token, expected_prefix=REFRESH_TOKEN_PREFIX)
    assert parsed_rt is not None
    rotated = store.rotate_refresh_token(
        pair.refresh_token,
        parsed_rt[0],
        parsed_rt[1],
        client_id=c1.client_id,
        resource="https://orbit.example.com/mcp",
        live_scopes_fn=lambda _o, _p, sc: sc - {"orbit:write"},
    )
    assert rotated.refresh_token is not None
    parsed_at2 = parse_oauth_token(rotated.access_token, expected_prefix=ACCESS_TOKEN_PREFIX)
    assert parsed_at2 is not None
    assert store.verify_access_token(rotated.access_token, parsed_at2[0], parsed_at2[1]) is not None

    with pytest.raises(OAuthProtocolError) as reuse_exc:
        store.rotate_refresh_token(
            pair.refresh_token,
            parsed_rt[0],
            parsed_rt[1],
            client_id=c1.client_id,
            resource="https://orbit.example.com/mcp",
            live_scopes_fn=lambda _o, _p, sc: sc,
        )
    assert reuse_exc.value.error == "invalid_grant"
    # Freshly rotated AT in the same family is now revoked too!
    assert store.verify_access_token(rotated.access_token, parsed_at2[0], parsed_at2[1]) is None

    # 90-day absolute family cap enforces expiration even with active 30d sliding refreshes.
    cap_pair = store.issue_grant_pair(
        organization_key="acme-org",
        principal_id="bob",
        client_id=c1.client_id,
        scopes=frozenset({"orbit:read", "offline_access"}),
        consented_project_keys=None,
        resource="https://orbit.example.com/mcp",
        issue_refresh=True,
    )
    assert cap_pair.refresh_token is not None
    rt_cur = cap_pair.refresh_token
    for step in (25, 25, 25):
        now[0] += step * 86_400
        pr = parse_oauth_token(rt_cur, expected_prefix=REFRESH_TOKEN_PREFIX)
        assert pr is not None
        nxt = store.rotate_refresh_token(
            rt_cur, pr[0], pr[1], client_id=c1.client_id, resource=None, live_scopes_fn=lambda _o, _p, sc: sc
        )
        assert nxt.refresh_token is not None
        rt_cur = nxt.refresh_token
    now[0] += 16 * 86_400  # 91d > REFRESH_FAMILY_MAX_SECONDS
    pr_final = parse_oauth_token(rt_cur, expected_prefix=REFRESH_TOKEN_PREFIX)
    assert pr_final is not None
    with pytest.raises(OAuthProtocolError) as cap_rt_exc:
        store.rotate_refresh_token(
            rt_cur, pr_final[0], pr_final[1], client_id=c1.client_id, resource=None, live_scopes_fn=lambda _o, _p, sc: sc
        )
    assert cap_rt_exc.value.error == "invalid_grant"
    assert ACCESS_TOKEN_TTL_SECONDS == 3600 and REFRESH_TOKEN_TTL_SECONDS == 2_592_000
    assert REFRESH_FAMILY_MAX_SECONDS == 7_776_000


def test_symlinks_tamper_auth_code_replay_and_browser_sessions(tmp_path: Path) -> None:
    now = [1000.0]
    codes = AuthCodeStore(clock=lambda: now[0])
    verifier = "v" * 48
    code = codes.issue(
        client_id="cli-1",
        redirect_uri="http://127.0.0.1:8000/cb",
        code_challenge=_s256(verifier),
        resource="https://orbit.example.com/mcp",
        organization_key="acme-org",
        principal_id="alice",
        scopes=frozenset({"orbit:read"}),
        consented_project_keys=None,
        issue_refresh=True,
    )
    rec = codes.redeem(
        code,
        client_id="cli-1",
        redirect_uri="http://127.0.0.1:8000/cb",
        code_verifier=verifier,
        resource="https://orbit.example.com/mcp",
    )
    codes.attach_family(rec.code_hash, "fam_deadbeef01020304")
    with pytest.raises(OAuthCodeReplayError) as replay_exc:
        codes.redeem(
            code,
            client_id="cli-1",
            redirect_uri="http://127.0.0.1:8000/cb",
            code_verifier=verifier,
            resource="https://orbit.example.com/mcp",
        )
    assert replay_exc.value.organization_key == "acme-org"
    assert replay_exc.value.family_id == "fam_deadbeef01020304"

    # Browser session rotates ID on login (fixation defense) and purges by principal.
    sessions = BrowserSessionStore(clock=lambda: now[0])
    pre_id, pre_sess = sessions.create_pre_login()
    assert pre_sess.authenticated is False and pre_sess.csrf_token
    new_id, auth_sess = sessions.promote_after_login(pre_id, "acme-org", "alice")
    assert new_id != pre_id and sessions.get(pre_id) is None
    assert auth_sess.authenticated is True and auth_sess.csrf_token != pre_sess.csrf_token
    assert sessions.purge_principal("acme-org", "alice") == 1
    assert sessions.get(new_id) is None

    # Ancestor symlink rejection on oauth/ and orgs/<org>/oauth/.
    sym_root = tmp_path / "sym"
    sym_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, sym_root / "oauth")
    sym_store = LocalOAuthStore(sym_root)
    with pytest.raises(AuthIntegrityError, match="Symlink"):
        sym_store.get_client("orb_pre_12345678")

    # Tampered grants.json fails closed with AuthIntegrityError.
    real_store = LocalOAuthStore(tmp_path / "real")
    real_store.issue_grant_pair(
        organization_key="acme-org",
        principal_id="alice",
        client_id="orb_pre_12345678",
        scopes=frozenset({"orbit:read"}),
        consented_project_keys=None,
        resource="https://orbit.example.com/mcp",
        issue_refresh=False,
    )
    gpath = tmp_path / "real" / "orgs" / "acme-org" / "oauth" / "grants.json"
    gpath.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(AuthIntegrityError):
        real_store.revoke_member_grants("acme-org", "alice")


def test_parallel_clients_and_grants_writes_under_flock(tmp_path: Path) -> None:
    store = LocalOAuthStore(tmp_path / "conc")

    def add_client(idx: int) -> str:
        rec = store.register_pre_registered_client(
            f"Client {idx}",
            [f"https://app-{idx}.example.com/cb"],
            client_id=f"client-{idx:03d}",
        )
        return rec.client_id

    def add_grant(idx: int) -> str:
        pair = store.issue_grant_pair(
            organization_key="acme-org",
            principal_id=f"user-{idx:02d}",
            client_id="client-000",
            scopes=frozenset({"orbit:read"}),
            consented_project_keys=None,
            resource="https://orbit.example.com/mcp",
            issue_refresh=True,
        )
        return pair.access_token

    with ThreadPoolExecutor(max_workers=8) as pool:
        cids = list(pool.map(add_client, range(24)))
    with ThreadPoolExecutor(max_workers=8) as pool:
        ats = list(pool.map(add_grant, range(24)))

    # Verify zero lost updates and intact SHA-256 on both files.
    for cid in cids:
        assert store.get_client(cid) is not None
    for raw_at in ats:
        parsed = parse_oauth_token(raw_at, expected_prefix=ACCESS_TOKEN_PREFIX)
        assert parsed is not None
        assert store.verify_access_token(raw_at, parsed[0], parsed[1]) is not None
    gdata = json.loads((tmp_path / "conc" / "orgs" / "acme-org" / "oauth" / "grants.json").read_text(encoding="utf-8"))
    assert len(gdata["tokens"]) == 48  # 24 access + 24 refresh


def test_orbit_users_cli_oauth_commands(tmp_path: Path) -> None:
    store_dir = tmp_path / "cli-store"
    repo_root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "PYTHONPATH": str(repo_root / "src")}

    def run_cli(*args: str, stdin_text: str | None = None, expect_ok: bool = True) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            [sys.executable, str(repo_root / "scripts" / "orbit_users.py"), "--store-dir", str(store_dir), *args],
            check=False,
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
        )
        if expect_ok:
            assert proc.returncode == 0, proc.stderr
        else:
            assert proc.returncode != 0
        return proc

    boot = json.loads(run_cli("bootstrap-admin", "--org", "acme-org", "--principal-id", "alice").stdout)
    api_token = boot["token"]

    # Reject any --password argv flag (passwords must never hit argv/shell history).
    run_cli(
        "set-password", "--org", "acme-org", "--principal-id", "alice",
        "--password", "secret-passphrase-123",
        expect_ok=False,
    )

    # Issue an active OAuth grant before set-password and prove set-password revokes it while keeping orb_v1. intact.
    oauth_store = LocalOAuthStore(store_dir)
    pair = oauth_store.issue_grant_pair(
        organization_key="acme-org",
        principal_id="alice",
        client_id="pre-cli-1",
        scopes=frozenset({"orbit:read", "offline_access"}),
        consented_project_keys=None,
        resource="https://orbit.example.com/mcp",
        issue_refresh=True,
    )
    pw = "  cli-passphrase-123  "
    pw_out = run_cli(
        "set-password", "--org", "acme-org", "--principal-id", "alice",
        "--password-stdin", "--actor", "ops",
        stdin_text=pw + "\n",
    )
    pw_payload = json.loads(pw_out.stdout)
    assert pw_payload["password_updated"] is True
    assert pw_payload["revoked_grant_families"] == 1
    assert pw_payload["member"]["has_password"] is True
    assert pw not in pw_out.stdout and pw not in pw_out.stderr
    assert "hash_hex" not in pw_out.stdout

    parsed_at = parse_oauth_token(pair.access_token, expected_prefix=ACCESS_TOKEN_PREFIX)
    assert parsed_at is not None
    assert oauth_store.verify_access_token(pair.access_token, parsed_at[0], parsed_at[1]) is None

    # Verify orb_v1. API token remains valid and exact leading/trailing spaces were preserved on password.
    from shadow_orbit.v0_auth import LocalAuthStore, parse_store_token
    auth_store = LocalAuthStore(store_dir)
    parsed_api = parse_store_token(api_token)
    assert parsed_api is not None
    assert auth_store.authenticate_store_token(*parsed_api) is not None
    assert auth_store.verify_member_password("acme-org", "alice", pw) is not None
    assert auth_store.verify_member_password("acme-org", "alice", pw.strip()) is None

    # register-client creates pre-registered public client exempt from DCR cap.
    reg_out = json.loads(run_cli(
        "register-client",
        "--client-name", "Pilot Desktop",
        "--client-id", "pilot-desktop",
        "--redirect-uri", "http://127.0.0.1/cb",
        "--redirect-uri", "https://claude.ai/api/mcp/auth_callback",
    ).stdout)
    assert reg_out["pre_registered"] is True
    assert reg_out["client"]["client_id"] == "pilot-desktop"
    assert oauth_store.get_client("pilot-desktop") is not None

    # revoke-grants revokes active grant families cleanly.
    oauth_store.issue_grant_pair(
        organization_key="acme-org",
        principal_id="alice",
        client_id="pilot-desktop",
        scopes=frozenset({"orbit:read", "offline_access"}),
        consented_project_keys=None,
        resource="https://orbit.example.com/mcp",
        issue_refresh=True,
    )
    rev_out = json.loads(run_cli(
        "revoke-grants", "--org", "acme-org", "--principal-id", "alice", "--actor", "ops",
    ).stdout)
    assert rev_out["revoked_grant_families"] == 1
    assert rev_out["actor"] == "ops"


def test_review_regressions_ports_ttl_caps_pruning_symlinks_and_replay_race(tmp_path: Path) -> None:
    # Port 0 rejected on issuer and https redirect_uri.
    with pytest.raises(AuthValidationError):
        validate_oauth_issuer("https://orbit.example.com:0")
    with pytest.raises(OAuthProtocolError):
        validate_redirect_uri("https://orbit.example.com:0/cb")

    # AuthCodeStore 120s TTL, max 1024 cap, and concurrent-replay flag via attach_family.
    now = [1000.0]
    codes = AuthCodeStore(clock=lambda: now[0])
    verifier = "z" * 48
    first_code = codes.issue(
        client_id="cli-1", redirect_uri="http://127.0.0.1:1/cb", code_challenge=_s256(verifier),
        resource="https://orbit.example.com/mcp", organization_key="acme-org", principal_id="alice",
        scopes=frozenset({"orbit:read"}), consented_project_keys=None, issue_refresh=False,
    )
    rec = codes.redeem(
        first_code, client_id="cli-1", redirect_uri="http://127.0.0.1:1/cb", code_verifier=verifier, resource=None,
    )
    assert rec.family_id is not None and rec.family_id.startswith("fam_")
    with pytest.raises(OAuthCodeReplayError):
        codes.redeem(
            first_code, client_id="cli-1", redirect_uri="http://127.0.0.1:1/cb", code_verifier=verifier, resource=None,
        )
    assert codes.attach_family(rec.code_hash, rec.family_id) is True

    now[0] += 121.0
    with pytest.raises(OAuthProtocolError):
        codes.redeem(
            first_code, client_id="cli-1", redirect_uri="http://127.0.0.1:1/cb", code_verifier=verifier, resource=None,
        )
    for i in range(1030):
        codes.issue(
            client_id="cli-1", redirect_uri="http://127.0.0.1:1/cb", code_challenge=_s256(verifier),
            resource="https://orbit.example.com/mcp", organization_key="acme-org", principal_id=f"u{i}",
            scopes=frozenset({"orbit:read"}), consented_project_keys=None, issue_refresh=False,
        )
    assert len(codes._codes) == 1024

    # BrowserSessionStore 12h absolute TTL and max 2048 cap.
    sessions = BrowserSessionStore(clock=lambda: now[0])
    sid, _ = sessions.create_pre_login()
    now[0] += 43_201.0
    assert sessions.get(sid) is None
    for _ in range(2055):
        sessions.create_pre_login()
    assert len(sessions._sessions) == 2048

    # Ancestor symlink rejection on orgs/, orgs/<org>/, and orgs/<org>/oauth/.
    outside = tmp_path / "outside"
    outside.mkdir()
    for rel in (Path("orgs"), Path("orgs/acme-org"), Path("orgs/acme-org/oauth")):
        root = tmp_path / ("sym-" + "-".join(rel.parts))
        (root / rel.parent).mkdir(parents=True, exist_ok=True)
        os.symlink(outside, root / rel)
        s = LocalOAuthStore(root)
        with pytest.raises(AuthIntegrityError, match="Symlink"):
            s.revoke_member_grants("acme-org", "alice")

    # Lazy pruning drops expired AT after 24h while retaining used RT hash within 90d family cap.
    pclock = [1_700_000_000.0]
    pstore = LocalOAuthStore(tmp_path / "prune", clock=lambda: pclock[0])
    pair = pstore.issue_grant_pair(
        organization_key="acme-org", principal_id="alice", client_id="orb_pre_12345678",
        scopes=frozenset({"orbit:read", "offline_access"}), consented_project_keys=None,
        resource="https://orbit.example.com/mcp", issue_refresh=True,
    )
    assert pair.refresh_token is not None
    old_at_id = parse_oauth_token(pair.access_token, expected_prefix=ACCESS_TOKEN_PREFIX)[1]  # type: ignore[index]
    old_rt_id = parse_oauth_token(pair.refresh_token, expected_prefix=REFRESH_TOKEN_PREFIX)[1]  # type: ignore[index]
    pclock[0] += 2 * 86_400
    pstore.rotate_refresh_token(
        pair.refresh_token, "acme-org", old_rt_id, client_id="orb_pre_12345678",
        resource=None, live_scopes_fn=lambda _o, _p, sc: sc,
    )
    gdata = json.loads((tmp_path / "prune" / "orgs" / "acme-org" / "oauth" / "grants.json").read_text(encoding="utf-8"))
    assert old_at_id not in gdata["tokens"]
    assert old_rt_id in gdata["tokens"]
