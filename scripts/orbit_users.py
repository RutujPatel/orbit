#!/usr/bin/env python3
"""Out-of-band CLI for managing ORBIT V0 durable org memberships and tokens (S-020)."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from typing import Any

from shadow_orbit.v0_auth import (
    _UNSET,
    DEFAULT_AUDIT_LIMIT,
    MAX_AUDIT_LIMIT,
    VALID_MEMBER_STATUSES,
    VALID_ROLES,
    AuthStoreError,
    LocalAuthStore,
)
from shadow_orbit.v0_oauth import LocalOAuthStore, OAuthProtocolError


def _parse_projects_arg(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orbit_users",
        description="Manage ORBIT V0 org-scoped memberships, roles, project grants, and tokens.",
    )
    parser.add_argument(
        "--store-dir",
        default=os.environ.get("ORBIT_STORE_DIR"),
        help="Path to LocalOrbitStore root directory (or set ORBIT_STORE_DIR).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    boot = sub.add_parser("bootstrap-admin", help="Create the initial org_admin (no public signup).")
    boot.add_argument("--org", required=True)
    boot.add_argument("--principal-id", required=True)
    scope = boot.add_mutually_exclusive_group()
    scope.add_argument("--projects", help="Comma-separated project keys (empty string = zero projects).")
    scope.add_argument("--all-projects", action="store_true", help="Grant ALL_IN_ORG access.")
    boot.add_argument("--display-name")
    boot.add_argument("--actor", default="cli:bootstrap")

    lst = sub.add_parser("list", help="List org members (zero hashes or tokens).")
    lst.add_argument("--org", required=True)

    add = sub.add_parser("add", help="Add a member and print their initial token once.")
    add.add_argument("--org", required=True)
    add.add_argument("--principal-id", required=True)
    add.add_argument("--role", required=True, choices=sorted(VALID_ROLES))
    scope_add = add.add_mutually_exclusive_group()
    scope_add.add_argument("--projects", help="Comma-separated project keys (empty string = zero projects).")
    scope_add.add_argument("--all-projects", action="store_true", help="Grant ALL_IN_ORG access.")
    add.add_argument("--display-name")
    add.add_argument("--actor", default="cli:operator")

    upd = sub.add_parser("update", help="Update role, project scope, status, or display name.")
    upd.add_argument("--org", required=True)
    upd.add_argument("--principal-id", required=True)
    upd.add_argument("--role", choices=sorted(VALID_ROLES))
    scope_upd = upd.add_mutually_exclusive_group()
    scope_upd.add_argument("--projects", help="Comma-separated project keys (empty string = zero projects).")
    scope_upd.add_argument("--all-projects", action="store_true", help="Switch to ALL_IN_ORG access.")
    upd.add_argument("--status", choices=sorted(VALID_MEMBER_STATUSES))
    upd.add_argument("--display-name")
    upd.add_argument("--actor", default="cli:operator")
    upd.add_argument("--allow-last-admin-override", action="store_true")

    rot = sub.add_parser("rotate-token", help="Revoke prior tokens and print a fresh token once.")
    rot.add_argument("--org", required=True)
    rot.add_argument("--principal-id", required=True)
    rot.add_argument("--actor", default="cli:operator")

    dis = sub.add_parser("disable", help="Disable a member immediately (history preserved).")
    dis.add_argument("--org", required=True)
    dis.add_argument("--principal-id", required=True)
    dis.add_argument("--actor", default="cli:operator")
    dis.add_argument("--allow-last-admin-override", action="store_true")

    ena = sub.add_parser("enable", help="Re-enable a disabled member.")
    ena.add_argument("--org", required=True)
    ena.add_argument("--principal-id", required=True)
    ena.add_argument("--actor", default="cli:operator")

    aud = sub.add_parser("audit", help="Read bounded newest-first auth audit log.")
    aud.add_argument("--org", required=True)
    aud.add_argument("--limit", type=int, default=DEFAULT_AUDIT_LIMIT)
    aud.add_argument("--offset", type=int, default=0)

    pw = sub.add_parser(
        "set-password",
        help="Set or reset a member's browser login password (no --password argv flag).",
    )
    pw.add_argument("--org", required=True)
    pw.add_argument("--principal-id", required=True)
    pw.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from stdin instead of prompting via getpass.",
    )
    pw.add_argument("--actor", default="cli:operator")

    reg = sub.add_parser(
        "register-client",
        help="Register a pre-approved public OAuth client (exempt from DCR cap).",
    )
    reg.add_argument("--client-name", required=True)
    reg.add_argument("--redirect-uri", action="append", required=True)
    reg.add_argument("--client-id")

    rev = sub.add_parser(
        "revoke-grants",
        help="Revoke all active OAuth grant families for a member immediately.",
    )
    rev.add_argument("--org", required=True)
    rev.add_argument("--principal-id", required=True)
    rev.add_argument("--actor", default="cli:operator")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.store_dir:
        parser.error("--store-dir or ORBIT_STORE_DIR is required.")

    try:
        store = LocalAuthStore(args.store_dir)
        cmd = args.command
        if cmd == "bootstrap-admin":
            projects = None if args.all_projects or args.projects is None else _parse_projects_arg(args.projects)
            member, token = store.bootstrap_admin(
                args.org,
                args.principal_id,
                allowed_project_keys=projects,
                display_name=args.display_name,
                actor=args.actor,
            )
            _emit({"member": member.to_public_dict(), "token": token})
        elif cmd == "list":
            members = store.list_members(args.org)
            _emit({"organization_key": args.org, "members": [m.to_public_dict() for m in members]})
        elif cmd == "add":
            projects = None if args.all_projects or args.projects is None else _parse_projects_arg(args.projects)
            member, token = store.create_member(
                args.org,
                args.principal_id,
                args.role,
                allowed_project_keys=projects,
                display_name=args.display_name,
                actor=args.actor,
            )
            _emit({"member": member.to_public_dict(), "token": token})
        elif cmd == "update":
            projects: Any = _UNSET
            if args.all_projects:
                projects = None
            elif args.projects is not None:
                projects = _parse_projects_arg(args.projects)
            member, changes = store.update_member(
                args.org,
                args.principal_id,
                role=args.role if args.role is not None else _UNSET,
                allowed_project_keys=projects,
                status=args.status if args.status is not None else _UNSET,
                display_name=args.display_name if args.display_name is not None else _UNSET,
                actor=args.actor,
                allow_last_admin_override=args.allow_last_admin_override,
            )
            _emit({"member": member.to_public_dict(), "changes": changes})
        elif cmd == "rotate-token":
            member, token = store.rotate_token(args.org, args.principal_id, actor=args.actor)
            _emit({"member": member.to_public_dict(), "token": token})
        elif cmd == "disable":
            member, changes = store.update_member(
                args.org,
                args.principal_id,
                status="DISABLED",
                actor=args.actor,
                allow_last_admin_override=args.allow_last_admin_override,
            )
            _emit({"member": member.to_public_dict(), "changes": changes})
        elif cmd == "enable":
            member, changes = store.update_member(
                args.org,
                args.principal_id,
                status="ACTIVE",
                actor=args.actor,
            )
            _emit({"member": member.to_public_dict(), "changes": changes})
        elif cmd == "audit":
            if args.limit < 1 or args.limit > MAX_AUDIT_LIMIT:
                sys.stderr.write(f"Error: --limit must be between 1 and {MAX_AUDIT_LIMIT}.\n")
                return 2
            _emit(store.list_audit(args.org, limit=args.limit, offset=args.offset))
        elif cmd == "set-password":
            if args.password_stdin:
                raw_pw = sys.stdin.read()
                if raw_pw.endswith("\r\n"):
                    raw_pw = raw_pw[:-2]
                elif raw_pw.endswith("\n"):
                    raw_pw = raw_pw[:-1]
            else:
                raw_pw = getpass.getpass("New password: ")
                confirm_pw = getpass.getpass("Confirm password: ")
                if raw_pw != confirm_pw:
                    sys.stderr.write("Error: Passwords do not match.\n")
                    return 2
            oauth_store = LocalOAuthStore(args.store_dir)
            member = store.set_member_password(args.org, args.principal_id, raw_pw, actor=args.actor)
            revoked = oauth_store.revoke_member_grants(args.org, args.principal_id)
            _emit({
                "member": member.to_public_dict(),
                "password_updated": True,
                "revoked_grant_families": revoked,
            })
        elif cmd == "register-client":
            oauth_store = LocalOAuthStore(args.store_dir)
            client = oauth_store.register_pre_registered_client(
                args.client_name,
                list(args.redirect_uri),
                client_id=args.client_id,
            )
            _emit({"client": client.to_registration_dict(), "pre_registered": True})
        elif cmd == "revoke-grants":
            oauth_store = LocalOAuthStore(args.store_dir)
            revoked = oauth_store.revoke_member_grants(args.org, args.principal_id)
            _emit({
                "organization_key": args.org,
                "principal_id": args.principal_id,
                "actor": args.actor,
                "revoked_grant_families": revoked,
            })
        else:
            parser.error(f"Unknown command: {cmd}")
    except (AuthStoreError, OAuthProtocolError, OSError, ValueError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
