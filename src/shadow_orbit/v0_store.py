"""Tenant-scoped, append-only immutable local JSON store for V0 reviews.

Implements persistence guarantees aligned with Shadow ORBIT canonical
invariants:
- Strict tenant and project isolation (S-033): path traversal and cross-org
  access are structurally impossible.
- Immutable snapshots & history (S-016, S-027, S-032): saving altered content
  for an existing snapshot raises ImmutableHistoryViolationError; saving
  identical content is a clean idempotent no-op.
- Idempotent creation ledger (S-026): decision and commitment mutations
  enforce `(organization_key, project_key, idempotency_key)` uniqueness,
  replaying identical calls and raising IdempotencyConflictError on divergence.
"""

from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import threading
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from weakref import WeakValueDictionary

from shadow_orbit.human_state import (
    COMMITMENT_STATUSES,
    Commitment,
    PriorFindingFeedback,
    PriorHumanState,
)
from shadow_orbit.human_state import (
    CONTRACT_VERSION as HUMAN_STATE_CONTRACT_VERSION,
)
from shadow_orbit.validation import parse_aware_datetime

_SAFE_IDENTIFIER_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
VALID_DECISION_ORIGINS: frozenset[str] = frozenset({"FINDING_BACKED", "MANUAL"})
VALID_FINDING_DISPOSITIONS: frozenset[str] = frozenset(
    {"ACKNOWLEDGED", "DISCUSSED", "DEFERRED", "RESOLVED"}
)


class OrbitStoreError(ValueError):
    """Base error raised by LocalOrbitStore operations."""


class CommitmentNotFoundError(OrbitStoreError):
    """Raised when a requested commitment does not exist for the tenant/project."""


class TenantIsolationError(OrbitStoreError):
    """Raised on invalid/unsafe tenant or project identifiers or boundary violation."""


class ImmutableHistoryViolationError(OrbitStoreError):
    """Raised when attempting to overwrite or mutate immutable historical state."""


class OrbitStoreIntegrityError(ImmutableHistoryViolationError):
    """Raised when persisted history cannot be verified."""


class IdempotencyConflictError(OrbitStoreError):
    """Raised when an idempotency key is reused with conflicting payload."""


class SnapshotNotFoundError(FileNotFoundError):
    """Raised when a requested review snapshot does not exist for the tenant/project."""


def validate_tenant_identifier(value: Any, field_name: str) -> str:
    """Validate an organization, project, or review label against traversal attacks."""
    if not isinstance(value, str) or not value:
        raise TenantIsolationError(f"{field_name} must be a non-empty string.")
    if ".." in value or "/" in value or "\\" in value or "\x00" in value:
        raise TenantIsolationError(
            f"{field_name} contains disallowed path characters: {value!r}."
        )
    if not _SAFE_IDENTIFIER_PATTERN.match(value):
        raise TenantIsolationError(
            f"{field_name} {value!r} must match {_SAFE_IDENTIFIER_PATTERN.pattern}."
        )
    return value


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _sha256_canonical(value: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(value)).hexdigest()


def _operation_key(operation: str, provided: str | None, payload: dict[str, Any]) -> str:
    if provided is None:
        return "auto_" + _sha256_canonical({"operation": operation, "payload": payload})
    if not isinstance(provided, str) or not provided.strip():
        raise OrbitStoreError("idempotency_key must be a non-empty string or None.")
    return provided


def _approver_fields(approved_by: str | None) -> dict[str, str]:
    if approved_by is None:
        return {}
    if not isinstance(approved_by, str) or not approved_by.strip():
        raise OrbitStoreError("approved_by must be a non-empty string or None.")
    return {"approved_by": approved_by}


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _normalize_timestamp(value: datetime | str | None, field_name: str) -> str:
    if value is None:
        return _utc_now_iso()
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise OrbitStoreError(f"{field_name} must be timezone-aware.")
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
    parsed = parse_aware_datetime(value, field_name)
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class DecisionRecord:
    """Immutable human review decision record."""

    decision_id: str
    organization_key: str
    project_key: str
    review_label: str
    decision_statement: str
    linked_entity_ids: tuple[str, ...]
    origin: Literal["FINDING_BACKED", "MANUAL"]
    recorded_by: str
    recorded_at: str
    idempotency_key: str
    approved_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "organization_key": self.organization_key,
            "project_key": self.project_key,
            "review_label": self.review_label,
            "decision_statement": self.decision_statement,
            "linked_entity_ids": list(self.linked_entity_ids),
            "origin": self.origin,
            "recorded_by": self.recorded_by,
            "recorded_at": self.recorded_at,
            "idempotency_key": self.idempotency_key,
            **_approver_fields(self.approved_by),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> DecisionRecord:
        return cls(
            decision_id=data["decision_id"],
            organization_key=data["organization_key"],
            project_key=data["project_key"],
            review_label=data["review_label"],
            decision_statement=data["decision_statement"],
            linked_entity_ids=tuple(data.get("linked_entity_ids", ())),
            origin=data["origin"],
            recorded_by=data["recorded_by"],
            recorded_at=data["recorded_at"],
            idempotency_key=data["idempotency_key"],
            approved_by=data.get("approved_by"),
        )


@dataclass(frozen=True, slots=True)
class CommitmentRecord:
    """Commitment view materialized from immutable creation + transition ledger."""

    commitment_id: str
    organization_key: str
    project_key: str
    origin_review_label: str
    origin_decision_id: str | None
    summary: str
    owner: str
    due_at: str
    status: str
    verification_criteria: str | None
    recorded_by: str
    created_at: str
    idempotency_key: str
    approved_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "commitment_id": self.commitment_id,
            "organization_key": self.organization_key,
            "project_key": self.project_key,
            "origin_review_label": self.origin_review_label,
            "origin_decision_id": self.origin_decision_id,
            "summary": self.summary,
            "owner": self.owner,
            "due_at": self.due_at,
            "status": self.status,
            "verification_criteria": self.verification_criteria,
            "recorded_by": self.recorded_by,
            "created_at": self.created_at,
            "idempotency_key": self.idempotency_key,
            **_approver_fields(self.approved_by),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CommitmentRecord:
        return cls(
            commitment_id=data["commitment_id"],
            organization_key=data["organization_key"],
            project_key=data["project_key"],
            origin_review_label=data["origin_review_label"],
            origin_decision_id=data.get("origin_decision_id"),
            summary=data["summary"],
            owner=data["owner"],
            due_at=data["due_at"],
            status=data["status"],
            verification_criteria=data.get("verification_criteria"),
            recorded_by=data["recorded_by"],
            created_at=data["created_at"],
            idempotency_key=data["idempotency_key"],
            approved_by=data.get("approved_by"),
        )


