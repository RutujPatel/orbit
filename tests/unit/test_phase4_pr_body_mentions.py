"""Phase 4 tests: opt-in, noise-filtered, provenance-tagged PR body mention scanning.

All fixtures and payloads are 100% synthetic (acme-org / CORE / K8S / SEC_1).
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from shadow_orbit.evidence_types import (
    EntityRef,
    EvidenceObservation,
    GitHubPullRequestState,
    JiraIssueState,
    ObservationContext,
    ProvenanceRef,
    SourceInstance,
    serialize_evidence_bundle,
)
from shadow_orbit.evidence_assembly import assemble_evidence_bundle
from shadow_orbit.github_mentions import (
    MentionLexicalPolicy,
    resolve_github_jira_mentions,
)
from shadow_orbit.github_normalization import normalize_github_fixture
from shadow_orbit.github_validation import validate_github_fixture
from shadow_orbit.v0_ingest import ingest_v0_snapshot
from shadow_orbit.v0_store import LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit


REPO_ROOT = Path(__file__).resolve().parents[2]
LOADER_SCRIPT = REPO_ROOT / "scripts" / "load_v0_snapshot.py"

JIRA_SRC = SourceInstance("jira", "acme-jira")
GH_SRC = SourceInstance("github", "acme-gh")
JIRA_CTX = ObservationContext("obs-jira-p4", JIRA_SRC, source_cutoff_at=None)


def _jira_doc(*keys_and_statuses: tuple[str, str], project_key: str = "CORE") -> dict:
    items = []
    for idx, (k, st) in enumerate(keys_and_statuses, start=1):
        items.append(
            {
                "source_id": str(1000 + idx),
                "key": k,
                "title": f"Synthetic Jira {k}",
                "item_type": "Story",
                "priority": "High",
                "status": st,
                "assignee": "alice",
                "created_at": "2026-03-01T09:00:00Z",
                "updated_at": "2026-03-05T10:00:00Z",
                "resolved_at": "2026-03-05T10:00:00Z" if st == "Done" else None,
                "due_at": None,
                "planned_at_period_start": False,
                "history_complete": True,
                "changes": [],
            }
        )
    return {
        "contract_version": "shadow-jira-fixture-v1",
        "fixture_id": "synthetic-p4-jira",
        "organization": {"external_key": "acme-org", "name": "Acme Org"},
        "team": {"external_key": "core-eng", "name": "Core Eng"},
        "project": {
            "provider": "jira",
            "site_key": "acme-jira",
            "project_key": project_key,
            "name": "Core Delivery",
            "accepted_key_prefixes": ["CORE", "K8S", "SEC_1"],
        },
        "timezone": "UTC",
        "review_period": {
            "label": "2026-W12",
            "starts_at": "2026-03-01T00:00:00Z",
            "ends_at_exclusive": "2026-03-21T00:00:00Z",
            "review_cutoff_at": "2026-03-20T00:00:00Z",
            "source_cutoff_at": "2026-03-20T00:00:00Z",
        },
        "configuration": {
            "planning_basis": {"key": "manual", "description": "Synthetic test"},
            "stalled_threshold_complete_days": 5,
            "status_mapping": {"Open": "todo", "In Progress": "in_progress", "Done": "done"},
            "priority_mapping": {"High": "high", "Medium": "ordinary"},
        },
        "source_completeness": {"scope_complete": True, "history_complete_by_default": True},
        "work_items": items,
    }


def _gh_doc(pull_requests: list[dict]) -> dict:
    return {
        "contract_version": "shadow-github-fixture-v1",
        "fixture_id": "synthetic-p4-gh",
        "source_instance": {"source_kind": "github", "instance_id": "acme-gh"},
        "observation_context": {
            "observation_id": "obs-gh-p4",
            "source_cutoff_at": "2026-03-20T00:00:00Z",
        },
        "repositories": [
            {
                "repo_id": "acme/core-svc",
                "owner": "acme",
                "name": "core-svc",
                "pull_requests": pull_requests,
            }
        ],
    }


def _jira_obs(key: str) -> EvidenceObservation:
    from datetime import datetime, timezone

    dt = datetime(2026, 3, 1, 9, 0, 0, tzinfo=timezone.utc)
    return EvidenceObservation(
        entity_ref=EntityRef(JIRA_SRC, "jira_issue", key),
        observation_context=JIRA_CTX,
        observed_state=JiraIssueState(
            key=key,
            source_status="Open",
            status_category="todo",
            source_priority="High",
            priority_band="high",
            assignee="alice",
            created_at=dt,
            updated_at=dt,
        ),
        provenance_refs=(ProvenanceRef(JIRA_SRC, "obs-jira-p4", "synthetic-p4-jira", "work_items[0]"),),
    )


def test_phase4_default_off_backward_compatible_and_byte_identical_none_body(tmp_path: Path):
    gh_with_body = _gh_doc(
        [
            {
                "pr_id": "acme/core-svc/10",
                "number": 10,
                "title": "Improve request retries",
                "state": "merged",
                "created_at": "2026-03-02T10:00:00Z",
                "merged_at": "2026-03-04T10:00:00Z",
                "body": "Fixes CORE-42 via retry backoff.",
            }
        ]
    )
    norm_gh = normalize_github_fixture(validate_github_fixture(gh_with_body))
    policy_default = MentionLexicalPolicy(frozenset({"CORE"}))
    assert policy_default.include_pr_body_mentions is False

    rels, unres = resolve_github_jira_mentions(
        norm_gh, (_jira_obs("CORE-42"),), JIRA_SRC, policy_default
    )
    assert rels == ()
    assert unres == ()

    # When body is None/absent, serialized GitHubPullRequestState omits "body" for byte compatibility
    gh_no_body = _gh_doc(
        [
            {
                "pr_id": "acme/core-svc/11",
                "number": 11,
                "title": "No body PR",
                "state": "open",
                "created_at": "2026-03-02T10:00:00Z",
            }
        ]
    )
    norm_no_body = normalize_github_fixture(validate_github_fixture(gh_no_body))
    bundle = assemble_evidence_bundle(
        bundle_id="b-no-body",
        bundle_version="1.0.0",
        jira_context=JIRA_CTX,
        jira_observations=(_jira_obs("CORE-42"),),
        jira_quality_issues=(),
        github_fixture=norm_no_body,
    )
    ser = serialize_evidence_bundle(bundle)
    pr_obs_ser = next(
        o["observed_state"] for o in ser["observations"] if o["entity_ref"]["entity_kind"] == "github_pull_request"
    )
    assert "body" not in pr_obs_ser

    # Default ingest_v0_snapshot also ignores body mentions
    j_path = tmp_path / "jira.json"
    g_path = tmp_path / "gh.json"
    j_path.write_text(json.dumps(_jira_doc(("CORE-42", "Open"))), encoding="utf-8")
    g_path.write_text(json.dumps(gh_with_body), encoding="utf-8")
    out = ingest_v0_snapshot(store=LocalOrbitStore(tmp_path / "store"), jira_fixture_path=j_path, github_fixture_path=g_path)
    assert [f for f in out["projection"]["track_b_findings"] if f["rule_id"] == "ORBIT-XB-02"] == []


def test_phase4_opt_in_url_and_inline_code_extraction_with_body_provenance():
    gh = _gh_doc(
        [
            {
                "pr_id": "acme/core-svc/20",
                "number": 20,
                "title": "Harden queue worker",
                "state": "open",
                "created_at": "2026-03-02T10:00:00Z",
                "body": "Closes https://acme.atlassian.net/browse/CORE-42 and `K8S-12` / SEC_1-7",
            }
        ]
    )
    norm = normalize_github_fixture(validate_github_fixture(gh))
    policy = MentionLexicalPolicy(
        frozenset({"CORE", "K8S", "SEC_1"}),
        include_pr_body_mentions=True,
    )
    rels, unres = resolve_github_jira_mentions(
        norm,
        (_jira_obs("CORE-42"), _jira_obs("K8S-12"), _jira_obs("SEC_1-7")),
        JIRA_SRC,
        policy,
    )
    assert unres == ()
    assert {r.object_ref.entity_id for r in rels} == {"CORE-42", "K8S-12", "SEC_1-7"}
    for r in rels:
        assert r.kind == "mentions"
        assert r.basis == "lexical_match"
        assert [p.source_field_path for p in r.provenance_refs] == ["body"]


def test_phase4_noise_stripping_comments_fences_and_blockquotes():
    noisy_body = (
        "<!-- PR template instruction: Fixes CORE-101 -->\n"
        "Summary:\n"
        "```python\n"
        "# pasted log line referencing CORE-102\n"
        "```\n"
        "~~~bash\n"
        "echo CORE-103\n"
        "~~~\n"
        "> Quoted reply: Previously saw CORE-104 in staging.\n"
        "  > Indented quote mentioning CORE-104 too\n"
        "\n"
        "Resolves CORE-105 in production.\n"
    )
    gh = _gh_doc(
        [
            {
                "pr_id": "acme/core-svc/30",
                "number": 30,
                "title": "Patch connection pool",
                "state": "open",
                "created_at": "2026-03-02T10:00:00Z",
                "body": noisy_body,
            }
        ]
    )
    norm = normalize_github_fixture(validate_github_fixture(gh))
    policy = MentionLexicalPolicy(frozenset({"CORE"}), include_pr_body_mentions=True)
    jira_targets = tuple(_jira_obs(f"CORE-{n}") for n in range(101, 106))
    rels, unres = resolve_github_jira_mentions(norm, jira_targets, JIRA_SRC, policy)
    assert unres == ()
    assert [r.object_ref.entity_id for r in rels] == ["CORE-105"]
    assert [p.source_field_path for p in rels[0].provenance_refs] == ["body"]


def test_phase4_deduplicates_multi_field_mentions_across_title_and_body():
    gh = _gh_doc(
        [
            {
                "pr_id": "acme/core-svc/40",
                "number": 40,
                "title": "CORE-42 fix token cache",
                "state": "open",
                "created_at": "2026-03-02T10:00:00Z",
                "body": "Follow-up details for CORE-42.",
            }
        ]
    )
    norm = normalize_github_fixture(validate_github_fixture(gh))
    policy = MentionLexicalPolicy(frozenset({"CORE"}), include_pr_body_mentions=True)
    rels, _ = resolve_github_jira_mentions(norm, (_jira_obs("CORE-42"),), JIRA_SRC, policy)
    assert len(rels) == 1
    assert sorted(p.source_field_path or "" for p in rels[0].provenance_refs) == ["body", "title"]


@pytest.mark.parametrize("bad_body", [123, ["CORE-42"], {"text": "CORE-42"}, True])
def test_phase4_invalid_body_type_fails_closed_via_quarantine(bad_body):
    gh = _gh_doc(
        [
            {
                "pr_id": "acme/core-svc/50",
                "number": 50,
                "title": "Bad body PR",
                "state": "open",
                "created_at": "2026-03-02T10:00:00Z",
                "body": bad_body,
            }
        ]
    )
    val = validate_github_fixture(gh)
    assert len(val.quarantined_records) == 1
    q = val.quarantined_records[0]
    assert q.reason_code == "INVALID_FIELD_TYPE"
    assert q.entity_kind == "github_pull_request"
    assert q.source_id == "acme/core-svc/50"


def test_phase4_end_to_end_ingest_cli_and_mcp_payload_body_hygiene(tmp_path: Path):
    sentinel_body = "Resolves CORE-42 SECRET_SENTINEL_UNTRUSTED_PR_PROSE <!-- CORE-999 -->"
    j_path = tmp_path / "jira.json"
    g_path = tmp_path / "gh.json"
    j_path.write_text(json.dumps(_jira_doc(("CORE-42", "Open"))), encoding="utf-8")
    g_path.write_text(
        json.dumps(
            _gh_doc(
                [
                    {
                        "pr_id": "acme/core-svc/60",
                        "number": 60,
                        "title": "Ship fix without key in title",
                        "state": "merged",
                        "created_at": "2026-03-02T10:00:00Z",
                        "merged_at": "2026-03-06T10:00:00Z",
                        "body": sentinel_body,
                    }
                ]
            )
        ),
        encoding="utf-8",
    )

    # 1. Opted in via ingest_v0_snapshot triggers ORBIT-XB-02
    store = LocalOrbitStore(tmp_path / "store")
    out = ingest_v0_snapshot(
        store=store,
        jira_fixture_path=j_path,
        github_fixture_path=g_path,
        include_pr_body_mentions=True,
    )
    xb02 = [f for f in out["projection"]["track_b_findings"] if f["rule_id"] == "ORBIT-XB-02"]
    assert len(xb02) == 1

    # 2. MCP read tools NEVER leak raw PR body prose into pull_request_summaries or code_entities
    toolkit = OrbitV0Toolkit(store)
    summary_json = json.dumps(toolkit.get_review_summary("acme-org", "CORE", "2026-W12")["data"])
    investigate_json = json.dumps(
        toolkit.investigate_delivery_question("acme-org", "CORE", "2026-W12")["data"]
    )
    assert "SECRET_SENTINEL_UNTRUSTED_PR_PROSE" not in summary_json
    assert "SECRET_SENTINEL_UNTRUSTED_PR_PROSE" not in investigate_json
    for pr_row in toolkit.get_review_summary("acme-org", "CORE", "2026-W12")["data"]["pull_request_summaries"]:
        assert "body" not in pr_row
    for ce_row in toolkit.investigate_delivery_question("acme-org", "CORE", "2026-W12")["data"]["code_entities"]:
        assert "body" not in ce_row

    # 3. CLI flag --include-pr-body-mentions works end-to-end
    spec = importlib.util.spec_from_file_location("load_v0_snapshot_cli", LOADER_SCRIPT)
    assert spec is not None and spec.loader is not None
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)

    cli_store = tmp_path / "cli_store"
    rc = cli_mod.main(
        [
            "--store-dir",
            str(cli_store),
            "--jira-fixture",
            str(j_path),
            "--github-fixture",
            str(g_path),
            "--include-pr-body-mentions",
        ]
    )
    assert rc == 0
    cli_snap = LocalOrbitStore(cli_store).load_review_snapshot("acme-org", "CORE", "2026-W12")
    assert any(f["rule_id"] == "ORBIT-XB-02" for f in cli_snap["projection"]["track_b_findings"])
