"""Validate live source credentials or collect a read-only ORBIT review."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys


if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shadow_orbit.jira_export import JiraExportConfig
from shadow_orbit.v0_github_client import GitHubApiConfig, GitHubRestClient, normalize_repositories
from shadow_orbit.v0_jira_client import JiraCloudClient, JiraCloudConfig
from shadow_orbit.v0_source_http import SourceRequestError
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_sync import SyncReviewConfig, sync_v0_review


class _SyncArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid sync arguments. Use --help. Credentials belong in environment variables.\n")


def _read_mapping(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not all(isinstance(value, str) for value in data.values()):
        raise ValueError("Mappings must be JSON objects with string values.")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = _SyncArgumentParser(description=__doc__)
    parser.add_argument("--site-key", required=True, help="Jira Cloud subdomain.")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--repository", help="Single GitHub repository (legacy form).")
    scope.add_argument("--github-repo", action="append", help="GitHub owner/name. Repeat for multiple repositories.")
    parser.add_argument("--validate-only", action="store_true",
                        help="Check configured source access without fetching review data.")
    parser.add_argument("--store-dir", type=Path, default=os.environ.get("ORBIT_STORE_DIR"))
    parser.add_argument("--organization-key")
    parser.add_argument("--organization-name")
    parser.add_argument("--team-key")
    parser.add_argument("--team-name")
    parser.add_argument("--project-key")
    parser.add_argument("--project-name")
    parser.add_argument("--review-label")
    parser.add_argument("--starts-at", help="Inclusive review-window start (aware ISO 8601).")
    parser.add_argument("--ends-at-exclusive", help="Exclusive review-window end (aware ISO 8601).")
    parser.add_argument("--timezone", default="UTC", help="Timezone used for Jira due dates.")
    parser.add_argument("--status-map", type=Path, help="JSON file mapping Jira status names to ORBIT categories.")
    parser.add_argument("--priority-map", type=Path, help="JSON file mapping Jira priority names to ORBIT bands.")
    parser.add_argument("--prior-review-label")
    parser.add_argument("--include-pr-body-mentions", action="store_true")
    parser.add_argument("--save-fixtures-dir", type=Path, help="Optionally keep the validated fixture JSON.")
    args = parser.parse_args(argv)
    if not args.validate_only:
        required = ("store_dir", "organization_key", "project_key", "review_label", "starts_at", "ends_at_exclusive")
        missing = ["--" + option.replace("_", "-") for option in required if not getattr(args, option)]
        if missing:
            print("Missing sync arguments: " + ", ".join(missing), file=sys.stderr)
            return 2

    try:
        jira = JiraCloudConfig(args.site_key, os.environ.get("ORBIT_JIRA_EMAIL", ""),
                               os.environ.get("ORBIT_JIRA_API_TOKEN", ""))
        token = os.environ.get("ORBIT_GITHUB_TOKEN", "")
        repos = normalize_repositories(
            [args.repository] if args.repository is not None else args.github_repo or (),
            credentials=(jira.api_token, token),
        )
        github = GitHubApiConfig(token) if repos else None
        if args.validate_only:
            JiraCloudClient(jira).validate_credentials()
            if github is not None:
                client = GitHubRestClient(github)
                for repo in repos:
                    client.validate_credentials(repo)
            summary = {"jira": "authenticated", "github": "authenticated" if github is not None else "not_requested"}
            if args.github_repo:
                summary["github_repositories"] = list(repos)
        else:
            export = JiraExportConfig(
                organization_key=args.organization_key, organization_name=args.organization_name or args.organization_key,
                team_key=args.team_key or args.project_key, team_name=args.team_name or args.project_key,
                site_key=args.site_key, project_key=args.project_key, project_name=args.project_name or args.project_key,
                review_label=args.review_label, starts_at=args.starts_at, ends_at_exclusive=args.ends_at_exclusive,
                review_cutoff_at=args.starts_at, timezone=args.timezone,
                explicit_status_mapping=_read_mapping(args.status_map) if args.status_map else None,
                priority_mapping=_read_mapping(args.priority_map),
            )
            config = SyncReviewConfig(
                jira=jira, jira_export=export, github=github, github_repositories=repos,
                prior_review_label=args.prior_review_label, include_pr_body_mentions=args.include_pr_body_mentions,
                save_fixtures_dir=args.save_fixtures_dir,
            )
            result = sync_v0_review(config, store=LocalOrbitStore(args.store_dir))
            summary = {key: result[key] for key in ("organization_key", "project_key", "review_label",
                                                     "track_a_finding_count", "track_b_finding_count",
                                                     "github_repositories", "github_repository_stats")}
            summary["source_coverage"] = {
                key: result["projection"]["source_coverage"][key]
                for key in ("jira_status", "github_status", "source_cutoff_at")
            }
    except SourceRequestError as exc:
        print(f"Source validation or collection failed. {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("ORBIT sync failed. Check source configuration, credentials, mappings and review window.", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