@dataclass(frozen=True, slots=True)
class CommitmentTransitionRecord:
    """Append-only commitment status transition entry."""

    transition_id: str
    commitment_id: str
    organization_key: str
    project_key: str
    review_label: str
    from_status: str
    to_status: str
    reason: str | None
    recorded_by: str
    recorded_at: str
    idempotency_key: str
    superseded_by_commitment_id: str | None = None
    approved_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "transition_id": self.transition_id,
            "commitment_id": self.commitment_id,
            "organization_key": self.organization_key,
            "project_key": self.project_key,
            "review_label": self.review_label,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "reason": self.reason,
            "recorded_by": self.recorded_by,
            "recorded_at": self.recorded_at,
            "idempotency_key": self.idempotency_key,
            **_approver_fields(self.approved_by),
        }
        if self.superseded_by_commitment_id is not None:
            payload["superseded_by_commitment_id"] = self.superseded_by_commitment_id
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CommitmentTransitionRecord:
        return cls(
            transition_id=data["transition_id"],
            commitment_id=data["commitment_id"],
            organization_key=data["organization_key"],
            project_key=data["project_key"],
            review_label=data["review_label"],
            from_status=data["from_status"],
            to_status=data["to_status"],
            reason=data.get("reason"),
            recorded_by=data["recorded_by"],
            recorded_at=data["recorded_at"],
            idempotency_key=data["idempotency_key"],
            approved_by=data.get("approved_by"),
            superseded_by_commitment_id=data.get("superseded_by_commitment_id"),
        )


@dataclass(frozen=True, slots=True)
class FindingDispositionRecord:
    """Append-only human review disposition entry for an observed finding."""

    disposition_id: str
    organization_key: str
    project_key: str
    review_label: str
    finding_id: str
    disposition: str
    rationale: str | None
    recorded_by: str
    recorded_at: str
    idempotency_key: str
    approved_by: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "disposition_id": self.disposition_id,
            "organization_key": self.organization_key,
            "project_key": self.project_key,
            "review_label": self.review_label,
            "finding_id": self.finding_id,
            "disposition": self.disposition,
            "rationale": self.rationale,
            "recorded_by": self.recorded_by,
            "recorded_at": self.recorded_at,
            "idempotency_key": self.idempotency_key,
            **_approver_fields(self.approved_by),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FindingDispositionRecord:
        return cls(
            disposition_id=data["disposition_id"],
            organization_key=data["organization_key"],
            project_key=data["project_key"],
            review_label=data["review_label"],
            finding_id=data["finding_id"],
            disposition=data["disposition"],
            rationale=data.get("rationale"),
            recorded_by=data["recorded_by"],
            recorded_at=data["recorded_at"],
            idempotency_key=data["idempotency_key"],
            approved_by=data.get("approved_by"),
        )


# Use the resolved project directory to share the lock across store instances.
_PROJECT_LOCKS: WeakValueDictionary = WeakValueDictionary()
_PROJECT_LOCKS_GUARD = threading.Lock()



DEFAULT_SNAPSHOT_CACHE_MAX_ENTRIES = 64


@dataclass(frozen=True, slots=True)
class SnapshotReadMeta:
    """Verification freshness metadata for a snapshot read."""

    verified_at: str
    served_from_cache: bool


class SnapshotLRUCache:
    """Thread-safe bounded LRU cache keyed by canonical snapshot path."""

    def __init__(self, max_entries: int = DEFAULT_SNAPSHOT_CACHE_MAX_ENTRIES) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1.")
        self._max_entries = max_entries
        self._lock = threading.RLock()
        self._entries: OrderedDict[
            str, tuple[tuple[int, int, int, int, int], str, dict[str, Any]]
        ] = OrderedDict()

    def get(
        self,
        canonical_path: str,
        stat_key: tuple[int, int, int, int, int],
        *,
        copy_envelope: bool = True,
    ) -> tuple[dict[str, Any], str] | None:
        """Return an envelope (deep-copied by default) and verified_at timestamp if stat matches."""
        with self._lock:
            hit = self._entries.get(canonical_path)
            if hit is None or hit[0] != stat_key:
                return None
            self._entries.move_to_end(canonical_path)
            envelope = copy.deepcopy(hit[2]) if copy_envelope else hit[2]
            return envelope, hit[1]

    def put(
        self,
        canonical_path: str,
        stat_key: tuple[int, int, int, int, int],
        verified_at: str,
        envelope: dict[str, Any],
        *,
        store_copy: bool = True,
    ) -> None:
        """Insert or overwrite a verified snapshot entry and evict least-recently-used."""
        with self._lock:
            stored = copy.deepcopy(envelope) if store_copy else envelope
            self._entries[canonical_path] = (stat_key, verified_at, stored)
            self._entries.move_to_end(canonical_path)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)

    def invalidate(self, canonical_path: str) -> None:
        """Drop any cached entry for `canonical_path`."""
        with self._lock:
            self._entries.pop(canonical_path, None)


