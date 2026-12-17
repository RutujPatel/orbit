"""Validate clickable source metadata separately from canonical record locators."""

from __future__ import annotations

import ipaddress
import re
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

JIRA_SITE_KEY = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_JIRA_ISSUE_KEY = re.compile(r"[A-Z][A-Z0-9_]*-[0-9]+")
_GITHUB_REPOSITORY = re.compile(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+")
_SHA = re.compile(r"[a-fA-F0-9]{7,64}")
_DISALLOWED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".arpa", ".home")


@lru_cache(maxsize=256)
def _validate_jira_browse_base_url_str(value: str) -> str:
    if not value:
        raise ValueError("jira_browse_base_url must be a non-empty string.")
    if any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise ValueError("jira_browse_base_url must not contain whitespace or control characters.")
    parsed = urlsplit(value)
    if parsed.scheme != "https":
        raise ValueError("jira_browse_base_url must use https://.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("jira_browse_base_url must not include credentials.")
    if parsed.query or parsed.fragment:
        raise ValueError("jira_browse_base_url must not include a query or fragment.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("jira_browse_base_url has an invalid port.") from exc
    if port is not None and port != 443:
        raise ValueError("jira_browse_base_url must not specify a non-443 port.")
    hostname = parsed.hostname
    if not isinstance(hostname, str) or not hostname or not hostname.isascii():
        raise ValueError("jira_browse_base_url must have a valid ASCII hostname.")
    host_lower = hostname.lower().rstrip(".")
    if "." not in host_lower or host_lower == "localhost":
        raise ValueError("jira_browse_base_url must use a public DNS hostname.")
    try:
        ipaddress.ip_address(host_lower)
    except ValueError:
        pass
    else:
        raise ValueError("jira_browse_base_url must not be an IP literal.")
    if any(host_lower.endswith(sfx) for sfx in _DISALLOWED_HOST_SUFFIXES):
        raise ValueError("jira_browse_base_url must not target local/internal domains.")
    if any(not label or len(label) > 63 for label in host_lower.split(".")):
        raise ValueError("jira_browse_base_url hostname contains an invalid DNS label.")
    raw_path = parsed.path or ""
    if "//" in raw_path:
        raise ValueError("jira_browse_base_url path must not contain '//'.")
    clean_path = raw_path.rstrip("/")
    if clean_path:
        segments = clean_path.lstrip("/").split("/")
        if any(seg in {".", ".."} or "%" in seg for seg in segments):
            raise ValueError("jira_browse_base_url path contains unsafe segments.")
    return f"https://{host_lower}{clean_path}"


def validate_jira_browse_base_url(value: Any) -> str:
    """Validate and normalize a display-only HTTPS Jira browse base URL (S-033)."""
    if not isinstance(value, str) or not value:
        raise ValueError("jira_browse_base_url must be a non-empty string.")
    return _validate_jira_browse_base_url_str(value)


def jira_browse_url(
    site_key: Any,
    issue_key: Any,
    *,
    browse_base_url: Any = None,
) -> str | None:
    if not isinstance(issue_key, str) or not _JIRA_ISSUE_KEY.fullmatch(issue_key):
        return None
    if browse_base_url is not None:
        try:
            base = validate_jira_browse_base_url(browse_base_url)
        except ValueError:
            return None
        return f"{base}/browse/{issue_key}"
    if isinstance(site_key, str) and JIRA_SITE_KEY.fullmatch(site_key):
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
