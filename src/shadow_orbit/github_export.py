"""Project saved GitHub REST data into a bounded, offline review fixture."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sys
from typing import Any

from shadow_orbit.github_validation import CONTRACT_VERSION
from shadow_orbit.validation import parse_aware_datetime
from shadow_orbit.v0_source_links import github_source_url
from shadow_orbit.v0_store import validate_tenant_identifier


_REPOSITORY = re.compile(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+")
_REVIEW_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"})


def _repository(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not _REPOSITORY.fullmatch(value)
        or value.split("/")[1] in {".", ".."}
    ):
        raise ValueError("Expected a GitHub repository in owner/name form.")
    return value.lower()


def _instant(value: Any, field: str) -> datetime:
    return parse_aware_datetime(value, field).astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


@dataclass(frozen=True, slots=True)
class GitHubExportConfig:
    source_instance_id: str
    repository: str
    source_cutoff_at: str
    exported_at: str | None = None
    organization_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source_instance_id, str) or not self.source_instance_id.strip():
            raise ValueError("source_instance_id must be a non-empty string.")
        object.__setattr__(self, "repository", _repository(self.repository))
        if self.organization_key is not None:
            validate_tenant_identifier(self.organization_key, "organization_key")
        cutoff = _instant(self.source_cutoff_at, "source_cutoff_at")
        if self.exported_at is not None:
            captured = _instant(self.exported_at, "exported_at")
            if captured < cutoff:
                raise ValueError("exported_at must not precede source_cutoff_at.")
            object.__setattr__(self, "exported_at", _iso(captured))
        object.__setattr__(self, "source_cutoff_at", _iso(cutoff))


@dataclass(frozen=True, slots=True)
class GitHubExportReport:
    raw_pr_count: int
    accepted_pr_count: int
    post_cutoff_excluded_pr_ids: tuple[str, ...]
    post_cutoff_state_reconstructed_count: int
    post_cutoff_excluded_commit_count: int
    post_cutoff_excluded_review_count: int
    incomplete_review_pr_ids: tuple[str, ...]
    bot_author_pr_ids: tuple[str, ...]
    scope_complete: bool
    reviews_complete: bool
    source_total_count: int | None
    warnings: tuple[str, ...]


def _object(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _optional_time(value: Any, field: str) -> datetime | None:
    return _instant(value, field) if value is not None else None


def _complete(metadata: Mapping[str, Any], count: int, *, default: bool = False) -> bool:
    """Require affirmative enumeration, and respect explicit negative evidence."""
    for key in ("is_partial", "has_next_page", "has_more", "truncated", "is_truncated", "incomplete_results"):
        if key in metadata and metadata[key] is not False:
            return False
    for key in ("is_complete", "is_last", "isLast"):
        if key in metadata and metadata[key] is not True:
            return False
    if any(metadata.get(key) for key in (
        "next", "next_page", "next_page_token", "nextPageToken", "next_cursor", "next_link",
        "error", "errors", "error_messages", "errorMessages",
    )):
        return False
    offset = metadata.get("startAt", metadata.get("offset", 0))
    if type(offset) is not int or offset != 0:
        return False
    if "total_count" in metadata:
        total = metadata["total_count"]
        if type(total) is not int or total < 0 or total > count:
            return False
    return default or any(key in metadata for key in (
        "total_count", "has_next_page", "is_partial", "is_complete", "is_last", "isLast",
    ))


def _pr_key(raw: Mapping[str, Any], fallback: str) -> tuple[str, int]:
    base = _object(_object(raw.get("base")).get("repo"))
    repo = _repository(base["full_name"]) if "full_name" in base else fallback
    number = raw.get("number")
    if type(number) is not int or number < 1:
        raise ValueError("Invalid pull request number.")
    return repo, number


def _project_pr(
    raw: Mapping[str, Any], number: int, cutoff: datetime, created: datetime
) -> tuple[dict[str, Any], bool, bool]:
    """Use dated terminal events and omit mutable fields from late observations."""
    dates: dict[str, datetime | None] = {}
    valid_dates = True
    for name in ("updated_at", "merged_at", "closed_at"):
        try:
            stamp = _optional_time(raw.get(name), name)
            if stamp is not None and stamp < created:
                raise ValueError("Timestamp precedes pull request creation.")
        except ValueError:
            stamp = None
            valid_dates = False
        dates[name] = stamp

    updated, merged, closed = (dates[name] for name in ("updated_at", "merged_at", "closed_at"))
    raw_state = raw.get("state")
    historical_metadata = (
        valid_dates and updated is not None and updated <= cutoff
        and all(stamp is None or stamp <= cutoff for stamp in (merged, closed))
    )
    reconstructed = False
    state = "unknown"
    if valid_dates and isinstance(raw_state, str) and raw_state in {"open", "closed", "merged"}:
        if merged is not None and merged <= cutoff:
            state = "merged"
        elif closed is not None and closed <= cutoff and merged is None and raw_state == "closed":
            state = "closed" if raw.get("merged") is not True else "unknown"
        elif (merged is not None and merged > cutoff) or (closed is not None and closed > cutoff):
            has_unknown_merge_time = (raw_state == "merged" or raw.get("merged") is True) and merged is None
            if not has_unknown_merge_time and (closed is None or closed > cutoff):
                state = "open"
                reconstructed = True
        elif raw_state == "open" and historical_metadata:
            state = "open"

    title = _text(raw.get("title")) if historical_metadata else None
    pr = {
        "number": number,
        "title": title or f"Pull request #{number}",
        "state": state,
        "created_at": _iso(created),
        "updated_at": _iso(max(
            [created] + [stamp for stamp in dates.values() if stamp is not None and stamp <= cutoff]
        )),
        "merged_at": _iso(merged if state == "merged" else None),
        "closed_at": _iso(closed if state in {"merged", "closed"} and closed is not None and closed <= cutoff else None),
    }
    author = _text(_object(raw.get("user")).get("login"))
    if author is not None:
        pr["author_login"] = author
    if historical_metadata:
        if isinstance(raw.get("body"), str):
            pr["body"] = raw["body"]
        for side, branch, sha in (
            ("head", "source_branch", "head_commit_sha"),
            ("base", "target_branch", "base_commit_sha"),
        ):
            ref = _object(raw.get(side))
            for raw_key, fixture_key in (("ref", branch), ("sha", sha)):
                if (value := _text(ref.get(raw_key))) is not None:
                    pr[fixture_key] = value
        head_name = _object(_object(raw.get("head")).get("repo")).get("full_name")
        if head_name is not None:
            try:
                pr["head_repository_id"] = _repository(head_name)
            except ValueError:
                pass
    return pr, reconstructed, historical_metadata and title is not None


def _child_rows(
    raw: Mapping[str, Any],
    maps: Mapping[str, Any],
    repo: str,
    number: int,
    name: str,
    single_repo: bool,
) -> tuple[list[Any], bool]:
    entries = raw.get(name)
    mapped = _object(maps.get(f"{name}_by_pr"))
    keys: tuple[str | int, ...] = (f"{repo}/{number}",)
    if single_repo:
        keys += (str(number), number)
    for key in keys:
        if key in mapped:
            entries = mapped[key]
            break
    if isinstance(entries, list):
        return entries, True
    if isinstance(entries, Mapping):
        rows = entries.get(name, entries.get("items"))
        if isinstance(rows, list):
            return rows, _complete(entries, len(rows), default=True)
    return [], False


def _commit(raw: Mapping[str, Any], repo: str) -> tuple[datetime, dict[str, Any]]:
    details = _object(raw.get("commit"))
    sha = _text(raw.get("sha"))
    message = details.get("message")
    if not sha or not isinstance(message, str):
        raise ValueError("Invalid commit identity or message.")
    at = _instant(_object(details.get("committer")).get("date"), "commit.committed_at")
    row: dict[str, Any] = {"sha": sha, "message": message, "committed_at": _iso(at)}
    if source_url := github_source_url(raw.get("html_url"), repo, "github_commit", sha):
        row["source_url"] = source_url
    if (author := _text(_object(raw.get("author")).get("login"))) is not None:
        row["author_login"] = author
    return at, row


def _review(raw: Mapping[str, Any], repo: str, number: int) -> tuple[datetime, dict[str, Any]]:
    identity = raw.get("id")
    state = raw.get("state")
    if not (type(identity) is int and identity > 0 or _text(identity)):
        raise ValueError("Invalid review identity.")
    if not isinstance(state, str) or state.upper() not in _REVIEW_STATES:
        raise ValueError("Invalid review state.")
    at = _instant(raw.get("submitted_at"), "review.submitted_at")
    row: dict[str, Any] = {"review_id": str(identity), "state": state.upper(), "submitted_at": _iso(at)}
    if source_url := github_source_url(raw.get("html_url"), repo, "github_review", str(identity), pr_number=number):
        row["source_url"] = source_url
    if (login := _text(_object(raw.get("user")).get("login"))) is not None:
        row["reviewer_login"] = login
    return at, row


def _dated_children(
    rows: list[Any],
    complete: bool,
    project: Callable[[Mapping[str, Any]], tuple[datetime, dict[str, Any]]],
    identity_key: str,
    cutoff: datetime,
    *,
    late_review_capture: bool = False,
    earliest: datetime | None = None,
) -> tuple[dict[str, dict[str, Any]], bool, list[str]]:
    accepted: dict[str, dict[str, Any]] = {}
    duplicates: set[str] = set()
    excluded: list[str] = []
    for raw in rows:
        try:
            at, row = project(_object(raw))
        except ValueError:
            complete = False
            continue
        identity = row[identity_key]
        if at > cutoff:
            excluded.append(identity)
            continue
        if earliest is not None and at < earliest:
            complete = False
            continue
        # A current dismissal does not supply its own historical timestamp.
        if late_review_capture and row.get("state") == "DISMISSED":
            complete = False
            continue
        if identity in accepted:
            duplicates.add(identity)
        else:
            accepted[identity] = row
    for identity in duplicates:
        del accepted[identity]
    return accepted, complete and not duplicates, excluded


def export_github_rest_with_report(
    raw_payload: Mapping[str, Any] | list[Any],
    config: GitHubExportConfig,
) -> tuple[dict[str, Any], GitHubExportReport]:
    """Convert an operator-supplied list or bundle of raw REST responses entirely offline."""
    metadata = _object(raw_payload)
    raw_prs = raw_payload if isinstance(raw_payload, list) else metadata.get("pull_requests")
    if not isinstance(raw_prs, list):
        raise ValueError("Expected a pull request list or a bundle containing pull_requests.")
    total = metadata.get("total_count")
    source_total = total if type(total) is int and total >= 0 else None
    cutoff = _instant(config.source_cutoff_at, "source_cutoff_at")
    warnings: list[str] = []
    enumeration_complete = _complete(metadata, len(raw_prs))
    if not enumeration_complete:
        warnings.append("Pull request enumeration is incomplete or unverified.")

    candidates: list[tuple[tuple[str, int], Mapping[str, Any]]] = []
    malformed = 0
    for entry in raw_prs:
        raw = _object(entry)
        try:
            candidates.append((_pr_key(raw, config.repository), raw))
        except ValueError:
            malformed += 1
    key_counts = Counter(key for key, _ in candidates)
    repo_keys = {key[0] for key in key_counts}
    repos: dict[str, list[dict[str, Any]]] = defaultdict(list)
    commits_by_repo: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    conflicting_shas: dict[str, set[str]] = defaultdict(set)
    future_shas: set[str] = set()
    incomplete_reviews: list[str] = []
    excluded_prs: list[str] = []
    bots: list[str] = []
    reconstructed = excluded_commits = excluded_reviews = 0
    commits_complete = True
    uncertain_projection = False
    late_metadata = 0

    for (repo, number), raw in sorted(candidates, key=lambda item: item[0]):
        if key_counts[repo, number] > 1:
            malformed += 1
            continue
        pr_id = f"{repo}/{number}"
        try:
            created = _instant(raw.get("created_at"), "pull_request.created_at")
        except ValueError:
            malformed += 1
            continue
        if created > cutoff:
            excluded_prs.append(pr_id)
            continue

        pr, rewound, metadata_known = _project_pr(raw, number, cutoff, created)
        if source_url := github_source_url(raw.get("html_url"), repo, "github_pull_request", number):
            pr["source_url"] = source_url
        reconstructed += int(rewound)
        late_metadata += int(not metadata_known)
        uncertain_projection |= pr["state"] == "unknown" or not metadata_known
        if pr.get("author_login", "").lower().endswith("[bot]"):
            bots.append(pr_id)

        rows, complete = _child_rows(raw, metadata, repo, number, "commits", len(repo_keys) == 1)
        commits, complete, excluded = _dated_children(rows, complete, lambda row: _commit(row, repo), "sha", cutoff)
        commits_complete &= complete
        excluded_commits += len(excluded)
        future_shas.update(excluded)
        for identity, commit in commits.items():
            previous = commits_by_repo[repo].setdefault(identity, commit)
            if previous != commit:
                conflicting_shas[repo].add(identity)
        if metadata_known and (commits or complete):
            pr["pull_request_commits"] = [{"sha": sha} for sha in sorted(commits)]

        rows, complete = _child_rows(raw, metadata, repo, number, "reviews", len(repo_keys) == 1)
        reviews, complete, excluded = _dated_children(
            rows, complete, lambda row: _review(row, repo, number), "review_id", cutoff,
            late_review_capture=config.exported_at != config.source_cutoff_at,
            earliest=created,
        )
        excluded_reviews += len(excluded)
        if not complete:
            incomplete_reviews.append(pr_id)
        if reviews or complete:
            pr["reviews"] = [reviews[key] for key in sorted(reviews)]
        repos[repo].append(pr)

    for repo, prs in repos.items():
        excluded_shas = conflicting_shas[repo] | future_shas
        repo_commits = commits_by_repo[repo]
        if conflicting_shas[repo] or future_shas.intersection(repo_commits):
            commits_complete = False
        for sha in excluded_shas.intersection(repo_commits):
            del repo_commits[sha]
        for pr in prs:
            for field in ("head_commit_sha", "base_commit_sha"):
                if pr.get(field) in excluded_shas:
                    del pr[field]
            if "pull_request_commits" in pr:
                pr["pull_request_commits"] = [
                    assoc for assoc in pr["pull_request_commits"] if assoc["sha"] not in excluded_shas
                ]
    if malformed:
        warnings.append(f"Excluded {malformed} pull request records with invalid or duplicate identities or dates.")
    if late_metadata:
        warnings.append(f"Withheld unverified pull request fields on {late_metadata} records.")
    if not commits_complete:
        warnings.append("One or more per-PR commit collections were missing, partial, or inconsistent.")
    if incomplete_reviews:
        warnings.append("One or more review collections were missing, partial, or malformed.")

    reviews_complete = not incomplete_reviews
    scope_complete = enumeration_complete and not malformed and not uncertain_projection and commits_complete and reviews_complete
    report = GitHubExportReport(
        raw_pr_count=len(raw_prs),
        accepted_pr_count=sum(len(prs) for prs in repos.values()),
        post_cutoff_excluded_pr_ids=tuple(excluded_prs),
        post_cutoff_state_reconstructed_count=reconstructed,
        post_cutoff_excluded_commit_count=excluded_commits,
        post_cutoff_excluded_review_count=excluded_reviews,
        incomplete_review_pr_ids=tuple(incomplete_reviews),
        bot_author_pr_ids=tuple(bots),
        scope_complete=scope_complete,
        reviews_complete=reviews_complete,
        source_total_count=source_total,
        warnings=tuple(warnings),
    )
    # An empty export has no accepted observations for ingestion to interpret.
    identity = json.dumps(
        [config.organization_key, config.source_instance_id, sorted(repo_keys or {config.repository}),
         config.source_cutoff_at],
        separators=(",", ":"),
    )
    fingerprint = sha256(identity.encode("utf-8")).hexdigest()[:20]
    context = {
        "observation_id": f"obs-github-export-{fingerprint}",
        "source_cutoff_at": config.source_cutoff_at,
        "coverage_note": "Complete within the submitted PR scope." if scope_complete else "Partial offline PR export.",
    }
    if config.exported_at is not None:
        context["exported_at"] = config.exported_at
    fixture = {
        "contract_version": CONTRACT_VERSION,
        "fixture_id": f"github-export-{fingerprint}",
        "source_instance": {"source_kind": "github", "instance_id": config.source_instance_id},
        "observation_context": context,
        "source_completeness": {
            "repositories_complete": None,
            "branches_complete": False,
            "commits_complete": False,  # Per-PR commits are not a repository-wide census.
            "pull_requests_complete": enumeration_complete and not malformed,
            "reviews_complete": reviews_complete,
        },
        "repositories": [
            {
                "repo_id": repo, "owner": repo.split("/")[0], "name": repo.split("/")[1],
                "pull_requests": prs,
                "commits": [commits_by_repo[repo][sha] for sha in sorted(commits_by_repo[repo])],
            }
            for repo, prs in sorted(repos.items())
        ],
    }
    return fixture, report


def export_github_rest_to_fixture(
    raw_payload: Mapping[str, Any] | list[Any], config: GitHubExportConfig
) -> dict[str, Any]:
    fixture, _ = export_github_rest_with_report(raw_payload, config)
    return fixture


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export saved GitHub REST JSON without network access.")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--source-instance-id", required=True)
    parser.add_argument("--source-cutoff-at", required=True)
    parser.add_argument("--exported-at")
    parser.add_argument("--organization-key")
    parser.add_argument("--report-output", type=Path)
    args = parser.parse_args(argv)
    try:
        destinations = [args.output] + ([args.report_output] if args.report_output is not None else [])
        if len({path.resolve() for path in [args.input, *destinations]}) != len(destinations) + 1:
            raise ValueError("Input, fixture output, and report output must be separate files.")
        config = GitHubExportConfig(
            args.source_instance_id, args.repository, args.source_cutoff_at,
            exported_at=args.exported_at, organization_key=args.organization_key,
        )
        fixture, report = export_github_rest_with_report(
            json.loads(args.input.read_text(encoding="utf-8")), config,
        )
        args.output.write_text(json.dumps(fixture, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        report_json = json.dumps(asdict(report), indent=2, sort_keys=True) + "\n"
        if args.report_output is not None:
            args.report_output.write_text(report_json, encoding="utf-8")
    except (OSError, ValueError) as exc:
        print(f"GitHub export failed. {exc}", file=sys.stderr)
        return 1
    print(report_json, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
