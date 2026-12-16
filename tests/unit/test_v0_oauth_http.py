"""End-to-end loopback HTTP integration and security tests for Stage 4B OAuth 2.1."""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import json
import re
import socket
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from test_audit_part1_cutoff_and_coverage import _github, _ingest, _jira

from shadow_orbit.v0_auth import FailedAuthLimiter, LocalAuthStore
from shadow_orbit.v0_http_server import HttpServerConfig, create_server
from shadow_orbit.v0_oauth import LocalOAuthStore, validate_oauth_issuer
from shadow_orbit.v0_store import LocalOrbitStore

LABEL = "2026-W06"
VERSION = "2025-11-25"
VERIFIER = "v" * 48
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
REDIRECT_URI = "http://127.0.0.1:49152/cb"


@pytest.fixture
def store(tmp_path: Path) -> LocalOrbitStore:
    s = LocalOrbitStore(tmp_path / "store")
    for org, project in (("acme-org", "CORE"), ("acme-org", "OPS"), ("beta-org", "CORE")):
        doc = _jira(LABEL, project=project)
        doc["organization"]["external_key"] = org
        _ingest(s, doc, _github())
    return s


def _extract_csrf(page: str) -> str:
    match = re.search(r"name='csrf_token' value='([^']+)'", page)
    assert match is not None, page
    return html_lib.unescape(match.group(1))


def _extract_cookie(hdrs: dict[str, str], name: str = "orbit_session") -> str:
    raw = hdrs.get("set-cookie", "")
    match = re.search(rf"{re.escape(name)}=([^;]*)", raw)
    assert match is not None, raw
    return match.group(1)


def _req(
    port: int,
    method: str,
    path: str,
    *,
    body: str | dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], str]:
    hdrs: dict[str, str] = {}
    payload: bytes | None = None
    if isinstance(body, dict):
        hdrs["Content-Type"] = "application/json"
        payload = json.dumps(body).encode("utf-8")
    elif isinstance(body, str):
        payload = body.encode("utf-8")
    hdrs.update(headers or {})
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=payload, headers=hdrs)
        res = conn.getresponse()
        raw = res.read().decode("utf-8", errors="replace")
        return res.status, {k.lower(): v for k, v in res.getheaders()}, raw
    finally:
        conn.close()


def _complete_authorize_flow(
    port: int,
    issuer: str,
    client_id: str,
    org: str,
    pid: str,
    password: str,
    *,
    scope: str | None = None,
    projects: list[str] | None = None,
    scope_choices: list[str] | None = None,
    state: str = "xyz123",
    redirect_uri: str = REDIRECT_URI,
    verifier: str = VERIFIER,
    challenge: str = CHALLENGE,
) -> tuple[str, str, str, str, dict[str, str]]:
    """Run GET authorize -> login -> consent approve and return (code, session_id, csrf, pre_sid, consent_hdrs)."""
    q: dict[str, str] = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    if scope is not None:
        q["scope"] = scope
    st, hdrs, page = _req(port, "GET", f"/oauth/authorize?{urlencode(q)}")
    assert st == 200
    pre_sid = _extract_cookie(hdrs)
    pre_csrf = _extract_csrf(page)

    login_form = {**q, "csrf_token": pre_csrf, "action": "login", "organization_key": org, "principal_id": pid, "password": password}
    st, login_hdrs, consent_page = _req(
        port,
        "POST",
        "/oauth/authorize",
        body=urlencode(login_form),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": issuer,
            "Cookie": f"orbit_session={pre_sid}",
        },
    )
    assert st == 200, consent_page
    auth_sid = _extract_cookie(login_hdrs)
    auth_csrf = _extract_csrf(consent_page)
    assert auth_sid != pre_sid  # Session fixation defense: rotated ID on login.

    if scope_choices is None:
        scope_choices = [html_lib.unescape(m) for m in re.findall(r"name='scope_choice' value='([^']+)'", consent_page)]
    pairs = [(k, v) for k, v in q.items()] + [
        ("csrf_token", auth_csrf),
        ("action", "approve"),
    ]
    for s in scope_choices:
        pairs.append(("scope_choice", s))
    if projects is not None:
        pairs.append(("project_narrowed", "1"))
        for p in projects:
            pairs.append(("project_choice", p))
    st, redir_hdrs, _ = _req(
        port,
        "POST",
        "/oauth/authorize",
        body=urlencode(pairs),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": issuer,
            "Cookie": f"orbit_session={auth_sid}",
        },
    )
    assert st == 303
    loc = urlsplit(redir_hdrs["location"])
    cb = parse_qs(loc.query)
    assert cb["state"] == [state]
    return cb["code"][0], auth_sid, auth_csrf, pre_sid, login_hdrs


