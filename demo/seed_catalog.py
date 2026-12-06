"""Seed two shelved preservation volumes for the disk-catalogue demo (stdlib only).

Each disk is a real ``RESCUE_VOLUME_DIR`` layout with issued ``permit.json``
files, but the demo writes the same minimal permit shape the rescue service
produces without re-running the whole rescue flow.  Record bytes are generated
deterministically so expected SHA-256 digests can be computed independently.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

SLOT_SIZE = 4096
TASK = "replay-task-01"
# slot -> seed of the record the retired disk wrote (these are the replay set)
REPLAY_SLOTS = {3: 3303, 4: 3404, 5: 3505}

# Disk A carries slots 3 and 5 of the task; disk B carries 4 and 5.  Neither
# disk alone can satisfy the whole replay, but slot 5 exists on both.
DISK_A = {"task_id": TASK, "slots": {3: 3303, 5: 3505}, "permit": "permit-A"}
DISK_B = {"task_id": TASK, "slots": {4: 3404, 5: 3505}, "permit": "permit-B"}


def record(seed: int) -> bytes:
    text = f"waveform replay seed={seed};".encode()
    body = (text * (SLOT_SIZE // len(text) + 1))[: SLOT_SIZE - 4]
    return body + seed.to_bytes(4, "big")


def digest(seed: int) -> str:
    return hashlib.sha256(record(seed)).hexdigest()


def write_disk(path: str, spec: dict) -> None:
    """Write a read-only-shaped preservation volume carrying one permit."""
    job_dir = os.path.join(path, "jobs", spec["task_id"])
    os.makedirs(job_dir, exist_ok=True)
    slot_sha = {str(index): digest(seed) for index, seed in spec["slots"].items()}
    permit = {
        "job_id": spec["task_id"],
        "permit_id": spec["permit"],
        "slots": sorted(spec["slots"]),
        "slot_sha256": slot_sha,
        "verified_at_utc": "2026-12-06T00:00:00+00:00",
    }
    with open(os.path.join(job_dir, "permit.json"), "w", encoding="utf-8") as handle:
        json.dump(permit, handle, indent=2, sort_keys=True)
    # Archived slot bytes are not needed for catalogue lookups; add them so the
    # mount looks like a real shelved volume.
    slots_dir = os.path.join(job_dir, "slots")
    os.makedirs(slots_dir, exist_ok=True)
    for index, seed in spec["slots"].items():
        with open(os.path.join(slots_dir, f"{index}.bin"), "wb") as handle:
            handle.write(record(seed))


def main(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    disk_a = os.path.join(out_dir, "disk-a")
    disk_b = os.path.join(out_dir, "disk-b")
    write_disk(disk_a, DISK_A)
    write_disk(disk_b, DISK_B)
    expected = {
        "task_id": TASK,
        "slot_size": SLOT_SIZE,
        "disks": {"A-001": disk_a, "B-002": disk_b},
        "requested_sha256": {
            str(index): digest(seed) for index, seed in REPLAY_SLOTS.items()
        },
        # A requested slot that neither shelved disk has archived.
        "absent_slot": 6,
        "absent_sha256": digest(3606),
    }
    with open(os.path.join(out_dir, "expected-catalog.json"), "w", encoding="utf-8") as handle:
        json.dump(expected, handle, indent=2, sort_keys=True)
    print(json.dumps(expected, indent=2, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/work/demo")
