"""Targeted regression & adversarial tests for Wave 1 Engine Audit Remediation."""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

import pytest

from shadow_orbit.cross_system_fusion import correlate_cross_system_evidence
from shadow_orbit.evaluation import calculate_supporting_facts, evaluate_stalled_work
from shadow_orbit.evidence_assembly import (
    assemble_evidence_bundle,
    validate_evidence_bundle,
)
from shadow_orbit.evidence_evaluation import evaluate_evidence_bundle
from shadow_orbit.evidence_types import (
    CodeChangeState,
    CrossSystemStateAlignment,
    EntityRef,
    EvidenceBundle,
    EvidenceObservation,
    EvidenceRelationship,
    GitHubCommitState,
    GitHubPullRequestState,
    JiraIssueState,
    ObservationContext,
    ProvenanceRef,
    QualityIssue,
    RepositoryEvolutionRelationship,
    RepositoryProvenanceRef,
    SourceInstance,
    UnresolvedReference,
    compute_relationship_id,
    deserialize_repository_evolution_relationship,
    serialize_evidence_bundle,
    validate_repository_evolution_relationship,
    verify_provenance_file_digest,
)
from shadow_orbit.github_mentions import MentionLexicalPolicy
from shadow_orbit.github_normalization import normalize_github_fixture
from shadow_orbit.github_relationships import resolve_github_relationships
from shadow_orbit.github_validation import validate_github_fixture
from shadow_orbit.jira_evidence_adapter import adapt_jira_evidence
from shadow_orbit.normalization import normalize_fixture
from shadow_orbit.provenance_dereference import dereference_locator, parse_locator
from shadow_orbit.temporal import blocked_since, status_at_period_end
from shadow_orbit.types import Change, ReviewPeriod, WorkItem
from shadow_orbit.validation import validate_fixture


UTC = timezone.utc


def _dt(year: int, month: int, day: int, hour: int = 12) -> datetime:
    return datetime(year, month, day, hour, 0, 0, tzinfo=UTC)


def _valid_sha() -> str:
    return hashlib.sha256(b"fixture-bytes").hexdigest()


def _jira_state(
    key: str,
    status: str = "Open",
    status_cat: str = "todo",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
    resolved_at: datetime | None = None,
) -> JiraIssueState:
    return JiraIssueState(
        key=key,
        source_status=status,
        source_priority="High",
        status_category=status_cat,
        priority_band="high",
        assignee=None,
        created_at=created_at,  # type: ignore[arg-type]
        updated_at=updated_at or _dt(2026, 2, 2),
        resolved_at=resolved_at,
    )


# ── 1. github_relationships.py ──────────────────────────────────────


class TestGitHubRelationshipsRemediation:
    def test_owner_repo_id_resolves_all_structural_relationships(self):
        doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-owner-repo",
            "source_instance": {"source_kind": "github", "instance_id": "gh-inst"},
            "observation_context": {"observation_id": "obs-gh"},
            "repositories": [
                {
                    "repo_id": "apache/flink",
                    "owner": "apache",
                    "name": "flink",
                    "default_branch": "master",
                    "branches": [
                        {"name": "master", "head_commit_id": "sha-base"},
                        {"name": "release/1.14.0", "head_commit_id": "sha-head"},
                    ],
                    "commits": [
                        {"sha": "sha-base", "message": "base commit", "committed_at": "2026-02-01T10:00:00Z"},
                        {"sha": "sha-head", "message": "head commit", "committed_at": "2026-02-02T10:00:00Z"},
                    ],
                    "pull_requests": [
                        {
                            "number": 42,
                            "title": "Fix state backend",
                            "state": "open",
                            "target_branch": "master",
                            "source_branch": "release/1.14.0",
                            "base_commit_sha": "sha-base",
                            "head_commit_sha": "sha-head",
                            "pull_request_commits": [{"sha": "sha-head"}],
                            "reviews": [
                                {"review_id": "rev-9", "state": "APPROVED", "submitted_at": "2026-02-02T12:00:00Z"}
                            ],
                        }
                    ],
                }
            ],
        }
        norm = normalize_github_fixture(validate_github_fixture(doc))
        rels, unres = resolve_github_relationships(norm)

        assert unres == ()
        kinds = {r.kind: r for r in rels}
        assert "belongs_to_repository" in kinds
        assert kinds["review_of"].object_ref.entity_id == "apache/flink/42"
        assert kinds["has_base_branch"].object_ref.entity_id == "apache/flink/master"
        assert kinds["has_head_branch"].object_ref.entity_id == "apache/flink/release/1.14.0"
        assert kinds["contains_commit"].object_ref.entity_id == "apache/flink/sha-head"
        assert kinds["has_head_commit"].object_ref.entity_id == "apache/flink/sha-head"
        assert kinds["has_base_commit"].object_ref.entity_id == "apache/flink/sha-base"

    def test_fork_pr_without_head_repository_id_does_not_claim_host_head_commit(self):
        doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-fork-head-commit",
            "source_instance": {"source_kind": "github", "instance_id": "gh-inst"},
            "observation_context": {"observation_id": "obs-gh"},
            "repositories": [
                {
                    "repo_id": "org/host",
                    "owner": "org",
                    "name": "host",
                    "branches": [{"name": "main"}],
                    "commits": [{"sha": "fork-sha", "message": "colliding sha"}],
                    "pull_requests": [
                        {
                            "number": 7,
                            "title": "Fork PR",
                            "state": "open",
                            "target_branch": "main",
                            "source_branch": "feat",
                            "head_commit_sha": "fork-sha",
                            "is_fork": True,
                            "head_repository_id": None,
                        }
                    ],
                }
            ],
        }
        norm = normalize_github_fixture(validate_github_fixture(doc))
        rels, unres = resolve_github_relationships(norm)

        assert not any(r.kind == "has_head_commit" for r in rels)
        head_commit_unres = [u for u in unres if u.relationship_kind == "has_head_commit"]
        assert len(head_commit_unres) == 1
        assert "fork" in head_commit_unres[0].reason.lower()


