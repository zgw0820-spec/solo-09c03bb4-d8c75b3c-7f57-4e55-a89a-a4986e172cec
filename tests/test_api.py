"""HTTP-level tests exercising the real FastAPI routes and on-disk volume."""

from __future__ import annotations

import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import app  # noqa: E402
from app.layout import SLOT_SIZE  # noqa: E402
from app.volume import VOLUME_DIR_ENV  # noqa: E402

SLOTS = 8


def _record(seed: int, index: int) -> bytes:
    text = f"record seed={seed} slot={index};".encode()
    body = (text * (SLOT_SIZE // len(text) + 1))[: SLOT_SIZE - 8]
    return body + index.to_bytes(4, "big") + seed.to_bytes(4, "big")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    volume = tmp_path / "volume"
    monkeypatch.setenv(VOLUME_DIR_ENV, str(volume))

    base = [_record(1, i) for i in range(SLOTS)]
    snap = list(base)
    retired = list(base)
    kept = list(base)
    kept[2] = _record(9, 2)                       # kept-only, not rescued
    retired[3] = kept[3] = _record(7, 3)          # shared post-snapshot write
    for i in (5, 6, 7):                           # retired-unique records
        retired[i] = _record(20 + i, i)

    for name, recs in (("snapshot", snap), ("retired", retired), ("kept", kept)):
        (tmp_path / f"{name}.bin").write_bytes(b"".join(recs))

    with TestClient(app) as c:
        c.paths = {k: str(tmp_path / f"{k}.bin") for k in ("snapshot", "retired", "kept")}
        c.tmp = tmp_path
        c.rescue = (5, 6, 7)
        yield c


def _create(client, job_id: str, quota: int):
    return client.post(
        "/jobs",
        json={
            "job_id": job_id,
            "snapshot_path": client.paths["snapshot"],
            "retired_path": client.paths["retired"],
            "kept_path": client.paths["kept"],
            "quota_bytes": quota,
        },
    )


def test_full_flow_http(client):
    created = _create(client, "job-full", len(client.rescue) * SLOT_SIZE)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["slots"] == list(client.rescue)

    preserved = client.post("/jobs/job-full/preserve")
    assert preserved.status_code == 200, preserved.text
    body = preserved.json()
    assert body["stored_total"] == list(client.rescue)
    assert body["complete"] is True
    assert body["quota_used"] == len(client.rescue) * SLOT_SIZE

    verified = client.post("/jobs/job-full/verify").json()
    assert verified["verified"] is True

    permit = client.post("/jobs/job-full/permit")
    assert permit.status_code == 200, permit.text
    assert permit.json()["slots"] == list(client.rescue)

    for idx in client.rescue:
        got = client.get(f"/jobs/job-full/slots/{idx}")
        assert got.status_code == 200
        assert got.content == _record(20 + idx, idx)

    moved = client.post("/jobs/job-full/move-sources")
    assert moved.status_code == 200
    assert set(moved.json()["moved"]) == {"snapshot", "retired", "kept"}
    for idx in client.rescue:
        got = client.get(f"/jobs/job-full/slots/{idx}")
        assert got.status_code == 200
        assert got.content == _record(20 + idx, idx)


def test_quota_exceeded_http_keeps_progress_and_restarts(client, monkeypatch):
    created = _create(client, "job-quota", SLOT_SIZE)
    assert created.status_code == 201, created.text

    first = client.post("/jobs/job-quota/preserve").json()
    assert first["stored_total"] == [5]
    assert first["complete"] is False
    assert first["quota_used"] == SLOT_SIZE
    assert first["quota_remaining"] == 0
    assert first["errors"][0]["error"] == "quota_exceeded"

    # A new client/store instance (same env volume) simulates a process restart.
    with TestClient(app) as restarted:
        restarted.paths = client.paths
        assert restarted.get("/jobs/job-quota").json()["stored_slots"] == [5]
        second = restarted.post("/jobs/job-quota/preserve").json()
        assert second["stored_now"] == []
        assert second["stored_total"] == [5]
        assert second["quota_used"] == SLOT_SIZE  # not charged twice
        denied = restarted.post("/jobs/job-quota/permit")
        assert denied.status_code == 409
        assert "not verified" in denied.json()["detail"]


def test_slot_write_failure_keeps_earlier_progress(client, monkeypatch):
    created = _create(client, "job-fail", len(client.rescue) * SLOT_SIZE)
    assert created.status_code == 201, created.text

    # Remove the source after the first slot is stored: the run stops but the
    # committed slot survives and a retry does not duplicate work.
    assert client.post("/jobs/job-fail/slots/5/preserve").status_code == 200
    os.replace(client.paths["retired"], client.paths["retired"] + ".gone")

    failed = client.post("/jobs/job-fail/preserve").json()
    assert failed["stored_total"] == [5]
    assert failed["complete"] is False
    assert failed["errors"]

    with TestClient(app) as restarted:
        assert restarted.get("/jobs/job-fail").json()["stored_slots"] == [5]


def test_tampered_archive_blocks_permit_http(client):
    _create(client, "job-tamper", len(client.rescue) * SLOT_SIZE)
    client.post("/jobs/job-tamper/preserve")

    slot_file = client.tmp / "volume" / "jobs" / "job-tamper" / "slots" / "6.bin"
    assert slot_file.exists()
    slot_file.write_bytes(b"\x00" * SLOT_SIZE)

    checks = client.post("/jobs/job-tamper/verify").json()
    assert checks["verified"] is False
    assert {c["index"] for c in checks["checks"] if not c["verified"]} == {6}
    denied = client.post("/jobs/job-tamper/permit")
    assert denied.status_code == 409


def test_duplicate_job_conflict_and_unknown_job(client):
    _create(client, "once", SLOT_SIZE)
    again = _create(client, "once", SLOT_SIZE)
    assert again.status_code == 409
    assert client.get("/jobs/nope").status_code == 404
    assert client.post("/jobs/nope/preserve").status_code == 404


def test_fetch_before_permit_http(client):
    _create(client, "job-gate", len(client.rescue) * SLOT_SIZE)
    client.post("/jobs/job-gate/preserve")
    got = client.get("/jobs/job-gate/slots/5")
    assert got.status_code == 409
