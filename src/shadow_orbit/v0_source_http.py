"""Bounded JSON transport for V0's authenticated, read-only source clients."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
import ssl
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener


class SourceRequestError(ValueError):
    """A source request failed without retaining request or response contents."""


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)


Transport = Callable[[Request, float, int], HttpResponse]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _https_transport() -> Transport:
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=ssl.create_default_context()), _NoRedirect())

    def send(request: Request, timeout: float, limit: int) -> HttpResponse:
        try:
            response = opener.open(request, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            body = response.read(limit + 1) if 200 <= response.status < 300 else b""
            headers = dict(response.headers.items())
            links = response.headers.get_all("Link", [])
            if links:
                headers["Link"] = ", ".join(links)
            return HttpResponse(response.status, headers, body)

    return send


def positive_int(value: Any, field_name: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{field_name} must be a positive integer.")
    return value


def validate_http_options(timeout: float, retries: int, backoff: float, limit: int) -> None:
    if type(timeout) not in {int, float} or not 0 < timeout < math.inf:
        raise ValueError("timeout_seconds must be finite and positive.")
    if type(retries) is not int or retries < 0:
        raise ValueError("max_retries must be a nonnegative integer.")
    if type(backoff) not in {int, float} or not 0 <= backoff < math.inf:
        raise ValueError("base_backoff_seconds must be finite and nonnegative.")
    positive_int(limit, "max_response_bytes")


def validate_header_value(value: Any, name: str) -> None:
    if (not isinstance(value, str) or not value or not value.isascii()
            or not value.isprintable() or any(char.isspace() for char in value)):
        raise ValueError(f"{name} is missing or invalid.")


def locked_url(candidate: str, host: str, paths: frozenset[str], label: str) -> str:
    """Check a URL before constructing a request containing credentials."""
    error = f"Rejected {label} URL outside the approved HTTPS endpoint."
    if (not isinstance(candidate, str) or not candidate.isascii() or not candidate.isprintable()
            or any(char.isspace() for char in candidate) or "\\" in candidate):
        raise ValueError(error)
    try:
        parts = urlsplit(candidate)
    except ValueError:
        raise ValueError(error) from None
    if parts.scheme != "https" or parts.netloc != host or parts.path not in paths or "#" in candidate:
        raise ValueError(error)
    return candidate


def _retry_after(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return 0.0
    return max(0.0, seconds)


def _contains_secret(value: Any, secrets: tuple[str, ...]) -> bool:
    pending = [value]
    while pending:
        element = pending.pop()
        if isinstance(element, str) and any(secret in element for secret in secrets):
            return True
        if isinstance(element, dict):
            pending.extend(element)
            pending.extend(element.values())
        elif isinstance(element, list):
            pending.extend(element)
    return False


class JsonSource:
    def __init__(
        self, *, host: str, headers: Mapping[str, str], secrets: tuple[str, ...],
        timeout: float, retries: int, backoff: float, limit: int, sleep: Callable[[float], None],
        transport: Transport | None, retry_github_403: bool = False,
    ) -> None:
        self._host = host
        self._headers = dict(headers)
        self._secrets = secrets
        self._timeout = timeout
        self._retries = retries
        self._backoff = backoff
        self._limit = limit
        self._sleep = sleep
        self._transport = transport if transport is not None else _https_transport()
        self._retry_github_403 = retry_github_403

    def get_json(
        self, url: str, *, paths: frozenset[str], body: dict[str, Any] | None = None,
    ) -> tuple[Any, dict[str, str]]:
        url = locked_url(url, self._host, paths, "request")
        redirects = retries = 0
        headers = self._headers
        if body is not None:
            if self._host.endswith(".atlassian.net") and paths == frozenset({"/rest/api/3/search/jql"}):
                headers = {**headers, "Content-Type": "application/json"}
            else:
                raise ValueError("Only Jira's read-only search accepts a POST body.")
        data = json.dumps(body).encode() if body is not None else None
        while True:
            if any(secret in url for secret in self._secrets):
                raise ValueError("Source URL contained credential material.")
            try:
                response = self._transport(Request(url, data=data, headers=headers), self._timeout, self._limit)
            except Exception:
                # Transport errors may contain request headers, URLs or response bodies.
                response = None
            if not isinstance(response, HttpResponse):
                raise SourceRequestError("Source transport failed.")
            status = response.status
            headers_received = {name.lower(): value for name, value in response.headers.items()}
            if status in {301, 302, 303, 307, 308}:
                location = headers_received.get("location")
                if redirects >= 3 or not location:
                    raise ValueError("Source redirect could not be followed.")
                if not location.isascii() or not location.isprintable() or any(c.isspace() for c in location):
                    raise ValueError("Rejected malformed source redirect.")
                try:
                    redirect = urljoin(url, location)
                except ValueError:
                    raise ValueError("Rejected malformed source redirect.") from None
                url = locked_url(redirect, self._host, paths, "redirect")
                redirects += 1
                continue
            rate_limit = self._retry_github_403 and status == 403 and (
                headers_received.get("x-ratelimit-remaining") == "0" or "retry-after" in headers_received
            )
            if retries < self._retries and (status == 429 or 500 <= status < 600 or rate_limit):
                wait = _retry_after(headers_received.get("retry-after"))
                if wait <= 60.0:
                    delay = min(60.0, self._backoff * 2 ** min(retries, 16))
                    self._sleep(max(delay, wait))
                    retries += 1
                    continue
            if not 200 <= status < 300:
                raise SourceRequestError(f"Source request failed (HTTP {status}).")
            if len(response.body) > self._limit:
                raise SourceRequestError("Source response exceeded the configured byte limit.")
            try:
                payload = json.loads(response.body)
            except (UnicodeError, ValueError, RecursionError):
                raise SourceRequestError("Source returned invalid JSON.") from None
            if _contains_secret(payload, self._secrets):
                raise ValueError("Source returned credential material.")
            return payload, headers_received