# ── 2. evidence_evaluation.py ───────────────────────────────────────


class TestEvidenceEvaluationRemediation:
    def test_xb02_triggers_on_rest_merged_pr_state_closed_with_merged_at(self):
        jira_inst = SourceInstance(source_kind="jira", instance_id="jira-1")
        gh_inst = SourceInstance(source_kind="github", instance_id="gh-1")
        jira_ctx = ObservationContext(observation_id="obs-j", source_instance=jira_inst)
        gh_ctx = ObservationContext(observation_id="obs-g", source_instance=gh_inst)

        jira_ref = EntityRef(source_instance=jira_inst, entity_kind="jira_issue", entity_id="PLAT-10")
        pr_ref = EntityRef(source_instance=gh_inst, entity_kind="github_pull_request", entity_id="repo/10")

        jira_obs = EvidenceObservation(
            entity_ref=jira_ref,
            observation_context=jira_ctx,
            observed_state=_jira_state(
                "PLAT-10",
                status="In Progress",
                status_cat="in_progress",
                created_at=_dt(2026, 2, 1),
                updated_at=_dt(2026, 2, 2),
            ),
            provenance_refs=(ProvenanceRef(source_instance=jira_inst, observation_id="obs-j"),),
        )
        pr_obs = EvidenceObservation(
            entity_ref=pr_ref,
            observation_context=gh_ctx,
            observed_state=GitHubPullRequestState(
                number=10,
                title="Merged via REST representation",
                state="closed",
                created_at=_dt(2026, 2, 1),
                merged_at=_dt(2026, 2, 3),
            ),
            provenance_refs=(ProvenanceRef(source_instance=gh_inst, observation_id="obs-g"),),
        )
        rel = EvidenceRelationship(
            subject_ref=pr_ref,
            object_ref=jira_ref,
            kind="mentions",
            basis="lexical_match",
            subject_observation_id="obs-g",
            object_observation_id="obs-j",
            provenance_refs=pr_obs.provenance_refs,
        )
        bundle = EvidenceBundle(
            bundle_id="b-xb02-rest",
            bundle_version="1.0.0",
            observation_contexts=(jira_ctx, gh_ctx),
            observations=(jira_obs, pr_obs),
            relationships=(rel,),
        )
        res = evaluate_evidence_bundle(bundle)
        assert any(f.rule_id == "ORBIT-XB-02" and f.disposition == "TRIGGERED" for f in res.findings)

    def test_unresolved_reference_does_not_contaminate_with_github_instance(self):
        jira_inst = SourceInstance(source_kind="jira", instance_id="jira-prod")
        gh_inst = SourceInstance(source_kind="github", instance_id="gh-prod")
        jira_ctx = ObservationContext(observation_id="obs-j", source_instance=jira_inst)
        gh_ctx = ObservationContext(observation_id="obs-g", source_instance=gh_inst)
        pr_ref = EntityRef(source_instance=gh_inst, entity_kind="github_pull_request", entity_id="repo/1")
        pr_obs = EvidenceObservation(
            entity_ref=pr_ref,
            observation_context=gh_ctx,
            observed_state=GitHubPullRequestState(number=1, title="Refs PLAT-999", state="open"),
            provenance_refs=(ProvenanceRef(source_instance=gh_inst, observation_id="obs-g"),),
        )

        # Unique Jira context resolves target_ref to Jira instance
        unres_jira = UnresolvedReference(
            source_ref=pr_ref,
            source_observation_id="obs-g",
            target_entity_kind="jira_issue",
            target_identifier="PLAT-999",
            relationship_kind="mentions",
            reason="Not observed",
            provenance_refs=pr_obs.provenance_refs,
        )
        bundle = EvidenceBundle(
            bundle_id="b-unres-clean",
            bundle_version="1.0.0",
            observation_contexts=(jira_ctx, gh_ctx),
            observations=(pr_obs,),
            unresolved_references=(unres_jira,),
        )
        res = evaluate_evidence_bundle(bundle)
        assert len(res.suppressed_evaluations) == 1
        assert res.suppressed_evaluations[0].subject_ref.source_instance == jira_inst

        # No Jira context falls back to source_kind="jira", instance_id="unresolved"
        bundle_no_jira = EvidenceBundle(
            bundle_id="b-unres-no-jira",
            bundle_version="1.0.0",
            observation_contexts=(gh_ctx,),
            observations=(pr_obs,),
            unresolved_references=(unres_jira,),
        )
        res2 = evaluate_evidence_bundle(bundle_no_jira)
        assert res2.suppressed_evaluations[0].subject_ref.source_instance == SourceInstance(
            source_kind="jira", instance_id="unresolved"
        )

        # Generic work_item with no non-github context falls back to unknown/unresolved
        cc_ref = EntityRef(source_instance=gh_inst, entity_kind="code_change", entity_id="mr/1")
        cc_obs = EvidenceObservation(
            entity_ref=cc_ref,
            observation_context=gh_ctx,
            observed_state=CodeChangeState(identifier="1", state="open", title="MR"),
            provenance_refs=pr_obs.provenance_refs,
        )
        unres_wi = UnresolvedReference(
            source_ref=cc_ref,
            source_observation_id="obs-g",
            target_entity_kind="work_item",
            target_identifier="WI-1",
            relationship_kind="mentions",
            reason="Not observed",
            provenance_refs=pr_obs.provenance_refs,
        )
        bundle_wi = EvidenceBundle(
            bundle_id="b-unres-wi",
            bundle_version="1.0.0",
            observation_contexts=(gh_ctx,),
            observations=(cc_obs,),
            unresolved_references=(unres_wi,),
        )
        res3 = evaluate_evidence_bundle(bundle_wi)
        assert res3.suppressed_evaluations[0].subject_ref.source_instance == SourceInstance(
            source_kind="unknown", instance_id="unresolved"
        )

    def test_stale_finding_id_hashes_suppressed_and_differs_from_triggered(self):
        jira_inst = SourceInstance(source_kind="jira", instance_id="j1")
        gh_inst = SourceInstance(source_kind="github", instance_id="g1")
        j_ctx = ObservationContext(observation_id="oj", source_instance=jira_inst)
        g_ctx = ObservationContext(observation_id="og", source_instance=gh_inst)
        j_ref = EntityRef(source_instance=jira_inst, entity_kind="jira_issue", entity_id="PLAT-1")
        pr_ref = EntityRef(source_instance=gh_inst, entity_kind="github_pull_request", entity_id="repo/1")

        pr_obs = EvidenceObservation(
            entity_ref=pr_ref,
            observation_context=g_ctx,
            observed_state=GitHubPullRequestState(number=1, title="Open PR", state="open"),
            provenance_refs=(ProvenanceRef(source_instance=gh_inst, observation_id="og"),),
        )
        rel = EvidenceRelationship(
            subject_ref=pr_ref,
            object_ref=j_ref,
            kind="mentions",
            basis="lexical_match",
            subject_observation_id="og",
            object_observation_id="oj",
            provenance_refs=pr_obs.provenance_refs,
        )
        fresh_jira = EvidenceObservation(
            entity_ref=j_ref,
            observation_context=j_ctx,
            observed_state=_jira_state(
                "PLAT-1", status="Done", status_cat="done",
                created_at=_dt(2026, 2, 1), updated_at=_dt(2026, 2, 2), resolved_at=_dt(2026, 2, 2),
            ),
            provenance_refs=(ProvenanceRef(source_instance=jira_inst, observation_id="oj"),),
        )
        stale_qi = QualityIssue(code="invalid", message="stale", subject_scope="provenance:temporal")
        stale_jira = EvidenceObservation(
            entity_ref=j_ref,
            observation_context=j_ctx,
            observed_state=fresh_jira.observed_state,
            provenance_refs=fresh_jira.provenance_refs,
            quality_issues=(stale_qi,),
        )

        res_fresh = evaluate_evidence_bundle(
            EvidenceBundle("bf", "1", (j_ctx, g_ctx), (fresh_jira, pr_obs), (rel,))
        )
        res_stale = evaluate_evidence_bundle(
            EvidenceBundle("bs", "1", (j_ctx, g_ctx), (stale_jira, pr_obs), (rel,))
        )
        assert res_fresh.findings[0].disposition == "TRIGGERED"
        assert res_stale.suppressed_evaluations[0].disposition == "SUPPRESSED"
        assert res_fresh.findings[0].finding_id != res_stale.suppressed_evaluations[0].finding_id

    def test_xb03_does_not_misclassify_open_pr_with_committed_at_as_commit(self):
        jira_inst = SourceInstance(source_kind="jira", instance_id="j1")
        gh_inst = SourceInstance(source_kind="github", instance_id="g1")
        j_ctx = ObservationContext(observation_id="oj", source_instance=jira_inst)
        g_ctx = ObservationContext(observation_id="og", source_instance=gh_inst)
        j_ref = EntityRef(source_instance=jira_inst, entity_kind="jira_issue", entity_id="PLAT-2")
        cc_ref = EntityRef(source_instance=gh_inst, entity_kind="code_change", entity_id="repo/2")

        jira_obs = EvidenceObservation(
            entity_ref=j_ref,
            observation_context=j_ctx,
            observed_state=_jira_state(
                "PLAT-2", status="Done", status_cat="done",
                created_at=_dt(2026, 2, 1), updated_at=_dt(2026, 2, 2), resolved_at=_dt(2026, 2, 2),
            ),
            provenance_refs=(ProvenanceRef(source_instance=jira_inst, observation_id="oj"),),
        )
        cc_obs = EvidenceObservation(
            entity_ref=cc_ref,
            observation_context=g_ctx,
            observed_state=CodeChangeState(
                change_type="pull_request",
                identifier="2",
                state="open",
                title="Open PR carrying committed_at",
                committed_at=_dt(2026, 2, 5),
                merged_at=None,
            ),
            provenance_refs=(ProvenanceRef(source_instance=gh_inst, observation_id="og"),),
        )
        rel = EvidenceRelationship(
            subject_ref=cc_ref,
            object_ref=j_ref,
            kind="mentions",
            basis="declared_mention",
            subject_observation_id="og",
            object_observation_id="oj",
            provenance_refs=cc_obs.provenance_refs,
        )
        res = evaluate_evidence_bundle(
            EvidenceBundle("b-open-pr-committed", "1", (j_ctx, g_ctx), (jira_obs, cc_obs), (rel,))
        )
        assert not any(f.rule_id == "ORBIT-XB-03" for f in res.findings)
        assert any(f.rule_id == "ORBIT-XB-01" for f in res.findings)

    def test_ambiguous_commit_pair_emits_xb03_rule_id(self):
        jira_inst = SourceInstance(source_kind="jira", instance_id="j1")
        gh_inst = SourceInstance(source_kind="github", instance_id="g1")
        j_ctx1 = ObservationContext(observation_id="oj1", source_instance=jira_inst)
        j_ctx2 = ObservationContext(observation_id="oj2", source_instance=jira_inst)
        g_ctx = ObservationContext(observation_id="og", source_instance=gh_inst)
        j_ref = EntityRef(source_instance=jira_inst, entity_kind="jira_issue", entity_id="PLAT-3")
        c_ref = EntityRef(source_instance=gh_inst, entity_kind="github_commit", entity_id="repo/abc12345")

        j1 = EvidenceObservation(
            entity_ref=j_ref, observation_context=j_ctx1,
            observed_state=_jira_state(
                "PLAT-3", status="Done", status_cat="done",
                created_at=_dt(2026, 2, 1), updated_at=_dt(2026, 2, 2), resolved_at=_dt(2026, 2, 2),
            ),
            provenance_refs=(ProvenanceRef(source_instance=jira_inst, observation_id="oj1"),),
        )
        j2 = EvidenceObservation(
            entity_ref=j_ref, observation_context=j_ctx2,
            observed_state=j1.observed_state,
            provenance_refs=(ProvenanceRef(source_instance=jira_inst, observation_id="oj2"),),
        )
        c1 = EvidenceObservation(
            entity_ref=c_ref, observation_context=g_ctx,
            observed_state=GitHubCommitState(sha="abc12345", message="fix PLAT-3", committed_at=_dt(2026, 2, 4)),
            provenance_refs=(ProvenanceRef(source_instance=gh_inst, observation_id="og"),),
        )
        rel = EvidenceRelationship(
            subject_ref=c_ref, object_ref=j_ref, kind="mentions", basis="lexical_match",
            subject_observation_id="og", object_observation_id="oj1", provenance_refs=c1.provenance_refs,
        )
        res = evaluate_evidence_bundle(
            EvidenceBundle("b-ambig-commit", "1", (j_ctx1, j_ctx2, g_ctx), (j1, j2, c1), (rel,))
        )
        assert len(res.suppressed_evaluations) == 1
        assert res.suppressed_evaluations[0].rule_id == "ORBIT-XB-03"
        assert res.suppressed_evaluations[0].sufficiency == "AMBIGUOUS"


