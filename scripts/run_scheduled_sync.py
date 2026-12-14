"""Prepare one weekly or daily review from a non-secret schedule configuration."""

import argparse
import fcntl
import json
import os
import secrets
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shadow_orbit.jira_export import JiraExportConfig
from shadow_orbit.v0_github_client import GitHubApiConfig, normalize_repositories
from shadow_orbit.v0_jira_client import JiraCloudConfig
from shadow_orbit.v0_store import LocalOrbitStore, validate_tenant_identifier
from shadow_orbit.v0_sync import (
    SyncReviewConfig,
    _fixture_bytes,
    _save_fixture,
    sync_v0_review,
)
from shadow_orbit.v0_telemetry import TelemetryLogger

_REQUIRED = {"state_dir", "organization_key", "project_key", "site_key"}
_OPTIONAL = {
    "cadence",
    "store_dir",
    "repository",
    "github_repository",
    "github_repositories",
    "organization_name",
    "project_name",
    "team_name",
    "team_key",
    "timezone",
    "status_mapping",
    "priority_mapping",
    "include_pr_body_mentions",
}


def _period(now, cadence):
    if now.utcoffset() is None or cadence not in ("weekly", "daily"):
        raise ValueError("Invalid schedule clock or cadence.")
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if cadence == "daily":
        return day.date().isoformat(), day, day + timedelta(days=1)
    monday = day - timedelta(days=day.weekday())
    return day.strftime("%G-W%V"), monday, monday + timedelta(weeks=1)


def _ensure_jira_export(store, directory, org, project, label):
    """Repair a missing export from the verified snapshot, rejecting conflicting bytes."""
    snapshot = store.load_review_snapshot(org, project, label)
    fixture = snapshot["fixtures_by_id"][snapshot["projection"]["fixture_id"]]
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest = directory / f"{org}-{project}-{label}-jira.fixture.json"
    _save_fixture(dest, _fixture_bytes(fixture))


def _run_locked(cfg, args, event, start, end, clock, state):
    org, project, label = (event[k] for k in ("organization_key", "project_key", "review_label"))
    store = LocalOrbitStore(cfg.get("store_dir") or os.environ["ORBIT_STORE_DIR"])
    labels = store.list_review_labels(org, project)
    directory = state / "fixtures" / org / project
    prior = store.latest_review_label(org, project)
    if label in labels:
        if not args.force:
            _ensure_jira_export(store, directory, org, project, label)
            return "skipped_existing"
        index = labels.index(label)
        prior = labels[index - 1] if index else None
    if prior:
        # sync_v0_review passes these same verified fixture bytes to ingest_v0_snapshot.
        _ensure_jira_export(store, directory, org, project, prior)
    team = cfg.get("team_key", project)
    export = JiraExportConfig(
        organization_key=org,
        organization_name=cfg.get("organization_name", org),
        project_key=project,
        project_name=cfg.get("project_name", project),
        team_key=team,
        team_name=cfg.get("team_name", team),
        site_key=cfg["site_key"],
        starts_at=start.isoformat(),
        ends_at_exclusive=end.isoformat(),
        review_cutoff_at=start.isoformat(),
        review_label=label,
        timezone=cfg.get("timezone", "UTC"),
        explicit_status_mapping=cfg.get("status_mapping"),
        priority_mapping=cfg.get("priority_mapping", {}),
    )
    config = SyncReviewConfig(
        jira=JiraCloudConfig(
            cfg["site_key"], os.environ["ORBIT_JIRA_EMAIL"], os.environ["ORBIT_JIRA_API_TOKEN"]
        ),
        jira_export=export,
        github_repositories=cfg["github_repositories"],
        github=GitHubApiConfig(os.environ["ORBIT_GITHUB_TOKEN"]) if cfg["github_repositories"] else None,
        prior_review_label=prior,
        save_fixtures_dir=directory,
        include_pr_body_mentions=cfg.get("include_pr_body_mentions", False),
    )
    result = sync_v0_review(config, store=store, clock=clock)
    coverage = result["projection"]["source_coverage"]
    event.update(jira_status=coverage["jira_status"], github_status=coverage["github_status"])
    return "success"


def _run(args, event, clock):
    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict) or not _REQUIRED <= cfg.keys() or cfg.keys() - (_REQUIRED | _OPTIONAL):
        raise ValueError("Invalid schedule configuration.")
    scope_keys = cfg.keys() & {"repository", "github_repository", "github_repositories"}
    if len(scope_keys) > 1:
        raise ValueError("Use one repository setting per schedule.")
    repos = cfg.get("github_repositories", ())
    single = cfg.get("github_repository", cfg.get("repository"))
    cfg["github_repositories"] = normalize_repositories((single,) if single is not None else repos)
    label, start, end = _period(clock(), args.cadence or cfg.get("cadence", "weekly"))
    scope = {
        "organization_key": cfg["organization_key"],
        "project_key": cfg["project_key"],
        "review_label": args.review_label or label,
    }
    for name, value in scope.items():
        validate_tenant_identifier(value, name)
        if any(
            secret in value
            for key in ("ORBIT_JIRA_API_TOKEN", "ORBIT_GITHUB_TOKEN", "ORBIT_AUTH_TOKEN")
            if (secret := os.environ.get(key))
        ):
            raise ValueError("Invalid scope.")
    event.update(scope)
    if args.dry_run:
        return "dry_run"
    state = Path(cfg["state_dir"])
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    with (state / ".sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "skipped_locked"
        return _run_locked(cfg, args, event, start, end, clock, state)


def _utc_now():
    return datetime.now(UTC)


def main(argv=None, *, clock=_utc_now):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument(
        "--usage-log-path", type=Path, default=os.environ.get("ORBIT_USAGE_LOG_PATH") or None
    )
    parser.add_argument("--cadence", choices=("weekly", "daily"))
    parser.add_argument("--review-label")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--force", action="store_true", help="Attempt collection even if the immutable label exists."
    )
    args = parser.parse_args(argv)
    started = time.monotonic()
    event = {
        "event_type": "sync_run",
        "sync_run_id": "sync_" + secrets.token_hex(8),
        "organization_key": None,
        "project_key": None,
        "review_label": None,
        "jira_status": None,
        "github_status": None,
        "error_code": None,
    }
    try:
        event["status"] = _run(args, event, clock)
        event["ok"] = True
    except Exception:  # noqa: BLE001 - keep provider errors out of cron output
        # Operator paths, provider exceptions and validation messages may contain source data.
        event.update(ok=False, status="failed", error_code="SYNC_FAILED")
    event["latency_ms"] = round((time.monotonic() - started) * 1000)
    TelemetryLogger(args.usage_log_path).write(event)
    print(json.dumps(event, sort_keys=True, separators=(",", ":")))
    return 0 if event["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
