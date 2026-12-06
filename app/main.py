"""FastAPI surface for the waveform-rescue service."""

from __future__ import annotations

import os
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, model_validator

from .catalog import (
    CATALOG_DIR_ENV,
    DEFAULT_CATALOG_DIR,
    CatalogError,
    CatalogStore,
    CatalogVersionConflict,
    DiskAlreadyRegistered,
    DiskNotFound,
    DiskUnreadable,
    PermitCorrupt,
    evaluate_lookup,
)
from .volume import (
    DEFAULT_VOLUME_DIR,
    VOLUME_DIR_ENV,
    JobNotFound,
    QuotaExceeded,
    VolumeError,
    VolumeStore,
)

app = FastAPI(
    title="Waveform Rescue API",
    version="1.1.0",
    description=(
        "Preserve the retired disk's post-disconnect records on a quota-limited "
        "volume, verify them by read-back, issue a retirement permit, and "
        "catalogue shelved preservation disks so one disk can satisfy a "
        "multi-slot replay."
    ),
)


def volume_root() -> str:
    return os.environ.get(VOLUME_DIR_ENV, DEFAULT_VOLUME_DIR)


def catalog_root() -> str:
    return os.environ.get(CATALOG_DIR_ENV, DEFAULT_CATALOG_DIR)


def store() -> VolumeStore:
    # Stateless construction; all state lives on the volume.
    return VolumeStore(volume_root())


def catalog() -> CatalogStore:
    return CatalogStore(catalog_root())


class CreateJobRequest(BaseModel):
    job_id: str = Field(min_length=1, max_length=128)
    snapshot_path: str
    retired_path: str
    kept_path: str
    quota_bytes: int = Field(ge=0)


class JobSummary(BaseModel):
    job_id: str
    quota_bytes: int
    slots: List[int]
    stored_slots: List[int]
    pending_slots: List[int]
    quota_used: int
    quota_remaining: int
    complete: bool
    permit: Optional[dict] = None


class PreserveResponse(BaseModel):
    job_id: str
    stored_now: List[int]
    errors: List[dict]
    stored_total: List[int]
    pending_slots: List[int]
    quota_used: int
    quota_remaining: int
    complete: bool


# -- catalogue models -----------------------------------------------------


class RegisterDiskRequest(BaseModel):
    label: str = Field(min_length=1, max_length=128)
    mount_path: str = Field(min_length=1)


class RescanDiskRequest(BaseModel):
    version: int = Field(ge=1, description="catalogue version observed by the archivist")


class RequiredSlot(BaseModel):
    index: int = Field(ge=0)
    sha256: str = Field(
        pattern=r"^[0-9a-fA-F]{64}$",
        description="expected SHA-256 of the 4 KiB record at this slot",
    )


class ReplayLookupRequest(BaseModel):
    task_id: str = Field(min_length=1, max_length=128)
    slots: List[RequiredSlot] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_indexes(self) -> "ReplayLookupRequest":
        indexes = [slot.index for slot in self.slots]
        if len(set(indexes)) != len(indexes):
            raise ValueError("slot indexes must be unique")
        return self


class DiskRef(BaseModel):
    label: str
    version: int


class CataloguedSlot(BaseModel):
    index: int
    sha256: str


class TaskCatalogue(BaseModel):
    task_id: str
    permit_id: Optional[str] = None
    verified_at_utc: Optional[str] = None
    slots: List[CataloguedSlot]


class DiskCatalogueResponse(BaseModel):
    label: str
    version: int
    mount_path: str
    registered_at_utc: str
    updated_at_utc: str
    tasks: List[TaskCatalogue]


class SlotCandidates(BaseModel):
    index: int
    sha256: str
    candidates: List[DiskRef]
    missing: bool
    mismatched_disks: List[DiskRef]


class ReplayLookupResponse(BaseModel):
    task_id: str
    complete: bool
    complete_disks: List[DiskRef]
    per_slot: List[SlotCandidates]
    missing_slots: List[int]
    checked_disks: List[DiskRef]


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "volume": volume_root(), "catalog": catalog_root()}


@app.post("/jobs", response_model=JobSummary, status_code=201)
def create_job(request: CreateJobRequest) -> JobSummary:
    try:
        volume = store()
        volume.create_job(
            request.job_id,
            request.snapshot_path,
            request.retired_path,
            request.kept_path,
            request.quota_bytes,
        )
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _summary(request.job_id, missing_status=409)


@app.get("/jobs/{job_id}", response_model=JobSummary)
def get_job(job_id: str) -> JobSummary:
    return _summary(job_id, missing_status=404)


