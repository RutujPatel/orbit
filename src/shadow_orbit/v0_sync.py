"""Collect a read-only Jira Cloud and optional GitHub.com review into LocalOrbitStore."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any

from shadow_orbit.github_export import GitHubExportConfig, export_github_rest_with_report
from shadow_orbit.jira_export import JiraExportConfig, _validate_export_config, export_jira_rest_with_report
from shadow_orbit.validation import parse_aware_datetime
from shadow_orbit.v0_github_client import (
    GitHubApiConfig, GitHubRestClient, merge_repository_bundles, normalize_repositories,
)
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_jira_client import JiraCloudClient, JiraCloudConfig
from shadow_orbit.v0_review import SourceCoverageStatus
from shadow_orbit.v0_store import LocalOrbitStore, validate_tenant_identifier


@dataclass(frozen=True, slots=True)
class SyncReviewConfig:
    jira: JiraCloudConfig
    jira_export: JiraExportConfig
    github: GitHubApiConfig | None = None
    repository: str | None = None
    prior_review_label: str | None = None
    include_pr_body_mentions: bool = False
    save_fixtures_dir: Path | None = None
    github_repository: str | None = None
    github_repositories: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.jira.site_key != self.jira_export.site_key:
            raise ValueError("The Jira client and export must use the same site.")
        credentials = (self.jira.api_token, self.github.token if self.github else "")
        repos = normalize_repositories(self.github_repositories, credentials=credentials)
        for singular in (self.repository, self.github_repository):
            if singular is not None:
                single = normalize_repositories((singular,), credentials=credentials)
                if repos and repos != single:
                    raise ValueError("Conflicting GitHub repository settings.")
                repos = single
        if bool(repos) != (self.github is not None):
            raise ValueError("Configure GitHub credentials and repositories together.")
        object.__setattr__(self, "github_repositories", repos)
        if len(repos) == 1:
            if self.repository is None:
                object.__setattr__(self, "repository", repos[0])
            if self.github_repository is None:
                object.__setattr__(self, "github_repository", repos[0])
        for field in ("organization_key", "project_key", "review_label"):
            validate_tenant_identifier(getattr(self.jira_export, field), field)
        if self.prior_review_label is not None:
            validate_tenant_identifier(self.prior_review_label, "prior_review_label")
        if type(self.include_pr_body_mentions) is not bool:
            raise ValueError("include_pr_body_mentions must be a boolean.")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("The sync clock must return an aware datetime.")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _fixture_bytes(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _save_fixture(dest: Path, data: bytes) -> None:
    """Publish a complete fixture without replacing an existing export."""
    with NamedTemporaryFile(dir=dest.parent) as staged:
        staged.write(data)
        staged.flush()
        try:
            dest.hardlink_to(staged.name)
        except FileExistsError:
            if dest.is_symlink() or not dest.is_file() or dest.read_bytes() != data:
                raise ValueError("Saved fixture already exists with different content.") from None


def sync_v0_review(
    config: SyncReviewConfig, *, store: LocalOrbitStore,
    jira_client: JiraCloudClient | None = None, github_client: GitHubRestClient | None = None,
    clock: Callable[[], datetime] = _utc_now,
) -> dict[str, Any]:
    """Validate both credentials, freeze one cutoff and ingest a verified review."""
    jira = jira_client if jira_client is not None else JiraCloudClient(config.jira)
    github = github_client
    if github is not None and config.github is None:
        raise ValueError("A GitHub client requires a configured repository.")
    if github is None and config.github is not None:
        github = GitHubRestClient(config.github)

    jira.validate_credentials()
    repos = config.github_repositories
    if github is not None and len(repos) == 1:
        github.validate_credentials(repos[0])

    cutoff = _timestamp(clock())
    settings = replace(config.jira_export, review_cutoff_at=cutoff, source_cutoff_at=cutoff, jira_cloud=True)
    _validate_export_config(settings)
    cutoff_at = parse_aware_datetime(cutoff, "source_cutoff_at")

    prior_doc = None
    if config.prior_review_label is not None:
        previous = store.load_review_snapshot(settings.organization_key, settings.project_key, config.prior_review_label)
        old_review = previous["projection"]["review"]
        if parse_aware_datetime(old_review["review_cutoff_at"], "prior cutoff") >= cutoff_at:
            raise ValueError("The prior review must precede the live cutoff.")
        prior_doc = (previous.get("fixtures_by_id") or {}).get(previous["projection"].get("fixture_id"))

    repo_stats = {}
    if github is not None and len(repos) > 1:
        # This call validates every repo before the first PR or Jira issue collection.
        payload, repo_stats = github.fetch_repositories_bundle(repos)

    jira_payload = jira.fetch_project_issues(settings.project_key)
    jira_doc = export_jira_rest_with_report(jira_payload, settings).fixture
    jira_status: SourceCoverageStatus | None = (
        "PARTIAL" if not jira_doc["source_completeness"]["scope_complete"] else None
    )
    github_doc = None
    github_status: SourceCoverageStatus = "NOT_REQUESTED"
    if github is not None:
        if len(repos) == 1:
            # Preserve the single-repository client interface for injected pilot clients.
            payload, repo_stats = merge_repository_bundles([(repos[0], github.fetch_repository_bundle(repos[0]))])
        captured_at = _timestamp(clock())
        github_doc, report = export_github_rest_with_report(
            payload,
            GitHubExportConfig(source_instance_id="github.com", repository=repos[0],
                               organization_key=settings.organization_key, source_cutoff_at=cutoff,
                               exported_at=captured_at),
        )
        github_status = (
            "PARTIAL" if not report.scope_complete else
            "OBSERVED" if report.accepted_pr_count else "EMPTY"
        )

    fixtures = {"jira": _fixture_bytes(jira_doc)}
    if github_doc is not None:
        fixtures["github"] = _fixture_bytes(github_doc)
    output = config.save_fixtures_dir
    paths: dict[str, Path] = {}
    if output is not None:
        output.mkdir(parents=True, exist_ok=True, mode=0o700)
        prefix = f"{settings.organization_key}-{settings.project_key}-{settings.review_label}"
        for source, data in fixtures.items():
            dest = output / f"{prefix}-{source}.fixture.json"
            if dest.is_symlink() or (dest.exists() and (not dest.is_file() or dest.read_bytes() != data)):
                raise ValueError("Saved fixture already exists with different content.")
            paths[source] = dest

    with TemporaryDirectory(prefix="orbit-sync-") as directory:
        scratch = Path(directory)
        for source, data in fixtures.items():
            (scratch / f"{source}.json").write_bytes(data)
        prior_path = None
        if prior_doc is not None:
            prior_path = scratch / "prior-jira.json"
            prior_path.write_bytes(_fixture_bytes(prior_doc))
        result = ingest_v0_snapshot(
            store=store, jira_fixture_path=scratch / "jira.json",
            github_fixture_path=scratch / "github.json" if github_doc is not None else None,
            jira_status=jira_status, github_status=github_status, prior_jira_fixture_path=prior_path,
            prior_review_label=config.prior_review_label, include_pr_body_mentions=config.include_pr_body_mentions,
        )

    for source, dest in paths.items():
        _save_fixture(dest, fixtures[source])
    return {**result, "github_repositories": list(repos), "github_repository_stats": repo_stats}