# ── 3. provenance_dereference.py ────────────────────────────────────


class TestProvenanceDereferenceRemediation:
    def test_dotted_repo_and_branch_locator_parses_and_resolves(self):
        fixture = {
            "repositories": [
                {
                    "repo_id": "vercel/next.js",
                    "owner": "vercel",
                    "name": "next.js",
                    "branches": [{"name": "release/1.14.0"}],
                }
            ]
        }
        segments, err = parse_locator("repositories[vercel/next.js].branches[release/1.14.0]")
        assert err is None
        assert len(segments) == 2
        assert segments[0].selector == "vercel/next.js"
        assert segments[1].selector == "release/1.14.0"

        gh_inst = SourceInstance(source_kind="github", instance_id="gh")
        ref = EntityRef(source_instance=gh_inst, entity_kind="github_branch", entity_id="vercel/next.js/release/1.14.0")
        res = dereference_locator(
            "repositories[vercel/next.js].branches[release/1.14.0]",
            fixture,
            expected_entity_ref=ref,
        )
        assert res.is_resolved

    def test_inv_id_03_rejects_cross_repo_and_cross_pr_identity_spoofing(self):
        fixture = {
            "repositories": [
                {
                    "repo_id": "org/repo-a",
                    "owner": "org",
                    "name": "repo-a",
                    "branches": [{"name": "main"}],
                    "commits": [{"sha": "sharedsha"}],
                    "pull_requests": [
                        {"number": 1, "reviews": [{"review_id": "r1"}]},
                        {"number": 2, "reviews": [{"review_id": "r1"}]},
                    ],
                },
                {
                    "repo_id": "org/repo-b",
                    "owner": "org",
                    "name": "repo-b",
                    "branches": [{"name": "main"}],
                    "commits": [{"sha": "sharedsha"}],
                    "pull_requests": [{"number": 1, "reviews": [{"review_id": "r1"}]}],
                },
            ]
        }
        gh_inst = SourceInstance(source_kind="github", instance_id="gh")

        # Claiming repo-a entities via repo-b locator must fail INV-ID-03
        for kind, eid, loc in (
            ("github_branch", "org/repo-a/main", "repositories[1].branches[0]"),
            ("github_commit", "org/repo-a/sharedsha", "repositories[1].commits[0]"),
            ("github_pull_request", "org/repo-a/1", "repositories[1].pull_requests[0]"),
            ("github_review", "org/repo-a/1/r1", "repositories[1].pull_requests[0].reviews[0]"),
            ("github_review", "org/repo-a/1/r1", "repositories[0].pull_requests[1].reviews[0]"),
            ("github_review", "r1", "repositories[0].pull_requests[0].reviews[0]"),
        ):
            res = dereference_locator(
                loc, fixture, expected_entity_ref=EntityRef(gh_inst, kind, eid)
            )
            assert res.status == "INVALID", f"Expected INVALID for {kind} {eid} at {loc}, got {res}"

    def test_stale_cutoff_fails_closed_on_naive_dt_and_checks_extended_timestamp_fields(self):
        # Naive timestamp -> INVALID (never silently swallowed)
        naive_fix = {"work_items": [{"key": "A-1", "updated_at": "2026-02-01T10:00:00"}]}
        res_naive = dereference_locator("work_items[0]", naive_fix, source_cutoff_at=_dt(2026, 2, 10))
        assert res_naive.status == "INVALID"
        assert res_naive.quality_issue is not None
        assert res_naive.quality_issue.code == "invalid"

        # Raw Jira fields.updated postdating cutoff -> STALE
        raw_jira = {"work_items": [{"key": "A-2", "fields": {"updated": "2026-02-15T10:00:00Z"}}]}
        assert dereference_locator("work_items[0]", raw_jira, source_cutoff_at=_dt(2026, 2, 10)).status == "STALE"

        # PR merged_at & review submitted_at postdating cutoff -> STALE
        gh_merged = {"repositories": [{"repo_id": "r", "pull_requests": [{"number": 1, "merged_at": "2026-02-15T10:00:00Z", "reviews": [{"review_id": "rev1", "submitted_at": "2026-02-16T10:00:00Z"}]}]}]}
        assert dereference_locator("repositories[0].pull_requests[0]", gh_merged, source_cutoff_at=_dt(2026, 2, 10)).status == "STALE"
        assert dereference_locator("repositories[0].pull_requests[0].reviews[0]", gh_merged, source_cutoff_at=_dt(2026, 2, 10)).status == "STALE"


