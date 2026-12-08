"""Synthetic tests for review history, verified ledgers, and concurrent writers."""

import json
import multiprocessing
import os
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from functools import partial

import pytest

from shadow_orbit.v0_store import ImmutableHistoryViolationError, LocalOrbitStore
from shadow_orbit.v0_tools import OrbitV0Toolkit

from test_audit_part1_cutoff_and_coverage import _github, _ingest, _jira

ORG = "acme-org"
PROJECT = "CORE"
PRIOR = "2026-W06"
CURRENT = "2026-W07"
SCOPE = {"organization_key": ORG, "project_key": PROJECT}


def _decision(store, **kwargs):
    args = dict(SCOPE, review_label=PRIOR, decision_statement="Wait for sign-off",
                recorded_by="manager", idempotency_key="decision")
    return store.record_decision(**(args | kwargs))


def _commitment(store, **kwargs):
    args = dict(SCOPE, origin_review_label=PRIOR, summary="Confirm sign-off",
                owner="reviewer", due_at="2026-03-25T00:00:00Z",
                recorded_by="manager", idempotency_key="commitment")
    return store.create_commitment(**(args | kwargs))


def _disposition(store, **kwargs):
    args = dict(SCOPE, review_label=PRIOR, finding_id="finding-1",
                disposition="DEFERRED", recorded_by="manager", idempotency_key="disposition")
    return store.record_finding_disposition(**(args | kwargs))


def _transition(store, commitment_id, **kwargs):
    args = dict(SCOPE, review_label=CURRENT, commitment_id=commitment_id,
                to_status="completed", recorded_by="manager", idempotency_key="transition")
    return store.transition_commitment_status(**(args | kwargs))


def _ledger(store, filename):
    return store.root_dir / "orgs" / ORG / "projects" / PROJECT / "ledger" / filename


@pytest.fixture
def store(tmp_path):
    return LocalOrbitStore(tmp_path / "orbit")


def _reviews(store):
    first = _jira()
    first["review_period"]["label"] = PRIOR
    second = _jira("W2")
    second["review_period"]["label"] = CURRENT
    _ingest(store, first, _github())
    _ingest(store, second, _github())


def test_fresh_session_reads_prepared_and_live_history(store):
    _reviews(store)
    snapshot_path = store.root_dir / "orgs" / ORG / "projects" / PROJECT / "snapshots" / f"{PRIOR}.json"
    original = snapshot_path.read_bytes()
    toolkit = OrbitV0Toolkit(store)
    d = toolkit.record_review_decision(**SCOPE, review_label=PRIOR, decision_statement="Wait",
                                       recorded_by="manager", confirmed_by_human=True,
                                       idempotency_key="d")["data"]
    c = toolkit.create_commitment(**SCOPE, origin_review_label=PRIOR, summary="Check sign-off",
                                  owner="reviewer", due_at="2026-03-25T00:00:00Z",
                                  recorded_by="manager", confirmed_by_human=True,
                                  idempotency_key="c")["data"]
    toolkit = OrbitV0Toolkit(store)
    for project in (PROJECT, "ALL"):
        result = toolkit.get_review_summary(ORG, project, PRIOR)["data"]
        assert result["commitment_counts"]["open_count"] == result["commitment_counts"]["total_count"] == 1
        assert result["at_preparation"]["commitment_counts"]["total_count"] == 0
        assert result["recorded_since_preparation"]["commitments"][0]["external_key"] == c["commitment_id"]
        assert result["decisions"][0]["decision_id"] == d["decision_id"]
        investigation = toolkit.investigate_delivery_question(ORG, project, PRIOR)["data"]
        assert investigation["decisions"][0]["decision_id"] == d["decision_id"]
        assert investigation["commitments"][0]["status"] == "open"
    assert toolkit.update_commitment_status(**SCOPE, commitment_id=c["commitment_id"],
                                            new_status="COMPLETED", confirmed_by_human=True)["ok"]
    result = OrbitV0Toolkit(store).get_review_summary(ORG, PROJECT, CURRENT)["data"]
    assert result["commitment_counts"]["completed_count"] == 1
    comparison = OrbitV0Toolkit(store).compare_review_periods(ORG, PROJECT, PRIOR, CURRENT)["data"]
    progress, = comparison["commitment_progression"]
    assert (progress["prior_status"], progress["current_status"]) == ("open", "completed")
    assert snapshot_path.read_bytes() == original
    assert store.load_review_snapshot(ORG, PROJECT, PRIOR)["content_sha256"] == json.loads(original)["content_sha256"]


