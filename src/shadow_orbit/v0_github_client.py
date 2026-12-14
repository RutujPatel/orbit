"""Read-only collection of GitHub.com pull requests, commits and reviews."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
import re
import time
from typing import Any
from urllib.parse import urlencode

from shadow_orbit.github_export import _child_rows, _complete, _repository
from shadow_orbit.v0_source_http import (
    JsonSource, SourceRequestError, Transport, locked_url, positive_int, validate_header_value,
    validate_http_options,
)
from shadow_orbit.validation import parse_aware_datetime


_HOST = "api.github.com"
_ROOT = f"https://{_HOST}"


@dataclass(frozen=True, slots=True)
class GitHubApiConfig:
    token: str = field(repr=False)
    api_version: str = "2022-11-28"
    timeout_seconds: float = 15.0
    max_retries: int = 3
    base_backoff_seconds: float = 0.5
    max_response_bytes: int = 10_485_760

    def __post_init__(self) -> None:
        validate_header_value(self.token, "GitHub token")
        if self.api_version != "2022-11-28":
            raise ValueError("GitHub API version must be 2022-11-28.")
        validate_http_options(self.timeout_seconds, self.max_retries, self.base_backoff_seconds, self.max_response_bytes)


def normalize_repositories(values: Sequence[str], *, credentials: tuple[str, ...] = ()) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError("Expected a sequence of GitHub repositories.")
    repos = tuple(sorted({_repository(value) for value in values}))
    if any(secret.lower() in repo for secret in credentials if secret for repo in repos):
        raise ValueError("Invalid repository scope.")
    return repos


def merge_repository_bundles(
    bundles: Iterable[tuple[str, dict[str, Any]]],
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Qualify child records with their collection endpoint before offline export."""
    merged: dict[str, Any] = {"pull_requests": [], "commits_by_pr": {}, "reviews_by_pr": {},
                              "has_next_page": False, "is_partial": False}
    stats = {}
    totals = []
    for repo, bundle in bundles:
        pulls = bundle["pull_requests"]
        partial = not _complete(bundle, len(pulls))
        counts = {"pull_request_count": len(pulls), "commit_count": 0, "review_count": 0}
        for pr in pulls:
            number = positive_int(pr.get("number"), "GitHub pull request number")
            base = pr.get("base", {})
            base_repo = base.get("repo", {}) if isinstance(base, dict) else None
            if not isinstance(base_repo, dict) or _repository(base_repo.get("full_name", repo)) != repo:
                raise ValueError("GitHub returned an invalid pull request base repository.")
            key = f"{repo}/{number}"
            if key in merged["commits_by_pr"]:
                raise ValueError("GitHub returned a duplicate pull request.")
            merged["pull_requests"].append({**pr, "base": {**base, "repo": {**base_repo, "full_name": repo}}})
            for name, count in (("commits", "commit_count"), ("reviews", "review_count")):
                rows, complete = _child_rows(pr, bundle, repo, number, name, single_repo=True)
                merged[name + "_by_pr"][key] = rows if complete else {"items": rows, "has_next_page": True}
                counts[count] += len(rows)
                partial |= not complete
        has_next = bundle.get("has_next_page", False) is not False
        stats[repo] = {**counts, "has_next_page": has_next, "is_partial": partial}
        merged["has_next_page"] |= has_next
        merged["is_partial"] |= partial
        total = bundle.get("total_count")
        if type(total) is int and total >= 0:
            totals.append(total)
    if totals and len(totals) == len(stats):
        merged["total_count"] = sum(totals)
    return merged, stats


def _next_link(header: str) -> str | None:
    next_url = None
    for entry in re.split(r",\s*(?=<)", header):
        url, separator, attributes = entry.strip().partition(">")
        if not separator or not url.startswith("<"):
            continue
        rel = re.search(r';\s*rel\s*=\s*(?:"([^"]*)"|([^;\s,]+))', attributes, re.IGNORECASE)
        if rel and "next" in (rel[1] or rel[2]).split():
            if next_url is not None or len(url) == 1:
                raise ValueError("GitHub pagination returned an ambiguous next link.")
            next_url = url[1:]
    return next_url


