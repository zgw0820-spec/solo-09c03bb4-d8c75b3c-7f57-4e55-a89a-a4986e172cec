"""Seed the demo disk images into a working directory (stdlib only)."""

from __future__ import annotations

import hashlib
import json
import os
import sys

SLOT_SIZE = 4096
SLOTS = 6

# slot 0: identical on all three disks            -> not rescued
# slot 1: kept-only post-disconnect write         -> not rescued
# slot 2: identical on retired and kept           -> not rescued
# slots 3..5: written only by the retired disk    -> rescued
RESCUE_SLOTS = [3, 4, 5]
SHARED_SLOT = 2
KEPT_ONLY_SLOT = 1


def record(seed: int, slot: int) -> bytes:
    text = f"waveform seed={seed} slot={slot};".encode()
    body = (text * (SLOT_SIZE // len(text) + 1))[: SLOT_SIZE - 8]
    return body + slot.to_bytes(4, "big") + seed.to_bytes(4, "big")


def main(out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    snapshot = [record(1, i) for i in range(SLOTS)]
    retired = list(snapshot)
    kept = list(snapshot)

    kept[KEPT_ONLY_SLOT] = record(100 + KEPT_ONLY_SLOT, KEPT_ONLY_SLOT)
    shared = record(200 + SHARED_SLOT, SHARED_SLOT)
    retired[SHARED_SLOT] = kept[SHARED_SLOT] = shared
    for slot in RESCUE_SLOTS:
        retired[slot] = record(300 + slot, slot)

    layout = {
        "snapshot": os.path.join(out_dir, "snapshot.bin"),
        "retired": os.path.join(out_dir, "retired.bin"),
        "kept": os.path.join(out_dir, "kept.bin"),
    }
    for name, records in (("snapshot", snapshot), ("retired", retired), ("kept", kept)):
        with open(layout[name], "wb") as handle:
            handle.write(b"".join(records))

    expected = {
        "slot_size": SLOT_SIZE,
        "slots": SLOTS,
        "rescue_slots": RESCUE_SLOTS,
        "paths": layout,
        "expected_sha256": {
            str(slot): hashlib.sha256(retired[slot]).hexdigest() for slot in RESCUE_SLOTS
        },
    }
    with open(os.path.join(out_dir, "expected.json"), "w", encoding="utf-8") as handle:
        json.dump(expected, handle, indent=2, sort_keys=True)
    print(json.dumps(expected, indent=2, sort_keys=True))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "/work")
