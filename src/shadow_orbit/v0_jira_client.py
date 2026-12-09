"""Read-only Jira Cloud collection for offline-compatible V0 review bundles."""

from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import re
import time
from typing import Any
from urllib.parse import urlencode

from shadow_orbit.v0_source_http import (
    JsonSource, SourceRequestError, Transport, positive_int, validate_header_value, validate_http_options,
)
from shadow_orbit.v0_source_links import JIRA_SITE_KEY


_PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]*")
_FIELDS = ("summary", "status", "priority", "issuetype", "assignee", "created", "updated",
           "resolutiondate", "duedate", "project")


@dataclass(frozen=True, slots=True)
class JiraCloudConfig:
    site_key: str
    account_email: str
    api_token: str = field(repr=False)
    timeout_seconds: float = 15.0
    max_retries: int = 3
    base_backoff_seconds: float = 0.5
    max_response_bytes: int = 10_485_760

    def __post_init__(self) -> None:
        if not isinstance(self.site_key, str) or not JIRA_SITE_KEY.fullmatch(self.site_key):
            raise ValueError("site_key must be a Jira Cloud subdomain.")
        validate_header_value(self.account_email, "Jira account email")
        if ":" in self.account_email:
            raise ValueError("Jira account email is invalid.")
        validate_header_value(self.api_token, "Jira API token")
        validate_http_options(self.timeout_seconds, self.max_retries, self.base_backoff_seconds, self.max_response_bytes)


class JiraCloudClient:
    def __init__(
        self, config: JiraCloudConfig, *, transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        host = f"{config.site_key}.atlassian.net"
        self._root = f"https://{host}"
        basic = base64.b64encode(f"{config.account_email}:{config.api_token}".encode()).decode("ascii")
        self._source = JsonSource(
            host=host, headers={"Authorization": f"Basic {basic}", "Accept": "application/json"},
            secrets=(config.api_token, basic), timeout=config.timeout_seconds, retries=config.max_retries,
            backoff=config.base_backoff_seconds, limit=config.max_response_bytes, sleep=sleep, transport=transport,
        )

    def validate_credentials(self) -> dict[str, Any]:
        path = "/rest/api/3/myself"
        profile, _ = self._source.get_json(self._root + path, paths=frozenset({path}))
        if not isinstance(profile, dict) or not isinstance(profile.get("accountId"), str) or not profile["accountId"]:
            raise ValueError("Jira did not verify the account identity.")
        return {"authenticated": True}

    def _changelog(self, key: str) -> dict[str, Any]:
        path = f"/rest/api/3/issue/{key}/changelog"
        histories: list[Any] = []
        complete = False
        total: int | None = None
        # Bound the offset walk as well as the bytes and retry budget of each page.
        for _ in range(100):
            offset = len(histories)
            url = self._root + path + "?" + urlencode({"startAt": offset, "maxResults": 100})
            try:
                page, _ = self._source.get_json(url, paths=frozenset({path}))
            except SourceRequestError:
                break
            if not isinstance(page, dict) or page.get("startAt", offset) != offset:
                break
            rows = page.get("values")
            if not isinstance(rows, list):
                break
            histories.extend(rows)
            declared = page.get("total")
            if type(declared) is int and declared >= 0:
                total = declared
            last = page.get("isLast")
            if last is not False and (last is True or total is not None and len(histories) >= total):
                complete = total is None or len(histories) == total
                break
            if not rows:
                break
        return {"startAt": 0, "total": total if total is not None else len(histories),
                "isLast": complete, "histories": histories}

    def fetch_project_issues(
        self, project_key: str, *, jql_extra: str | None = None, max_results_per_page: int = 50,
        max_pages: int = 50, fetch_full_changelogs: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(project_key, str) or not _PROJECT_KEY.fullmatch(project_key):
            raise ValueError("Invalid Jira project key.")
        if jql_extra is not None and (not isinstance(jql_extra, str) or not jql_extra.strip()):
            raise ValueError("jql_extra must be a nonempty JQL expression.")
        if type(fetch_full_changelogs) is not bool:
            raise ValueError("fetch_full_changelogs must be a boolean.")
        positive_int(max_results_per_page, "max_results_per_page")
        positive_int(max_pages, "max_pages")
        jql = f'project = "{project_key}"'
        if jql_extra is not None:
            jql += f" AND ({jql_extra})"
        body: dict[str, Any] = {"jql": jql, "fields": list(_FIELDS), "maxResults": max_results_per_page}
        path = "/rest/api/3/search/jql"
        issue_pattern = re.compile(rf"{project_key}-[0-9]+")
        issues: list[dict[str, Any]] = []
        keys: set[str] = set()
        tokens: set[str] = set()
        complete = False
        for _ in range(max_pages):
            try:
                page, _ = self._source.get_json(self._root + path, paths=frozenset({path}), body=body)
                if not isinstance(page, dict) or not isinstance(page.get("issues"), list):
                    raise SourceRequestError("Jira returned an invalid search page.")
            except SourceRequestError:
                if not issues:
                    raise
                break
            for row in page["issues"]:
                key = row.get("key") if isinstance(row, dict) else None
                if not isinstance(key, str) or not issue_pattern.fullmatch(key) or key in keys:
                    raise ValueError("Jira returned an invalid, out-of-scope or duplicate issue key.")
                keys.add(key)
                issues.append(dict(row))
            token = page.get("nextPageToken")
            last = page.get("isLast")
            errors = any(page.get(name) for name in ("error", "errors", "errorMessages", "issueErrors"))
            if last is True or not token:
                complete = not errors and not token and last is not False
                break
            if errors or not isinstance(token, str) or token in tokens:
                break
            tokens.add(token)
            body["nextPageToken"] = token

        if fetch_full_changelogs:
            for row in issues:
                row["changelog"] = self._changelog(row["key"])
        return {"issues": issues, "isLast": complete}
