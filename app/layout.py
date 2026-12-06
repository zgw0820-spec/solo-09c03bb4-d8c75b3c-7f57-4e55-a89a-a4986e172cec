"""Binary layout helpers for the waveform rescue service.

The platform stores recordings in fixed 4 KiB slots.  Each slot holds one
independent record.  This module is deliberately small and dependency free so
it can be used both by the API and by the demo tooling.
"""

from __future__ import annotations

import os

SLOT_SIZE = 4096
IMAGE_NAME = "image.bin"


class ImageError(ValueError):
    """Raised when an image does not match the fixed-slot layout."""


def slot_count(size: int) -> int:
    if size <= 0:
        raise ImageError("image is empty")
    if size % SLOT_SIZE:
        raise ImageError(
            f"image size {size} is not a multiple of {SLOT_SIZE} bytes"
        )
    return size // SLOT_SIZE


def read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def image_size(path: str) -> int:
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise ImageError(f"cannot stat image {path!r}: {exc}") from exc
    slot_count(size)
    return size


def read_slot(data: bytes, index: int) -> bytes:
    start = index * SLOT_SIZE
    return data[start : start + SLOT_SIZE]


def differing_slot_indexes(snapshot: bytes, retired: bytes, kept: bytes) -> list[int]:
    """Slot indexes where the retired disk differs from both snapshot and kept.

    A slot is rescue-worthy only when it is distinct from the pre-disconnect
    snapshot (so it is a post-disconnect write) and also distinct from the kept
    disk (so the kept disk cannot supply it).  Three-way equality is not enough
    to reconstruct the record, hence the two comparisons must both differ.
    """
    if len(snapshot) != len(retired) or len(retired) != len(kept):
        raise ImageError("snapshot, retired and kept images must be equal length")
    count = slot_count(len(retired))
    indexes: list[int] = []
    for index in range(count):
        retired_slot = read_slot(retired, index)
        if retired_slot != read_slot(snapshot, index) and retired_slot != read_slot(
            kept, index
        ):
            indexes.append(index)
    return indexes


def differing_slot_indexes_file(
    snapshot_path: str, retired_path: str, kept_path: str
) -> list[int]:
    """Same predicate as :func:`differing_slot_indexes`, streamed per slot.

    Images are compared one 4 KiB slot at a time so arbitrarily large volumes
    do not need to fit in memory, and a short/ragged image is rejected.
    """
    sizes = [image_size(p) for p in (snapshot_path, retired_path, kept_path)]
    if len(set(sizes)) != 1:
        raise ImageError("snapshot, retired and kept images must be equal length")
    count = slot_count(sizes[0])
    indexes: list[int] = []
    handles = [open(p, "rb") for p in (snapshot_path, retired_path, kept_path)]
    try:
        for index in range(count):
            slots = [h.read(SLOT_SIZE) for h in handles]
            if any(len(s) != SLOT_SIZE for s in slots):
                raise ImageError(f"short read on slot {index}")
            if slots[1] != slots[0] and slots[1] != slots[2]:
                indexes.append(index)
    finally:
        for handle in handles:
            handle.close()
    return indexes