# ── 4. evidence_types.py & evidence_assembly.py ─────────────────────


class TestEvidenceTypesAndAssemblyRemediation:
    def test_verify_provenance_file_digest_blocks_traversal_and_absolute_paths(self, tmp_path: Path):
        base = tmp_path / "base"
        outside = tmp_path / "secret.txt"
        base.mkdir()
        outside.write_bytes(b"secret")
        inside = base / "valid.json"
        inside.write_bytes(b"valid")

        outside_sha = hashlib.sha256(b"secret").hexdigest()
        inside_sha = hashlib.sha256(b"valid").hexdigest()
        gh_inst = SourceInstance(source_kind="github", instance_id="gh")

        bad_rel = RepositoryProvenanceRef(gh_inst, "../secret.txt", "work_items[0]", outside_sha)
        bad_abs = RepositoryProvenanceRef(gh_inst, str(outside), "work_items[0]", outside_sha)
        good_rel = RepositoryProvenanceRef(gh_inst, "valid.json", "work_items[0]", inside_sha)

        assert verify_provenance_file_digest(bad_rel, base_dir=str(base)) is False
        assert verify_provenance_file_digest(bad_abs, base_dir=str(base)) is False
        assert verify_provenance_file_digest(good_rel, base_dir=str(base)) is True

    def test_repository_evolution_enforces_inv_gr_03_and_verification_status(self):
        inst = SourceInstance(source_kind="github", instance_id="gh")
        src = EntityRef(inst, "repository", "org/a")
        tgt = EntityRef(inst, "repository", "org/b")
        prov = (RepositoryProvenanceRef(inst, "f.json", "repositories[0]", _valid_sha()),)
        rel_id = compute_relationship_id("gh", "FORK", "org/a", "org/b")

        with pytest.raises(ValueError, match="INV-GR-03"):
            RepositoryEvolutionRelationship(
                relationship_id=rel_id,
                relationship_family="REPOSITORY_TOPOLOGY",
                relationship_type="FORK",
                source_repository=src,
                target_repository=tgt,
                directionality="DIRECTED_FORWARD",
                transitivity_rule="TRANSITIVE_PERMITTED",
                verification_status="PROVEN",
                observed_at=_dt(2026, 2, 1),
                provenance_refs=prov,
            )

        with pytest.raises(ValueError, match="Unknown verification_status"):
            RepositoryEvolutionRelationship(
                relationship_id=rel_id,
                relationship_family="REPOSITORY_TOPOLOGY",
                relationship_type="FORK",
                source_repository=src,
                target_repository=tgt,
                directionality="DIRECTED_FORWARD",
                transitivity_rule="STRICTLY_NON_TRANSITIVE",
                verification_status="MADE_UP",  # type: ignore[arg-type]
                observed_at=_dt(2026, 2, 1),
                provenance_refs=prov,
            )

    def test_deserialize_repository_evolution_fails_closed_on_missing_firewall_keys(self):
        inst = SourceInstance(source_kind="github", instance_id="gh")
        rel = RepositoryEvolutionRelationship.create(
            relationship_family="REPOSITORY_TOPOLOGY",
            relationship_type="FORK",
            source_repository=EntityRef(inst, "repository", "org/a"),
            target_repository=EntityRef(inst, "repository", "org/b"),
            verification_status="PROVEN",
            observed_at=_dt(2026, 2, 1),
            provenance_refs=(RepositoryProvenanceRef(inst, "f.json", "repositories[0]", _valid_sha()),),
        )
        raw = rel.to_dict()
        del raw["semantic_firewall"]["state_transfer_forbidden"]
        with pytest.raises(ValueError, match="semantic_firewall"):
            deserialize_repository_evolution_relationship(raw)

        raw_no_fw = rel.to_dict()
        del raw_no_fw["semantic_firewall"]
        with pytest.raises(ValueError, match="semantic_firewall"):
            deserialize_repository_evolution_relationship(raw_no_fw)

    def test_validate_evidence_bundle_accepts_declared_mention_and_structural_containment(self):
        j_inst = SourceInstance("jira", "j1")
        g_inst = SourceInstance("github", "g1")
        j_ctx = ObservationContext("oj", j_inst)
        g_ctx = ObservationContext("og", g_inst)
        j_ref = EntityRef(j_inst, "jira_issue", "PLAT-1")
        pr_ref = EntityRef(g_inst, "github_pull_request", "repo/1")
        repo_ref = EntityRef(g_inst, "github_repository", "repo")

        j_obs = EvidenceObservation(
            j_ref, j_ctx,
            _jira_state("PLAT-1", "Done", "done", _dt(2026, 2, 1), _dt(2026, 2, 2)),
            provenance_refs=(ProvenanceRef(j_inst, "oj"),),
        )
        pr_obs = EvidenceObservation(
            pr_ref, g_ctx,
            GitHubPullRequestState(number=1, title="PR", state="open"),
            provenance_refs=(ProvenanceRef(g_inst, "og"),),
        )
        from shadow_orbit.evidence_types import GitHubRepositoryState
        repo_obs = EvidenceObservation(
            repo_ref, g_ctx,
            GitHubRepositoryState(owner="o", name="r"),
            provenance_refs=(ProvenanceRef(g_inst, "og"),),
        )
        rel_mention = EvidenceRelationship(pr_ref, j_ref, "mentions", "declared_mention", "og", "oj", pr_obs.provenance_refs)
        rel_struct = EvidenceRelationship(pr_ref, repo_ref, "belongs_to_repository", "structural_containment", "og", "og", pr_obs.provenance_refs)

        bundle = EvidenceBundle(
            "b-bases", "1.0.0", (j_ctx, g_ctx), (j_obs, pr_obs, repo_obs), (rel_mention, rel_struct)
        )
        assert validate_evidence_bundle(bundle) == ()

    def test_multi_instance_permutation_invariance_in_serialization(self):
        inst_a = SourceInstance("linear", "lin-a")
        inst_b = SourceInstance("jira", "lin-a")  # same instance_id, different source_kind
        ctx_a = ObservationContext("oa", inst_a)
        ctx_b = ObservationContext("ob", inst_b)
        ref_a = EntityRef(inst_a, "work_item", "ITEM-1")
        ref_b = EntityRef(inst_b, "jira_issue", "ITEM-1")
        state_j = _jira_state("ITEM-1", "Done", "done", _dt(2026, 2, 1), _dt(2026, 2, 2))
        obs_a = EvidenceObservation(ref_a, ctx_a, state_j, provenance_refs=(ProvenanceRef(inst_a, "oa"),))
        obs_b = EvidenceObservation(ref_b, ctx_b, state_j, provenance_refs=(ProvenanceRef(inst_b, "ob"),))

        b1 = assemble_evidence_bundle("b", "1.0", jira_context=ctx_b, jira_observations=(obs_b, obs_a))
        b2 = assemble_evidence_bundle("b", "1.0", jira_context=ctx_b, jira_observations=(obs_a, obs_b))
        assert json.dumps(serialize_evidence_bundle(b1), sort_keys=True) == json.dumps(serialize_evidence_bundle(b2), sort_keys=True)

    def test_repository_relationships_in_memory_order_invariant_across_source_instances(self):
        gh_inst = SourceInstance(source_kind="github", instance_id="inst-b")
        gl_inst = SourceInstance(source_kind="gitlab", instance_id="inst-a")
        prov_gh = RepositoryProvenanceRef(gh_inst, "f-gh.json", "repositories[0]", _valid_sha())
        prov_gl = RepositoryProvenanceRef(gl_inst, "f-gl.json", "repositories[0]", _valid_sha())

        rel_gh = RepositoryEvolutionRelationship.create(
            relationship_family="REPOSITORY_TOPOLOGY",
            relationship_type="FORK",
            source_repository=EntityRef(gh_inst, "repository", "org/a"),
            target_repository=EntityRef(gh_inst, "repository", "org/b"),
            verification_status="PROVEN",
            observed_at=_dt(2026, 2, 1),
            provenance_refs=(prov_gl, prov_gh),
        )
        rel_gl = RepositoryEvolutionRelationship.create(
            relationship_family="REPOSITORY_TOPOLOGY",
            relationship_type="FORK",
            source_repository=EntityRef(gl_inst, "repository", "org/a"),
            target_repository=EntityRef(gl_inst, "repository", "org/b"),
            verification_status="PROVEN",
            observed_at=_dt(2026, 2, 1),
            provenance_refs=(prov_gl,),
        )

        # Ensure relationship_id order opposes (source_kind, instance_id) order
        assert rel_gl.relationship_id < rel_gh.relationship_id

        b1 = assemble_evidence_bundle("b-repo", "1.0", repository_relationships=(rel_gl, rel_gh))
        b2 = assemble_evidence_bundle("b-repo", "1.0", repository_relationships=(rel_gh, rel_gl))

        assert b1.repository_relationships == b2.repository_relationships
        assert [r.relationship_id for r in b1.repository_relationships] == [
            rel_gh.relationship_id,
            rel_gl.relationship_id,
        ]
        assert b1.repository_relationships[0].provenance_refs == (prov_gh, prov_gl)