class LocalOrbitStore:
    """Tenant-scoped, append-only, immutable local JSON persistence store."""

    def __init__(
        self,
        root_dir: Path | str,
        *,
        snapshot_cache: SnapshotLRUCache | None = None,
    ) -> None:
        self._root = Path(root_dir).resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._snapshot_cache = (
            snapshot_cache if snapshot_cache is not None else SnapshotLRUCache()
        )

    @property
    def root_dir(self) -> Path:
        return self._root

    @property
    def snapshot_cache(self) -> SnapshotLRUCache:
        return self._snapshot_cache

    def _project_dir(self, organization_key: str, project_key: str) -> Path:
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        candidate = (self._root / "orgs" / org / "projects" / proj).resolve()
        if not candidate.is_relative_to(self._root):
            raise TenantIsolationError("Resolved project directory escapes store root.")
        return candidate

    @contextmanager
    def _project_write_lock(self, organization_key: str, project_key: str):
        project = self._project_dir(organization_key, project_key)
        with _PROJECT_LOCKS_GUARD:
            lock = _PROJECT_LOCKS.get(project)
            if lock is None:
                lock = threading.RLock()
                _PROJECT_LOCKS[project] = lock
        with lock:
            project.mkdir(parents=True, exist_ok=True)
            path = project / ".lock"
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OrbitStoreIntegrityError("Project lock must be a regular file.")
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def _snapshot_path(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
    ) -> Path:
        label = validate_tenant_identifier(review_label, "review_label")
        proj_dir = self._project_dir(organization_key, project_key)
        candidate = (proj_dir / "snapshots" / f"{label}.json").resolve()
        if not candidate.is_relative_to(proj_dir):
            raise TenantIsolationError("Snapshot path escapes project tenant boundary.")
        return candidate

    def _ledger_dir(self, organization_key: str, project_key: str) -> Path:
        proj_dir = self._project_dir(organization_key, project_key)
        ledger = proj_dir / "ledger"
        ledger.mkdir(parents=True, exist_ok=True)
        resolved = ledger.resolve()
        if not resolved.is_relative_to(proj_dir):
            raise TenantIsolationError("Ledger path escapes project tenant boundary.")
        return resolved

    def _verified_ledger_file(
        self,
        organization_key: str,
        project_key: str,
        filename: str,
        *,
        create_dir: bool = False,
    ) -> Path:
        proj_dir = self._project_dir(organization_key, project_key)
        if create_dir:
            ledger_dir = self._ledger_dir(organization_key, project_key)
        else:
            ledger_dir = proj_dir / "ledger"
            if ledger_dir.exists() and not ledger_dir.resolve().is_relative_to(proj_dir):
                raise TenantIsolationError("Ledger directory escapes project tenant boundary.")
        target = (ledger_dir / filename).resolve()
        if not target.is_relative_to(proj_dir):
            raise TenantIsolationError(
                f"Ledger file {filename!r} escapes project tenant boundary."
            )
        return target

    def _append_jsonl(
        self,
        path: Path,
        record: dict[str, Any],
        *,
        proj_dir: Path | None = None,
    ) -> None:
        if proj_dir is not None:
            resolved = path.resolve()
            if not resolved.is_relative_to(proj_dir.resolve()):
                raise TenantIsolationError("Ledger write path escapes project tenant boundary.")
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {**record, "content_sha256": _sha256_canonical(record)}
        with path.open("ab") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            handle.write(_canonical_json_bytes(row) + b"\n")

    def _read_jsonl(
        self,
        path: Path,
        organization_key: str,
        project_key: str,
        *,
        proj_dir: Path | None = None,
    ) -> list[dict[str, Any]]:
        if proj_dir is not None:
            resolved = path.resolve()
            if not resolved.is_relative_to(proj_dir.resolve()):
                raise TenantIsolationError("Ledger read path escapes project tenant boundary.")
        if not path.exists():
            return []
        entries: list[dict[str, Any]] = []
        try:
            with path.open("rb") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
                for line_no, raw_line in enumerate(handle, start=1):
                    location = f"{path.name}:{line_no}"
                    try:
                        if not raw_line.endswith(b"\n"):
                            raise ValueError("Ledger row is missing its terminator.")
                        row = json.loads(raw_line.decode("utf-8"))
                    except ValueError as exc:
                        raise OrbitStoreIntegrityError(f"Corrupted JSONL record in {location}.") from exc
                    if not isinstance(row, dict):
                        raise OrbitStoreIntegrityError(f"Malformed non-object JSONL record in {location}.")
                    if (
                        row.get("organization_key") != organization_key
                        or row.get("project_key") != project_key
                    ):
                        raise TenantIsolationError(f"Cross-tenant record detected in {location}.")
                    digest = row.pop("content_sha256", None)
                    if digest != _sha256_canonical(row):
                        raise OrbitStoreIntegrityError(f"Ledger SHA-256 verification failed in {location}.")
                    entries.append(row)
        except OSError as exc:
            raise OrbitStoreIntegrityError(f"Cannot read ledger {path.name}.") from exc
        return entries

    @staticmethod
    def _verify_snapshot_envelope(
        envelope: Any,
        organization_key: str,
        project_key: str,
        review_label: str,
    ) -> dict[str, Any]:
        """Verify snapshot schema, tenant isolation, and SHA-256 content digest."""
        if not isinstance(envelope, dict):
            raise OrbitStoreIntegrityError("Snapshot envelope must be a JSON object.")

        if (
            envelope.get("organization_key") != organization_key
            or envelope.get("project_key") != project_key
            or envelope.get("review_label") != review_label
        ):
            raise TenantIsolationError("Snapshot metadata violates tenant boundary.")

        required_keys = (
            "schema_version",
            "content_sha256",
            "organization_key",
            "project_key",
            "review_label",
            "projection",
            "evidence_bundle",
            "fixtures_by_id",
        )
        missing = [k for k in required_keys if k not in envelope]
        if missing:
            raise OrbitStoreIntegrityError(
                f"Snapshot envelope missing required integrity fields: {missing}."
            )

        recorded_sha = envelope.get("content_sha256")
        if not isinstance(recorded_sha, str) or not recorded_sha:
            raise OrbitStoreIntegrityError(
                "Snapshot envelope has missing or invalid content_sha256."
            )

        payload_body = {
            "organization_key": envelope["organization_key"],
            "project_key": envelope["project_key"],
            "review_label": envelope["review_label"],
            "projection": envelope["projection"],
            "evidence_bundle": envelope["evidence_bundle"],
            "fixtures_by_id": envelope["fixtures_by_id"],
        }
        if "prepared_decisions" in envelope:
            payload_body["prepared_decisions"] = envelope["prepared_decisions"]
        computed_sha = _sha256_canonical(payload_body)
        if computed_sha != recorded_sha:
            raise OrbitStoreIntegrityError(
                f"Snapshot tamper detected for {organization_key}/{project_key}/{review_label}: "
                f"expected sha256={recorded_sha}, computed sha256={computed_sha}."
            )
        return envelope

    # ── Immutable Review Snapshots ──────────────────────────────────────

    def save_review_snapshot(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
        projection: dict[str, Any],
        *,
        evidence_bundle_dict: dict[str, Any] | None = None,
        fixtures_by_id: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist an immutable review snapshot with SHA-256 content verification."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        label = validate_tenant_identifier(review_label, "review_label")

        if not isinstance(projection, dict):
            raise OrbitStoreError("projection must be a dict.")

        proj_review = projection.get("review", {})
        if isinstance(proj_review, dict):
            if proj_review.get("organization_key") not in (None, org):
                raise TenantIsolationError(
                    "Projection organization_key does not match target store tenant."
                )
            if proj_review.get("project_key") not in (None, proj):
                raise TenantIsolationError(
                    "Projection project_key does not match target store project."
                )
            if proj_review.get("label") not in (None, label):
                raise OrbitStoreError(
                    "Projection review.label does not match review_label."
                )

        payload_body = {
            "organization_key": org,
            "project_key": proj,
            "review_label": label,
            "projection": projection,
            "evidence_bundle": evidence_bundle_dict,
            "fixtures_by_id": fixtures_by_id,
        }
        with self._project_write_lock(org, proj):
            snapshot_path = self._snapshot_path(org, proj, label)
            if snapshot_path.exists():
                try:
                    existing_raw = json.loads(snapshot_path.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise OrbitStoreIntegrityError(
                        f"Existing snapshot {org}/{proj}/{label} is corrupted JSON."
                    ) from exc
                existing = self._verify_snapshot_envelope(existing_raw, org, proj, label)
                if "prepared_decisions" in existing:
                    payload_body["prepared_decisions"] = existing["prepared_decisions"]
                digest = _sha256_canonical(payload_body)
                if existing["content_sha256"] == digest:
                    return existing
                raise ImmutableHistoryViolationError(
                    f"Snapshot {org}/{proj}/{label} already exists with different content "
                    f"(existing sha256={existing['content_sha256']}, new sha256={digest})."
                )

            prepared_decisions = [
                record.to_dict()
                for record in self.list_decisions(org, proj, review_label=label)
            ]
            if prepared_decisions:
                payload_body["prepared_decisions"] = prepared_decisions
            envelope = {
                "schema_version": "orbit-v0-snapshot-v1",
                "content_sha256": _sha256_canonical(payload_body),
                **payload_body,
            }
            snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            proj_dir = self._project_dir(org, proj)
            if not snapshot_path.parent.resolve().is_relative_to(proj_dir):
                raise TenantIsolationError("Snapshot parent escapes project tenant boundary.")

            serialized = json.dumps(envelope, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
            tmp_name: str | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    dir=snapshot_path.parent,
                    prefix=f".{label}.",
                    suffix=".tmp",
                    delete=False,
                ) as tmp_file:
                    tmp_name = tmp_file.name
                    tmp_file.write(serialized)
                os.replace(tmp_name, snapshot_path)
                tmp_name = None
            finally:
                if tmp_name is not None and os.path.exists(tmp_name):
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
            self._snapshot_cache.invalidate(str(snapshot_path))
            return envelope

    def _open_dir_nofollow(self, dir_path: Path) -> int:
        return os.open(
            dir_path,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK,
        )

    def _check_snapshot_ancestors(
        self, org: str, proj: str, proj_dir: Path,
    ) -> None:
        """Reject symlinks and verify ancestor directory descriptors with O_NOFOLLOW."""
        for ancestor in (
            self._root / "orgs",
            self._root / "orgs" / org,
            self._root / "orgs" / org / "projects",
            self._root / "orgs" / org / "projects" / proj,
            proj_dir / "snapshots",
        ):
            if ancestor.is_symlink():
                raise TenantIsolationError("Snapshot path component must not be a symlink.")
            try:
                dfd = self._open_dir_nofollow(ancestor)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise TenantIsolationError(
                    "Snapshot path component must be a non-symlink directory."
                ) from exc
            os.close(dfd)

    def load_review_snapshot_with_meta(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
        *,
        bypass_cache: bool = False,
        copy_envelope: bool = True,
    ) -> tuple[dict[str, Any], SnapshotReadMeta]:
        """Load and verify a snapshot with LRU caching and tamper-safe stat checks."""
        if not isinstance(bypass_cache, bool):
            raise TypeError("bypass_cache must be a boolean.")
        if not isinstance(copy_envelope, bool):
            raise TypeError("copy_envelope must be a boolean.")
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        label = validate_tenant_identifier(review_label, "review_label")
        proj_dir = self._project_dir(org, proj)
        self._check_snapshot_ancestors(org, proj, proj_dir)
        snap_dir = proj_dir / "snapshots"
        raw_snapshot_path = snap_dir / f"{label}.json"
        if raw_snapshot_path.is_symlink():
            raise TenantIsolationError("Snapshot file must not be a symlink.")
        snapshot_path = self._snapshot_path(org, proj, label)
        canonical_path = str(snapshot_path)

        dir_fd = -1
        fd = -1
        try:
            dir_fd = self._open_dir_nofollow(snap_dir)
            fd = os.open(
                f"{label}.json",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=dir_fd,
            )
        except FileNotFoundError as exc:
            self._snapshot_cache.invalidate(canonical_path)
            raise SnapshotNotFoundError(
                f"Snapshot not found for {org}/{proj}/{label}."
            ) from exc
        except OSError as exc:
            self._snapshot_cache.invalidate(canonical_path)
            raise OrbitStoreIntegrityError(
                f"Unsafe or unreadable snapshot for {org}/{proj}/{label}."
            ) from exc
        finally:
            if dir_fd >= 0:
                os.close(dir_fd)

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                self._snapshot_cache.invalidate(canonical_path)
                raise OrbitStoreIntegrityError(
                    f"Snapshot must be a regular file for {org}/{proj}/{label}."
                )
            stat_key = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            if not bypass_cache:
                hit = self._snapshot_cache.get(
                    canonical_path, stat_key, copy_envelope=copy_envelope,
                )
                if hit is not None:
                    cached_envelope, cached_verified_at = hit
                    return cached_envelope, SnapshotReadMeta(
                        verified_at=cached_verified_at,
                        served_from_cache=True,
                    )
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                raw_text = handle.read()
        except OrbitStoreIntegrityError:
            raise
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            self._snapshot_cache.invalidate(canonical_path)
            raise OrbitStoreIntegrityError(
                f"Corrupted snapshot JSON for {org}/{proj}/{label}."
            ) from exc
        finally:
            if fd >= 0:
                os.close(fd)

        try:
            raw = json.loads(raw_text)
        except ValueError as exc:
            self._snapshot_cache.invalidate(canonical_path)
            raise OrbitStoreIntegrityError(
                f"Corrupted snapshot JSON for {org}/{proj}/{label}."
            ) from exc
        try:
            verified = self._verify_snapshot_envelope(raw, org, proj, label)
        except Exception:
            self._snapshot_cache.invalidate(canonical_path)
            raise
        verified_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self._snapshot_cache.put(
            canonical_path, stat_key, verified_at, verified, store_copy=False,
        )
        out_envelope = copy.deepcopy(verified) if copy_envelope else verified
        return out_envelope, SnapshotReadMeta(
            verified_at=verified_at,
            served_from_cache=False,
        )

    def load_review_snapshot(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
        *,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """Load an immutable review snapshot strictly scoped to `(org, project)`."""
        envelope, _ = self.load_review_snapshot_with_meta(
            organization_key,
            project_key,
            review_label,
            bypass_cache=bypass_cache,
        )
        return envelope

    def list_organizations(self) -> list[str]:
        """List valid, non-symlink organization keys present under `<root>/orgs/` (S-033)."""
        orgs_dir = (self._root / "orgs").resolve()
        if not orgs_dir.is_relative_to(self._root):
            raise TenantIsolationError("Resolved orgs directory escapes store root.")
        if not orgs_dir.is_dir():
            return []
        return sorted(
            p.name
            for p in orgs_dir.iterdir()
            if p.is_dir()
            and not p.is_symlink()
            and _SAFE_IDENTIFIER_PATTERN.match(p.name)
            and p.resolve().is_relative_to(orgs_dir)
        )

    def list_projects(self, organization_key: str) -> list[str]:
        """List project keys stored strictly inside a single `organization_key` (S-033)."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        org_dir = (self._root / "orgs" / org).resolve()
        if not org_dir.is_relative_to(self._root):
            raise TenantIsolationError("Resolved organization directory escapes store root.")
        projects_dir = (org_dir / "projects").resolve()
        if not projects_dir.is_relative_to(org_dir):
            raise TenantIsolationError("Resolved projects directory escapes organization boundary.")
        if not projects_dir.is_dir():
            return []
        return sorted(
            p.name
            for p in projects_dir.iterdir()
            if p.is_dir()
            and not p.is_symlink()
            and _SAFE_IDENTIFIER_PATTERN.match(p.name)
            and p.resolve().is_relative_to(projects_dir)
        )

    def list_review_labels(
        self,
        organization_key: str,
        project_key: str,
    ) -> list[str]:
        """List saved reviews in ascending cutoff order."""
        cutoffs = self._snapshot_review_cutoffs(organization_key, project_key)
        undated = datetime.min.replace(tzinfo=UTC)
        return sorted(cutoffs, key=lambda label: (cutoffs[label] or undated, label))

    def accessible_project_scope(
        self,
        organization_key: str,
    ) -> tuple[Literal["ALL_IN_ORG", "PROJECT_SCOPED"], list[str]]:
        """Return access scope label and sorted accessible project keys for an organization."""
        return "ALL_IN_ORG", self.list_projects(organization_key)

    def project_snapshot_metadata(
        self,
        organization_key: str,
        project_key: str,
    ) -> dict[str, Any]:
        """Read lightweight snapshot counts and latest cutoff without SHA-256 hashing."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        # Run _project_dir first so subclasses (e.g. _PrincipalStore) enforce authorization
        # before any filesystem symlink checks.
        proj_dir = self._project_dir(org, proj)
        self._check_snapshot_ancestors(org, proj, proj_dir)

        raw_snap_dir = proj_dir / "snapshots"
        if not raw_snap_dir.exists():
            return {
                "snapshot_count": 0,
                "latest_review_label": None,
                "latest_review_cutoff_at": None,
                "unreadable_snapshot_count": 0,
            }
        resolved_snap_dir = raw_snap_dir.resolve()
        if not resolved_snap_dir.is_relative_to(proj_dir) or not resolved_snap_dir.is_dir():
            raise TenantIsolationError("Resolved snapshots directory escapes project boundary.")

        snapshot_count = 0
        unreadable_snapshot_count = 0
        latest_dated: tuple[datetime, str] | None = None
        for entry in sorted(resolved_snap_dir.iterdir(), key=lambda p: p.name):
            if entry.suffix != ".json":
                continue
            if entry.is_symlink():
                unreadable_snapshot_count += 1
                continue
            try:
                resolved_entry = entry.resolve()
                if not resolved_entry.is_relative_to(resolved_snap_dir):
                    unreadable_snapshot_count += 1
                    continue
                fd = os.open(entry, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        unreadable_snapshot_count += 1
                        continue
                    with os.fdopen(fd, "rb") as handle:
                        fd = -1
                        raw_bytes = handle.read()
                finally:
                    if fd >= 0:
                        os.close(fd)
                envelope = json.loads(raw_bytes.decode("utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                unreadable_snapshot_count += 1
                continue

            if (
                not isinstance(envelope, dict)
                or envelope.get("organization_key") != org
                or envelope.get("project_key") != proj
                or envelope.get("review_label") != entry.stem
                or not isinstance(envelope.get("projection"), dict)
            ):
                unreadable_snapshot_count += 1
                continue

            review_meta = envelope["projection"].get("review")
            if review_meta is not None and not isinstance(review_meta, dict):
                unreadable_snapshot_count += 1
                continue
            cutoff_raw = review_meta.get("review_cutoff_at") if isinstance(review_meta, dict) else None
            cutoff_dt: datetime | None = None
            if cutoff_raw is not None:
                if not isinstance(cutoff_raw, str):
                    unreadable_snapshot_count += 1
                    continue
                try:
                    cutoff_dt = parse_aware_datetime(cutoff_raw, "review_cutoff_at").astimezone(
                        UTC
                    )
                except ValueError:
                    unreadable_snapshot_count += 1
                    continue

            snapshot_count += 1
            if cutoff_dt is not None and (
                latest_dated is None or (cutoff_dt, entry.stem) > latest_dated
            ):
                latest_dated = (cutoff_dt, entry.stem)

        return {
            "snapshot_count": snapshot_count,
            "latest_review_label": latest_dated[1] if latest_dated is not None else None,
            "latest_review_cutoff_at": (
                latest_dated[0].isoformat().replace("+00:00", "Z")
                if latest_dated is not None
                else None
            ),
            "unreadable_snapshot_count": unreadable_snapshot_count,
        }

    # ── Append-Only Decisions & Commitments Ledger ──────────────────────

    def _derive_decision_origin(
        self,
        organization_key: str,
        project_key: str,
        review_label: str,
        linked_entity_ids: tuple[str, ...],
    ) -> Literal["FINDING_BACKED", "MANUAL"]:
        if not linked_entity_ids:
            return "MANUAL"
        try:
            snapshot = self.load_review_snapshot(
                organization_key, project_key, review_label
            )
        except SnapshotNotFoundError:
            return "MANUAL"

        proj = snapshot.get("projection", {})
        known_refs: set[str] = set()
        for f in proj.get("track_a_findings", []):
            known_refs.add(f.get("finding_id", ""))
            known_refs.add(f.get("subject_key", ""))
        for f in proj.get("track_b_findings", []):
            known_refs.add(f.get("finding_id", ""))
            known_refs.add(f.get("subject_ref", {}).get("entity_id", ""))
        known_refs.discard("")
        return "FINDING_BACKED" if any(eid in known_refs for eid in linked_entity_ids) else "MANUAL"

    def record_decision(
        self,
        *,
        organization_key: str,
        project_key: str,
        review_label: str,
        decision_statement: str,
        recorded_by: str,
        idempotency_key: str | None = None,
        linked_entity_ids: list[str] | tuple[str, ...] | None = None,
        origin: Literal["FINDING_BACKED", "MANUAL"] | None = None,
        recorded_at: datetime | str | None = None,
        approved_by: str | None = None,
    ) -> DecisionRecord:
        """Append an immutable human review decision with S-026 idempotency."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        label = validate_tenant_identifier(review_label, "review_label")
        if not isinstance(decision_statement, str) or not decision_statement.strip():
            raise OrbitStoreError("decision_statement must be a non-empty string.")
        if not isinstance(recorded_by, str) or not recorded_by.strip():
            raise OrbitStoreError("recorded_by must be a non-empty string.")

        if linked_entity_ids is None:
            links: tuple[str, ...] = ()
        else:
            if not isinstance(linked_entity_ids, (list, tuple)) or not all(
                isinstance(x, str) for x in linked_entity_ids
            ):
                raise OrbitStoreError(
                    "linked_entity_ids must be a list or tuple of strings or None."
                )
            links = tuple(sorted({x.strip() for x in linked_entity_ids if x.strip()}))

        if origin is not None and origin not in VALID_DECISION_ORIGINS:
            raise OrbitStoreError(f"Unsupported decision origin: {origin!r}.")

        explicit_ts = (
            _normalize_timestamp(recorded_at, "recorded_at")
            if recorded_at is not None
            else None
        )

        # Hash caller-supplied `origin` so retries with `origin=None` remain
        # idempotent even if a snapshot is saved between retries.
        semantic_payload = {
            "organization_key": org,
            "project_key": proj,
            "review_label": label,
            "decision_statement": decision_statement,
            "linked_entity_ids": list(links),
            "origin": origin,
            "recorded_by": recorded_by,
            "recorded_at": explicit_ts,
        }
        semantic_payload.update(_approver_fields(approved_by))
        idempotency_key = _operation_key("record_decision", idempotency_key, semantic_payload)
        payload_hash = _sha256_canonical(semantic_payload)

        with self._project_write_lock(org, proj):
            proj_dir = self._project_dir(org, proj)
            decisions_path = self._verified_ledger_file(
                org, proj, "decisions.jsonl", create_dir=True
            )
            for row in self._read_jsonl(decisions_path, org, proj, proj_dir=proj_dir):
                if row.get("idempotency_key") == idempotency_key:
                    if row.get("payload_sha256") != payload_hash:
                        raise IdempotencyConflictError(
                            f"Idempotency key {idempotency_key!r} already used for a different decision payload."
                        )
                    return DecisionRecord.from_dict(row)

            resolved_origin: Literal["FINDING_BACKED", "MANUAL"]
            if origin is None:
                resolved_origin = self._derive_decision_origin(org, proj, label, links)
            else:
                resolved_origin = origin

            decision_id = "dec_" + _sha256_canonical(
                {
                    "org": org,
                    "proj": proj,
                    "idempotency_key": idempotency_key,
                    "payload_sha256": payload_hash,
                }
            )[:16]

            record = DecisionRecord(
                decision_id=decision_id,
                organization_key=org,
                project_key=proj,
                review_label=label,
                decision_statement=decision_statement,
                linked_entity_ids=links,
                origin=resolved_origin,
                recorded_by=recorded_by,
                approved_by=approved_by,
                recorded_at=explicit_ts or _utc_now_iso(),
                idempotency_key=idempotency_key,
            )
            stored_row = {
                **record.to_dict(),
                "payload_sha256": payload_hash,
            }
            self._append_jsonl(decisions_path, stored_row, proj_dir=proj_dir)
            return record

    def list_decisions(
        self,
        organization_key: str,
        project_key: str,
        *,
        review_label: str | None = None,
    ) -> tuple[DecisionRecord, ...]:
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        proj_dir = self._project_dir(org, proj)
        decisions_path = self._verified_ledger_file(org, proj, "decisions.jsonl")
        rows = self._read_jsonl(decisions_path, org, proj, proj_dir=proj_dir)
        records = [DecisionRecord.from_dict(r) for r in rows]
        if review_label is not None:
            label = validate_tenant_identifier(review_label, "review_label")
            records = [r for r in records if r.review_label == label]
        return tuple(records)

    def create_commitment(
        self,
        *,
        organization_key: str,
        project_key: str,
        origin_review_label: str,
        summary: str,
        owner: str,
        due_at: datetime | str,
        recorded_by: str,
        idempotency_key: str | None = None,
        origin_decision_id: str | None = None,
        verification_criteria: str | None = None,
        created_at: datetime | str | None = None,
        approved_by: str | None = None,
    ) -> CommitmentRecord:
        """Append an immutable commitment creation entry with S-026 idempotency."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        origin_label = validate_tenant_identifier(
            origin_review_label, "origin_review_label"
        )
        if not isinstance(summary, str) or not summary.strip():
            raise OrbitStoreError("summary must be a non-empty string.")
        if not isinstance(owner, str) or not owner.strip():
            raise OrbitStoreError("owner must be a non-empty string.")
        if not isinstance(recorded_by, str) or not recorded_by.strip():
            raise OrbitStoreError("recorded_by must be a non-empty string.")
        if origin_decision_id is not None and (
            not isinstance(origin_decision_id, str) or not origin_decision_id.strip()
        ):
            raise OrbitStoreError("origin_decision_id must be a non-empty string when provided.")
        if verification_criteria is not None and not isinstance(verification_criteria, str):
            raise OrbitStoreError("verification_criteria must be a string or None.")

        due_at_iso = _normalize_timestamp(due_at, "due_at")
        explicit_created_iso = (
            _normalize_timestamp(created_at, "created_at")
            if created_at is not None
            else None
        )

        semantic_payload = {
            "organization_key": org,
            "project_key": proj,
            "origin_review_label": origin_label,
            "origin_decision_id": origin_decision_id,
            "summary": summary,
            "owner": owner,
            "due_at": due_at_iso,
            "verification_criteria": verification_criteria,
            "recorded_by": recorded_by,
            "created_at": explicit_created_iso,
        }
        semantic_payload.update(_approver_fields(approved_by))
        idempotency_key = _operation_key("create_commitment", idempotency_key, semantic_payload)
        payload_hash = _sha256_canonical(semantic_payload)

        with self._project_write_lock(org, proj):
            proj_dir = self._project_dir(org, proj)
            created_path = self._verified_ledger_file(
                org, proj, "commitments_created.jsonl", create_dir=True
            )
            self._load_commitment_transitions(org, proj)
            if origin_decision_id is not None:
                self.list_decisions(org, proj)
            for row in self._read_jsonl(created_path, org, proj, proj_dir=proj_dir):
                if row.get("idempotency_key") == idempotency_key:
                    if row.get("payload_sha256") != payload_hash:
                        raise IdempotencyConflictError(
                            f"Idempotency key {idempotency_key!r} already used for a different commitment payload."
                        )
                    return self.get_commitment(org, proj, row["commitment_id"])

            commitment_id = "cmt_" + _sha256_canonical(
                {
                    "org": org,
                    "proj": proj,
                    "idempotency_key": idempotency_key,
                    "payload_sha256": payload_hash,
                }
            )[:16]

            record = CommitmentRecord(
                commitment_id=commitment_id,
                organization_key=org,
                project_key=proj,
                origin_review_label=origin_label,
                origin_decision_id=origin_decision_id,
                summary=summary,
                owner=owner,
                due_at=due_at_iso,
                status="open",
                verification_criteria=verification_criteria,
                recorded_by=recorded_by,
                approved_by=approved_by,
                created_at=explicit_created_iso or _utc_now_iso(),
                idempotency_key=idempotency_key,
            )
            stored_row = {
                **record.to_dict(),
                "payload_sha256": payload_hash,
            }
            self._append_jsonl(created_path, stored_row, proj_dir=proj_dir)
            return record

    def transition_commitment_status(
        self,
        *,
        organization_key: str,
        project_key: str,
        commitment_id: str,
        review_label: str | None,
        to_status: Literal["completed", "cancelled", "superseded"],
        recorded_by: str,
        idempotency_key: str | None = None,
        reason: str | None = None,
        superseded_by_commitment_id: str | None = None,
        recorded_at: datetime | str | None = None,
        approved_by: str | None = None,
    ) -> CommitmentRecord:
        """Append a governed status transition (`open -> terminal`) without mutating history."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        label = (validate_tenant_identifier(review_label, "review_label")
                 if review_label is not None else None)
        if not isinstance(commitment_id, str) or not commitment_id.strip():
            raise OrbitStoreError("commitment_id must be a non-empty string.")
        if reason is not None and not isinstance(reason, str):
            raise OrbitStoreError("reason must be a string or None.")
        if superseded_by_commitment_id is not None:
            if (
                not isinstance(superseded_by_commitment_id, str)
                or not superseded_by_commitment_id.strip()
            ):
                raise OrbitStoreError(
                    "superseded_by_commitment_id must be a non-empty string when provided."
                )
            if superseded_by_commitment_id.strip() == commitment_id.strip():
                raise OrbitStoreError(
                    "superseded_by_commitment_id must differ from commitment_id."
                )
        if to_status not in COMMITMENT_STATUSES or to_status == "open":
            raise OrbitStoreError(
                f"Invalid target commitment transition status {to_status!r}; "
                "must be one of ('completed', 'cancelled', 'superseded')."
            )
        if not isinstance(recorded_by, str) or not recorded_by.strip():
            raise OrbitStoreError("recorded_by must be a non-empty string.")

        with self._project_write_lock(org, proj):
            proj_dir = self._project_dir(org, proj)
            trans_path = self._verified_ledger_file(
                org, proj, "commitment_transitions.jsonl", create_dir=True
            )
            explicit_ts = (
                _normalize_timestamp(recorded_at, "recorded_at")
                if recorded_at is not None
                else None
            )
            semantic_payload: dict[str, Any] = {
                "organization_key": org,
                "project_key": proj,
                "commitment_id": commitment_id,
                "review_label": label,
                "to_status": to_status,
                "reason": reason,
                "recorded_by": recorded_by,
                "recorded_at": explicit_ts,
            }
            if superseded_by_commitment_id is not None:
                semantic_payload["superseded_by_commitment_id"] = superseded_by_commitment_id
            semantic_payload.update(_approver_fields(approved_by))
            idempotency_key = _operation_key("transition_commitment_status", idempotency_key, semantic_payload)
            payload_hash = _sha256_canonical(semantic_payload)

            for row in self._read_jsonl(trans_path, org, proj, proj_dir=proj_dir):
                if row.get("idempotency_key") == idempotency_key:
                    if row.get("payload_sha256") != payload_hash:
                        raise IdempotencyConflictError(
                            f"Idempotency key {idempotency_key!r} already used for a different transition payload."
                        )
                    return self.get_commitment(org, proj, commitment_id)

            current = self.get_commitment(org, proj, commitment_id)
            if current.status != "open":
                raise ImmutableHistoryViolationError(
                    f"Commitment {commitment_id} is already in terminal state {current.status!r}."
                )

            if label is None:
                label = self.latest_review_label(org, proj) or current.origin_review_label

            transition_id = "tr_" + _sha256_canonical(
                {
                    "org": org,
                    "proj": proj,
                    "idempotency_key": idempotency_key,
                    "payload_sha256": payload_hash,
                }
            )[:16]
            trans = CommitmentTransitionRecord(
                transition_id=transition_id,
                commitment_id=commitment_id,
                organization_key=org,
                project_key=proj,
                review_label=label,
                from_status=current.status,
                to_status=to_status,
                reason=reason,
                recorded_by=recorded_by,
                approved_by=approved_by,
                recorded_at=explicit_ts or _utc_now_iso(),
                idempotency_key=idempotency_key,
                superseded_by_commitment_id=superseded_by_commitment_id,
            )
            self._append_jsonl(
                trans_path,
                {
                    **trans.to_dict(),
                    "payload_sha256": payload_hash,
                },
                proj_dir=proj_dir,
            )
            return self.get_commitment(org, proj, commitment_id)

    def _load_commitment_transitions(
        self,
        organization_key: str,
        project_key: str,
    ) -> list[CommitmentTransitionRecord]:
        proj_dir = self._project_dir(organization_key, project_key)
        trans_path = self._verified_ledger_file(
            organization_key, project_key, "commitment_transitions.jsonl"
        )
        rows = self._read_jsonl(
            trans_path, organization_key, project_key, proj_dir=proj_dir
        )
        return [CommitmentTransitionRecord.from_dict(r) for r in rows]

    def list_commitments(
        self,
        organization_key: str,
        project_key: str,
    ) -> tuple[CommitmentRecord, ...]:
        """Materialize all commitments for `(org, project)` by folding append-only history."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        proj_dir = self._project_dir(org, proj)
        created_path = self._verified_ledger_file(
            org, proj, "commitments_created.jsonl"
        )
        created_rows = self._read_jsonl(created_path, org, proj, proj_dir=proj_dir)
        transitions = self._load_commitment_transitions(org, proj)

        latest_status_by_id: dict[str, str] = {}
        for tr in transitions:
            latest_status_by_id[tr.commitment_id] = tr.to_status

        result: list[CommitmentRecord] = []
        for row in created_rows:
            rec = CommitmentRecord.from_dict(row)
            folded_status = latest_status_by_id.get(rec.commitment_id, rec.status)
            if folded_status != rec.status:
                rec = replace(rec, status=folded_status)
            result.append(rec)
        return tuple(result)

    def get_commitment(
        self,
        organization_key: str,
        project_key: str,
        commitment_id: str,
    ) -> CommitmentRecord:
        for rec in self.list_commitments(organization_key, project_key):
            if rec.commitment_id == commitment_id:
                return rec
        raise CommitmentNotFoundError(
            f"Commitment {commitment_id!r} not found in {organization_key}/{project_key}."
        )

    def record_finding_disposition(
        self,
        *,
        organization_key: str,
        project_key: str,
        review_label: str,
        finding_id: str,
        disposition: Literal["ACKNOWLEDGED", "DISCUSSED", "DEFERRED", "RESOLVED"],
        recorded_by: str,
        idempotency_key: str | None = None,
        rationale: str | None = None,
        recorded_at: datetime | str | None = None,
        approved_by: str | None = None,
    ) -> FindingDispositionRecord:
        """Append an immutable human disposition entry for an observed finding (S-024/S-026)."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        label = validate_tenant_identifier(review_label, "review_label")
        if not isinstance(finding_id, str) or not finding_id.strip():
            raise OrbitStoreError("finding_id must be a non-empty string.")
        if disposition not in VALID_FINDING_DISPOSITIONS:
            raise OrbitStoreError(
                f"Invalid finding disposition {disposition!r}; "
                "must be one of ('ACKNOWLEDGED', 'DISCUSSED', 'DEFERRED', 'RESOLVED')."
            )
        if rationale is not None and not isinstance(rationale, str):
            raise OrbitStoreError("rationale must be a string or None.")
        if not isinstance(recorded_by, str) or not recorded_by.strip():
            raise OrbitStoreError("recorded_by must be a non-empty string.")

        explicit_ts = (
            _normalize_timestamp(recorded_at, "recorded_at")
            if recorded_at is not None
            else None
        )
        semantic_payload = {
            "organization_key": org,
            "project_key": proj,
            "review_label": label,
            "finding_id": finding_id,
            "disposition": disposition,
            "rationale": rationale,
            "recorded_by": recorded_by,
            "recorded_at": explicit_ts,
        }
        semantic_payload.update(_approver_fields(approved_by))
        idempotency_key = _operation_key("record_finding_disposition", idempotency_key, semantic_payload)
        payload_hash = _sha256_canonical(semantic_payload)

        with self._project_write_lock(org, proj):
            proj_dir = self._project_dir(org, proj)
            disp_path = self._verified_ledger_file(
                org, proj, "finding_dispositions.jsonl", create_dir=True
            )
            for row in self._read_jsonl(disp_path, org, proj, proj_dir=proj_dir):
                if row.get("idempotency_key") == idempotency_key:
                    if row.get("payload_sha256") != payload_hash:
                        raise IdempotencyConflictError(
                            f"Idempotency key {idempotency_key!r} already used for a different disposition payload."
                        )
                    return FindingDispositionRecord.from_dict(row)

            disposition_id = "disp_" + _sha256_canonical(
                {
                    "org": org,
                    "proj": proj,
                    "idempotency_key": idempotency_key,
                    "payload_sha256": payload_hash,
                }
            )[:16]
            record = FindingDispositionRecord(
                disposition_id=disposition_id,
                organization_key=org,
                project_key=proj,
                review_label=label,
                finding_id=finding_id,
                disposition=disposition,
                rationale=rationale,
                recorded_by=recorded_by,
                approved_by=approved_by,
                recorded_at=explicit_ts or _utc_now_iso(),
                idempotency_key=idempotency_key,
            )
            self._append_jsonl(
                disp_path,
                {
                    **record.to_dict(),
                    "payload_sha256": payload_hash,
                },
                proj_dir=proj_dir,
            )
            return record

    def list_finding_dispositions(
        self,
        organization_key: str,
        project_key: str,
        *,
        review_label: str | None = None,
        finding_id: str | None = None,
    ) -> tuple[FindingDispositionRecord, ...]:
        """List append-only finding disposition entries in chronological order."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        proj_dir = self._project_dir(org, proj)
        disp_path = self._verified_ledger_file(org, proj, "finding_dispositions.jsonl")
        rows = self._read_jsonl(disp_path, org, proj, proj_dir=proj_dir)
        records = [FindingDispositionRecord.from_dict(r) for r in rows]
        if review_label is not None:
            label = validate_tenant_identifier(review_label, "review_label")
            records = [r for r in records if r.review_label == label]
        if finding_id is not None:
            records = [r for r in records if r.finding_id == finding_id]
        return tuple(records)

    # ── Continuity Bridge to Cycle N+1 ──────────────────────────────────

    def _snapshot_review_cutoffs_with_meta(
        self,
        organization_key: str,
        project_key: str,
        *,
        bypass_cache: bool = False,
    ) -> tuple[dict[str, datetime | None], bool]:
        proj_dir = self._project_dir(organization_key, project_key)
        self._check_snapshot_ancestors(organization_key, project_key, proj_dir)
        snap_dir = proj_dir / "snapshots"
        try:
            dfd = self._open_dir_nofollow(snap_dir)
        except FileNotFoundError:
            return {}, True
        except OSError as exc:
            raise OrbitStoreIntegrityError(
                f"Unsafe snapshot directory for {organization_key}/{project_key}."
            ) from exc
        os.close(dfd)
        cutoffs: dict[str, datetime | None] = {}
        all_cached = True
        for path in sorted(snap_dir.glob("*.json")):
            if not path.is_file():
                continue
            label = path.stem
            snap, meta = self.load_review_snapshot_with_meta(
                organization_key,
                project_key,
                label,
                bypass_cache=bypass_cache,
                copy_envelope=False,
            )
            if not meta.served_from_cache:
                all_cached = False
            cutoff = snap["projection"].get("review", {}).get("review_cutoff_at")
            try:
                cutoffs[label] = (
                    parse_aware_datetime(cutoff, "review_cutoff_at").astimezone(UTC)
                    if cutoff is not None else None
                )
            except ValueError as exc:
                raise OrbitStoreIntegrityError(f"Invalid review cutoff in snapshot {label}.") from exc
        return cutoffs, all_cached

    def _snapshot_review_cutoffs(
        self,
        organization_key: str,
        project_key: str,
    ) -> dict[str, datetime | None]:
        cutoffs, _ = self._snapshot_review_cutoffs_with_meta(organization_key, project_key)
        return cutoffs

    def latest_review_label_with_meta(
        self,
        organization_key: str,
        project_key: str,
        *,
        bypass_cache: bool = False,
    ) -> tuple[str | None, bool]:
        cutoffs, all_cached = self._snapshot_review_cutoffs_with_meta(
            organization_key, project_key, bypass_cache=bypass_cache,
        )
        dated = [(cutoff, label) for label, cutoff in cutoffs.items() if cutoff is not None]
        return (max(dated)[1] if dated else None), all_cached

    def latest_review_label(self, organization_key: str, project_key: str) -> str | None:
        label, _ = self.latest_review_label_with_meta(organization_key, project_key)
        return label

    def export_prior_human_state(
        self,
        organization_key: str,
        project_key: str,
        prior_review_label: str,
        current_review_label: str,
        *,
        finding_feedback: tuple[PriorFindingFeedback, ...] = (),
        team_key: str | None = None,
        fixture_id: str | None = None,
        prior_cutoff_at: datetime | None = None,
        current_cutoff_at: datetime | None = None,
    ) -> PriorHumanState:
        """Export persisted commitments into the canonical PriorHumanState schema."""
        org = validate_tenant_identifier(organization_key, "organization_key")
        proj = validate_tenant_identifier(project_key, "project_key")
        prior_label = validate_tenant_identifier(prior_review_label, "prior_review_label")
        current_label = validate_tenant_identifier(
            current_review_label, "current_review_label"
        )
        if prior_label == current_label:
            raise OrbitStoreError(
                "prior_review_label and current_review_label must differ."
            )
        if prior_cutoff_at is not None and (
            prior_cutoff_at.tzinfo is None or prior_cutoff_at.utcoffset() is None
        ):
            raise OrbitStoreError("prior_cutoff_at must be timezone-aware.")
        if current_cutoff_at is not None and (
            current_cutoff_at.tzinfo is None or current_cutoff_at.utcoffset() is None
        ):
            raise OrbitStoreError("current_cutoff_at must be timezone-aware.")

        resolved_team = team_key
        if resolved_team is None:
            try:
                snap = self.load_review_snapshot(org, proj, prior_label)
                resolved_team = snap.get("projection", {}).get("review", {}).get("team_key")
            except SnapshotNotFoundError:
                resolved_team = None
        if not resolved_team:
            resolved_team = proj

        self.list_decisions(org, proj)
        self.list_finding_dispositions(org, proj)
        label_to_cutoff = self._snapshot_review_cutoffs(org, proj)
        resolved_prior_cutoff = prior_cutoff_at or label_to_cutoff.get(prior_label)
        resolved_current_cutoff = current_cutoff_at or label_to_cutoff.get(current_label)

        def _within_boundary(
            target_label: str,
            *,
            boundary_label: str,
            boundary_cutoff: datetime | None,
            explicit_cutoff: datetime | None,
            record_ts: str | None,
        ) -> bool:
            if target_label == boundary_label:
                return True
            if boundary_cutoff is not None and (target_cutoff := label_to_cutoff.get(target_label)) is not None:
                return (target_cutoff, target_label) <= (boundary_cutoff, boundary_label)
            if (
                explicit_cutoff is not None
                and record_ts is not None
                and parse_aware_datetime(record_ts, "record_ts") > explicit_cutoff
            ):
                return False
            return target_label <= boundary_label

        transitions = self._load_commitment_transitions(org, proj)
        status_at_prior: dict[str, str] = {}
        status_at_current: dict[str, str] = {}
        for tr in transitions:
            if tr.review_label != current_label and _within_boundary(
                tr.review_label,
                boundary_label=prior_label,
                boundary_cutoff=resolved_prior_cutoff,
                explicit_cutoff=prior_cutoff_at,
                record_ts=tr.recorded_at,
            ):
                status_at_prior[tr.commitment_id] = tr.to_status

            if _within_boundary(
                tr.review_label,
                boundary_label=current_label,
                boundary_cutoff=resolved_current_cutoff,
                explicit_cutoff=current_cutoff_at,
                record_ts=tr.recorded_at,
            ):
                status_at_current[tr.commitment_id] = tr.to_status

        proj_dir = self._project_dir(org, proj)
        created_path = self._verified_ledger_file(org, proj, "commitments_created.jsonl")
        raw_commitments = [
            CommitmentRecord.from_dict(r)
            for r in self._read_jsonl(created_path, org, proj, proj_dir=proj_dir)
        ]

        exported: list[Commitment] = []
        for rec in sorted(raw_commitments, key=lambda c: c.commitment_id):
            if rec.origin_review_label == current_label:
                continue
            if not _within_boundary(
                rec.origin_review_label,
                boundary_label=prior_label,
                boundary_cutoff=resolved_prior_cutoff,
                explicit_cutoff=current_cutoff_at,
                record_ts=rec.created_at,
            ):
                continue
            exported.append(
                Commitment(
                    external_key=rec.commitment_id,
                    origin_review_label=rec.origin_review_label,
                    origin_decision_key=rec.origin_decision_id,
                    summary=rec.summary,
                    owner=rec.owner,
                    due_at=parse_aware_datetime(rec.due_at, "commitment.due_at"),
                    created_at=parse_aware_datetime(rec.created_at, "commitment.created_at"),
                    status_at_prior_review_completion=status_at_prior.get(
                        rec.commitment_id, "open"
                    ),
                    status_at_current_preparation=status_at_current.get(
                        rec.commitment_id, "open"
                    ),
                    normally_lives=rec.verification_criteria,
                )
            )

        return PriorHumanState(
            contract_version=HUMAN_STATE_CONTRACT_VERSION,
            fixture_id=fixture_id or f"v0-store-{org}-{proj}-{current_label}",
            organization_key=org,
            team_key=resolved_team,
            prior_review_label=prior_label,
            current_review_label=current_label,
            finding_feedback=tuple(
                sorted(finding_feedback, key=lambda fb: fb.subject_key)
            ),
            commitments=tuple(exported),
        )