@pytest.mark.parametrize("filename,field,malformed", [
    ("decisions.jsonl", "decision_statement", False),
    ("commitments_created.jsonl", "owner", False),
    ("commitment_transitions.jsonl", "recorded_by", False),
    ("finding_dispositions.jsonl", "rationale", False),
    ("decisions.jsonl", "decision_statement", True),
])
def test_corrupt_ledger_blocks_consumers_and_writes(store, filename, field, malformed):
    _reviews(store)
    _decision(store)
    commitment = _commitment(store)
    _transition(store, commitment.commitment_id)
    _disposition(store)
    path = _ledger(store, filename)
    row = json.loads(path.read_text())
    row[field] = "modified"
    path.write_text('{"incomplete":' if malformed else json.dumps(row) + "\n")
    readers = {
        "decisions.jsonl": lambda: store.list_decisions(ORG, PROJECT),
        "commitments_created.jsonl": lambda: store.list_commitments(ORG, PROJECT),
        "commitment_transitions.jsonl": lambda: store.list_commitments(ORG, PROJECT),
        "finding_dispositions.jsonl": lambda: store.list_finding_dispositions(ORG, PROJECT),
    }
    writers = {
        "decisions.jsonl": lambda: _decision(store, idempotency_key="new"),
        "commitments_created.jsonl": lambda: _commitment(store, idempotency_key="new"),
        "commitment_transitions.jsonl": lambda: _transition(store, commitment.commitment_id),
        "finding_dispositions.jsonl": lambda: _disposition(store, idempotency_key="new"),
    }
    with pytest.raises(ImmutableHistoryViolationError):
        readers[filename]()
    with pytest.raises(ImmutableHistoryViolationError):
        writers[filename]()
    with pytest.raises(ImmutableHistoryViolationError):
        store.export_prior_human_state(ORG, PROJECT, PRIOR, CURRENT)
    toolkit = OrbitV0Toolkit(store)
    for project in (PROJECT, "ALL"):
        for result in (
            toolkit.get_review_summary(ORG, project, CURRENT),
            toolkit.compare_review_periods(ORG, project, PRIOR, CURRENT),
            toolkit.investigate_delivery_question(ORG, project, CURRENT),
        ):
            assert result["error"]["code"] == "INTEGRITY_ERROR"


def _race_worker(root, operation, value):
    store = LocalOrbitStore(root)
    try:
        if operation == "snapshot":
            return store.save_review_snapshot(ORG, PROJECT, PRIOR, {"value": value})["content_sha256"]
        if operation == "terminal":
            cid, status = value
            return _transition(store, cid, to_status=status, idempotency_key=status).status
        write, field = {
            "commitment": (_commitment, "commitment_id"),
            "decision": (_decision, "decision_id"),
            "disposition": (_disposition, "disposition_id"),
        }[operation]
        return getattr(write(store), field)
    except ImmutableHistoryViolationError:
        return "conflict"


@pytest.mark.parametrize("mode", ["thread", "process"])
@pytest.mark.parametrize("operation", ["snapshot", "terminal", "commitment", "decision", "disposition"])
def test_exclusive_writers(store, monkeypatch, mode, operation):
    replace = os.replace
    append = LocalOrbitStore._append_jsonl

    def delayed_replace(*args):
        time.sleep(0.08)
        return replace(*args)

    def delayed_append(*args, **kwargs):
        time.sleep(0.08)
        return append(*args, **kwargs)

    if operation == "terminal":
        cid = _commitment(store).commitment_id
        inputs = [(cid, "completed"), (cid, "cancelled")]
    else:
        inputs = [1, 2] if operation == "snapshot" else [None] * 8
    monkeypatch.setattr(os, "replace", delayed_replace)
    monkeypatch.setattr(LocalOrbitStore, "_append_jsonl", delayed_append)
    pool = (ThreadPoolExecutor(max_workers=len(inputs)) if mode == "thread" else
            ProcessPoolExecutor(max_workers=len(inputs), mp_context=multiprocessing.get_context("fork")))
    with pool:
        outcomes = list(pool.map(partial(_race_worker, store.root_dir, operation), inputs))
    if operation in {"snapshot", "terminal"}:
        winner, = [outcome for outcome in outcomes if outcome != "conflict"]
        if operation == "snapshot":
            assert store.load_review_snapshot(ORG, PROJECT, PRIOR)["content_sha256"] == winner
            assert store.list_review_labels(ORG, PROJECT) == [PRIOR]
        else:
            assert store.get_commitment(ORG, PROJECT, cid).status == winner
            assert len(store._load_commitment_transitions(ORG, PROJECT)) == 1
    else:
        assert len(set(outcomes)) == 1
        list_records = {
            "commitment": store.list_commitments,
            "decision": store.list_decisions,
            "disposition": store.list_finding_dispositions,
        }[operation]
        assert len(list_records(ORG, PROJECT)) == 1
    assert store.list_organizations() == [ORG]
    assert store.list_projects(ORG) == [PROJECT]


def test_omitted_keys_are_idempotent(store):
    _reviews(store)
    c = _commitment(store)
    toolkit = OrbitV0Toolkit(store)
    transition = dict(SCOPE, commitment_id=c.commitment_id, new_status="COMPLETED", confirmed_by_human=True)
    first = toolkit.update_commitment_status(**transition)
    assert first["ok"] and toolkit.update_commitment_status(**transition) == first
    assert len(store._load_commitment_transitions(ORG, PROJECT)) == 1