# ── 5. cross_system_fusion.py ───────────────────────────────────────


class TestCrossSystemFusionRemediation:
    def test_unknown_not_false_on_open_pr_with_unknown_jira_status_and_missing_created_at(self):
        jira_inst = SourceInstance("jira", "j1")
        gh_inst = SourceInstance("github", "g1")
        j_ctx = ObservationContext("oj", jira_inst)
        j_ref = EntityRef(jira_inst, "jira_issue", "PLAT-50")

        jira_obs = EvidenceObservation(
            j_ref, j_ctx,
            _jira_state("PLAT-50", "CustomWaiting", "unknown", _dt(2026, 2, 1), _dt(2026, 2, 2)),
            provenance_refs=(ProvenanceRef(jira_inst, "oj"),),
        )
        # Case A: Open PR + unknown jira status category
        gh_doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-f",
            "source_instance": {"source_kind": "github", "instance_id": "g1"},
            "observation_context": {"observation_id": "og"},
            "repositories": [
                {
                    "repo_id": "r1",
                    "owner": "o",
                    "name": "r",
                    "pull_requests": [
                        {"number": 50, "title": "Fix PLAT-50", "state": "open", "created_at": "2026-02-02T10:00:00Z"}
                    ],
                }
            ],
        }
        gh_norm = normalize_github_fixture(validate_github_fixture(gh_doc))
        res = correlate_cross_system_evidence(
            (jira_obs,), gh_norm, MentionLexicalPolicy(project_key_prefixes=frozenset({"PLAT"}))
        )
        assert len(res.state_alignments) == 1
        assert res.state_alignments[0].state_comparison == "INSUFFICIENT_EVIDENCE"
        assert res.state_alignments[0].temporal_comparison == "INDETERMINATE"

        # Case B: Commit with jira_resolved=None and jira_created=None
        jira_no_dates = EvidenceObservation(
            j_ref, j_ctx,
            _jira_state("PLAT-50", "In Progress", "in_progress", None, _dt(2026, 2, 2), resolved_at=None),
            provenance_refs=(ProvenanceRef(jira_inst, "oj"),),
        )
        gh_doc_commit = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-c",
            "source_instance": {"source_kind": "github", "instance_id": "g1"},
            "observation_context": {"observation_id": "og"},
            "repositories": [
                {
                    "repo_id": "r1",
                    "owner": "o",
                    "name": "r",
                    "commits": [
                        {"sha": "abc1234", "message": "PLAT-50 patch", "committed_at": "2026-02-02T10:00:00Z"}
                    ],
                }
            ],
        }
        gh_norm_c = normalize_github_fixture(validate_github_fixture(gh_doc_commit))
        res_c = correlate_cross_system_evidence(
            (jira_no_dates,), gh_norm_c, MentionLexicalPolicy(project_key_prefixes=frozenset({"PLAT"}))
        )
        assert len(res_c.state_alignments) == 1
        assert res_c.state_alignments[0].temporal_comparison == "INDETERMINATE"
        assert res_c.state_alignments[0].state_comparison == "INSUFFICIENT_EVIDENCE"

    def test_fusion_fails_closed_on_multiple_jira_source_instances(self):
        j_a = SourceInstance("jira", "site-a")
        j_b = SourceInstance("jira", "site-b")
        obs_a = EvidenceObservation(
            EntityRef(j_a, "jira_issue", "PLAT-1"), ObservationContext("oa", j_a),
            _jira_state("PLAT-1", "Open", "todo", _dt(2026, 2, 1), _dt(2026, 2, 2)),
        )
        obs_b = EvidenceObservation(
            EntityRef(j_b, "jira_issue", "PLAT-1"), ObservationContext("ob", j_b),
            _jira_state("PLAT-1", "Open", "todo", _dt(2026, 2, 1), _dt(2026, 2, 2)),
        )
        gh_doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh",
            "source_instance": {"source_kind": "github", "instance_id": "g1"},
            "observation_context": {"observation_id": "og"},
            "repositories": [],
        }
        gh_norm = normalize_github_fixture(validate_github_fixture(gh_doc))
        with pytest.raises(ValueError, match="Multiple distinct SourceInstance"):
            correlate_cross_system_evidence(
                (obs_a, obs_b), gh_norm, MentionLexicalPolicy(project_key_prefixes=frozenset({"PLAT"}))
            )


