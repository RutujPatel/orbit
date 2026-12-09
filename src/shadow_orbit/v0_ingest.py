"""Reusable offline V0 snapshot ingestion orchestrator.

Loads validated Jira and optional GitHub fixture documents, runs deterministic
Track A + Track B assembly/evaluation, attaches prior continuity state from
`LocalOrbitStore`, persists immutable review snapshots, and returns structured
projection and Markdown outputs.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import re
from typing import Any

from shadow_orbit.cross_system_fusion import correlate_cross_system_evidence
from shadow_orbit.evidence_assembly import assemble_evidence_bundle
from shadow_orbit.evidence_types import (
    EvidenceBundle,
    ObservationContext,
    SourceInstance,
    serialize_evidence_bundle,
)
from shadow_orbit.fixture_io import load_fixture
from shadow_orbit.github_mentions import MentionLexicalPolicy
from shadow_orbit.github_normalization import normalize_github_fixture
from shadow_orbit.github_relationships import resolve_github_relationships
from shadow_orbit.github_validation import (
    ValidatedGitHubFixture,
    _validate_document_structure,
    validate_github_fixture,
)
from shadow_orbit.jira_evidence_adapter import adapt_jira_evidence
from shadow_orbit.normalization import normalize_fixture
from shadow_orbit.types import NormalizedFixture, WorkItem
from shadow_orbit.v0_review import (
    DEFAULT_OUT_OF_BAND_NOTE,
    SourceCoverage,
    SourceCoverageStatus,
    build_v0_review_projection,
    render_v0_review_markdown,
)
from shadow_orbit.v0_store import LocalOrbitStore, SnapshotNotFoundError
from shadow_orbit.validation import (
    _extract_accepted_key_prefixes,
    parse_aware_datetime,
    validate_fixture,
)


_PROJECT_KEY_PREFIX_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _resolve_mention_policy(
    *,
    project_key: str,
    mention_prefixes: tuple[str, ...] | list[str] | None,
    accepted_key_prefixes: tuple[str, ...] | list[str] | None = None,
    include_pr_body_mentions: bool = False,
) -> MentionLexicalPolicy:
    if not isinstance(include_pr_body_mentions, bool):
        raise ValueError("include_pr_body_mentions must be a strict boolean.")

    if mention_prefixes is not None:
        cleaned = tuple(
            prefix.strip()
            for prefix in mention_prefixes
            if isinstance(prefix, str) and prefix.strip()
        )
        if not cleaned:
            raise ValueError(
                "mention_prefixes must contain at least one non-empty project prefix."
            )
        return MentionLexicalPolicy(
            project_key_prefixes=frozenset(cleaned),
            include_pr_body_mentions=include_pr_body_mentions,
        )

    if _PROJECT_KEY_PREFIX_PATTERN.match(project_key):
        derived: set[str] = {project_key}
        if accepted_key_prefixes:
            for pfx in accepted_key_prefixes:
                if isinstance(pfx, str) and _PROJECT_KEY_PREFIX_PATTERN.match(pfx.strip()):
                    derived.add(pfx.strip())
        return MentionLexicalPolicy(
            project_key_prefixes=frozenset(derived),
            include_pr_body_mentions=include_pr_body_mentions,
        )

    raise ValueError(
        f"project_key {project_key!r} does not match ^[A-Z][A-Z0-9_]*$; "
        "provide explicit --mention-prefixes / mention_prefixes."
    )


def _check_github_timestamp(value: datetime | None, field: str, cutoff: datetime) -> None:
    if value is not None and value > cutoff:
        raise ValueError(f"GitHub {field} is later than the Jira review cutoff {cutoff.isoformat()}.")


def _validate_empty_github_export(
    document: dict[str, Any], review_cutoff: datetime,
) -> ValidatedGitHubFixture:
    """Keep the declared observation context for a complete zero-PR export."""
    _validate_document_structure(document)
    context = document["observation_context"]
    cutoff = parse_aware_datetime(context.get("source_cutoff_at"), "GitHub source_cutoff_at")
    _check_github_timestamp(cutoff, "source_cutoff_at", review_cutoff)
    start = context.get("observed_interval_starts_at")
    end = context.get("observed_interval_ends_at_exclusive")
    observed_start = parse_aware_datetime(start, "GitHub observed_interval_starts_at") if start is not None else None
    observed_end = parse_aware_datetime(end, "GitHub observed_interval_ends_at_exclusive") if end is not None else None
    if observed_start is not None and observed_end is not None and observed_start >= observed_end:
        raise ValueError("GitHub observation start must precede its exclusive end.")
    note = context.get("coverage_note")
    if note is not None and not isinstance(note, str):
        raise ValueError("GitHub coverage_note must be a string.")
    source = SourceInstance("github", document["source_instance"]["instance_id"])
    return ValidatedGitHubFixture(
        raw_document=document,
        source_instance=source,
        observation_context=ObservationContext(
            observation_id=context["observation_id"],
            source_instance=source,
            observed_interval_starts_at=observed_start,
            observed_interval_ends_at_exclusive=observed_end,
            source_cutoff_at=cutoff,
            coverage_note=note,
        ),
        accepted_repositories=(),
        quarantined_records=(),
        quality_issues=(),
    )


def ingest_v0_snapshot(
    *,
    store: LocalOrbitStore,
    jira_fixture_path: str | Path,
    github_fixture_path: str | Path | None = None,
    prior_jira_fixture_path: str | Path | None = None,
    prior_review_label: str | None = None,
    jira_status: SourceCoverageStatus | None = None,
    github_status: SourceCoverageStatus | None = None,
    mention_prefixes: tuple[str, ...] | list[str] | None = None,
    out_of_band_note: str | None = None,
    attach_raw_fixtures: bool = True,
    jira_site_instance_id: str | None = None,
    include_pr_body_mentions: bool = False,
) -> dict[str, Any]:
    """Ingest Jira (+ optional GitHub & prior continuity) into `LocalOrbitStore`."""
    if not isinstance(include_pr_body_mentions, bool):
        raise ValueError("include_pr_body_mentions must be a strict boolean.")
    jira_doc = load_fixture(jira_fixture_path)
    validated_jira = validate_fixture(jira_doc)
    normalized_jira = normalize_fixture(validated_jira)

    source_cutoff = normalized_jira.review_period.source_cutoff_at
    post_cutoff_items: list[WorkItem] = [
        item for item in normalized_jira.work_items if item.created_at > source_cutoff
    ]
    raw_completeness = jira_doc.get("source_completeness") or {}
    declared_post_cutoff = (
        raw_completeness.get("post_cutoff_excluded_keys")
        if isinstance(raw_completeness.get("post_cutoff_excluded_keys"), list)
        else []
    )
    post_cutoff_keys = tuple(
        sorted({*(str(k) for k in declared_post_cutoff if k), *(w.key for w in post_cutoff_items)})
    )
    declared_post_count = raw_completeness.get("post_cutoff_excluded_count")
    post_cutoff_count = max(
        int(declared_post_count) if isinstance(declared_post_count, int) and declared_post_count >= 0 else 0,
        len(post_cutoff_keys),
    )
    in_window_normalized_jira = (
        NormalizedFixture(
            raw_document=normalized_jira.raw_document,
            review_period=normalized_jira.review_period,
            work_items=tuple(
                item for item in normalized_jira.work_items if item.created_at <= source_cutoff
            ),
            quarantined_records=normalized_jira.quarantined_records,
            data_quality_conditions=normalized_jira.data_quality_conditions,
        )
        if post_cutoff_items
        else normalized_jira
    )

    org_key = jira_doc["organization"]["external_key"]
    project_key = jira_doc["project"]["project_key"]
    review_label = normalized_jira.review_period.label
    site_id = jira_site_instance_id or jira_doc["project"]["site_key"]

    resolved_jira_status: SourceCoverageStatus = (
        jira_status
        if jira_status is not None
        else ("OBSERVED" if in_window_normalized_jira.work_items else "EMPTY")
    )

    if raw_completeness.get("scope_complete") is False and resolved_jira_status == "OBSERVED":
        resolved_jira_status = "PARTIAL"

    evidence_bundle: EvidenceBundle | None = None
    evidence_bundle_dict: dict[str, Any] | None = None

    if github_fixture_path is None:
        fixtures_by_id: dict[str, Any] | None = (
            {jira_doc["fixture_id"]: jira_doc} if attach_raw_fixtures else None
        )
        resolved_github_status: SourceCoverageStatus = github_status or "NOT_REQUESTED"
    else:
        gh_doc = load_fixture(github_fixture_path)
        review_cutoff = normalized_jira.review_period.review_cutoff_at
        if gh_doc.get("repositories") == [] and github_status in (None, "EMPTY"):
            val_gh = _validate_empty_github_export(gh_doc, review_cutoff)
        else:
            val_gh = validate_github_fixture(gh_doc)
            github_cutoff = gh_doc["observation_context"].get("source_cutoff_at")
            if github_cutoff is not None:
                _check_github_timestamp(
                    parse_aware_datetime(github_cutoff, "GitHub source_cutoff_at"),
                    "source_cutoff_at",
                    review_cutoff,
                )
        norm_gh = normalize_github_fixture(val_gh)
        for obs in norm_gh.observations:
            for field in ("created_at", "merged_at", "committed_at", "submitted_at"):
                _check_github_timestamp(getattr(obs.observed_state, field, None), field, review_cutoff)
        # The normalized PR state does not carry closed_at.
        for repo in val_gh.accepted_repositories:
            for pr in repo.get("pull_requests", []):
                if pr.get("closed_at") is not None:
                    _check_github_timestamp(
                        parse_aware_datetime(pr["closed_at"], "GitHub closed_at"),
                        "closed_at",
                        review_cutoff,
                    )

        jira_instance = SourceInstance("jira", site_id)
        j_ctx, j_obs, j_qi = adapt_jira_evidence(
            in_window_normalized_jira,
            source_instance=jira_instance,
            observation_id=f"obs-jira-{review_label}",
            fixture_id=jira_doc["fixture_id"],
            source_cutoff_at=normalized_jira.review_period.source_cutoff_at,
        )
        g_rels, g_unres = resolve_github_relationships(norm_gh)
        configured_prefixes = _extract_accepted_key_prefixes(jira_doc)
        policy = _resolve_mention_policy(
            project_key=project_key,
            mention_prefixes=mention_prefixes,
            accepted_key_prefixes=configured_prefixes,
            include_pr_body_mentions=include_pr_body_mentions,
        )
        fusion = correlate_cross_system_evidence(
            j_obs,
            norm_gh,
            policy,
            jira_source_instance=jira_instance,
        )
        evidence_bundle = assemble_evidence_bundle(
            bundle_id=f"bundle-{project_key.lower()}-{review_label}",
            bundle_version="1.0.0",
            jira_context=j_ctx,
            jira_observations=j_obs,
            jira_quality_issues=j_qi,
            github_fixture=norm_gh,
            github_structural_relationships=g_rels,
            github_structural_unresolved=g_unres,
            github_mention_relationships=fusion.declared_mentions,
            github_mention_unresolved=fusion.unresolved_references,
            cross_system_alignments=fusion.state_alignments,
        )
        evidence_bundle_dict = serialize_evidence_bundle(evidence_bundle)
        fixtures_by_id = (
            {
                jira_doc["fixture_id"]: jira_doc,
                gh_doc["fixture_id"]: gh_doc,
            }
            if attach_raw_fixtures
            else None
        )
        resolved_github_status = (
            github_status
            if github_status is not None
            else ("OBSERVED" if len(norm_gh.observations) > 0 else "EMPTY")
        )

    prior_normalized_jira: NormalizedFixture | None = None
    if prior_jira_fixture_path is not None:
        prior_jira_doc = load_fixture(prior_jira_fixture_path)
        prior_normalized_jira = normalize_fixture(validate_fixture(prior_jira_doc))
        prior_period = prior_normalized_jira.review_period
        if (
            prior_jira_doc["organization"]["external_key"] != org_key
            or prior_jira_doc["project"]["project_key"] != project_key
        ):
            raise ValueError("The prior Jira fixture must belong to the current organization and project.")
        if (
            prior_period.review_cutoff_at >= normalized_jira.review_period.review_cutoff_at
            or prior_period.source_cutoff_at >= source_cutoff
        ):
            raise ValueError("The prior Jira cutoffs must precede the current cutoffs.")
        if prior_period.label == review_label:
            raise ValueError("The prior Jira label must differ from the current label.")
        if prior_review_label is not None and prior_period.label != prior_review_label:
            raise ValueError("The prior Jira fixture label must match prior_review_label.")

    effective_prior_label = prior_review_label or (
        prior_normalized_jira.review_period.label
        if prior_normalized_jira is not None
        else None
    )

    prior_human_state = None
    prior_prepared_commitment_keys: frozenset[str] = frozenset()
    if effective_prior_label is not None:
        try:
            prior_snap = store.load_review_snapshot(org_key, project_key, effective_prior_label)
        except SnapshotNotFoundError as exc:
            if prior_review_label is not None and prior_normalized_jira is not None:
                raise ValueError("The prior_review_label must identify a stored snapshot.") from exc
        else:
            stored_review = prior_snap["projection"]["review"]
            for field in ("review_cutoff_at", "source_cutoff_at"):
                stored_cutoff = parse_aware_datetime(stored_review.get(field), f"prior snapshot {field}")
                if stored_cutoff >= getattr(normalized_jira.review_period, field):
                    raise ValueError(f"The prior snapshot {field} must precede the current cutoff.")
                if prior_normalized_jira is not None and stored_cutoff != getattr(prior_period, field):
                    raise ValueError(f"The prior Jira fixture {field} disagrees with the stored snapshot.")
            prior_prepared_commitment_keys = frozenset(
                c["external_key"]
                for c in prior_snap["projection"].get("commitments", {}).get("items", [])
            )
        prior_human_state = store.export_prior_human_state(
            org_key,
            project_key,
            effective_prior_label,
            review_label,
            current_cutoff_at=normalized_jira.review_period.review_cutoff_at,
        )

    source_coverage = SourceCoverage(
        jira_status=resolved_jira_status,
        github_status=resolved_github_status,
        source_cutoff_at=normalized_jira.review_period.source_cutoff_at,
        out_of_band_note=out_of_band_note or DEFAULT_OUT_OF_BAND_NOTE,
        post_cutoff_excluded_count=post_cutoff_count,
        post_cutoff_excluded_keys=post_cutoff_keys,
    )

    projection = build_v0_review_projection(
        validated_jira=validated_jira,
        normalized_jira=in_window_normalized_jira,
        source_coverage=source_coverage,
        evidence_bundle=evidence_bundle,
        fixtures_by_id=fixtures_by_id,
        prior_normalized_jira=prior_normalized_jira,
        prior_human_state=prior_human_state,
        prior_prepared_commitment_keys=prior_prepared_commitment_keys,
    )

    envelope = store.save_review_snapshot(
        org_key,
        project_key,
        review_label,
        projection,
        evidence_bundle_dict=evidence_bundle_dict,
        fixtures_by_id=fixtures_by_id,
    )
    markdown = render_v0_review_markdown(projection)

    return {
        "organization_key": org_key,
        "project_key": project_key,
        "review_label": review_label,
        "content_sha256": envelope["content_sha256"],
        "track_a_finding_count": len(projection.get("track_a_findings", [])),
        "track_b_finding_count": len(projection.get("track_b_findings", [])),
        "open_commitment_count": projection.get("commitments", {}).get("open_count", 0),
        "limitation_condition_count": projection.get("limitations", {}).get(
            "condition_count", 0
        ),
        "projection": projection,
        "markdown": markdown,
    }
