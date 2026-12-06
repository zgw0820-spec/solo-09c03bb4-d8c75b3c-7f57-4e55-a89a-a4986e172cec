"""Unit tests for the rescue layout and quota/verification semantics."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.layout import SLOT_SIZE, differing_slot_indexes  # noqa: E402
from app.volume import (  # noqa: E402
    JobNotFound,
    QuotaExceeded,
    VolumeError,
    VolumeStore,
    sha256_hex,
)

SLOTS = 6


def _records(seed: int) -> list[bytes]:
    """Deterministic, slot-distinct 4 KiB records."""
    out = []
    for i in range(SLOTS):
        body = f"seed={seed} slot={i} ".encode() * (SLOT_SIZE // 16)
        block = (body + b"\x00" * SLOT_SIZE)[: SLOT_SIZE - 8]
        out.append(block + i.to_bytes(4, "big") + seed.to_bytes(4, "big"))
    return out


def _image(records: list[bytes]) -> bytes:
    data = b"".join(records)
    assert len(data) == SLOTS * SLOT_SIZE
    return data


@pytest.fixture()
def triple(tmp_path):
    """Build snapshot/retired/kept with a known rescue set.

    Slot 0: identical everywhere                         -> not rescued
    Slot 1: retired == snapshot, differs from kept        -> not rescued
    Slot 2: retired == kept, differs from snapshot        -> not rescued
    Slot 3: retired differs from both                     -> rescued
    Slot 4: retired differs from both                     -> rescued
    Slot 5: retired differs from both                     -> rescued
    """
    base = _records(1)
    snap = list(base)
    retired = list(base)
    kept = list(base)

    # slot 1: kept differs only
    kept[1] = _records(2)[1]
    # slot 2: retired == kept but differs from snapshot
    retired[2] = _records(3)[2]
    kept[2] = retired[2]
    # slots 3..5: retired unique
    for i in (3, 4, 5):
        retired[i] = _records(4 + i)[i]

    paths = {}
    for name, recs in (("snapshot", snap), ("retired", retired), ("kept", kept)):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(_image(recs))
        paths[name] = str(path)
    return paths, (3, 4, 5)


def test_differing_slots(triple):
    paths, expected = triple
    data = {k: Path(v).read_bytes() for k, v in paths.items()}
    assert tuple(differing_slot_indexes(data["snapshot"], data["retired"], data["kept"])) == expected


def test_unequal_lengths_rejected(triple):
    paths, _ = triple
    snapshot = Path(paths["snapshot"]).read_bytes()
    retired = Path(paths["retired"]).read_bytes()
    kept = Path(paths["kept"]).read_bytes()[: SLOT_SIZE * 5]
    with pytest.raises(ValueError):
        differing_slot_indexes(snapshot, retired, kept)


def test_full_preserve_and_permit(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    job = volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    assert [s.index for s in job.slots] == list(expected)

    result = volume.store_all("j1")
    assert result["complete"] is True
    assert result["stored_total"] == list(expected)
    assert result["quota_used"] == 3 * SLOT_SIZE

    checks = volume.verify_all("j1")
    assert all(c["verified"] for c in checks)
    permit = volume.issue_permit("j1")
    assert permit["slots"] == list(expected)
    assert volume.get_permit("j1") == permit

    for idx in expected:
        archived = volume.read_stored_slot("j1", idx)
        assert archived == _records(4 + idx)[idx]


def test_quota_shortfall_keeps_progress_and_resumes(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 2 * SLOT_SIZE)

    first = volume.store_all("j1")
    assert first["stored_total"] == [3, 4]
    assert first["complete"] is False
    assert first["quota_used"] == 2 * SLOT_SIZE
    assert first["quota_remaining"] == 0
    assert first["errors"][0]["error"] == "quota_exceeded"

    # Simulate a restart: a fresh store instance sees exactly the committed work.
    restarted = VolumeStore(tmp_path / "vol")
    assert restarted.stored_slots("j1") == [3, 4]
    second = restarted.store_all("j1")
    assert second["stored_now"] == []
    assert second["complete"] is False
    assert restarted.quota_used("j1") == 2 * SLOT_SIZE  # no double charge

    # Quota top-up via new job is not allowed; instead prove idempotent re-store.
    assert restarted.store_slot("j1", 3).index == 3
    assert restarted.quota_used("j1") == 2 * SLOT_SIZE

    with pytest.raises(VolumeError) as excinfo:
        restarted.issue_permit("j1")
    assert "not verified" in str(excinfo.value)


def test_source_removal_then_slot_fetch(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    volume.store_all("j1")
    permit = volume.issue_permit("j1")
    moved = volume.move_sources("j1")
    assert set(moved) == {"snapshot", "retired", "kept"}
    for name in paths:
        assert not os.path.exists(paths[name])

    for idx in expected:
        assert volume.read_stored_slot("j1", idx) == _records(4 + idx)[idx]
    assert volume.get_permit("j1") == permit


def test_permit_blocked_when_volume_bytes_tampered(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    volume.store_all("j1")
    victim = volume._slot_path("j1", 4)
    victim.write_bytes(b"x" * SLOT_SIZE)

    checks = volume.verify_all("j1")
    failed = {c["index"] for c in checks if not c["verified"]}
    assert failed == {4}
    with pytest.raises(VolumeError):
        volume.issue_permit("j1")


def test_fetch_before_permit_denied(tmp_path, triple):
    paths, expected = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    volume.store_all("j1")
    with pytest.raises(VolumeError):
        volume.read_stored_slot("j1", 3)


def test_unknown_slot_rejected(tmp_path, triple):
    paths, _ = triple
    volume = VolumeStore(tmp_path / "vol")
    volume.create_job("j1", paths["snapshot"], paths["retired"], paths["kept"], 3 * SLOT_SIZE)
    with pytest.raises(VolumeError):
        volume.store_slot("j1", 1)


def test_missing_job(tmp_path):
    volume = VolumeStore(tmp_path / "vol")
    with pytest.raises(JobNotFound):
        volume.get_job("absent")


def test_empty_rescue_set_still_gets_vacuous_permit(tmp_path):
    """All three disks identical: nothing to preserve, permit covers nothing."""
    recs = _records(1)
    image = _image(recs)
    paths = {}
    for name in ("snapshot", "retired", "kept"):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(image)
        paths[name] = str(path)
    volume = VolumeStore(tmp_path / "vol")
    job = volume.create_job("j0", paths["snapshot"], paths["retired"], paths["kept"], 0)
    assert job.slots == []
    assert volume.store_all("j0")["complete"] is True
    permit = volume.issue_permit("j0")
    assert permit["slots"] == []