def test_oauth_disabled_by_default(store: LocalOrbitStore) -> None:
    auth_store = LocalAuthStore(store.root_dir)
    _, admin_tok = auth_store.bootstrap_admin("acme-org", "alice")
    cfg = HttpServerConfig(principals=(), allow_empty_principals=True)
    with create_server(store, cfg, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            st, hdrs, _ = _req(server.server_port, "POST", "/mcp", body={})
            assert st == 401 and hdrs["www-authenticate"] == "Bearer"
            for path in (
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-protected-resource/mcp",
                "/.well-known/oauth-authorization-server",
            ):
                st, _, _ = _req(server.server_port, "GET", path)
                assert st == 404
            st, _, _ = _req(server.server_port, "POST", "/oauth/register", body={"redirect_uris": [REDIRECT_URI]})
            assert st == 404
            st, _, _ = _req(
                server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {admin_tok}"}
            )
            assert st == 200
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_full_oauth_flow_security_live_rbac_and_isolation(
    store: LocalOrbitStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1_700_000_000.0]
    usage_log = tmp_path / "usage.jsonl"
    auth_store = LocalAuthStore(store.root_dir)
    admin, admin_api_tok = auth_store.bootstrap_admin("acme-org", "alice")
    admin_pw = "alice-strong-pass-123"
    auth_store.set_member_password("acme-org", "alice", admin_pw, actor="alice")
    auth_store.create_member("acme-org", "nopw", "viewer", allowed_project_keys=["CORE"], actor="alice")
    auth_store.bootstrap_admin("beta-org", "beta-admin")
    auth_store.set_member_password("beta-org", "beta-admin", "beta-strong-pass-123", actor="beta-admin")

    cfg = HttpServerConfig(
        principals=(),
        allow_empty_principals=True,
        allowed_origins=frozenset({"https://app.example.com"}),
        usage_log_path=usage_log,
        oauth_issuer=validate_oauth_issuer("http://127.0.0.1:8080"),
    )
    login_limiter = FailedAuthLimiter(
        ip_limit=50,
        ip_window_seconds=60.0,
        credential_limit=2,
        credential_window_seconds=60.0,
        clock=lambda: now[0],
    )
    dcr_limiter = FailedAuthLimiter(
        ip_limit=5,
        ip_window_seconds=3600.0,
        credential_limit=5,
        credential_window_seconds=3600.0,
        clock=lambda: now[0],
    )
    with create_server(
        store,
        cfg,
        port=0,
        auth_limiter=login_limiter,
        oauth_clock=lambda: now[0],
        dcr_limiter=dcr_limiter,
    ) as server:
        # Align issuer origin to live ephemeral port for browser Origin checks.
        issuer_url = f"http://127.0.0.1:{server.server_port}"
        server.config = HttpServerConfig(
            principals=(),
            allow_empty_principals=True,
            allowed_origins=frozenset({"https://app.example.com"}),
            usage_log_path=usage_log,
            oauth_issuer=validate_oauth_issuer(issuer_url),
        )
        resource = f"{issuer_url}/mcp"
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            # 1. Discovery + 401 resource_metadata challenge.
            st, hdrs, _ = _req(server.server_port, "POST", "/mcp", body={})
            assert st == 401
            assert f'resource_metadata="{issuer_url}/.well-known/oauth-protected-resource/mcp"' in hdrs["www-authenticate"]
            for p in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
                st, _, raw = _req(server.server_port, "GET", p)
                assert st == 200 and json.loads(raw)["resource"] == resource
            st, _, raw = _req(server.server_port, "GET", "/.well-known/oauth-authorization-server")
            asm = json.loads(raw)
            assert st == 200 and asm["client_id_metadata_document_supported"] is False

            # ORBIT_ALLOWED_ORIGINS remains strictly enforced on /mcp and /admin/*.
            st, _, _ = _req(
                server.server_port,
                "GET",
                "/admin/members",
                headers={"Authorization": f"Bearer {admin_api_tok}", "Origin": issuer_url},
            )
            assert st == 403

            # 2. DCR creates two clients (client A & client B).
            st, _, raw_a = _req(
                server.server_port, "POST", "/oauth/register",
                body={"client_name": "Client A", "redirect_uris": ["http://127.0.0.1/cb"]},
            )
            assert st == 201
            client_a = json.loads(raw_a)["client_id"]
            st, _, raw_b = _req(
                server.server_port, "POST", "/oauth/register",
                body={"client_name": "Client B", "redirect_uris": ["http://127.0.0.1/cb"]},
            )
            assert st == 201
            client_b = json.loads(raw_b)["client_id"]

            # Invalid client_id / redirect_uri / plain PKCE render non-redirecting HTML 400.
            for qstr in (
                urlencode({"client_id": "missing-client", "redirect_uri": REDIRECT_URI, "response_type": "code", "code_challenge": CHALLENGE, "code_challenge_method": "S256"}),
                urlencode({"client_id": client_a, "redirect_uri": "https://evil.example.com/cb", "response_type": "code", "code_challenge": CHALLENGE, "code_challenge_method": "S256"}),
                urlencode({"client_id": client_a, "redirect_uri": REDIRECT_URI, "response_type": "code", "code_challenge": CHALLENGE, "code_challenge_method": "plain"}),
                urlencode({"client_id": client_a, "redirect_uri": REDIRECT_URI, "response_type": "code"}),
            ):
                st, hdrs, raw = _req(server.server_port, "GET", f"/oauth/authorize?{qstr}")
                assert st == 400 and "location" not in hdrs and "text/html" in hdrs["content-type"]

            # 3. Extra assertion #1: identical generic "Invalid credentials." & 429 BEFORE scrypt.
            auth_q = {
                "client_id": client_a,
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
            }
            st, login_hdrs, login_page = _req(server.server_port, "POST", "/oauth/authorize", body=urlencode(auth_q))
            assert st == 415  # Wrong Content-Type rejected.
            st, login_hdrs, login_page = _req(server.server_port, "GET", f"/oauth/authorize?{urlencode(auth_q)}")
            pre_sid = _extract_cookie(login_hdrs)
            pre_csrf = _extract_csrf(login_page)

            # Cross-origin browser POST and bad CSRF fail 403.
            base_login = {**auth_q, "csrf_token": pre_csrf, "action": "login", "organization_key": "acme-org", "principal_id": "alice", "password": "wrong-password-123"}
            st, _, _ = _req(
                server.server_port, "POST", "/oauth/authorize",
                body=urlencode(base_login),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://evil.example.com", "Cookie": f"orbit_session={pre_sid}"},
            )
            assert st == 403
            st, _, _ = _req(
                server.server_port, "POST", "/oauth/authorize",
                body=urlencode({**base_login, "csrf_token": "wrong"}),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer_url, "Cookie": f"orbit_session={pre_sid}"},
            )
            assert st == 403
            # Non-ASCII CSRF token returns 403 CSRF_FAILED (never drops socket with TypeError).
            st, _, _ = _req(
                server.server_port, "POST", "/oauth/authorize",
                body=urlencode({**base_login, "csrf_token": "é-non-ascii"}),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer_url, "Cookie": f"orbit_session={pre_sid}"},
            )
            assert st == 403

            errors_seen = []
            for o, p, pw in (
                ("ghost-org", "alice", "wrong-password-123"),
                ("acme-org", "nobody", "wrong-password-123"),
                ("acme-org", "nopw", "wrong-password-123"),
                ("acme-org", "alice", "wrong-password-123"),
            ):
                now[0] += 61.0  # Keep each enumeration check outside credential throttle window.
                st, _, err_html = _req(
                    server.server_port, "POST", "/oauth/authorize",
                    body=urlencode({**base_login, "organization_key": o, "principal_id": p, "password": pw}),
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer_url, "Cookie": f"orbit_session={pre_sid}"},
                )
                assert st == 401 and "Invalid credentials." in err_html
                errors_seen.append(re.search(r"<strong>([^<]+)</strong>", err_html).group(1))  # type: ignore[union-attr]
            assert len(set(errors_seen)) == 1 and errors_seen[0] == "Invalid credentials."

            # Hit credential throttle (limit=2), then prove monkeypatched hashlib.scrypt is NOT called on 429!
            st, _, _ = _req(
                server.server_port, "POST", "/oauth/authorize",
                body=urlencode(base_login),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer_url, "Cookie": f"orbit_session={pre_sid}"},
            )
            assert st == 401
            scrypt_calls = [0]
            real_scrypt = hashlib.scrypt

            def _counting_scrypt(*args, **kwargs):
                scrypt_calls[0] += 1
                return real_scrypt(*args, **kwargs)

            monkeypatch.setattr(hashlib, "scrypt", _counting_scrypt)
            st, thr_hdrs, _ = _req(
                server.server_port, "POST", "/oauth/authorize",
                body=urlencode({**base_login, "password": admin_pw}),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer_url, "Cookie": f"orbit_session={pre_sid}"},
            )
            assert st == 429 and int(thr_hdrs["retry-after"]) >= 1 and scrypt_calls[0] == 0
            monkeypatch.setattr(hashlib, "scrypt", real_scrypt)
            now[0] += 61.0

            # 4. Complete flow with omitted scope (defaults exclude orbit:admin!) & narrowed project CORE only.
            code, _auth_sid, auth_csrf, _pre_sid, consent_hdrs = _complete_authorize_flow(
                server.server_port,
                issuer_url,
                client_a,
                "acme-org",
                "alice",
                admin_pw,
                scope=None,
                projects=["CORE"],
            )
            assert consent_hdrs["x-frame-options"] == "DENY"
            assert consent_hdrs["cache-control"] == "no-store"
            assert "form-action 'self' http://127.0.0.1:49152" in consent_hdrs["content-security-policy"]

            # Extra assertion #2: bad verifier, wrong redirect_uri, wrong resource rejected at /oauth/token.
            def _tok_post(form: dict[str, str]) -> tuple[int, dict[str, str], dict]:
                s, h, r = _req(
                    server.server_port, "POST", "/oauth/token",
                    body=urlencode(form),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                return s, h, json.loads(r)

            st, _, bad = _tok_post({"grant_type": "authorization_code", "client_id": client_a, "code": code, "redirect_uri": REDIRECT_URI, "code_verifier": "x" * 48})
            assert st == 400 and bad["error"] == "invalid_grant"
            # Wait—above failed before marking used; test wrong redirect_uri and wrong resource too.
            st, _, bad = _tok_post({"grant_type": "authorization_code", "client_id": client_a, "code": code, "redirect_uri": "http://127.0.0.1:49152/other", "code_verifier": VERIFIER})
            assert st == 400 and bad["error"] == "invalid_grant"
            st, _, bad = _tok_post({"grant_type": "authorization_code", "client_id": client_a, "code": code, "redirect_uri": REDIRECT_URI, "code_verifier": VERIFIER, "resource": "https://other.example.com/mcp"})
            assert st == 400 and bad["error"] == "invalid_target"

            # Raw HTTP/1.0 missing Content-Length & duplicate form keys rejected 400.
            with socket.create_connection(("127.0.0.1", server.server_port), timeout=5) as sock:
                sock.sendall(
                    b"POST /oauth/token HTTP/1.0\r\nContent-Type: application/x-www-form-urlencoded\r\n\r\ngrant_type=authorization_code"
                )
                raw_chunks = []
                while chunk := sock.recv(4096):
                    raw_chunks.append(chunk)
                raw_resp = b"".join(raw_chunks).decode("ascii", errors="replace")
            assert "400" in raw_resp.splitlines()[0] and "invalid_request" in raw_resp and "Pragma: no-cache" in raw_resp
            st, _, _dup = _tok_post({"grant_type": "authorization_code", "client_id": client_a})  # sanity
            assert st == 400
            st, _, _ = _req(
                server.server_port, "POST", "/oauth/token",
                body=f"grant_type=authorization_code&grant_type=refresh_token&client_id={client_a}",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == 400

            # Redeem valid code.
            st, tok_hdrs, tok = _tok_post({
                "grant_type": "authorization_code",
                "client_id": client_a,
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": VERIFIER,
                "resource": resource,
            })
            assert st == 200 and tok_hdrs["cache-control"] == "no-store" and tok_hdrs["pragma"] == "no-cache"
            assert "orbit:admin" not in tok["scope"]
            assert "orbit:read" in tok["scope"] and "orbit:write" in tok["scope"] and "offline_access" in tok["scope"]
            at_a, rt_a = tok["access_token"], tok["refresh_token"]

            # OAuth token without orbit:admin gets HTTP 403 insufficient_scope on /admin/*.
            st, adm_hdrs, _ = _req(server.server_port, "GET", "/admin/members", headers={"Authorization": f"Bearer {at_a}"})
            assert st == 403 and 'error="insufficient_scope", scope="orbit:admin"' in adm_hdrs["www-authenticate"]

            # Extra assertion #3: narrowed consent allows CORE, denies OPS.
            st, _, _ = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {at_a}"})
            assert st == 200
            st, _, _ = _req(server.server_port, "GET", f"/brief/OPS/{LABEL}", headers={"Authorization": f"Bearer {at_a}"})
            assert st == 403

            # Cross-client revoke returns 200 OK without revoking client A's token!
            st, _, _ = _req(
                server.server_port, "POST", "/oauth/revoke",
                body=urlencode({"token": at_a, "client_id": client_b}),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == 200
            st, _, _ = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {at_a}"})
            assert st == 200

            # Auth-code replay within 120s revokes the associated grant family!
            st, _, replay = _tok_post({
                "grant_type": "authorization_code",
                "client_id": client_a,
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": VERIFIER,
            })
            assert st == 400 and replay["error"] == "invalid_grant"
            st, _, _ = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {at_a}"})
            assert st == 401

            # 5. Live tightening: second org_admin + alice grant with orbit:read+write, then demote alice to viewer mid-AT!
            auth_store.create_member("acme-org", "alice2", "org_admin", actor="alice")
            code2, _auth_sid2, _auth_csrf2, _, _ = _complete_authorize_flow(
                server.server_port, issuer_url, client_a, "acme-org", "alice", admin_pw, scope="orbit:read orbit:write offline_access"
            )
            st, _, tok2 = _tok_post({
                "grant_type": "authorization_code", "client_id": client_a, "code": code2, "redirect_uri": REDIRECT_URI, "code_verifier": VERIFIER
            })
            assert st == 200
            at2, rt2 = tok2["access_token"], tok2["refresh_token"]

            # Shrink alice to viewer + zero projects -> immediate tightening before 1h AT TTL!
            auth_store.update_member("acme-org", "alice", role="viewer", allowed_project_keys=[], actor="alice2")
            st, _, _ = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {at2}"})
            assert st == 403
            st, _, rpc_raw = _req(
                server.server_port, "POST", "/mcp",
                headers={"Authorization": f"Bearer {at2}", "Accept": "application/json, text/event-stream"},
                body={
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "create_commitment", "arguments": {"project_key": "CORE", "title": "t", "owner": "o", "due_at": "2026-04-01T00:00:00Z", "confirmed_by_human": True, "idempotency_key": "k1", "recorded_by": "alice"}},
                },
            )
            rpc = json.loads(rpc_raw)
            assert st == 200 and rpc["result"]["isError"] is True and rpc["result"]["structuredContent"]["error"]["code"] == "ACCESS_DENIED"

            # Refresh rotation + reuse detection revokes entire family.
            st, _, rot = _tok_post({"grant_type": "refresh_token", "client_id": client_a, "refresh_token": rt2})
            assert st == 200 and "orbit:write" not in rot["scope"]
            at3 = rot["access_token"]
            st, _, reused = _tok_post({"grant_type": "refresh_token", "client_id": client_a, "refresh_token": rt2})
            assert st == 400 and reused["error"] == "invalid_grant"
            st, _, _ = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {at3}"})
            assert st == 401

            # 6. Admin password reset purges browser session + OAuth grants without echoing password or killing orb_v1.
            new_pw = "alice-reset-pass-456"
            _, alice2_tok = auth_store.rotate_token("acme-org", "alice2", actor="alice2")
            code3, sid3, _csrf3, _, _ = _complete_authorize_flow(
                server.server_port, issuer_url, client_a, "acme-org", "alice", admin_pw, scope="orbit:read offline_access"
            )
            st, _, tok3 = _tok_post({"grant_type": "authorization_code", "client_id": client_a, "code": code3, "redirect_uri": REDIRECT_URI, "code_verifier": VERIFIER})
            at_pw = tok3["access_token"]
            st, _, pw_res = _req(
                server.server_port, "POST", "/admin/members/alice/password",
                headers={"Authorization": f"Bearer {alice2_tok}"},
                body={"password": new_pw},
            )
            assert st == 200 and new_pw not in pw_res and json.loads(pw_res)["password_updated"] is True
            assert server.browser_sessions.get(sid3) is None
            st, _, _ = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {at_pw}"})
            assert st == 401
            # orb_v1. remains valid after password reset.
            st, _, _ = _req(server.server_port, "GET", "/admin/members", headers={"Authorization": f"Bearer {alice2_tok}"})
            assert st == 200

            # Logout clears cookie and requires CSRF.
            _, out_sid, out_csrf, _, _ = _complete_authorize_flow(
                server.server_port, issuer_url, client_a, "acme-org", "alice", new_pw, scope="orbit:read"
            )
            st, _, _ = _req(
                server.server_port, "POST", "/oauth/logout",
                body=urlencode({"csrf_token": "bad"}),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer_url, "Cookie": f"orbit_session={out_sid}"},
            )
            assert st == 403
            st, out_hdrs, _ = _req(
                server.server_port, "POST", "/oauth/logout",
                body=urlencode({"csrf_token": out_csrf}),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer_url, "Cookie": f"orbit_session={out_sid}"},
            )
            assert st == 200 and "Max-Age=0" in out_hdrs["set-cookie"] and server.browser_sessions.get(out_sid) is None

            # 7. DISABLED member purges browser sessions + OAuth grants immediately.
            code4, dis_sid, _, _, _ = _complete_authorize_flow(
                server.server_port, issuer_url, client_a, "acme-org", "alice", new_pw, scope="orbit:read"
            )
            st, _, tok4 = _tok_post({"grant_type": "authorization_code", "client_id": client_a, "code": code4, "redirect_uri": REDIRECT_URI, "code_verifier": VERIFIER})
            at_dis = tok4["access_token"]
            st, _, _ = _req(
                server.server_port, "PATCH", "/admin/members/alice",
                headers={"Authorization": f"Bearer {alice2_tok}"},
                body={"status": "DISABLED"},
            )
            assert st == 200 and server.browser_sessions.get(dis_sid) is None
            st, _, _ = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {at_dis}"})
            assert st == 401

            # 8. Sibling-org grants.json tamper isolation & clients.json tamper isolation (orb_v1. + acme OAuth unaffected!).
            acme_ok_pair = server.oauth_store.issue_grant_pair(
                organization_key="acme-org", principal_id="alice2", client_id=client_a,
                scopes=frozenset({"orbit:read"}), consented_project_keys=None, resource=resource, issue_refresh=False,
            )
            beta_pair = server.oauth_store.issue_grant_pair(
                organization_key="beta-org", principal_id="beta-admin", client_id=client_a,
                scopes=frozenset({"orbit:read"}), consented_project_keys=None, resource=resource, issue_refresh=False,
            )
            # Explicit empty resource= rejected with invalid_target; missing Content-Type on /oauth/token returns RFC 6749 JSON + Pragma: no-cache.
            st, form_err_hdrs, form_err_raw = _req(
                server.server_port, "POST", "/oauth/token",
                body=urlencode({"grant_type": "authorization_code", "client_id": client_a, "resource": ""}),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            assert st == 400 and form_err_hdrs["pragma"] == "no-cache" and json.loads(form_err_raw)["error"] == "invalid_target"
            st, ct_err_hdrs, ct_err_raw = _req(
                server.server_port, "POST", "/oauth/token",
                body="grant_type=authorization_code",
                headers={"Content-Type": "text/plain"},
            )
            assert st == 415 and ct_err_hdrs["pragma"] == "no-cache" and json.loads(ct_err_raw)["error"] == "invalid_request"

            # Client registered strictly with authorization_code never receives refresh tokens or refresh_token grant.
            st, _, raw_noref = _req(
                server.server_port, "POST", "/oauth/register",
                body={"client_name": "NoRefresh", "grant_types": ["authorization_code"], "redirect_uris": ["http://127.0.0.1/cb"]},
            )
            assert st == 201
            client_noref = json.loads(raw_noref)["client_id"]
            auth_store.set_member_password("acme-org", "alice2", "alice2-strong-pass-789", actor="alice2")
            code_nr, _, _, _, _ = _complete_authorize_flow(
                server.server_port, issuer_url, client_noref, "acme-org", "alice2", "alice2-strong-pass-789", scope=None,
            )
            st, _, tok_nr = _tok_post({
                "grant_type": "authorization_code", "client_id": client_noref, "code": code_nr,
                "redirect_uri": REDIRECT_URI, "code_verifier": VERIFIER,
            })
            assert st == 200 and "refresh_token" not in tok_nr

            # HTTP 403 insufficient_scope for missing orbit:read on /mcp and /brief/*.
            write_only_pair = server.oauth_store.issue_grant_pair(
                organization_key="acme-org", principal_id="alice2", client_id=client_a,
                scopes=frozenset({"orbit:write"}), consented_project_keys=None, resource=resource, issue_refresh=False,
            )
            st, ro_hdrs, _ = _req(
                server.server_port, "GET", f"/brief/CORE/{LABEL}",
                headers={"Authorization": f"Bearer {write_only_pair.access_token}"},
            )
            assert st == 403 and 'error="insufficient_scope", scope="orbit:read"' in ro_hdrs["www-authenticate"]
            st, mcp_ro_hdrs, _ = _req(
                server.server_port, "POST", "/mcp",
                headers={"Authorization": f"Bearer {write_only_pair.access_token}"},
                body={},
            )
            assert st == 403 and 'error="insufficient_scope", scope="orbit:read"' in mcp_ro_hdrs["www-authenticate"]

            # Trigger invalid_client_metadata and verify telemetry does NOT clamp it to INTERNAL_ERROR.
            st, _, _ = _req(
                server.server_port, "POST", "/oauth/register",
                body={"token_endpoint_auth_method": "client_secret_basic", "redirect_uris": [REDIRECT_URI]},
            )
            assert st == 400

            (store.root_dir / "orgs" / "beta-org" / "oauth" / "grants.json").write_text("{corrupt", encoding="utf-8")
            st, _, raw = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {beta_pair.access_token}"})
            assert st == 500 and json.loads(raw)["error"]["code"] == "INTEGRITY_ERROR"
            st, _, _ = _req(server.server_port, "GET", f"/brief/CORE/{LABEL}", headers={"Authorization": f"Bearer {acme_ok_pair.access_token}"})
            assert st == 200
            st, _, _ = _req(server.server_port, "GET", "/admin/members", headers={"Authorization": f"Bearer {alice2_tok}"})
            assert st == 200

            (store.root_dir / "oauth" / "clients.json").write_text("{corrupt", encoding="utf-8")
            st, _, raw = _req(server.server_port, "POST", "/oauth/register", body={"redirect_uris": [REDIRECT_URI]})
            assert st == 500 and json.loads(raw)["error"]["code"] == "INTEGRITY_ERROR"
            st, _, _ = _req(server.server_port, "GET", "/admin/members", headers={"Authorization": f"Bearer {alice2_tok}"})
            assert st == 200

            # 9. Telemetry records /.well-known, /oauth, uppercase error codes, and ZERO secrets!
            raw_usage = usage_log.read_text(encoding="utf-8")
            rows = [json.loads(line) for line in raw_usage.splitlines()]
            endpoints = {r["endpoint"] for r in rows}
            err_codes = {r["error_code"] for r in rows if r.get("error_code")}
            assert "/.well-known" in endpoints and "/oauth" in endpoints
            assert {"INVALID_GRANT", "INVALID_CLIENT", "INVALID_CLIENT_METADATA", "CSRF_FAILED"}.issubset(err_codes)
            for secret_val in (admin_pw, new_pw, admin_api_tok, alice2_tok, at_a, rt_a, at2, rt2, at3, code, code2, pre_csrf, auth_csrf):
                assert secret_val not in raw_usage
            assert admin.principal_id == "alice"
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_oauth_token_rejected_when_oauth_disabled(store: LocalOrbitStore) -> None:
    auth_store = LocalAuthStore(store.root_dir)
    auth_store.bootstrap_admin("acme-org", "alice")
    oauth_store = LocalOAuthStore(store.root_dir)
    pair = oauth_store.issue_grant_pair(
        organization_key="acme-org", principal_id="alice", client_id="orb_pre_12345678",
        scopes=frozenset({"orbit:read"}), consented_project_keys=None,
        resource="https://orbit.example.com/mcp", issue_refresh=False,
    )
    cfg = HttpServerConfig(principals=(), allow_empty_principals=True, oauth_issuer=None)
    with create_server(store, cfg, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            st, _, _ = _req(
                server.server_port, "GET", f"/brief/CORE/{LABEL}",
                headers={"Authorization": f"Bearer {pair.access_token}"},
            )
            assert st == 401
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_oauth_authorize_null_origin_and_callback_no_referrer(store: LocalOrbitStore) -> None:
    auth_store = LocalAuthStore(store.root_dir)
    auth_store.bootstrap_admin("acme-org", "alice")
    pw = "alice-oauth-origin-pass-123"
    auth_store.set_member_password("acme-org", "alice", pw, actor="alice")
    oauth_store = LocalOAuthStore(store.root_dir)
    client_rec, _ = oauth_store.register_client(
        {"client_name": "CLI", "redirect_uris": [REDIRECT_URI]},
    )
    assert client_rec is not None
    client_id = client_rec.client_id

    cfg = HttpServerConfig(principals=(), allow_empty_principals=True, oauth_issuer="http://127.0.0.1:8080")
    with create_server(store, cfg, port=0) as server:
        server.config = HttpServerConfig(
            principals=(), allow_empty_principals=True, oauth_issuer=f"http://127.0.0.1:{server.server_port}",
        )
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            q = {
                "client_id": client_id,
                "redirect_uri": REDIRECT_URI,
                "response_type": "code",
                "code_challenge": CHALLENGE,
                "code_challenge_method": "S256",
                "state": "st1",
            }
            st, hdrs, page = _req(server.server_port, "GET", f"/oauth/authorize?{urlencode(q)}")
            assert st == 200 and hdrs["referrer-policy"] == "same-origin"
            pre_sid = _extract_cookie(hdrs)
            pre_csrf = _extract_csrf(page)
            login_body = urlencode({
                **q, "csrf_token": pre_csrf, "action": "login",
                "organization_key": "acme-org", "principal_id": "alice", "password": pw,
            })

            for bad_sfs in (None, "cross-site", "same-site", "none"):
                bad_h = {"Content-Type": "application/x-www-form-urlencoded", "Origin": "null", "Cookie": f"orbit_session={pre_sid}"}
                if bad_sfs is not None:
                    bad_h["Sec-Fetch-Site"] = bad_sfs
                st, _, _ = _req(server.server_port, "POST", "/oauth/authorize", body=login_body, headers=bad_h)
                assert st == 403, bad_sfs

            st, lhdrs, consent_page = _req(
                server.server_port, "POST", "/oauth/authorize", body=login_body,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "null",
                    "Sec-Fetch-Site": "same-origin",
                    "Cookie": f"orbit_session={pre_sid}",
                },
            )
            assert st == 200 and lhdrs["referrer-policy"] == "same-origin"
            auth_sid = _extract_cookie(lhdrs)
            auth_csrf = _extract_csrf(consent_page)
            pairs = [(k, v) for k, v in q.items()] + [("csrf_token", auth_csrf), ("action", "approve"), ("scope_choice", "orbit:read")]
            st, redir_hdrs, _ = _req(
                server.server_port, "POST", "/oauth/authorize", body=urlencode(pairs),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": "null",
                    "Sec-Fetch-Site": "same-origin",
                    "Cookie": f"orbit_session={auth_sid}",
                },
            )
            assert st == 303 and redir_hdrs["referrer-policy"] == "no-referrer"
            assert parse_qs(urlsplit(redir_hdrs["location"]).query)["state"] == ["st1"]
        finally:
            server.shutdown()
            worker.join(timeout=5)
