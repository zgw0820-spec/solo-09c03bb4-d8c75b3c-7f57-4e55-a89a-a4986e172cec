"""Archive-cabinet disk catalogue: registration, rescan and replay lookup."""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.catalog import (  # noqa: E402
    CATALOG_DIR_ENV,
    DEFAULT_CATALOG_DIR,
    CatalogStore,
    CatalogVersionConflict,
    DiskAlreadyRegistered,
    DiskNotFound,
    DiskUnreadable,
    PermitCorrupt,
    evaluate_lookup,
    scan_volume,
)
from app.main import app  # noqa: E402
from app.volume import VolumeStore  # noqa: E402

SLOT_SIZE = 4096


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _permit(task_id: str, slots: dict[int, str]) -> dict:
    return {
        "job_id": task_id,
        "permit_id": "permit-" + task_id,
        "slots": sorted(slots),
        "slot_sha256": {str(index): digest for index, digest in sorted(slots.items())},
        "verified_at_utc": "2026-01-01T00:00:00+00:00",
    }


def write_disk(mount, permits: dict[str, dict[int, str]]) -> str:
    """Write a minimal read-only preservation volume with issued permits."""
    for task_id, slots in permits.items():
        job_dir = os.path.join(str(mount), "jobs", task_id)
        os.makedirs(job_dir, exist_ok=True)
        with open(os.path.join(job_dir, "permit.json"), "w", encoding="utf-8") as handle:
            json.dump(_permit(task_id, slots), handle)
    return str(mount)


def tree_fingerprint(root: str) -> dict:
    """Relative path -> (size, sha256) for every file in the mount."""
    out = {}
    for base, _dirs, files in os.walk(root):
        for name in files:
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root)
            with open(path, "rb") as handle:
                data = handle.read()
            out[rel] = (len(data), hashlib.sha256(data).hexdigest())
    return out


@pytest.fixture()
def catalogue(tmp_path, monkeypatch):
    catalog_dir = tmp_path / "catalog"
    monkeypatch.setenv(CATALOG_DIR_ENV, str(catalog_dir))
    with TestClient(app) as client:
        client.catalog_dir = catalog_dir
        client.tmp = tmp_path
        yield client


def register(client, label: str, mount_path: str):
    return client.post(
        "/catalog/disks", json={"label": label, "mount_path": mount_path}
    )


def rescan(client, label: str, version: int):
    return client.post(f"/catalog/disks/{label}/rescan", json={"version": version})


def lookup(client, task_id: str, slots: list[tuple[int, str]]):
    return client.post(
        "/catalog/lookup",
        json={
            "task_id": task_id,
            "slots": [{"index": i, "sha256": d} for i, d in slots],
        },
    )


# -- registration --------------------------------------------------------


def test_register_reads_permits_without_writing_mount(catalogue):
    mount = write_disk(
        catalogue.tmp / "disk-a",
        {"task-x": {3: _digest("a3"), 4: _digest("a4")}, "task-y": {3: _digest("b3")}},
    )
    before = tree_fingerprint(mount)
    created = register(catalogue, "A-001", mount)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["version"] == 1
    assert body["mount_path"] == os.path.abspath(mount)
    assert {task["task_id"] for task in body["tasks"]} == {"task-x", "task-y"}
    assert tree_fingerprint(mount) == before  # mount never written

    again = register(catalogue, "A-001", mount)
    assert again.status_code == 409

    listed = catalogue.get("/catalog/disks").json()
    assert [disk["label"] for disk in listed] == ["A-001"]


def test_register_unreadable_mount_is_rejected(catalogue):
    created = register(catalogue, "A-404", str(catalogue.tmp / "missing"))
    assert created.status_code == 503
    assert "missing" in created.json()["detail"]
    assert catalogue.get("/catalog/disks/A-404").status_code == 404

    not_volume = catalogue.tmp / "not-a-volume"
    not_volume.mkdir()
    created = register(catalogue, "A-405", str(not_volume))
    assert created.status_code == 503
    assert "jobs/" in created.json()["detail"]


