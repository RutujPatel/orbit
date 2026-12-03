"""CLI entrypoint for loading V0 review snapshots into LocalOrbitStore."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any


def _ensure_src_on_path() -> None:
    try:
        import shadow_orbit  # noqa: F401
    except ImportError:
        repo_src = Path(__file__).resolve().parents[1] / "src"
        if repo_src.is_dir() and str(repo_src) not in sys.path:
            sys.path.insert(0, str(repo_src))


_ensure_src_on_path()

from shadow_orbit.v0_ingest import ingest_v0_snapshot  # noqa: E402
from shadow_orbit.v0_review import VALID_SOURCE_COVERAGE_STATUSES  # noqa: E402
from shadow_orbit.v0_store import LocalOrbitStore, OrbitStoreError  # noqa: E402


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="load_v0_snapshot",
        description="Load a Jira (+ optional GitHub/prior) fixture snapshot into LocalOrbitStore.",
    )
    parser.add_argument(
        "--store-dir",
        default=None,
        help="Path to LocalOrbitStore root directory (overrides ORBIT_STORE_DIR).",
    )
    parser.add_argument(
        "--jira-fixture",
        required=True,
        help="Path to the current-period Jira fixture JSON file.",
    )
    parser.add_argument(
        "--github-fixture",
        default=None,
        help="Optional path to the current-period GitHub fixture JSON file.",
    )
    parser.add_argument(
        "--prior-jira-fixture",
        default=None,
        help="Optional path to the prior-period Jira fixture JSON file.",
    )
    parser.add_argument(
        "--prior-review-label",
        default=None,
        help="Optional prior review label for continuity carry-forward.",
    )
    parser.add_argument(
        "--jira-status",
        choices=sorted(VALID_SOURCE_COVERAGE_STATUSES),
        default=None,
        help="Explicit Jira source coverage status override.",
    )
    parser.add_argument(
        "--github-status",
        choices=sorted(VALID_SOURCE_COVERAGE_STATUSES),
        default=None,
        help="Explicit GitHub source coverage status override.",
    )
    parser.add_argument(
        "--mention-prefixes",
        default=None,
        help="Comma-separated uppercase project prefixes for GitHub mention matching (e.g. GG,MAHOUT).",
    )
    parser.add_argument(
        "--include-pr-body-mentions",
        action="store_true",
        help="Opt in to scanning noise-filtered PR bodies for Jira mentions.",
    )
    parser.add_argument(
        "--out-of-band-note",
        default=None,
        help="Optional out-of-band coverage disclosure note.",
    )
    parser.add_argument(
        "--no-attach-raw-fixtures",
        action="store_true",
        help="Do not attach raw fixture JSON blobs inside the stored snapshot.",
    )
    parser.add_argument(
        "--print-markdown",
        action="store_true",
        help="Print the rendered Markdown manager brief to stdout instead of the JSON summary.",
    )
    parser.add_argument(
        "--output-markdown",
        default=None,
        help="Optional output file path to write the rendered Markdown manager brief.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    store_dir = args.store_dir or os.environ.get("ORBIT_STORE_DIR")
    if not store_dir:
        sys.stderr.write(
            "Error: --store-dir or ORBIT_STORE_DIR environment variable is required.\n"
        )
        return 2

    prefixes: list[str] | None = None
    if args.mention_prefixes is not None:
        prefixes = [p.strip() for p in args.mention_prefixes.split(",") if p.strip()]
        if not prefixes:
            sys.stderr.write(
                "Error: --mention-prefixes must contain at least one non-empty prefix.\n"
            )
            return 2

    try:
        store = LocalOrbitStore(store_dir)
        result = ingest_v0_snapshot(
            store=store,
            jira_fixture_path=args.jira_fixture,
            github_fixture_path=args.github_fixture,
            prior_jira_fixture_path=args.prior_jira_fixture,
            prior_review_label=args.prior_review_label,
            jira_status=args.jira_status,
            github_status=args.github_status,
            mention_prefixes=prefixes,
            out_of_band_note=args.out_of_band_note,
            attach_raw_fixtures=not args.no_attach_raw_fixtures,
            include_pr_body_mentions=args.include_pr_body_mentions,
        )
        if args.output_markdown:
            out_path = Path(args.output_markdown)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(result["markdown"], encoding="utf-8")
    except (OrbitStoreError, OSError, ValueError, FileNotFoundError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        return 1

    if args.print_markdown:
        sys.stdout.write(result["markdown"])
    else:
        summary: dict[str, Any] = {
            "organization_key": result["organization_key"],
            "project_key": result["project_key"],
            "review_label": result["review_label"],
            "content_sha256": result["content_sha256"],
            "track_a_finding_count": result["track_a_finding_count"],
            "track_b_finding_count": result["track_b_finding_count"],
            "open_commitment_count": result["open_commitment_count"],
            "limitation_condition_count": result["limitation_condition_count"],
        }
        sys.stdout.write(json.dumps(summary, sort_keys=True, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