class GitHubRestClient:
    def __init__(
        self, config: GitHubApiConfig, *, transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._repository_ids: dict[str, int] = {}
        self._source = JsonSource(
            host=_HOST, headers={"Authorization": f"Bearer {config.token}",
                                 "Accept": "application/vnd.github+json",
                                 "X-GitHub-Api-Version": config.api_version},
            secrets=(config.token,), timeout=config.timeout_seconds, retries=config.max_retries,
            backoff=config.base_backoff_seconds, limit=config.max_response_bytes, sleep=sleep,
            transport=transport, retry_github_403=True,
        )

    def validate_credentials(self, repository: str) -> dict[str, Any]:
        repo = _repository(repository)
        path = f"/repos/{repo}"
        data, _ = self._source.get_json(_ROOT + path, paths=frozenset({path}))
        if not isinstance(data, dict) or _repository(data.get("full_name")) != repo:
            raise ValueError("GitHub did not verify the requested repository.")
        repo_id = data.get("id")
        if type(repo_id) is int and repo_id > 0:
            self._repository_ids[repo] = repo_id
        return {"authenticated": True, "repository": repo}

    def _collect(
        self, repo: str, resource: str, *, params: dict[str, Any], max_pages: int,
        child: bool = False, since: datetime | None = None,
    ) -> tuple[list[dict[str, Any]], bool, bool]:
        path = f"/repos/{repo}/{resource}"
        paths = {path}
        if repo_id := self._repository_ids.get(repo):
            paths.add(f"/repositories/{repo_id}/{resource}")
        allowed_paths = frozenset(paths)
        url = _ROOT + path + "?" + urlencode(params)
        seen = set()
        rows: list[dict[str, Any]] = []
        uncertain_dates = False

        for _ in range(max_pages):
            seen.add(url)
            try:
                page, headers = self._source.get_json(url, paths=allowed_paths)
                if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
                    raise SourceRequestError("GitHub returned an invalid collection page.")
            except SourceRequestError:
                if not child and len(seen) == 1:
                    raise
                return rows, True, True

            next_url = _next_link(headers.get("link", ""))
            if next_url is not None:
                next_url = locked_url(next_url, _HOST, allowed_paths, "pagination")
            if since is not None:
                retained = []
                for row in page:
                    try:
                        updated = parse_aware_datetime(row.get("updated_at"), "GitHub updated_at")
                    except ValueError:
                        uncertain_dates = True
                        retained.append(row)
                    else:
                        if updated >= since:
                            retained.append(row)
                if page and not retained:
                    return rows, False, uncertain_dates
                page = retained

            rows.extend(page)
            if next_url is None:
                return rows, False, uncertain_dates
            if next_url in seen:
                return rows, True, True
            url = next_url
        return rows, True, True

    def fetch_repository_bundle(
        self, repository: str, *, updated_since: str | None = None, per_page: int = 50,
        max_pr_pages: int = 20, max_child_pages: int = 10,
    ) -> dict[str, Any]:
        repo = _repository(repository)
        if positive_int(per_page, "per_page") > 100:
            raise ValueError("per_page must be at most 100.")
        positive_int(max_pr_pages, "max_pr_pages")
        positive_int(max_child_pages, "max_child_pages")
        since = parse_aware_datetime(updated_since, "updated_since") if updated_since is not None else None
        pulls, has_next_page, partial = self._collect(
            repo, "pulls", params={"state": "all", "sort": "updated", "direction": "desc", "per_page": per_page},
            max_pages=max_pr_pages, since=since,
        )
        commits: dict[str, Any] = {}
        reviews: dict[str, Any] = {}
        for pr in pulls:
            number = positive_int(pr.get("number"), "GitHub pull request number")
            if str(number) in commits:
                raise ValueError("GitHub returned a duplicate pull request number.")
            base = pr.get("base")
            base_repo = base.get("repo") if isinstance(base, dict) else None
            full_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
            if full_name is not None and _repository(full_name) != repo:
                raise ValueError("GitHub returned a pull request outside the requested repository.")
            for collection, destination in (("commits", commits), ("reviews", reviews)):
                children, truncated, child_partial = self._collect(
                    repo, f"pulls/{number}/{collection}", params={"per_page": per_page},
                    max_pages=max_child_pages, child=True,
                )
                partial |= child_partial
                destination[str(number)] = {"items": children, "has_next_page": True} if truncated else children
        return {
            "pull_requests": pulls, "commits_by_pr": commits, "reviews_by_pr": reviews,
            "has_next_page": has_next_page, "is_partial": partial,
        }

    def fetch_repositories_bundle(
        self, repositories: Sequence[str], *, updated_since: str | None = None, per_page: int = 50,
        max_pr_pages: int = 20, max_child_pages: int = 10,
    ) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        repos = normalize_repositories(repositories)
        if not repos:
            raise ValueError("Expected at least one GitHub repository.")
        for repo in repos:
            self.validate_credentials(repo)
        return merge_repository_bundles(
            (repo, self.fetch_repository_bundle(repo, updated_since=updated_since, per_page=per_page,
                                                max_pr_pages=max_pr_pages, max_child_pages=max_child_pages))
            for repo in repos
        )