def test_register_corrupt_permit_leaves_no_record(catalogue):
    mount = catalogue.tmp / "disk-corrupt"
    job_dir = mount / "jobs" / "task-x"
    job_dir.mkdir(parents=True)
    (job_dir / "permit.json").write_text("{not json", encoding="utf-8")

    created = register(catalogue, "A-406", str(mount))
    assert created.status_code == 409
    assert "task-x" in created.json()["detail"]
    assert catalogue.get("/catalog/disks/A-406").status_code == 404


def test_register_rejects_invalid_label(catalogue):
    mount = write_disk(catalogue.tmp / "disk-a", {"task-x": {3: _digest("a3")}})
    for bad in ("", "  ", "with\ncontrol", "with/slash", "..\\escape"):
        response = register(catalogue, bad, mount)
        assert response.status_code in (400, 422), (bad, response.text)
        assert not (catalogue.catalog_dir / "disks").exists()
    assert register(catalogue, "valid", mount).status_code == 201
    assert (catalogue.catalog_dir / "disks").exists()


# -- rescan -------------------------------------------------------------


def test_rescan_replaces_whole_catalogue_and_bumps_version(catalogue):
    mount_a = write_disk(
        catalogue.tmp / "disk-a", {"task-x": {3: _digest("a3"), 4: _digest("a4")}}
    )
    created = register(catalogue, "A-001", mount_a)
    assert created.status_code == 201

    # Disk gains task-y and loses task-x before it is shelved with a rescan.
    import shutil

    shutil.rmtree(mount_a)
    write_disk(mount_a, {"task-y": {5: _digest("a5")}})
    response = rescan(catalogue, "A-001", 1)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version"] == 2
    assert [task["task_id"] for task in body["tasks"]] == ["task-y"]

    stale = rescan(catalogue, "A-001", 1)
    assert stale.status_code == 409
    detail = stale.json()["detail"]
    assert detail["error"] == "version_conflict"
    assert detail["current_version"] == 2
    assert [task["task_id"] for task in detail["current_catalogue"]["tasks"]] == ["task-y"]

    retried = rescan(catalogue, "A-001", 2)
    assert retried.status_code == 200
    assert retried.json()["version"] == 3


def test_rescan_keeps_catalogue_when_mount_or_permit_fails(catalogue):
    mount = write_disk(catalogue.tmp / "disk-a", {"task-x": {3: _digest("a3")}})
    assert register(catalogue, "A-001", mount).status_code == 201
    original = catalogue.get("/catalog/disks/A-001").json()

    os.rename(mount, mount + ".unplugged")
    failed = rescan(catalogue, "A-001", 1)
    assert failed.status_code == 503
    assert "disk-a" in failed.json()["detail"]
    assert catalogue.get("/catalog/disks/A-001").json() == original

    os.rename(mount + ".unplugged", mount)
    with open(os.path.join(mount, "jobs", "task-x", "permit.json"), "w") as handle:
        handle.write("{}")
    corrupt = rescan(catalogue, "A-001", 1)
    assert corrupt.status_code == 409
    assert "permit" in corrupt.json()["detail"]
    assert catalogue.get("/catalog/disks/A-001").json() == original
    assert original["version"] == 1


def test_rescan_rejects_permit_digest_mismatch(catalogue):
    mount = write_disk(catalogue.tmp / "disk-a", {"task-x": {3: _digest("a3")}})
    assert register(catalogue, "A-001", mount).status_code == 201

    job_dir = os.path.join(mount, "jobs", "task-x")
    with open(os.path.join(job_dir, "permit.json"), "w", encoding="utf-8") as handle:
        json.dump(
            {
                "job_id": "task-x",
                "slots": [3, 4],
                "slot_sha256": {"3": _digest("a3")},
            },
            handle,
        )
    response = rescan(catalogue, "A-001", 1)
    assert response.status_code == 409
    assert catalogue.get("/catalog/disks/A-001").json()["version"] == 1


