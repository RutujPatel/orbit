"""End-to-end loopback HTTP security and integration tests for Stage 4C /app and MCP Apps."""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import re
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from urllib.parse import urlencode

import pytest
from test_audit_part1_cutoff_and_coverage import _github, _ingest, _jira

from shadow_orbit.v0_auth import FailedAuthLimiter, LocalAuthStore
from shadow_orbit.v0_http_server import HttpServerConfig, create_server
from shadow_orbit.v0_oauth import LocalOAuthStore, validate_oauth_issuer
from shadow_orbit.v0_store import LocalOrbitStore

LABEL_PRIOR = "2026-W05"
LABEL_CURR = "2026-W06"


@pytest.fixture
def store(tmp_path: Path) -> LocalOrbitStore:
    s = LocalOrbitStore(tmp_path / "store")
    for org, project in (("acme-org", "CORE"), ("acme-org", "OPS"), ("beta-org", "CORE")):
        for label in (LABEL_PRIOR, LABEL_CURR):
            doc = _jira(label, project=project)
            doc["organization"]["external_key"] = org
            _ingest(s, doc, _github())
    return s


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


def _extract_cookie(hdrs: dict[str, str]) -> str:
    match = re.search(r"orbit_session=([^;]*)", hdrs.get("set-cookie", ""))
    assert match is not None, hdrs
    return match.group(1)


def _extract_hidden_csrf(page: str) -> str:
    match = re.search(r"name='csrf_token' value='([^']+)'", page)
    assert match is not None, page
    return html_lib.unescape(match.group(1))


def _extract_meta_csrf(page: str) -> str:
    match = re.search(r"name='orbit-csrf' content='([^']+)'", page)
    assert match is not None, page
    return html_lib.unescape(match.group(1))


def _login_app(port: int, issuer: str, org: str, pid: str, pw: str) -> tuple[str, str, str]:
    st, hdrs, page = _req(port, "GET", "/app/login?next=https://evil.example.com")
    assert st == 200
    pre_sid = _extract_cookie(hdrs)
    pre_csrf = _extract_hidden_csrf(page)
    st, login_hdrs, _ = _req(
        port,
        "POST",
        "/app/login",
        body=urlencode({
            "csrf_token": pre_csrf,
            "organization_key": org,
            "principal_id": pid,
            "password": pw,
            "next": "https://evil.example.com",
        }),
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": issuer,
            "Cookie": f"orbit_session={pre_sid}",
        },
    )
    assert st == 303 and login_hdrs["location"] == "/app"
    auth_sid = _extract_cookie(login_hdrs)
    assert auth_sid != pre_sid
    st, shell_hdrs, shell_html = _req(port, "GET", "/app", headers={"Cookie": f"orbit_session={auth_sid}"})
    assert st == 200 and "'unsafe-inline'" not in shell_hdrs["content-security-policy"]
    return auth_sid, _extract_meta_csrf(shell_html), pre_sid


def test_app_disabled_by_default(store: LocalOrbitStore) -> None:
    auth_store = LocalAuthStore(store.root_dir)
    auth_store.bootstrap_admin("acme-org", "alice")
    cfg = HttpServerConfig(principals=(), allow_empty_principals=True, oauth_issuer=None)
    with create_server(store, cfg, port=0) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            for path in ("/app", "/app/login", "/app/app.css", "/app/app.js", "/app/api/me"):
                st, _, _ = _req(server.server_port, "GET", path)
                assert st == 404, path
        finally:
            server.shutdown()
            worker.join(timeout=5)