@app.post("/jobs/{job_id}/preserve", response_model=PreserveResponse)
def preserve(job_id: str) -> PreserveResponse:
    try:
        result = store().store_all(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return PreserveResponse(job_id=job_id, **result)


@app.post("/jobs/{job_id}/slots/{index}/preserve")
def preserve_one(job_id: str, index: int) -> dict:
    try:
        record = store().store_slot(job_id, index)
        volume = store()
        return {
            "job_id": job_id,
            "index": record.index,
            "sha256": record.sha256,
            "size": record.size,
            "stored_total": volume.stored_slots(job_id),
            "quota_used": volume.quota_used(job_id),
            "quota_remaining": volume.quota_remaining(job_id),
            "pending_slots": volume.pending_slots(job_id),
        }
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except QuotaExceeded as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "quota_exceeded",
                "needed": exc.needed,
                "remaining": exc.remaining,
                "stored_total": store().stored_slots(job_id),
            },
        ) from exc
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/jobs/{job_id}/verify")
def verify(job_id: str) -> dict:
    try:
        checks = store().verify_all(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "job_id": job_id,
        "verified": all(c["verified"] for c in checks),
        "checks": checks,
    }


@app.post("/jobs/{job_id}/permit")
def permit(job_id: str) -> dict:
    try:
        return store().issue_permit(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/jobs/{job_id}/slots/{index}")
def fetch_slot(job_id: str, index: int) -> Response:
    try:
        data = store().read_stored_slot(job_id, index)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except VolumeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"X-Slot-Index": str(index), "X-Slot-Bytes": str(len(data))},
    )


@app.post("/jobs/{job_id}/move-sources")
def move_sources(job_id: str) -> dict:
    try:
        moved = store().move_sources(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"job_id": job_id, "moved": moved}


# -- archive-cabinet disk catalogue --------------------------------------


def _disk_response(record) -> DiskCatalogueResponse:
    return DiskCatalogueResponse(
        label=record.label,
        version=record.version,
        mount_path=record.mount_path,
        registered_at_utc=record.registered_at_utc,
        updated_at_utc=record.updated_at_utc,
        tasks=[
            TaskCatalogue(
                task_id=task.task_id,
                permit_id=task.permit_id,
                verified_at_utc=task.verified_at_utc,
                slots=[
                    CataloguedSlot(index=index, sha256=digest)
                    for index, digest in sorted(task.slots.items())
                ],
            )
            for task in sorted(record.tasks.values(), key=lambda item: item.task_id)
        ],
    )


@app.post("/catalog/disks", response_model=DiskCatalogueResponse, status_code=201)
def register_disk(request: RegisterDiskRequest) -> DiskCatalogueResponse:
    try:
        record = catalog().register(request.label, request.mount_path)
    except DiskAlreadyRegistered as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except DiskUnreadable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except PermitCorrupt as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _disk_response(record)


@app.get("/catalog/disks", response_model=List[DiskCatalogueResponse])
def list_disks() -> List[DiskCatalogueResponse]:
    try:
        records = catalog().list_disks()
    except CatalogError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return [_disk_response(record) for record in records]


@app.get("/catalog/disks/{label}", response_model=DiskCatalogueResponse)
def get_disk(label: str) -> DiskCatalogueResponse:
    try:
        record = catalog().get(label)
    except DiskNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _disk_response(record)


@app.post("/catalog/disks/{label}/rescan", response_model=DiskCatalogueResponse)
def rescan_disk(label: str, request: RescanDiskRequest) -> DiskCatalogueResponse:
    try:
        record = catalog().rescan(label, request.version)
    except DiskNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except CatalogVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "version_conflict",
                "message": str(exc),
                "current_version": exc.current_version,
                "current_catalogue": _disk_response(
                    catalog().get(label)
                ).model_dump(),
            },
        ) from exc
    except DiskUnreadable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except PermitCorrupt as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CatalogError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _disk_response(record)


@app.post("/catalog/lookup", response_model=ReplayLookupResponse)
def lookup(request: ReplayLookupRequest) -> ReplayLookupResponse:
    """Find, from one catalogue snapshot, disks that can fetch all slots."""
    try:
        records = catalog().snapshot()
    except CatalogError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    result = evaluate_lookup(
        records,
        request.task_id,
        [(slot.index, slot.sha256.lower()) for slot in request.slots],
    )
    return ReplayLookupResponse(**result)


def _summary(job_id: str, missing_status: int = 404) -> JobSummary:
    try:
        volume = store()
        job = volume.get_job(job_id)
        stored = volume.stored_slots(job_id)
        pending = volume.pending_slots(job_id)
    except JobNotFound as exc:
        raise HTTPException(status_code=missing_status, detail=str(exc)) from exc
    return JobSummary(
        job_id=job_id,
        quota_bytes=job.quota_bytes,
        slots=[r.index for r in job.slots],
        stored_slots=stored,
        pending_slots=pending,
        quota_used=volume.quota_used(job_id),
        quota_remaining=volume.quota_remaining(job_id),
        complete=not pending,
        permit=volume.get_permit(job_id),
    )