def test_rescan_running_does_not_block_lookup(catalogue, monkeypatch):
    """A lookup sees the committed version while a rescan is still scanning."""
    mount = write_disk(
        catalogue.tmp / "disk-a", {"task-x": {3: _digest("a3"), 4: _digest("a4")}}
    )
    assert register(catalogue, "A-001", mount).status_code == 201

    started = threading.Event()
    release = threading.Event()
    real_scan = scan_volume

    def slow_scan(path):
        started.set()
        assert release.wait(timeout=10)
        return real_scan(path)

    monkeypatch.setattr("app.catalog.scan_volume", slow_scan)

    result = {}

    def run_rescan():
        try:
            result["record"] = CatalogStore(catalogue.catalog_dir).rescan("A-001", 1)
        except Exception as exc:  # pragma: no cover - surfaced below
            result["error"] = exc

    thread = threading.Thread(target=run_rescan)
    thread.start()
    assert started.wait(timeout=10)

    during = lookup(catalogue, "task-x", [(3, _digest("a3"))])
    assert during.status_code == 200
    assert during.json()["complete_disks"][0]["version"] == 1

    release.set()
    thread.join(timeout=10)
    assert "error" not in result
    assert result["record"].version == 2

    after = lookup(catalogue, "task-x", [(3, _digest("a3")), (4, _digest("a4"))])
    assert after.status_code == 200
    assert after.json()["complete_disks"][0]["version"] == 2


# -- lookup -------------------------------------------------------------


