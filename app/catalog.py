"""Archive-cabinet disk catalogue (盘册).

The rescue workflow leaves a signed retirement permit in every preservation
volume (``jobs/<task_id>/permit.json``).  A preservation disk that is shelved
in the archive cabinet is presented read-only; an archivist *registers* it by
label and mount path.  Registration and later rescans only read the permits
(the catalogue never writes to the mounted disk) and record, per task, the
covered slot indexes and their SHA-256 digests.

Catalogue records are persisted under ``RESCUE_CATALOG_DIR`` (one JSON file per
disk label, replaced atomically), so a lookup keeps working after the disk is
unplugged or the service restarts.  Each disk record carries a monotonically
increasing *catalogue version*.  A rescan must carry the version it observed;
the whole per-disk catalogue is replaced only when the version still matches.
Stale versions, unreadable mounts and corrupt permits leave the current
catalogue untouched and report why.

Lookup takes one immutable snapshot of all committed catalogue records at the
start of the request, so a concurrent rescan cannot make a single lookup observe
a mix of old and new records.  Rescans scan the mount *outside* the commit lock,
so lookups are not blocked while a slow disk is being rescanned.
"""

from __future__ import annotations

import datetime as _datetime
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

CATALOG_DIR_ENV = "RESCUE_CATALOG_DIR"
DEFAULT_CATALOG_DIR = "rescue-catalog"

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class CatalogError(RuntimeError):
    """Operational failure while touching the disk catalogue."""


class DiskNotFound(CatalogError):
    """No catalogue record exists for the requested disk label."""


class DiskAlreadyRegistered(CatalogError):
    """The disk label is already present in the catalogue."""


class DiskUnreadable(CatalogError):
    """The preservation disk's mount path cannot be read."""


class PermitCorrupt(CatalogError):
    """An issued permit on the disk is unreadable or malformed."""


class CatalogVersionConflict(CatalogError):
    """A rescan carried a catalogue version that has since been superseded."""

    def __init__(self, label: str, seen_version: int, current_version: int):
        self.label = label
        self.seen_version = seen_version
        self.current_version = current_version
        super().__init__(
            f"disk {label}: rescan saw catalogue version {seen_version}, "
            f"but version {current_version} is current; current catalogue kept"
        )


# -- durable primitives ----------------------------------------------------

_LOCKS: Dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _root_lock(root: str) -> threading.RLock:
    """One process-wide lock per catalogue root.

    The catalogue store is constructed per request, so the lock must be shared
    by root path rather than by instance.  It only guards short commits and
    snapshot reads; disk scans deliberately happen outside it.
    """
    key = os.path.abspath(root)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _utc_now() -> str:
    return _datetime.datetime.now(_datetime.timezone.utc).isoformat()


# -- catalogue data --------------------------------------------------------


@dataclass
class TaskEntry:
    """One task (= rescue job) covered by a disk's signed permits."""

    task_id: str
    permit_id: Optional[str]
    verified_at_utc: Optional[str]
    slots: Dict[int, str]  # slot index -> SHA-256 (lower-case hex)
    permit_path: str

    def to_json(self) -> dict:
        return {
            "task_id": self.task_id,
            "permit_id": self.permit_id,
            "verified_at_utc": self.verified_at_utc,
            "slots": {str(index): digest for index, digest in sorted(self.slots.items())},
            "permit_path": self.permit_path,
        }

    @classmethod
    def from_json(cls, payload: dict) -> "TaskEntry":
        return cls(
            task_id=payload["task_id"],
            permit_id=payload.get("permit_id"),
            verified_at_utc=payload.get("verified_at_utc"),
            slots={int(index): digest for index, digest in payload["slots"].items()},
            permit_path=payload.get("permit_path", ""),
        )


