"""Copy the open local library to a cloud library (desktop app, loopback only)."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import cloud_transfer
from .remote import loopback_only

router = APIRouter(
    prefix="/api/cloud-upload",
    tags=["cloud-upload"],
    dependencies=[Depends(loopback_only)],
)


class CloudUploadBody(BaseModel):
    library_id: str = Field(min_length=1, max_length=64)


def _error(exc: cloud_transfer.UploadError) -> JSONResponse:
    # Never 401: the app would take that for its own login having expired.
    return JSONResponse({"detail": exc.code, **exc.extra}, status_code=exc.status)


@router.post("/preview")
def preview_upload(body: CloudUploadBody):
    try:
        return cloud_transfer.preview(body.library_id)
    except cloud_transfer.UploadError as exc:
        return _error(exc)


@router.post("/rebind")
def rebind_upload_source(body: CloudUploadBody):
    try:
        return cloud_transfer.rebind(body.library_id)
    except cloud_transfer.UploadError as exc:
        return _error(exc)


@router.post("", status_code=202)
def start_upload(body: CloudUploadBody):
    try:
        return cloud_transfer.start(body.library_id)
    except cloud_transfer.UploadError as exc:
        return _error(exc)


@router.get("")
def upload_status():
    return cloud_transfer.status()


@router.delete("")
def cancel_upload():
    try:
        return cloud_transfer.cancel()
    except cloud_transfer.UploadError as exc:
        return _error(exc)
