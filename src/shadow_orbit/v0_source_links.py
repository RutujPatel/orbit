"""Validate clickable source metadata separately from canonical record locators."""

from __future__ import annotations

import re
from typing import Any


JIRA_SITE_KEY = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_JIRA_ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
_GITHUB_REPOSITORY = re.compile(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+")
_SHA = re.compile(r"[a-fA-F0-9]{7,64}")


def jira_browse_url(site_key: Any, issue_key: Any) -> str | None:
    if (isinstance(site_key, str) and JIRA_SITE_KEY.fullmatch(site_key)
            and isinstance(issue_key, str) and _JIRA_ISSUE_KEY.fullmatch(issue_key)):
        return f"https://{site_key}.atlassian.net/browse/{issue_key}"
    return None


def github_source_url(value: Any, repo: Any, kind: str, identity: Any, *, pr_number: Any = None) -> str | None:
    if (not isinstance(value, str) or not value.startswith("https://github.com/")
            or not isinstance(repo, str) or not _GITHUB_REPOSITORY.fullmatch(repo)
            or repo.split("/")[1] in {".", ".."}):
        return None
    if kind == "github_pull_request" and type(identity) is int and identity > 0:
        suffix = f"pull/{identity}"
    elif kind == "github_commit" and isinstance(identity, str) and _SHA.fullmatch(identity):
        suffix = f"commit/{identity}"
    elif (kind == "github_review" and type(pr_number) is int and pr_number > 0
          and isinstance(identity, str) and identity.isascii() and identity.isdecimal()):
        suffix = f"pull/{pr_number}#pullrequestreview-{identity}"
    else:
        return None
    path = value.removeprefix("https://github.com/")
    if path.isascii() and path.lower() == f"{repo}/{suffix}".lower():
        return value
    return None
