"""Durable preservation-volume journal and slot archive.

Design notes
------------
* A *job* is created for a (snapshot, retired, kept) image triple.  The
  rescue-worthy slot set and the retired disk's original slot bytes are
  computed once, at job creation, and frozen into ``job.json``.  Later
  requests work from that frozen set, never from a re-scan, so moving the
  source image away cannot change what must be preserved.
* Every preserved slot is written to the volume as ``slots/<index>.bin`` and
  recorded in ``manifest.json``.  The manifest is replaced atomically, and a
  slot file is only accepted once its length and hash match the frozen
  original bytes.  Re-running a job skips slots already in the manifest, so
  the quota is charged exactly once per slot.
* ``quota_bytes`` is measured against the original record bytes.  Each
  distinct slot consumes exactly ``SLOT_SIZE`` bytes of the quota.
* Issuing a retirement permit is gated on reading *every* frozen slot back
  from the volume and byte-comparing it with the frozen original.  The
  permit, the frozen bytes and the manifest live on the volume, so slots can
  be fetched after the source images are gone.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .layout import (
    SLOT_SIZE,
    ImageError,
    differing_slot_indexes_file,
)

VOLUME_DIR_ENV = "RESCUE_VOLUME_DIR"
DEFAULT_VOLUME_DIR = "preserve-volume"


class VolumeError(RuntimeError):
    """Operational failure while touching the preservation volume."""


class JobNotFound(VolumeError):
    """The requested job does not exist on the volume."""


class QuotaExceeded(VolumeError):
    def __init__(self, needed: int, remaining: int):
        self.needed = needed
        self.remaining = remaining
        super().__init__(
            f"slot needs {needed} bytes but only {remaining} quota bytes remain"
        )


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict) -> None:
    _atomic_write_bytes(path, json.dumps(payload, indent=2, sort_keys=True).encode())


_LOCKS: Dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _volume_lock(root: str) -> threading.RLock:
    """One process-wide lock per volume root.

    ``VolumeStore`` is constructed per request, so an instance lock alone would
    not serialise concurrent manifest updates.  Keyed on the resolved root, all
    stores pointed at the same volume share a lock.
    """
    key = os.path.abspath(root)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _LOCKS[key] = lock
        return lock


@dataclass
class SlotRecord:
    index: int
    sha256: str
    size: int


@dataclass
class Job:
    job_id: str
    snapshot: str
    retired: str
    kept: str
    quota_bytes: int
    slots: List[SlotRecord] = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "job_id": self.job_id,
            "snapshot": self.snapshot,
            "retired": self.retired,
            "kept": self.kept,
            "quota_bytes": self.quota_bytes,
            "slots": [
                {"index": s.index, "sha256": s.sha256, "size": s.size}
                for s in self.slots
            ],
        }

    @classmethod
    def from_json(cls, payload: dict) -> "Job":
        return cls(
            job_id=payload["job_id"],
            snapshot=payload["snapshot"],
            retired=payload["retired"],
            kept=payload["kept"],
            quota_bytes=int(payload["quota_bytes"]),
            slots=[
                SlotRecord(
                    index=int(s["index"]), sha256=s["sha256"], size=int(s["size"])
                )
                for s in payload["slots"]
            ],
        )


class VolumeStore:
    """File-backed preservation volume.

    Layout::

        preserve-volume/
          jobs/<job_id>/job.json      frozen slot set + originals' hashes
          jobs/<job_id>/manifest.json stored slots, quota accounting, permit
          jobs/<job_id>/slots/<idx>.bin
    """

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = _volume_lock(str(self.root))

    # -- paths -----------------------------------------------------------
    def _job_dir(self, job_id: str) -> Path:
        if not job_id or "/" in job_id or "\\" in job_id or ".." in job_id:
            raise VolumeError("invalid job id")
        return self.root / "jobs" / job_id

    def _job_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "job.json"

    def _manifest_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "manifest.json"

    def _slot_path(self, job_id: str, index: int) -> Path:
        return self._job_dir(job_id) / "slots" / f"{index}.bin"

    def _permit_path(self, job_id: str) -> Path:
        return self._job_dir(job_id) / "permit.json"

    # -- job lifecycle ---------------------------------------------------
    def create_job(
        self, job_id: str, snapshot: str, retired: str, kept: str, quota_bytes: int
    ) -> Job:
        with self._lock:
            job_path = self._job_path(job_id)
            if job_path.exists():
                raise VolumeError(f"job {job_id} already exists")
            if quota_bytes < 0:
                raise VolumeError("quota_bytes must be non-negative")

            indexes = differing_slot_indexes_file(snapshot, retired, kept)
            job = Job(
                job_id=job_id,
                snapshot=snapshot,
                retired=retired,
                kept=kept,
                quota_bytes=quota_bytes,
                slots=[
                    SlotRecord(
                        index=i,
                        sha256=sha256_hex(self._retired_slot(retired, i)),
                        size=SLOT_SIZE,
                    )
                    for i in indexes
                ],
            )
            _atomic_write_json(job_path, job.to_json())
            _atomic_write_json(
                self._manifest_path(job_id),
                {"job_id": job_id, "stored": {}, "permit": None},
            )
            return job

    def get_job(self, job_id: str) -> Job:
        path = self._job_path(job_id)
        if not path.exists():
            raise JobNotFound(f"job {job_id} not found")
        return Job.from_json(json.loads(path.read_text()))

    def exists(self, job_id: str) -> bool:
        return self._job_path(job_id).exists()

    def _frozen_original(self, job: Job, index: int) -> bytes:
        """Read one frozen original slot from the retired image.

        The source may still be present (normal resume) or absent (post-move,
        permit-only access).  The source is only a transport here; the
        authoritative bytes are frozen in job.json by hash.  Callers verify the
        returned bytes against ``SlotRecord.sha256``.
        """
        record = self._record(job, index)
        try:
            data = self._retired_slot(job.retired, index)
        except ImageError as exc:
            raise VolumeError(f"retired image unavailable: {exc}") from exc
        if sha256_hex(data) != record.sha256:
            raise VolumeError(
                f"retired image slot {index} no longer matches frozen hash"
            )
        return data

    @staticmethod
    def _retired_slot(path: str, index: int) -> bytes:
        try:
            with open(path, "rb") as handle:
                handle.seek(index * SLOT_SIZE)
                data = handle.read(SLOT_SIZE)
        except OSError as exc:
            raise VolumeError(f"cannot read retired image {path!r}: {exc}") from exc
        if len(data) != SLOT_SIZE:
            raise VolumeError(f"retired image {path!r} ends before slot {index}")
        return data

    @staticmethod
    def _record(job: Job, index: int) -> SlotRecord:
        for record in job.slots:
            if record.index == index:
                return record
        raise VolumeError(f"slot {index} is not in job {job.job_id}")

    # -- manifest --------------------------------------------------------
    def _manifest(self, job_id: str) -> dict:
        path = self._manifest_path(job_id)
        if not path.exists():
            raise JobNotFound(f"job {job_id} has no manifest")
        return json.loads(path.read_text())

    def _stored(self, job_id: str) -> Dict[int, SlotRecord]:
        manifest = self._manifest(job_id)
        return {
            int(idx): SlotRecord(
                index=int(idx), sha256=entry["sha256"], size=int(entry["size"])
            )
            for idx, entry in manifest.get("stored", {}).items()
        }

    def stored_slots(self, job_id: str) -> List[int]:
        return sorted(self._stored(job_id))

    def quota_used(self, job_id: str) -> int:
        return sum(r.size for r in self._stored(job_id).values())

    def quota_remaining(self, job_id: str) -> int:
        job = self.get_job(job_id)
        return job.quota_bytes - self.quota_used(job_id)

    def pending_slots(self, job_id: str) -> List[int]:
        job = self.get_job(job_id)
        stored = self._stored(job_id)
        return [r.index for r in job.slots if r.index not in stored]

    # -- the work ---------------------------------------------------------
    def store_slot(self, job_id: str, index: int) -> SlotRecord:
        """Copy one frozen slot onto the volume.

        Idempotent: an already-stored slot is returned untouched and does not
        consume quota again.
        """
        with self._lock:
            job = self.get_job(job_id)
            record = self._record(job, index)
            stored = self._stored(job_id)
            if index in stored:
                return stored[index]

            data = self._frozen_original(job, index)
            size = len(data)
            if size != record.size:
                raise VolumeError(f"slot {index} size drift on source image")

            used = sum(r.size for r in stored.values())
            remaining = job.quota_bytes - used
            if size > remaining:
                raise QuotaExceeded(size, remaining)

            target = self._slot_path(job_id, index)
            _atomic_write_bytes(target, data)
            # Read back and hash before accepting the write.
            written = target.read_bytes()
            if sha256_hex(written) != record.sha256:
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
                raise VolumeError(f"slot {index} failed read-back verification")

            manifest = self._manifest(job_id)
            manifest.setdefault("stored", {})[str(index)] = {
                "sha256": record.sha256,
                "size": size,
            }
            _atomic_write_json(self._manifest_path(job_id), manifest)
            return SlotRecord(index=index, sha256=record.sha256, size=size)

    def store_all(self, job_id: str) -> dict:
        """Attempt every pending slot, stopping cleanly on quota exhaustion.

        Progress already committed stays committed; failures are reported per
        slot so a restart can resume from ``pending_slots``.
        """
        with self._lock:
            job = self.get_job(job_id)
            attempted: List[int] = []
            errors: List[dict] = []
            for record in job.slots:
                stored = self._stored(job_id)
                if record.index in stored:
                    continue
                try:
                    self.store_slot(job_id, record.index)
                    attempted.append(record.index)
                except QuotaExceeded as exc:
                    errors.append(
                        {
                            "index": record.index,
                            "error": "quota_exceeded",
                            "needed": exc.needed,
                            "remaining": exc.remaining,
                        }
                    )
                    break
                except VolumeError as exc:
                    errors.append(
                        {"index": record.index, "error": str(exc)}
                    )
                    break
            return {
                "stored_now": attempted,
                "errors": errors,
                "stored_total": self.stored_slots(job_id),
                "pending_slots": self.pending_slots(job_id),
                "quota_used": self.quota_used(job_id),
                "quota_remaining": self.quota_remaining(job_id),
                "complete": not self.pending_slots(job_id),
            }

    # -- verification and permit -----------------------------------------
    def verify_all(self, job_id: str) -> List[dict]:
        """Read every frozen slot back from the volume and compare bytes."""
        with self._lock:
            job = self.get_job(job_id)
            stored = self._stored(job_id)
            results: List[dict] = []
            for record in job.slots:
                entry = stored.get(record.index)
                if entry is None:
                    results.append(
                        {"index": record.index, "verified": False, "reason": "missing"}
                    )
                    continue
                path = self._slot_path(job_id, record.index)
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    results.append(
                        {
                            "index": record.index,
                            "verified": False,
                            "reason": f"read_failed: {exc}",
                        }
                    )
                    continue
                if len(data) != record.size:
                    results.append(
                        {
                            "index": record.index,
                            "verified": False,
                            "reason": "size_mismatch",
                        }
                    )
                    continue
                if sha256_hex(data) != record.sha256:
                    results.append(
                        {
                            "index": record.index,
                            "verified": False,
                            "reason": "hash_mismatch",
                        }
                    )
                    continue
                results.append(
                    {
                        "index": record.index,
                        "verified": True,
                        "size": len(data),
                        "sha256": record.sha256,
                    }
                )
            return results

    def issue_permit(self, job_id: str) -> dict:
        """Issue a retirement permit only after full read-back verification.

        A job whose frozen slot set is empty has nothing to preserve; its
        permit is vacuously valid and records an empty slot list.
        """
        with self._lock:
            job = self.get_job(job_id)
            checks = self.verify_all(job_id)
            if not all(c["verified"] for c in checks):
                failed = [c for c in checks if not c["verified"]]
                raise VolumeError(
                    "refusing permit: slots not verified: "
                    + ", ".join(str(c["index"]) for c in failed)
                )
            permit = {
                "job_id": job_id,
                "permit_id": hashlib.sha256(
                    (job_id + "|" + "|".join(sorted(c["sha256"] for c in checks))).encode()
                ).hexdigest(),
                "slots": [c["index"] for c in checks],
                "slot_sha256": {str(c["index"]): c["sha256"] for c in checks},
                "verified_at_utc": _utc_now(),
            }
            manifest = self._manifest(job_id)
            manifest["permit"] = permit
            _atomic_write_json(self._manifest_path(job_id), manifest)
            _atomic_write_json(self._permit_path(job_id), permit)
            return permit

    def get_permit(self, job_id: str) -> Optional[dict]:
        path = self._permit_path(job_id)
        if not path.exists():
            return None
        return json.loads(path.read_text())

    def read_stored_slot(self, job_id: str, index: int) -> bytes:
        """Fetch a slot from the volume alone, gated on the permit."""
        permit = self.get_permit(job_id)
        if permit is None:
            raise VolumeError("no retirement permit; cannot serve archived slot")
        if str(index) not in permit["slot_sha256"]:
            raise VolumeError(f"slot {index} is not covered by the permit")
        data = self._slot_path(job_id, index).read_bytes()
        if sha256_hex(data) != permit["slot_sha256"][str(index)]:
            raise VolumeError(f"archived slot {index} does not match permit")
        return data

    # -- source removal --------------------------------------------------
    def move_sources(self, job_id: str) -> List[str]:
        """Move source images out of their paths, keeping the volume intact."""
        job = self.get_job(job_id)
        moved: List[str] = []
        for label, path in (("snapshot", job.snapshot), ("retired", job.retired), ("kept", job.kept)):
            if os.path.exists(path):
                target = f"{path}.moved-{job_id}"
                os.replace(path, target)
                moved.append(label)
        return moved


def _utc_now() -> str:
    import datetime as _datetime

    return _datetime.datetime.now(_datetime.timezone.utc).isoformat()
