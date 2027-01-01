"""Refresh originals edited on disk (desktop app, loopback only)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import cloud_transfer, originals
from .remote import loopback_only

router = APIRouter(
    prefix="/api/originals",
    tags=["originals"],
    dependencies=[Depends(loopback_only)],
)


class RefreshBody(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=10_000)


@router.post("/scan")
def scan_originals(after: int = 0):
    return originals.scan(after)


@router.post("/refresh")
def refresh_originals(body: RefreshBody):
    if cloud_transfer.uploading():
        raise HTTPException(status_code=409, detail="upload_running")
    return originals.refresh(body.ids)