def test_lookup_lists_all_single_disk_solutions(catalogue):
    mount_a = write_disk(
        catalogue.tmp / "disk-a",
        {
            "task-x": {3: _digest("a3"), 5: _digest("a5")},
            "task-z": {3: _digest("z3")},
        },
    )
    mount_b = write_disk(
        catalogue.tmp / "disk-b",
        {"task-x": {3: _digest("a3"), 4: _digest("a4"), 5: _digest("a5")}},
    )
    assert register(catalogue, "A-001", mount_a).status_code == 201
    assert register(catalogue, "B-002", mount_b).status_code == 201

    response = lookup(
        catalogue,
        "task-x",
        [(3, _digest("a3")), (4, _digest("a4")), (5, _digest("a5"))],
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["complete"] is True
    assert body["complete_disks"] == [{"label": "B-002", "version": 1}]
    assert body["missing_slots"] == []
    assert body["checked_disks"] == [
        {"label": "A-001", "version": 1},
        {"label": "B-002", "version": 1},
    ]


def test_lookup_reports_per_slot_candidates_when_no_disk_has_everything(catalogue):
    mount_a = write_disk(
        catalogue.tmp / "disk-a",
        {"task-x": {3: _digest("a3")}, "task-z": {3: _digest("z3"), 4: _digest("z4")}},
    )
    mount_b = write_disk(catalogue.tmp / "disk-b", {"task-x": {4: _digest("a4")}})
    assert register(catalogue, "A-001", mount_a).status_code == 201
    assert register(catalogue, "B-002", mount_b).status_code == 201

    body = lookup(
        catalogue,
        "task-x",
        [(3, _digest("a3")), (4, _digest("a4")), (7, _digest("a7"))],
    ).json()
    assert body["complete"] is False
    assert body["complete_disks"] == []
    assert body["missing_slots"] == [7]

    by_index = {item["index"]: item for item in body["per_slot"]}
    assert by_index[3]["candidates"] == [{"label": "A-001", "version": 1}]
    assert by_index[3]["missing"] is False
    assert by_index[4]["candidates"] == [{"label": "B-002", "version": 1}]
    assert by_index[4]["missing"] is False
    assert by_index[7]["candidates"] == []
    assert by_index[7]["missing"] is True


def test_lookup_never_offers_digest_mismatched_disk(catalogue):
    mount = write_disk(
        catalogue.tmp / "disk-a", {"task-x": {3: _digest("wrong"), 4: _digest("a4")}}
    )
    assert register(catalogue, "A-001", mount).status_code == 201
    body = lookup(catalogue, "task-x", [(3, _digest("a3"))]).json()
    assert body["complete"] is False
    assert body["per_slot"][0]["candidates"] == []
    assert body["per_slot"][0]["missing"] is True
    assert body["per_slot"][0]["mismatched_disks"] == [{"label": "A-001", "version": 1}]


def test_lookup_unknown_task_and_empty_catalogue(catalogue):
    assert lookup(catalogue, "task-none", [(3, _digest("a3"))]).json() == {
        "task_id": "task-none",
        "complete": False,
        "complete_disks": [],
        "per_slot": [
            {
                "index": 3,
                "sha256": _digest("a3"),
                "candidates": [],
                "missing": True,
                "mismatched_disks": [],
            }
        ],
        "missing_slots": [3],
        "checked_disks": [],
    }


def test_lookup_rejects_duplicate_slots(catalogue):
    response = lookup(catalogue, "task-x", [(3, _digest("a")), (3, _digest("b"))])
    assert response.status_code == 422


# -- persistence --------------------------------------------------------


def test_catalogue_survives_unplug_and_restart(catalogue):
    mount = write_disk(
        catalogue.tmp / "disk-a", {"task-x": {3: _digest("a3"), 4: _digest("a4")}}
    )
    assert register(catalogue, "A-001", mount).status_code == 201

    os.rename(mount, mount + ".unplugged")  # disk pulled from the cabinet

    with TestClient(app) as restarted:  # new process-equivalent store
        got = restarted.get("/catalog/disks/A-001")
        assert got.status_code == 200
        assert got.json()["version"] == 1
        found = restarted.post(
            "/catalog/lookup",
            json={
                "task_id": "task-x",
                "slots": [{"index": 3, "sha256": _digest("a3")},
                          {"index": 4, "sha256": _digest("a4")}],
            },
        ).json()
        assert found["complete"] is True
        assert found["complete_disks"] == [{"label": "A-001", "version": 1}]

        denied = restarted.post("/catalog/disks/A-001/rescan", json={"version": 1})
        assert denied.status_code == 503


def test_catalogue_records_are_durable_and_label_safe(catalogue):
    store = CatalogStore(catalogue.catalog_dir)
    mount = write_disk(catalogue.tmp / "disk-a", {"task-x": {3: _digest("a3")}})
    record = store.register("盘-甲-01", mount)
    assert store.get("盘-甲-01").version == 1
    with pytest.raises(DiskNotFound):
        store.get("盘-甲-02")
    assert record.label == "盘-甲-01"
    # Non-ASCII labels must be reachable through the URL path.
    got = catalogue.get("/catalog/disks/盘-甲-01")
    assert got.status_code == 200
    assert got.json()["label"] == "盘-甲-01"


def test_evaluate_lookup_uses_all_requested_digests():
    from app.catalog import DiskRecord, TaskEntry

    entry = TaskEntry(
        task_id="t",
        permit_id="p",
        verified_at_utc=None,
        slots={1: _digest("one"), 2: _digest("two")},
        permit_path="",
    )
    now = "2026-01-01T00:00:00+00:00"
    disk = DiskRecord(
        label="D",
        mount_path="/m",
        version=1,
        registered_at_utc=now,
        updated_at_utc=now,
        tasks={"t": entry},
    )
    result = evaluate_lookup([disk], "t", [(1, _digest("one")), (2, _digest("nope"))])
    assert result["complete"] is False
    assert result["missing_slots"] == [2]
    assert result["per_slot"][1]["mismatched_disks"] == [{"label": "D", "version": 1}]


# -- compatibility with real issued permits --------------------------------


def test_catalog_reads_real_volume_permits(tmp_path):
    """Register a genuine preservation volume, then look slots up offline."""
    records = []
    for slot in range(4):
        body = f"real slot={slot};".encode()
        records.append((body * (SLOT_SIZE // len(body) + 1))[: SLOT_SIZE - 4]
                       + slot.to_bytes(4, "big"))
    paths = {}
    for name in ("snapshot", "retired", "kept"):
        path = tmp_path / f"{name}.bin"
        path.write_bytes(b"".join(records))
        paths[name] = str(path)
    # Make slot 2 retired-unique so the volume stores and permits it.
    retired_records = list(records)
    retired_records[2] = b"R" * (SLOT_SIZE - 4) + (2).to_bytes(4, "big")
    (tmp_path / "retired.bin").write_bytes(b"".join(retired_records))

    volume = VolumeStore(tmp_path / "shelved")
    volume.create_job(
        "replay-42", paths["snapshot"], paths["retired"], paths["kept"], SLOT_SIZE
    )
    volume.store_all("replay-42")
    permit = volume.issue_permit("replay-42")
    assert permit["slots"] == [2]

    store = CatalogStore(tmp_path / "catalog")
    record = store.register("S-77", str(tmp_path / "shelved"))
    task = record.tasks["replay-42"]
    assert sorted(task.slots) == [2]
    assert task.slots[2] == permit["slot_sha256"]["2"]
    assert task.permit_id == permit["permit_id"]

    # The disk is taken offline; the catalogue still answers.
    import shutil

    shutil.rmtree(tmp_path / "shelved")
    found = evaluate_lookup(
        store.snapshot(), "replay-42", [(2, task.slots[2])]
    )
    assert found["complete"] is True
    assert found["complete_disks"] == [{"label": "S-77", "version": 1}]


def test_lookup_pins_one_snapshot_while_rescan_commits(catalogue, monkeypatch):
    """A lookup that took its snapshot before a rescan commits keeps that view.

    The snapshot read is short and under the commit lock; evaluation happens
    outside it.  A rescan therefore commits while this lookup is evaluating,
    and the lookup must still report the version-1 catalogue it opened with.
    """
    mount = write_disk(catalogue.tmp / "disk-a", {"task-x": {3: _digest("a3")}})
    assert register(catalogue, "A-001", mount).status_code == 201

    snapshot_taken = threading.Event()
    release = threading.Event()
    import app.main as main_module

    real_evaluate = main_module.evaluate_lookup

    def gated_evaluate(records, task_id, requested):
        snapshot_taken.set()
        assert release.wait(timeout=10)
        return real_evaluate(records, task_id, requested)

    monkeypatch.setattr(main_module, "evaluate_lookup", gated_evaluate)
    outcome = {}

    def run_lookup():
        try:
            outcome["body"] = lookup(
                catalogue, "task-x", [(3, _digest("a3")), (4, _digest("a4"))]
            ).json()
        except Exception as exc:  # surfaced by the assertions below
            outcome["error"] = exc

    thread = threading.Thread(target=run_lookup)
    thread.start()
    assert snapshot_taken.wait(timeout=10)

    # The rescan adds slot 4 and commits version 2 while the lookup evaluates.
    write_disk(mount, {"task-x": {3: _digest("a3"), 4: _digest("a4")}})
    rescanned = rescan(catalogue, "A-001", 1)
    assert rescanned.status_code == 200, rescanned.text

    release.set()
    thread.join(timeout=10)
    assert "error" not in outcome, outcome.get("error")
    body = outcome["body"]
    # The in-flight lookup sees only the version-1 catalogue (no slot 4).
    assert body["complete"] is False
    assert body["missing_slots"] == [4]
    assert body["checked_disks"] == [{"label": "A-001", "version": 1}]

    # A lookup started after the commit sees version 2 and is complete.
    after = lookup(catalogue, "task-x", [(3, _digest("a3")), (4, _digest("a4"))]).json()
    assert after["complete"] is True
    assert after["complete_disks"] == [{"label": "A-001", "version": 2}]
    # The in-flight lookup sees only the version-1 catalogue (no slot 4).
    assert body["complete"] is False
    assert body["missing_slots"] == [4]
    assert body["checked_disks"] == [{"label": "A-001", "version": 1}]
