"""Unit tests for SnapshotLRUCache, tamper detection, and freshness metadata."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from shadow_orbit.v0_store import (
    LocalOrbitStore,
    OrbitStoreIntegrityError,
    SnapshotLRUCache,
    TenantIsolationError,
)
from shadow_orbit.v0_tools import OrbitV0Toolkit


def _sample_projection(project_key: str, review_label: str, cutoff_at: str) -> dict[str, Any]:
    return {
        "review": {
            "organization_key": "acme-org",
            "project_key": project_key,
            "label": review_label,
            "review_cutoff_at": cutoff_at,
            "source_cutoff_at": cutoff_at,
            "prior_review_label": None,
            "comparison_available": False,
        },
        "source_coverage": {
            "jira_status": "OBSERVED",
            "github_status": "UNAVAILABLE",
            "source_cutoff_at": cutoff_at,
            "out_of_band_note": "Chat and email are not captured.",
        },
        "supporting_facts": {"accepted_work_item_count": 1, "completed_during_period_count": 0},
        "work_items_index": [
            {
                "key": f"{project_key}-1",
                "title": "Sample item",
                "source_priority": "Major",
                "priority_band": "high",
                "source_status": "Open",
                "status_category": "todo",
                "assignee": None,
                "reopen_count": 0,
                "linked_pr_count": 0,
            }
        ],
        "track_a_findings": [],
        "track_b_findings": [],
        "limitations": {
            "condition_count": 0,
            "quarantined_record_count": 0,
            "missing_due_date_count": 1,
            "suppressed_track_a_count": 0,
            "suppressed_track_b_count": 0,
            "bundle_quality_issue_count": 0,
            "post_cutoff_excluded_count": 0,
        },
        "fixture_id": f"{project_key.lower()}-{review_label}-jira",
    }


def _seed_snapshot(
    store: LocalOrbitStore,
    *,
    project_key: str = "CORE",
    review_label: str = "2026-W10",
    cutoff_at: str = "2026-03-09T00:00:00Z",
) -> Path:
    proj = _sample_projection(project_key, review_label, cutoff_at)
    store.save_review_snapshot(
        "acme-org",
        project_key,
        review_label,
        proj,
        evidence_bundle_dict={"observations": [], "unresolved_references": []},
        fixtures_by_id={},
    )
    return store.root_dir / "orgs" / "acme-org" / "projects" / project_key / "snapshots" / f"{review_label}.json"


def test_snapshot_lru_cache_hit_miss_deepcopy_and_path_overwrite(tmp_path: Path) -> None:
    cache = SnapshotLRUCache(max_entries=2)
    store = LocalOrbitStore(tmp_path / "store", snapshot_cache=cache)
    _seed_snapshot(store, project_key="CORE", review_label="2026-W10")
    _seed_snapshot(store, project_key="OPS", review_label="2026-W10")
    _seed_snapshot(store, project_key="BILL", review_label="2026-W10")

    snap1, meta1 = store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")
    assert meta1.served_from_cache is False

    # Mutate returned snapshot dict locally; cached copy must stay untouched.
    snap1["projection"]["review"]["label"] = "MUTATED"

    snap2, meta2 = store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")
    assert meta2.served_from_cache is True
    assert meta2.verified_at == meta1.verified_at
    assert snap2["projection"]["review"]["label"] == "2026-W10"

    # Load OPS then BILL so CORE is evicted from 2-slot LRU.
    store.load_review_snapshot_with_meta("acme-org", "OPS", "2026-W10")
    # Promote OPS -> BILL evicts CORE
    _, meta_bill = store.load_review_snapshot_with_meta("acme-org", "BILL", "2026-W10")
    assert meta_bill.served_from_cache is False
    _, meta_core_reloaded = store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")
    assert meta_core_reloaded.served_from_cache is False

    # Explicit bypass overwrites path slot rather than duplicating entries.
    _, meta_fresh = store.load_review_snapshot_with_meta(
        "acme-org", "CORE", "2026-W10", bypass_cache=True,
    )
    assert meta_fresh.served_from_cache is False
    assert meta_fresh.verified_at > meta1.verified_at
    assert len(cache._entries) == 2


def test_in_place_same_length_tamper_invalidates_cache_and_fails_closed(tmp_path: Path) -> None:
    store = LocalOrbitStore(tmp_path / "store")
    snap_path = _seed_snapshot(store, project_key="CORE", review_label="2026-W10")

    _, cold_meta = store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")
    _, warm_meta = store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")
    assert cold_meta.served_from_cache is False and warm_meta.served_from_cache is True

    raw = snap_path.read_text(encoding="utf-8")
    tampered = raw.replace('"Sample item"', '"Tamper item"', 1)
    assert len(tampered) == len(raw)
    snap_path.write_text(tampered, encoding="utf-8")

    with pytest.raises(OrbitStoreIntegrityError, match="Snapshot tamper detected"):
        store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")
    assert str(snap_path) not in store.snapshot_cache._entries


def test_snapshot_symlink_rejected_even_with_cache(tmp_path: Path) -> None:
    store = LocalOrbitStore(tmp_path / "store")
    snap_path = _seed_snapshot(store, project_key="CORE", review_label="2026-W10")
    raw_snap = snap_path.read_text(encoding="utf-8")

    # Symlink pointing inside proj_dir is rejected before resolution.
    inside_target = snap_path.parent / "target-inside.json"
    inside_target.write_text(raw_snap, encoding="utf-8")
    snap_path.unlink()
    os.symlink(inside_target, snap_path)
    with pytest.raises(TenantIsolationError, match="symlink"):
        store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")

    # Symlink pointing outside proj_dir is also rejected.
    other = tmp_path / "outside.json"
    other.write_text(raw_snap, encoding="utf-8")
    snap_path.unlink()
    os.symlink(other, snap_path)
    with pytest.raises(TenantIsolationError, match="symlink|escapes project tenant boundary"):
        store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")

    # Symlinked snapshots directory fails TenantIsolationError.
    snap_dir = snap_path.parent
    snap_path.unlink()
    inside_target.unlink()
    snap_dir.rmdir()
    os.symlink(tmp_path, snap_dir)
    with pytest.raises(TenantIsolationError, match="symlink"):
        store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")


def test_toolkit_freshness_metadata_and_fresh_bypass_across_all_read_tools(tmp_path: Path) -> None:
    store = LocalOrbitStore(tmp_path / "store")
    _seed_snapshot(store, project_key="CORE", review_label="2026-W09", cutoff_at="2026-03-02T00:00:00Z")
    _seed_snapshot(store, project_key="CORE", review_label="2026-W10", cutoff_at="2026-03-09T00:00:00Z")
    _seed_snapshot(store, project_key="OPS", review_label="2026-W09", cutoff_at="2026-03-02T00:00:00Z")
    _seed_snapshot(store, project_key="OPS", review_label="2026-W10", cutoff_at="2026-03-09T00:00:00Z")
    toolkit = OrbitV0Toolkit(store, default_organization_key="acme-org")

    # Portfolio summary: first cold, second warm, third fresh=True bypass.
    r1 = toolkit.get_review_summary("acme-org", "ALL", "2026-W10")
    assert r1["ok"] is True
    f1 = r1["data"]["freshness"]
    assert f1["source_cutoff_at"] == "2026-03-09T00:00:00Z"
    assert f1["served_from_cache"] is False

    r2 = toolkit.get_review_summary("acme-org", "ALL", "2026-W10")
    f2 = r2["data"]["freshness"]
    assert f2["served_from_cache"] is True
    assert f2["verified_at"] == f1["verified_at"]

    r3 = toolkit.get_review_summary("acme-org", "ALL", "2026-W10", fresh=True)
    f3 = r3["data"]["freshness"]
    assert f3["served_from_cache"] is False
    assert f3["verified_at"] > f2["verified_at"]

    # Compare periods mixes cold W09 + warm W10 -> first call served_from_cache=False, second True.
    d1 = toolkit.compare_review_periods("acme-org", "ALL", "2026-W09", "2026-W10")
    assert d1["ok"] is True and d1["data"]["freshness"]["served_from_cache"] is False
    assert d1["data"]["freshness"]["source_cutoff_at"] == "2026-03-09T00:00:00Z"
    d2 = toolkit.compare_review_periods("acme-org", "ALL", "2026-W09", "2026-W10")
    assert d2["ok"] is True and d2["data"]["freshness"]["served_from_cache"] is True
    d3 = toolkit.compare_review_periods("acme-org", "ALL", "2026-W09", "2026-W10", fresh=True)
    assert d3["ok"] is True and d3["data"]["freshness"]["served_from_cache"] is False

    # Investigate delivery question uses cache & fresh bypass.
    i1 = toolkit.investigate_delivery_question("acme-org", "CORE", "2026-W10")
    assert i1["ok"] is True and i1["data"]["freshness"]["served_from_cache"] is True
    i2 = toolkit.investigate_delivery_question("acme-org", "CORE", "2026-W10", fresh=True)
    assert i2["ok"] is True and i2["data"]["freshness"]["served_from_cache"] is False

    # Non-boolean fresh rejected with INVALID_INPUT.
    bad = toolkit.get_review_summary("acme-org", "CORE", "2026-W10", fresh="yes")  # type: ignore[arg-type]
    assert bad["ok"] is False and bad["error"]["code"] == "INVALID_INPUT"


def test_cached_snapshot_remains_byte_identical_after_read_tools_and_caller_mutations(
    tmp_path: Path,
) -> None:
    store = LocalOrbitStore(tmp_path / "store")
    _seed_snapshot(store, project_key="CORE", review_label="2026-W09", cutoff_at="2026-03-02T00:00:00Z")
    _seed_snapshot(store, project_key="CORE", review_label="2026-W10", cutoff_at="2026-03-09T00:00:00Z")

    # Baseline canonical SHA-256 of cached envelopes before read tool calls
    snap_w09_before, _ = store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W09")
    snap_w10_before, _ = store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")
    canonical_w09_before = json.dumps(snap_w09_before, sort_keys=True, separators=(",", ":"))
    canonical_w10_before = json.dumps(snap_w10_before, sort_keys=True, separators=(",", ":"))

    # Default copy_envelope=True isolates callers from the cached envelope
    snap_w10_before["projection"]["review"]["label"] = "MUTATED"
    snap_w10_reload, meta_reload = store.load_review_snapshot_with_meta("acme-org", "CORE", "2026-W10")
    assert meta_reload.served_from_cache is True
    assert snap_w10_reload["projection"]["review"]["label"] == "2026-W10"

    toolkit = OrbitV0Toolkit(store, default_organization_key="acme-org")
    summary = toolkit.get_review_summary("acme-org", "CORE", "2026-W10")["data"]
    summary["review"]["label"] = "MUTATED"
    if summary["finding_summaries"]:
        summary["finding_summaries"][0]["subject"] = "MUTATED"

    diff = toolkit.compare_review_periods("acme-org", "CORE", "2026-W09", "2026-W10")["data"]
    for bucket in ("newly_appeared_findings", "persisting_findings", "resolved_findings"):
        if diff[bucket]:
            diff[bucket][0]["rules"].append("MUTATED")

    inv = toolkit.investigate_delivery_question(
        "acme-org", "CORE", "2026-W10", include_provenance=True,
    )["data"]
    if inv["work_items"]:
        inv["work_items"][0]["key"] = "MUTATED"

    if summary["finding_summaries"]:
        fid = summary["finding_summaries"][0]["finding_id"]
        ev = toolkit.get_finding_evidence("acme-org", "CORE", "2026-W10", fid)["data"]
        ev["finding"]["finding_id"] = "MUTATED"
        if ev["live_dereference"] and isinstance(ev["live_dereference"][0].get("record"), dict):
            ev["live_dereference"][0]["record"]["status"] = "MUTATED"

    snap_w09_after, meta_w09_after = store.load_review_snapshot_with_meta(
        "acme-org", "CORE", "2026-W09", copy_envelope=False,
    )
    snap_w10_after, meta_w10_after = store.load_review_snapshot_with_meta(
        "acme-org", "CORE", "2026-W10", copy_envelope=False,
    )
    assert meta_w09_after.served_from_cache is True and meta_w10_after.served_from_cache is True
    assert json.dumps(snap_w09_after, sort_keys=True, separators=(",", ":")) == canonical_w09_before
    assert json.dumps(snap_w10_after, sort_keys=True, separators=(",", ":")) == canonical_w10_before