def test_omitted_disposition_key_is_idempotent(store):
    _reviews(store)
    toolkit = OrbitV0Toolkit(store)
    projection = store.load_review_snapshot(ORG, PROJECT, PRIOR)["projection"]
    finding, = projection["track_b_findings"]
    args = dict(SCOPE, review_label=PRIOR, finding_id=finding["finding_id"],
                disposition="DEFERRED", confirmed_by_human=True)
    first = toolkit.record_finding_disposition(**args)
    assert first["ok"] and toolkit.record_finding_disposition(**args) == first
    assert toolkit.record_finding_disposition(**(args | {"disposition": "DISCUSSED"}))["ok"]
    assert len(store.list_finding_dispositions(ORG, PROJECT)) == 2


def test_latest_review_uses_verified_chronology(store):
    prior, current = "2026-W9", "2026-W10"
    for label, cutoff in [(prior, "2026-03-01T00:00:00Z"), (current, "2026-03-08T05:30:00+05:30")]:
        store.save_review_snapshot(ORG, PROJECT, label, {"review": {"label": label, "review_cutoff_at": cutoff}})
    assert store.list_review_labels(ORG, PROJECT) == [prior, current]
    toolkit = OrbitV0Toolkit(store)
    assert toolkit.get_review_summary(**SCOPE)["data"]["review"]["label"] == current
    c = _commitment(store, origin_review_label=prior)
    result = toolkit.update_commitment_status(**SCOPE, commitment_id=c.commitment_id,
                                              new_status="COMPLETED", confirmed_by_human=True)
    assert result["data"]["review_label"] == current


def test_prepared_decisions_are_frozen_with_snapshot(store):
    earlier = _decision(store)
    projection = {"review": {"label": PRIOR, "review_cutoff_at": "2026-03-20T00:00:00Z"}}
    prepared = store.save_review_snapshot(ORG, PROJECT, PRIOR, projection)
    later = _decision(store, idempotency_key="later", decision_statement="Release approved")
    assert store.save_review_snapshot(ORG, PROJECT, PRIOR, projection) == prepared
    result = OrbitV0Toolkit(store).get_review_summary(**SCOPE)["data"]
    assert result["at_preparation"]["decision_count"] == 1
    assert [row["decision_id"] for row in result["recorded_since_preparation"]["decisions"]] == [
        later.decision_id,
    ]
    assert {row["decision_id"] for row in result["decisions"]} == {earlier.decision_id, later.decision_id}


def test_undigested_legacy_row_fails_closed(store):
    _decision(store)
    path = _ledger(store, "decisions.jsonl")
    row = json.loads(path.read_text())
    assert len(row.pop("content_sha256")) == 64
    path.write_text(json.dumps(row) + "\n")
    with pytest.raises(ImmutableHistoryViolationError, match="SHA-256"):
        store.list_decisions(ORG, PROJECT)
    with pytest.raises(ImmutableHistoryViolationError, match="SHA-256"):
        _decision(store, idempotency_key="later")


def test_latest_default_retry_survives_new_snapshot(store):
    _reviews(store)
    toolkit = OrbitV0Toolkit(store)
    c = _commitment(store)
    args = dict(SCOPE, commitment_id=c.commitment_id, new_status="COMPLETED", confirmed_by_human=True)
    first = toolkit.update_commitment_status(**args)
    assert first["data"]["review_label"] == CURRENT
    store.save_review_snapshot(ORG, PROJECT, "2026-W08", {
        "review": {"review_cutoff_at": "2026-04-01T00:00:00Z"},
    })
    assert OrbitV0Toolkit(store).update_commitment_status(**args) == first


def test_omitted_creation_keys_and_portfolio_pagination(store):
    _reviews(store)
    _ingest(store, _jira(PRIOR, "OPS"))
    toolkit = OrbitV0Toolkit(store)
    for project in (PROJECT, "OPS"):
        args = dict(organization_key=ORG, project_key=project, review_label=PRIOR,
                    decision_statement="Wait", recorded_by="manager", confirmed_by_human=True)
        first = toolkit.record_review_decision(**args)
        assert first["ok"] and toolkit.record_review_decision(**args) == first
        commitment = dict(organization_key=ORG, project_key=project, origin_review_label=PRIOR,
                          summary="Confirm", owner="reviewer", recorded_by="manager",
                          due_at="2026-03-25T05:30:00+05:30", confirmed_by_human=True)
        c = toolkit.create_commitment(**commitment)
        assert c["ok"]
        assert toolkit.create_commitment(**(commitment | {"due_at": "2026-03-25T00:00:00Z"})) == c
    pages = [toolkit.investigate_delivery_question(ORG, "ALL", PRIOR, limit=1, offset=i)["data"]
             for i in range(2)]
    for key in ("decisions", "commitments"):
        assert [page[key][0]["project_key"] for page in pages] == ["CORE", "OPS"]
        assert pages[0]["pagination"]["collections"][key]["total_count"] == 2