@dataclass
class DiskRecord:
    """The complete catalogue of one physical preservation disk."""

    label: str
    mount_path: str
    version: int
    registered_at_utc: str
    updated_at_utc: str
    tasks: Dict[str, TaskEntry] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "label": self.label,
            "mount_path": self.mount_path,
            "version": self.version,
            "registered_at_utc": self.registered_at_utc,
            "updated_at_utc": self.updated_at_utc,
            "tasks": {
                task_id: task.to_json()
                for task_id, task in sorted(self.tasks.items())
            },
        }

    @classmethod
    def from_json(cls, payload: dict) -> "DiskRecord":
        return cls(
            label=payload["label"],
            mount_path=payload["mount_path"],
            version=int(payload["version"]),
            registered_at_utc=payload["registered_at_utc"],
            updated_at_utc=payload["updated_at_utc"],
            tasks={
                task_id: TaskEntry.from_json(task)
                for task_id, task in payload.get("tasks", {}).items()
            },
        )


# -- reading a preservation disk ------------------------------------------


def _read_permit(permit_path: Path, expected_task_id: str) -> TaskEntry:
    """Read and strictly validate one issued permit.

    Only the permit is consulted: task number, covered slot indexes and their
    digests.  Any unreadable or internally inconsistent permit aborts the whole
    scan so a rescan can never publish a half-understood disk.
    """
    where = f"permit {str(permit_path)!r}"
    try:
        raw = permit_path.read_bytes()
    except OSError as exc:
        raise PermitCorrupt(f"{where}: cannot be read: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PermitCorrupt(f"{where}: malformed JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise PermitCorrupt(f"{where}: top-level value is not an object")

    task_id = payload.get("job_id")
    if not isinstance(task_id, str) or not task_id:
        raise PermitCorrupt(f"{where}: missing or invalid job_id")
    if task_id != expected_task_id:
        raise PermitCorrupt(
            f"{where}: job_id {task_id!r} does not match directory "
            f"{expected_task_id!r}"
        )

    slots = payload.get("slots")
    digest_map = payload.get("slot_sha256")
    if not isinstance(slots, list):
        raise PermitCorrupt(f"{where}: slots is missing or not a list")
    if not isinstance(digest_map, dict):
        raise PermitCorrupt(f"{where}: slot_sha256 is missing or not an object")

    indexes: List[int] = []
    for value in slots:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise PermitCorrupt(f"{where}: invalid slot index {value!r}")
        indexes.append(value)
    if len(set(indexes)) != len(indexes):
        raise PermitCorrupt(f"{where}: duplicate slot index")
    if set(digest_map) != {str(index) for index in indexes}:
        raise PermitCorrupt(
            f"{where}: slot_sha256 keys do not match the permit's slot list"
        )

    digests: Dict[int, str] = {}
    for key, value in digest_map.items():
        if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
            raise PermitCorrupt(f"{where}: invalid SHA-256 for slot {key}")
        digests[int(key)] = value.lower()

    permit_id = payload.get("permit_id")
    if permit_id is not None and not isinstance(permit_id, str):
        raise PermitCorrupt(f"{where}: invalid permit_id")
    verified_at = payload.get("verified_at_utc")
    if verified_at is not None and not isinstance(verified_at, str):
        raise PermitCorrupt(f"{where}: invalid verified_at_utc")

    return TaskEntry(
        task_id=task_id,
        permit_id=permit_id,
        verified_at_utc=verified_at,
        slots=digests,
        permit_path=str(permit_path),
    )


def scan_volume(mount_path: str) -> Dict[str, TaskEntry]:
    """Read every issued permit under ``<mount>/jobs/<task>/permit.json``.

    The mount is opened read-only.  A missing/unreadable mount, a missing
    ``jobs/`` directory, or any corrupt permit raises and causes the caller to
    keep the previously committed catalogue.
    """
    root = Path(mount_path)
    try:
        if not root.is_dir():
            raise DiskUnreadable(
                f"mount path {mount_path!r} is missing or not a directory"
            )
        jobs_dir = root / "jobs"
        if not jobs_dir.is_dir():
            raise DiskUnreadable(
                f"mount path {mount_path!r} is not a preservation volume: "
                "jobs/ directory not found"
            )
        job_dirs = sorted(
            (entry for entry in jobs_dir.iterdir() if entry.is_dir()),
            key=lambda entry: entry.name,
        )
    except DiskUnreadable:
        raise
    except OSError as exc:
        raise DiskUnreadable(f"mount path {mount_path!r} cannot be read: {exc}") from exc

    tasks: Dict[str, TaskEntry] = {}
    for job_dir in job_dirs:
        permit_path = job_dir / "permit.json"
        try:
            if not permit_path.is_file():
                # No permit issued (job still running, or vacuous job absent).
                continue
        except OSError as exc:
            raise DiskUnreadable(
                f"cannot inspect {str(permit_path)!r}: {exc}"
            ) from exc
        entry = _read_permit(permit_path, job_dir.name)
        tasks[entry.task_id] = entry
    return tasks


# -- catalogue storage -----------------------------------------------------


def validate_label(label: str) -> str:
    """Validate a human-chosen disk tag.

    Labels are percent-encoded for the on-disk file name and must be usable as
    a single URL path segment, so separators are refused (they could never be
    looked up through ``/catalog/disks/{label}``); other characters, including
    non-ASCII tags, are fine because the file name encoding keeps them inside
    the catalogue directory.
    """
    if not isinstance(label, str) or not label.strip() or len(label) > 128:
        raise CatalogError("disk label must be a non-blank string of 1..128 characters")
    if "/" in label or "\\" in label:
        raise CatalogError("disk label must not contain path separators")
    if any(ord(char) < 32 or ord(char) == 127 for char in label):
        raise CatalogError("disk label must not contain control characters")
    return label


class CatalogStore:
    """Durable per-disk catalogue records.

    Layout::

        rescue-catalog/disks/<encoded-label>.json

    Each file is one complete disk catalogue, atomically replaced.  Labels are
    percent-encoded for the file name, so any non-blank label (including
    non-ASCII tags) is safe without permitting path traversal.
    """

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)
        try:
            self.root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise CatalogError(
                f"catalogue root {str(self.root)!r} cannot be used: {exc}"
            ) from exc
        self._lock = _root_lock(str(self.root))

    def _disks_dir(self) -> Path:
        return self.root / "disks"

    def _path_for(self, label: str) -> Path:
        return self._disks_dir() / (quote(validate_label(label), safe="") + ".json")

    def _load(self, label: str) -> DiskRecord:
        path = self._path_for(label)
        if not path.exists():
            raise DiskNotFound(f"disk {label!r} is not registered")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CatalogError(f"catalogue record for disk {label!r} is corrupt: {exc}") from exc
        try:
            return DiskRecord.from_json(payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise CatalogError(f"catalogue record for disk {label!r} is corrupt: {exc}") from exc

    def _load_all(self) -> List[DiskRecord]:
        disks = self._disks_dir()
        if not disks.exists():
            return []
        records: List[DiskRecord] = []
        for path in sorted(disks.glob("*.json"), key=lambda item: item.name):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                records.append(DiskRecord.from_json(payload))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                raise CatalogError(
                    f"catalogue record {str(path)!r} is corrupt: {exc}"
                ) from exc
        return sorted(records, key=lambda record: record.label)

    # -- registration / rescan ------------------------------------------
    def register(self, label: str, mount_path: str) -> DiskRecord:
        """Register a disk label against a read-only preservation mount.

        The mount is scanned before the commit lock is taken; concurrent
        lookups therefore keep serving the previous catalogue.  A second
        registration of the same label loses at commit time.
        """
        label = validate_label(label)
        if not isinstance(mount_path, str) or not mount_path.strip():
            raise CatalogError("mount_path must be a non-blank path")
        resolved = os.path.abspath(mount_path)
        path = self._path_for(label)
        with self._lock:
            if path.exists():
                raise DiskAlreadyRegistered(f"disk {label!r} is already registered")

        tasks = scan_volume(resolved)

        with self._lock:
            if path.exists():
                raise DiskAlreadyRegistered(f"disk {label!r} is already registered")
            now = _utc_now()
            record = DiskRecord(
                label=label,
                mount_path=resolved,
                version=1,
                registered_at_utc=now,
                updated_at_utc=now,
                tasks=tasks,
            )
            _atomic_write_json(path, record.to_json())
        return record

    def get(self, label: str) -> DiskRecord:
        with self._lock:
            return self._load(label)

    def list_disks(self) -> List[DiskRecord]:
        with self._lock:
            return self._load_all()

    def rescan(self, label: str, seen_version: int) -> DiskRecord:
        """Replace the whole per-disk catalogue, gated on the observed version.

        The disk is scanned outside the commit lock, so lookups stay responsive
        during a slow rescan.  At commit the version is checked again: another
        successful rescan in between makes this one a version conflict, and the
        current catalogue is kept.
        """
        label = validate_label(label)
        with self._lock:
            current = self._load(label)
            if current.version != seen_version:
                raise CatalogVersionConflict(label, seen_version, current.version)
            mount_path = current.mount_path
            registered_at = current.registered_at_utc

        tasks = scan_volume(mount_path)

        with self._lock:
            current = self._load(label)
            if current.version != seen_version:
                raise CatalogVersionConflict(label, seen_version, current.version)
            record = DiskRecord(
                label=label,
                mount_path=current.mount_path,
                version=seen_version + 1,
                registered_at_utc=registered_at,
                updated_at_utc=_utc_now(),
                tasks=tasks,
            )
            _atomic_write_json(self._path_for(label), record.to_json())
        return record

    def snapshot(self) -> List[DiskRecord]:
        """Immutable set of committed catalogue records for one lookup."""
        with self._lock:
            return self._load_all()


# -- lookup evaluation -----------------------------------------------------


def evaluate_lookup(
    records: List[DiskRecord],
    task_id: str,
    requested: List[Tuple[int, str]],
) -> dict:
    """Evaluate required (slot, digest) pairs against one catalogue snapshot.

    A disk "can fetch everything at once" when its permit catalogue contains
    that task and every requested slot with the requested digest.  When no disk
    qualifies, each slot is reported separately with its candidate disks and a
    ``missing`` flag; disks that hold the slot under a different digest are
    reported for diagnostics but are never offered as candidates.
    """
    ordered = sorted(records, key=lambda record: record.label)

    def ref(record: DiskRecord) -> dict:
        return {"label": record.label, "version": record.version}

    complete_disks: List[dict] = []
    for record in ordered:
        task = record.tasks.get(task_id)
        if task is not None and all(
            task.slots.get(index) == digest for index, digest in requested
        ):
            complete_disks.append(ref(record))

    per_slot: List[dict] = []
    for index, digest in requested:
        candidates: List[dict] = []
        mismatched: List[dict] = []
        for record in ordered:
            task = record.tasks.get(task_id)
            if task is None:
                continue
            actual = task.slots.get(index)
            if actual is None:
                continue
            if actual == digest:
                candidates.append(ref(record))
            else:
                mismatched.append(ref(record))
        per_slot.append(
            {
                "index": index,
                "sha256": digest,
                "candidates": candidates,
                "missing": not candidates,
                "mismatched_disks": mismatched,
            }
        )

    return {
        "task_id": task_id,
        "complete": bool(complete_disks),
        "complete_disks": complete_disks,
        "per_slot": per_slot,
        "missing_slots": [item["index"] for item in per_slot if item["missing"]],
        "checked_disks": [ref(record) for record in ordered],
    }