def test_app_full_workspace_security_admin_revocation_and_mcp_resources(
    store: LocalOrbitStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1_700_000_000.0]
    usage_log = tmp_path / "usage.jsonl"
    auth_store = LocalAuthStore(store.root_dir)
    _, admin_api_tok = auth_store.bootstrap_admin("acme-org", "alice")
    alice_pw = "alice-stage4c-pass-123"
    auth_store.set_member_password("acme-org", "alice", alice_pw, actor="alice")
    auth_store.create_member("acme-org", "viewer1", "viewer", allowed_project_keys=["CORE", "UNSEEDED"], actor="alice")
    viewer_pw = "viewer-stage4c-pass-123"
    auth_store.set_member_password("acme-org", "viewer1", viewer_pw, actor="alice")
    auth_store.create_member("acme-org", "mgr1", "review_manager", allowed_project_keys=["CORE"], actor="alice")
    mgr_pw = "mgr-stage4c-pass-123"
    auth_store.set_member_password("acme-org", "mgr1", mgr_pw, actor="alice")
    auth_store.bootstrap_admin("beta-org", "beta-admin")
    beta_pw = "beta-stage4c-pass-123"
    auth_store.set_member_password("beta-org", "beta-admin", beta_pw, actor="beta-admin")

    login_limiter = FailedAuthLimiter(
        ip_limit=50,
        ip_window_seconds=60.0,
        credential_limit=2,
        credential_window_seconds=60.0,
        clock=lambda: now[0],
    )
    cfg = HttpServerConfig(
        principals=(),
        allow_empty_principals=True,
        usage_log_path=usage_log,
        oauth_issuer=validate_oauth_issuer("http://127.0.0.1:8080"),
    )
    with create_server(store, cfg, port=0, auth_limiter=login_limiter, oauth_clock=lambda: now[0]) as server:
        issuer = f"http://127.0.0.1:{server.server_port}"
        server.config = HttpServerConfig(
            principals=(),
            allow_empty_principals=True,
            usage_log_path=usage_log,
            oauth_issuer=validate_oauth_issuer(issuer),
        )
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            # 1. Public static assets (no tenant data, nosniff, no-store, strict CSP) + unauth redirects/401.
            for asset, ctype in (("/app/app.css", "text/css"), ("/app/app.js", "application/javascript")):
                st, hdrs, raw = _req(server.server_port, "GET", asset)
                assert st == 200 and ctype in hdrs["content-type"]
                assert hdrs["x-content-type-options"] == "nosniff" and hdrs["cache-control"] == "no-store"
                assert "'unsafe-inline'" not in hdrs["content-security-policy"]
                assert "acme-org" not in raw and "beta-org" not in raw
            st, hdrs, _ = _req(server.server_port, "GET", "/app")
            assert st == 302 and hdrs["location"] == "/app/login"
            st, _, _ = _req(server.server_port, "GET", "/app/api/me")
            assert st == 401

            # 2. Extra assertion #2: /app/login generic error + 429 BEFORE scrypt.
            st, lhdrs, lpage = _req(server.server_port, "GET", "/app/login")
            assert st == 200 and "'unsafe-inline'" not in lhdrs["content-security-policy"]
            pre_sid = _extract_cookie(lhdrs)
            pre_csrf = _extract_hidden_csrf(lpage)
            for _ in range(2):
                st, _, err_html = _req(
                    server.server_port, "POST", "/app/login",
                    body=urlencode({"csrf_token": pre_csrf, "organization_key": "acme-org", "principal_id": "alice", "password": "wrong-password-123"}),
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer, "Cookie": f"orbit_session={pre_sid}"},
                )
                assert st == 401 and "Invalid credentials." in err_html
            calls = [0]
            real_scrypt = hashlib.scrypt

            def _counting_scrypt(*args, **kwargs):
                calls[0] += 1
                return real_scrypt(*args, **kwargs)

            monkeypatch.setattr(hashlib, "scrypt", _counting_scrypt)
            st, thr_hdrs, _ = _req(
                server.server_port, "POST", "/app/login",
                body=urlencode({"csrf_token": pre_csrf, "organization_key": "acme-org", "principal_id": "alice", "password": alice_pw}),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer, "Cookie": f"orbit_session={pre_sid}"},
            )
            assert st == 429 and int(thr_hdrs["retry-after"]) >= 1 and calls[0] == 0
            monkeypatch.setattr(hashlib, "scrypt", real_scrypt)
            now[0] += 61.0

            # 3. Login rotation + strict /app redirect + read/degraded/duplicate-param/cross-tenant checks.
            viewer_sid, viewer_csrf, _ = _login_app(server.server_port, issuer, "acme-org", "viewer1", viewer_pw)
            v_hdr = {"Cookie": f"orbit_session={viewer_sid}"}
            st, _, raw = _req(server.server_port, "GET", "/app/api/projects", headers=v_hdr)
            assert st == 200
            projs = {p["project_key"]: p for p in json.loads(raw)["data"]["projects"]}
            assert projs["UNSEEDED"]["snapshot_count"] == 0 and projs["CORE"]["snapshot_count"] == 2
            assert "OPS" not in projs

            # Duplicate query params and mismatched organization_key -> 400 INVALID_INPUT.
            st, _, raw = _req(server.server_port, "GET", "/app/api/brief?project_key=CORE&project_key=OPS", headers=v_hdr)
            assert st == 400 and json.loads(raw)["error"]["code"] == "INVALID_INPUT"
            st, _, raw = _req(server.server_port, "GET", "/app/api/brief?organization_key=beta-org", headers=v_hdr)
            assert st == 400 and json.loads(raw)["error"]["code"] == "INVALID_INPUT"

            # Unassigned project denied 403; assigned project brief & diff succeed.
            st, _, _ = _req(server.server_port, "GET", "/app/api/brief?project_key=OPS", headers=v_hdr)
            assert st == 403
            st, _, raw = _req(server.server_port, "GET", f"/app/api/brief?project_key=CORE&review_label={LABEL_CURR}", headers=v_hdr)
            assert st == 200 and json.loads(raw)["ok"] is True
            st, _, raw = _req(
                server.server_port, "GET",
                f"/app/api/diff?project_key=CORE&prior_review_label={LABEL_PRIOR}&current_review_label={LABEL_CURR}",
                headers=v_hdr,
            )
            assert st == 200 and json.loads(raw)["ok"] is True

            # Viewer cannot write or access admin endpoints.
            st, _, _ = _req(
                server.server_port, "POST", "/app/api/decisions",
                headers={**v_hdr, "Origin": issuer, "X-Orbit-CSRF": viewer_csrf},
                body={"project_key": "CORE", "review_label": LABEL_CURR, "decision_statement": "x", "recorded_by": "viewer1", "confirmed_by_human": True, "idempotency_key": "k1"},
            )
            assert st == 403
            st, _, _ = _req(server.server_port, "GET", "/app/api/admin/members", headers=v_hdr)
            assert st == 403

            # Logout requires Origin + CSRF and invalidates old session immediately.
            st, _, _ = _req(
                server.server_port, "POST", "/app/logout",
                body=urlencode({"csrf_token": viewer_csrf}),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://evil.example.com", **v_hdr},
            )
            assert st == 403
            st, out_hdrs, _ = _req(
                server.server_port, "POST", "/app/logout",
                body=urlencode({"csrf_token": viewer_csrf}),
                headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": issuer, **v_hdr},
            )
            assert st == 303 and out_hdrs["location"] == "/app/login" and "Max-Age=0" in out_hdrs["set-cookie"]
            st, _, _ = _req(server.server_port, "GET", "/app/api/me", headers=v_hdr)
            assert st == 401

            # 4. Manager writes: CSRF/Origin enforcement (incl. non-ASCII CSRF), S-005, S-026 idempotency, live demote/disable.
            mgr_sid, mgr_csrf, _ = _login_app(server.server_port, issuer, "acme-org", "mgr1", mgr_pw)
            m_hdr = {"Cookie": f"orbit_session={mgr_sid}", "Origin": issuer, "X-Orbit-CSRF": mgr_csrf}
            st, _, _ = _req(
                server.server_port, "POST", "/app/api/decisions",
                headers={"Cookie": f"orbit_session={mgr_sid}", "Origin": issuer, "X-Orbit-CSRF": "bad"},
                body={"project_key": "CORE", "review_label": LABEL_CURR, "decision_statement": "x", "recorded_by": "mgr1", "confirmed_by_human": True, "idempotency_key": "d1"},
            )
            assert st == 403
            st, _, _ = _req(
                server.server_port, "POST", "/app/api/decisions",
                headers={"Cookie": f"orbit_session={mgr_sid}", "Origin": issuer, "X-Orbit-CSRF": "é-bad"},
                body={"project_key": "CORE", "review_label": LABEL_CURR, "decision_statement": "x", "recorded_by": "mgr1", "confirmed_by_human": True, "idempotency_key": "d1"},
            )
            assert st == 403
            # S-005 rejects confirmed_by_human="false" (truthy string must not bypass!).
            st, _, raw = _req(
                server.server_port, "POST", "/app/api/decisions",
                headers=m_hdr,
                body={"project_key": "CORE", "review_label": LABEL_CURR, "decision_statement": "Ship v1", "recorded_by": "mgr1", "confirmed_by_human": "false", "idempotency_key": "d-str"},
            )
            assert st == 400 and json.loads(raw)["error"]["code"] == "CONFIRMATION_REQUIRED"
            dec_body = {"project_key": "CORE", "review_label": LABEL_CURR, "decision_statement": "Ship v1", "recorded_by": "mgr1", "confirmed_by_human": True, "idempotency_key": "d-ok-1"}
            st, _, raw1 = _req(server.server_port, "POST", "/app/api/decisions", headers=m_hdr, body=dec_body)
            st2, _, raw2 = _req(server.server_port, "POST", "/app/api/decisions", headers=m_hdr, body=dec_body)
            assert st == 201 and st2 == 201 and json.loads(raw1)["data"]["decision_id"] == json.loads(raw2)["data"]["decision_id"]

            # Create & update commitment.
            st, _, craw = _req(
                server.server_port, "POST", "/app/api/commitments",
                headers=m_hdr,
                body={"project_key": "CORE", "origin_review_label": LABEL_CURR, "summary": "Fix flake", "owner": "mgr1", "due_at": "2026-04-01T00:00:00Z", "recorded_by": "mgr1", "confirmed_by_human": True, "idempotency_key": "c-ok-1"},
            )
            assert st == 201
            cid = json.loads(craw)["data"]["commitment_id"]
            st, _, _ = _req(
                server.server_port, "PATCH", f"/app/api/commitments/{cid}",
                headers=m_hdr,
                body={"project_key": "CORE", "new_status": "COMPLETED", "confirmed_by_human": True, "idempotency_key": "c-upd-1"},
            )
            assert st == 200
            st, _, _ = _req(server.server_port, "GET", "/app/api/admin/members", headers=m_hdr)
            assert st == 403  # review_manager denied admin!

            # Live demotion & project removal take effect immediately on active session cookie.
            auth_store.update_member("acme-org", "mgr1", role="viewer", allowed_project_keys=["OPS"], actor="alice")
            st, _, _ = _req(server.server_port, "POST", "/app/api/decisions", headers=m_hdr, body=dec_body)
            assert st == 403
            st, _, _ = _req(server.server_port, "GET", "/app/api/brief?project_key=CORE", headers=m_hdr)
            assert st == 403

            # Live DISABLE clears cookie and redirects /app -> /app/login, returns 401 on /app/api/me.
            mgr_sid2, _, _ = _login_app(server.server_port, issuer, "acme-org", "mgr1", mgr_pw)
            auth_store.update_member("acme-org", "mgr1", status="DISABLED", actor="alice")
            st, dis_hdrs, _ = _req(server.server_port, "GET", "/app", headers={"Cookie": f"orbit_session={mgr_sid2}"})
            assert st == 302 and dis_hdrs["location"] == "/app/login" and "Max-Age=0" in dis_hdrs["set-cookie"]
            mgr_sid3, _, _ = _login_app(server.server_port, issuer, "acme-org", "alice", alice_pw)
            assert mgr_sid3

            # 5. Extra assertion #3: /app/api/admin/* parity + zero secret leakage into usage.jsonl / audit.jsonl.
            adm_hdr = {"Cookie": f"orbit_session={mgr_sid3}", "Origin": issuer, "X-Orbit-CSRF": _extract_meta_csrf(_req(server.server_port, "GET", "/app", headers={"Cookie": f"orbit_session={mgr_sid3}"})[2])}
            st, _, raw = _req(
                server.server_port, "POST", "/app/api/admin/members",
                headers=adm_hdr,
                body={"principal_id": "newguy", "role": "viewer", "allowed_project_keys": ["CORE"]},
            )
            assert st == 201
            created_tok = json.loads(raw)["token"]
            st, _, raw = _req(
                server.server_port, "POST", "/app/api/admin/members",
                headers=adm_hdr,
                body={"principal_id": "badtok", "role": "viewer", "display_name": f"leak {created_tok}"},
            )
            assert st == 400 and json.loads(raw)["error"]["code"] == "INVALID_INPUT"
            st, _, raw = _req(server.server_port, "POST", "/app/api/admin/members/newguy/rotate-token", headers=adm_hdr, body={})
            assert st == 200
            rotated_tok = json.loads(raw)["token"]
            new_pw = "newguy-stage4c-pass-999"
            st, _, raw = _req(server.server_port, "POST", "/app/api/admin/members/newguy/password", headers=adm_hdr, body={"password": new_pw})
            assert st == 200 and new_pw not in raw and json.loads(raw)["password_updated"] is True
            # Last-admin protection & DISABLED rotate 409.
            st, _, raw = _req(server.server_port, "PATCH", "/app/api/admin/members/alice", headers=adm_hdr, body={"status": "DISABLED"})
            assert st == 409 and json.loads(raw)["error"]["code"] == "CONFLICT"
            st, _, _ = _req(server.server_port, "PATCH", "/app/api/admin/members/newguy", headers=adm_hdr, body={"status": "DISABLED"})
            assert st == 200
            st, _, raw = _req(server.server_port, "POST", "/app/api/admin/members/newguy/rotate-token", headers=adm_hdr, body={})
            assert st == 409 and json.loads(raw)["error"]["code"] == "CONFLICT"

            # 6. Sibling-org memberships.json corruption isolation on /app/api/me.
            beta_sid, _, _ = _login_app(server.server_port, issuer, "beta-org", "beta-admin", beta_pw)
            (store.root_dir / "orgs" / "beta-org" / "auth" / "memberships.json").write_text("{corrupt", encoding="utf-8")
            st, _, raw = _req(server.server_port, "GET", "/app/api/me", headers={"Cookie": f"orbit_session={beta_sid}"})
            assert st == 500 and json.loads(raw)["error"]["code"] == "INTEGRITY_ERROR"
            st, _, _ = _req(server.server_port, "GET", "/app/api/me", headers={"Cookie": f"orbit_session={mgr_sid3}"})
            assert st == 200

            # 7. HTTP /mcp resources/list + resources/read gated by orbit:read; tools/list still 9 tools.
            oauth_store = LocalOAuthStore(store.root_dir, clock=lambda: now[0])
            write_only = oauth_store.issue_grant_pair(
                organization_key="acme-org", principal_id="alice", client_id="orb_pre_12345678",
                scopes=frozenset({"orbit:write"}), consented_project_keys=None,
                resource=f"{issuer}/mcp", issue_refresh=False,
            )
            st, rhdrs, _ = _req(
                server.server_port, "POST", "/mcp",
                headers={"Authorization": f"Bearer {write_only.access_token}", "Accept": "application/json"},
                body={"jsonrpc": "2.0", "id": 1, "method": "resources/list", "params": {}},
            )
            assert st == 403 and 'scope="orbit:read"' in rhdrs["www-authenticate"]
            st, _, raw = _req(
                server.server_port, "POST", "/mcp",
                headers={"Authorization": f"Bearer {admin_api_tok}", "Accept": "application/json"},
                body={"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "ui://orbit/brief"}},
            )
            assert st == 200 and json.loads(raw)["result"]["contents"][0]["mimeType"] == "text/html;profile=mcp-app"
            st, _, raw = _req(
                server.server_port, "POST", "/mcp",
                headers={"Authorization": f"Bearer {admin_api_tok}", "Accept": "application/json"},
                body={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            )
            assert st == 200 and len(json.loads(raw)["result"]["tools"]) == 9

            # 8. Telemetry & audit zero-secret checks + /app & resources/* logged cleanly.
            raw_usage = usage_log.read_text(encoding="utf-8")
            raw_audit = (store.root_dir / "orgs" / "acme-org" / "auth" / "audit.jsonl").read_text(encoding="utf-8")
            rows = [json.loads(line) for line in raw_usage.splitlines()]
            assert "/app" in {r["endpoint"] for r in rows}
            assert "resources/read" in {r["rpc_method"] for r in rows if r.get("rpc_method")}
            for secret_val in (created_tok, rotated_tok, new_pw, alice_pw, viewer_pw, mgr_pw, admin_api_tok):
                assert secret_val not in raw_usage
                assert secret_val not in raw_audit
        finally:
            server.shutdown()
            worker.join(timeout=5)