# ── 6. validation.py, temporal.py, evaluation.py, github_validation.py ─


class TestCoreModulesRemediation:
    def test_validation_rejects_invalid_timezone_and_bad_configuration(self, clean_week_one_document):
        bad_tz = deepcopy(clean_week_one_document)
        bad_tz["timezone"] = "Mars/Olympus_Mons"
        with pytest.raises(ValueError, match="timezone"):
            validate_fixture(bad_tz)

        bad_days = deepcopy(clean_week_one_document)
        bad_days["configuration"]["stalled_threshold_complete_days"] = True
        with pytest.raises(ValueError, match="stalled_threshold_complete_days"):
            validate_fixture(bad_days)

        bad_map = deepcopy(clean_week_one_document)
        bad_map["configuration"]["status_mapping"] = ["To Do"]
        with pytest.raises(ValueError, match="status_mapping"):
            validate_fixture(bad_map)

    def test_validation_quarantines_malformed_item_and_prevents_quality_condition_leak(self, clean_week_one_document):
        doc = deepcopy(clean_week_one_document)
        # Item 0: non-list changes -> quarantined without TypeError
        doc["work_items"][0]["changes"] = "not-a-list"
        # Item 1: non-string title -> quarantined without TypeError
        doc["work_items"][1]["title"] = 12345
        # Item 2: invalid due_at AND invalid planned_at_period_start -> quarantined BEFORE optional timestamp condition appended
        doc["work_items"][2]["due_at"] = "invalid-ts"
        doc["work_items"][2]["planned_at_period_start"] = "yes"

        validated = validate_fixture(doc)
        quarantined_keys = {q.source_key for q in validated.quarantined_records}
        assert {doc["work_items"][0]["key"], doc["work_items"][1]["key"], doc["work_items"][2]["key"]} <= quarantined_keys
        assert not any(
            c.subject_key == doc["work_items"][2]["key"]
            for c in validated.validation_conditions
        )

    def test_temporal_and_evaluation_edge_cases(self, clean_week_one_document):
        # 1. status_at_period_end returns unknown on mismatched post-period change
        period = ReviewPeriod(
            label="2026-W06",
            starts_at=_dt(2026, 2, 2, 9),
            ends_at_exclusive=_dt(2026, 2, 9, 0),
            review_cutoff_at=_dt(2026, 2, 9, 9),
            source_cutoff_at=_dt(2026, 2, 9, 9),
        )
        mismatched_item = WorkItem(
            source_id="1", key="PLAT-901", title="T", item_type="Task",
            source_priority="High", priority_band="high",
            source_status="Done", status_category="done",
            assignee=None, created_at=_dt(2026, 2, 1), updated_at=_dt(2026, 2, 10),
            resolved_at=_dt(2026, 2, 10), due_at=None,
            planned_at_period_start=True, history_complete=True,
            source_status_at_period_start="To Do",
            changes=(Change(field="status", from_value="In Progress", to_value="Review", changed_at=_dt(2026, 2, 10)),),
        )
        assert status_at_period_end(mismatched_item, period, {"Done": "done", "In Progress": "in_progress"}) == "unknown"

        # 2. blocked_since walks back contiguous blocked transitions
        contiguous_blocked = WorkItem(
            source_id="2", key="PLAT-902", title="T", item_type="Task",
            source_priority="High", priority_band="high",
            source_status="On Hold", status_category="blocked",
            assignee=None, created_at=_dt(2026, 2, 1), updated_at=_dt(2026, 2, 6),
            resolved_at=None, due_at=None,
            planned_at_period_start=True, history_complete=True,
            source_status_at_period_start="In Progress",
            changes=(
                Change(field="status", from_value="In Progress", to_value="Blocked", changed_at=_dt(2026, 2, 3)),
                Change(field="status", from_value="Blocked", to_value="On Hold", changed_at=_dt(2026, 2, 6)),
            ),
        )
        assert blocked_since(contiguous_blocked, {"Blocked": "blocked", "On Hold": "blocked"}) == _dt(2026, 2, 3)

        # 3. evaluate_stalled_work suppresses instead of crashing when last_change > review_cutoff_at
        # and calculate_supporting_facts excludes post-period created_at from known_incomplete_at_period_end
        doc = deepcopy(clean_week_one_document)
        post_period_item = deepcopy(doc["work_items"][1])
        post_period_item["key"] = "PLAT-999"
        post_period_item["source_id"] = "99999"
        post_period_item["status"] = "In Progress"
        post_period_item["created_at"] = "2026-02-09T12:00:00Z"
        post_period_item["updated_at"] = "2026-02-09T13:00:00Z"
        post_period_item["changes"] = [
            {"field": "status", "from": "To Do", "to": "In Progress", "changed_at": "2026-02-09T13:00:00Z"}
        ]
        doc["work_items"].append(post_period_item)
        norm = normalize_fixture(validate_fixture(doc))
        facts = calculate_supporting_facts(norm)
        assert "PLAT-999" not in facts["known_incomplete_at_period_end_keys"]

        wi_999 = next(w for w in norm.work_items if w.key == "PLAT-999")
        stalled_res = evaluate_stalled_work(wi_999, norm)
        assert stalled_res is not None
        assert stalled_res.__class__.__name__ == "SuppressedEvaluation"

    def test_post_period_indeterminate_item_excluded_from_supporting_facts(self, clean_week_one_document):
        doc = deepcopy(clean_week_one_document)
        post_period_indet = deepcopy(doc["work_items"][1])
        post_period_indet["key"] = "PLAT-998"
        post_period_indet["source_id"] = "99998"
        post_period_indet["created_at"] = "2026-02-09T12:00:00Z"
        post_period_indet["updated_at"] = "2026-02-09T13:00:00Z"
        post_period_indet["history_complete"] = False
        post_period_indet["changes"] = []
        doc["work_items"].append(post_period_indet)

        norm = normalize_fixture(validate_fixture(doc))
        facts = calculate_supporting_facts(norm)
        assert "PLAT-998" not in facts["indeterminate_at_period_end_keys"]

    def test_github_validation_whitespace_strings_and_merged_before_created(self):
        doc = {
            "contract_version": "shadow-github-fixture-v1",
            "fixture_id": "gh-val-edge",
            "source_instance": {"source_kind": "github", "instance_id": "gh"},
            "observation_context": {"observation_id": "obs"},
            "repositories": [
                {
                    "repo_id": "o/r",
                    "owner": "o",
                    "name": "r",
                    "commits": [{"sha": "abc", "message": "m", "author_login": "   "}],
                    "pull_requests": [
                        {
                            "number": 1,
                            "title": "Bad dates",
                            "state": "merged",
                            "author_login": "",
                            "target_branch": "  ",
                            "source_branch": "\t",
                            "created_at": "2026-02-10T10:00:00Z",
                            "merged_at": "2026-02-01T10:00:00Z",
                            "reviews": [{"review_id": "r1", "state": "APPROVED", "reviewer_login": " "}],
                        }
                    ],
                }
            ],
        }
        val = validate_github_fixture(doc)
        repo = val.accepted_repositories[0]
        assert repo["commits"][0]["author_login"] is None
        pr = repo["pull_requests"][0]
        assert pr["author_login"] is None
        assert pr["target_branch"] is None
        assert pr["source_branch"] is None
        assert pr["reviews"][0]["reviewer_login"] is None
        assert any(
            q.code == "contradictory" and q.subject_scope == "temporal:pr_lifecycle"
            for q in val.quality_issues
        )
