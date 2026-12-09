"""Seed a fresh ORBIT store with two wholly synthetic engineering reviews."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shadow_orbit.github_export import GitHubExportConfig, export_github_rest_to_fixture
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_store import LocalOrbitStore, OrbitStoreError
from shadow_orbit.v0_tools import OrbitV0Toolkit


ORG, PROJECT, REPO = "acme-org", "CORE", "acme/core-svc"
WEEKS = (
    ("2026-W11", "2026-03-09T00:00:00Z", "2026-03-16T00:00:00Z", "2026-03-15T23:00:00Z"),
    ("2026-W12", "2026-03-16T00:00:00Z", "2026-03-23T00:00:00Z", "2026-03-22T23:00:00Z"),
)
SCOPE = {"organization_key": ORG, "project_key": PROJECT}


def _jira_issue(
    number: int, title: str, started: str, due: str, *, resolved: str | None = None,
) -> dict[str, Any]:
    changes = [{"field": "status", "from": "Open", "to": "In Progress", "changed_at": started}]
    if resolved is not None:
        changes.append({"field": "status", "from": "In Progress", "to": "Done", "changed_at": resolved})
    return {
        "source_id": str(number),
        "key": f"CORE-{number}",
        "title": title,
        "item_type": "Story",
        "priority": "High",
        "status": "Done" if resolved is not None else "In Progress",
        "assignee": "demo-engineer",
        "created_at": "2026-03-02T10:00:00Z",
        "updated_at": resolved or started,
        "resolved_at": resolved,
        "due_at": due,
        "planned_at_period_start": True,
        "history_complete": True,
        "changes": changes,
    }


def _jira_fixture(week: tuple[str, str, str, str], *, retries_done: bool) -> dict[str, Any]:
    label, start, end, cutoff = week
    return {
        "contract_version": "shadow-jira-fixture-v1",
        "fixture_id": f"acme-jira-{label}",
        "organization": {"external_key": ORG, "name": "Acme Org"},
        "team": {"external_key": "core-eng", "name": "Core Engineering"},
        "project": {"provider": "jira", "site_key": "acme-jira", "project_key": PROJECT,
                    "name": "Core Delivery"},
        "timezone": "UTC",
        "review_period": {
            "label": label, "starts_at": start, "ends_at_exclusive": end,
            "review_cutoff_at": cutoff, "source_cutoff_at": cutoff,
        },
        "configuration": {
            "planning_basis": {"key": "manual", "description": "Synthetic demo scope"},
            "stalled_threshold_complete_days": 5,
            "status_mapping": {"Open": "todo", "In Progress": "in_progress", "Done": "done"},
            "priority_mapping": {"High": "high"},
        },
        "source_completeness": {"scope_complete": True, "history_complete_by_default": True},
        "work_items": [
            _jira_issue(1, "Finish retry validation", "2026-03-05T10:00:00Z", "2026-03-12T18:00:00Z",
                        resolved="2026-03-17T10:00:00Z" if retries_done else None),
            _jira_issue(2, "Document rollback steps", "2026-03-06T10:00:00Z", "2026-03-27T18:00:00Z"),
        ],
    }


def _github_fixture(cutoff: str) -> dict[str, Any]:
    merged = "2026-03-12T11:00:00Z"
    pr = {
        "number": 1,
        "title": "CORE-1 Implement retry limits",
        "state": "closed",
        "created_at": "2026-03-09T10:00:00Z",
        "updated_at": merged,
        "closed_at": merged,
        "merged_at": merged,
        "head": {"ref": "retry-limits", "repo": {"full_name": REPO}},
        "base": {"ref": "main", "repo": {"full_name": REPO}},
        "user": {"login": "demo-engineer"},
        "commits": [],
        "reviews": [],
    }
    return export_github_rest_to_fixture(
        {"pull_requests": [pr], "total_count": 1, "has_next_page": False},
        GitHubExportConfig(source_instance_id="acme-gh", repository=REPO, source_cutoff_at=cutoff,
                           organization_key=ORG),
    )


def _write_fixture(path: Path, fixture: dict[str, Any]) -> Path:
    path.write_text(json.dumps(fixture, sort_keys=True), encoding="utf-8")
    return path


def _record_week_one(toolkit: OrbitV0Toolkit, label: str) -> tuple[str, str]:
    confirmed = {**SCOPE, "confirmed_by_human": True, "recorded_by": "demo-manager"}
    decision = toolkit.record_review_decision(
        **confirmed, review_label=label, idempotency_key="demo-week-one-decision",
        decision_statement="Keep CORE-1 open until staging retry validation passes.",
        linked_entity_ids=["CORE-1"],
    )
    if not decision["ok"]:
        raise OrbitStoreError("Could not record the Week 1 demo decision.")
    decision_id = decision["data"]["decision_id"]
    commitment = toolkit.create_commitment(
        **confirmed, origin_review_label=label, origin_decision_id=decision_id,
        idempotency_key="demo-week-one-commitment", owner="demo-engineer",
        summary="Publish the retry validation results in the release notes.",
        due_at="2026-03-25T18:00:00Z", verification_criteria="Release notes link the staging results.",
    )
    if not commitment["ok"]:
        raise OrbitStoreError("Could not record the Week 1 demo commitment.")
    return decision_id, commitment["data"]["commitment_id"]


def seed_demo_store(root: Path, *, force_fresh: bool = False) -> dict[str, Any]:
    root.mkdir(parents=True, exist_ok=True)
    orgs = root / "orgs"
    if orgs.is_symlink() or (orgs.exists() and (not orgs.is_dir() or any(orgs.iterdir()))):
        raise ValueError("The target store already contains organization data.")
    if force_fresh and any(root.iterdir()):
        raise ValueError("The target directory already contains files. --force-fresh requires an empty directory.")

    # Publish the store only after both snapshots and ledger records are ready.
    # Renaming a directory over a nonempty destination fails if another writer gets there first.
    with TemporaryDirectory(prefix=".orbit-demo-", dir=root) as staging:
        scratch = Path(staging)
        store = LocalOrbitStore(scratch / "store")
        prior, current = WEEKS
        jira_prior = _write_fixture(scratch / "jira-prior.json", _jira_fixture(prior, retries_done=False))
        github_prior = _write_fixture(scratch / "github-prior.json", _github_fixture(prior[3]))
        first = ingest_v0_snapshot(store=store, jira_fixture_path=jira_prior, github_fixture_path=github_prior)
        decision_id, commitment_id = _record_week_one(OrbitV0Toolkit(store), prior[0])

        jira_current = _write_fixture(scratch / "jira-current.json", _jira_fixture(current, retries_done=True))
        github_current = _write_fixture(scratch / "github-current.json", _github_fixture(current[3]))
        second = ingest_v0_snapshot(
            store=store, jira_fixture_path=jira_current, github_fixture_path=github_current,
            prior_jira_fixture_path=jira_prior, prior_review_label=prior[0],
        )
        mismatch = next(row for row in first["projection"]["track_b_findings"]
                        if row["rule_id"] == "ORBIT-XB-02")
        (store.root_dir / "orgs").rename(orgs)

    return {
        **SCOPE,
        "reviews": [
            {key: result[key] for key in (
                "review_label", "track_a_finding_count", "track_b_finding_count",
            )}
            for result in (first, second)
        ],
        "open_commitment_count": second["open_commitment_count"],
        "decision_id": decision_id,
        "commitment_id": commitment_id,
        "client_test_prompts": [
            f"Summarize the {prior[0]} CORE review for acme-org, including findings and decisions.",
            f"Show the evidence for finding {mismatch['finding_id']} in {prior[0]} for acme-org CORE.",
            f"Compare CORE {prior[0]} and {current[0]} for acme-org. What resolved and what carried forward?",
            f"Investigate CORE-1 in the {current[0]} CORE review for acme-org. What changed?",
            f"For acme-org CORE {prior[0]}, propose marking finding {mismatch['finding_id']} as DEFERRED "
            "with the rationale 'Wait for the staging retry validation.' Ask me to confirm before recording it. "
            "After approval, use a fresh session to check the disposition and who approved it (approved_by).",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--store-dir", type=Path, required=True, help="Target ORBIT store directory.")
    parser.add_argument("--force-fresh", action="store_true",
                        help="Require an entirely empty target directory before seeding.")
    args = parser.parse_args(argv)
    try:
        summary = seed_demo_store(args.store_dir, force_fresh=args.force_fresh)
    except (OSError, ValueError) as exc:
        print(f"Could not seed demo store. {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
