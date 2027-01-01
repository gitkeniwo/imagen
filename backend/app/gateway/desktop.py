"""Desktop shell bridge for cloud gateway mode (no app.db import)."""
from __future__ import annotations

import asyncio
import os
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from .. import cloud_libraries, remote
from ..remote_gate import is_lan

CLIENT_TTL_S = 20.0
MAX_WAIT_S = 30.0

_client = {"queued": 0, "running": 0, "uploading": 0, "lang": None, "at": 0.0}


def _loopback_only(request: Request) -> None:
    if is_lan(request.scope) or remote.is_server_auth():
        raise HTTPException(status_code=404, detail="Not found")


router = APIRouter(
    prefix="/api/desktop",
    tags=["desktop"],
    dependencies=[Depends(_loopback_only)],
)


def active_cloud_url() -> str | None:
    cloud_id = (os.environ.get("IMAGEN_CLOUD_ID") or "").strip()
    if not cloud_id:
        return None
    lib = cloud_libraries.get_library(cloud_id)
    return lib["url"] if lib else None


def paused_remote_status() -> dict:
    """Return fixed paused remote-access status for cloud gateway mode."""
    return {
        "available": False,
        "enabled": False,
        "state": "paused",
        "reason": "cloud_mode",
        "cloud_url": active_cloud_url(),
        "port": remote.DEFAULT_PORT,
        "require_code": True,
        "code": None,
        "addresses": [],
        "local_name": None,
        "host_name": remote.host_name(),
        "devices": [],
        "anon_active": False,
        "anon_running": 0,
        "failed_last_hour": 0,
        "keep_awake": False,
        "awake_now": False,
        "firewall": "unknown",
    }


def _activity() -> dict:
    fresh = _client["at"] > 0 and time.monotonic() - _client["at"] < CLIENT_TTL_S
    # Generations run on the cloud server and pass through as short requests, so
    # the page's own count is the only one here. The shell shows it in the menu
    # bar; only ``queued_local`` (not yet submitted) holds back quitting.
    return {
        "generating": _client["running"] if fresh else 0,
        "queued_local": _client["queued"] if fresh else 0,
        "uploading": _client["uploading"] if fresh else 0,
        "lang": _client["lang"],
    }


def _snapshot() -> dict:
    revision = remote.revision()
    return {
        "revision": revision,
        "status": paused_remote_status(),
        "activity": _activity(),
        "library_request": None,
    }


class ClientState(BaseModel):
    queued: int = Field(default=0, ge=0)
    running: int = Field(default=0, ge=0)
    uploading: int = Field(default=0, ge=0)
    lang: Literal["zh", "en"] | None = None


@router.put("/client")
def put_client(body: ClientState):
    """Frontend queue snapshot (memory only)."""
    before = _activity()
    _client["queued"] = body.queued
    _client["running"] = body.running
    _client["uploading"] = body.uploading
    if body.lang:
        _client["lang"] = body.lang
    _client["at"] = time.monotonic()
    if _activity() != before:
        remote.bump_revision()
    return {"ok": True}


@router.get("/activity")
def activity():
    return _activity()


@router.get("/wait")
async def wait(
    since: int = Query(0, ge=0),
    timeout: float = Query(25.0, ge=0, le=MAX_WAIT_S),
):
    """Long-poll tray snapshot for the desktop shell."""
    if remote.revision() == since:
        await asyncio.to_thread(remote.wait_for_revision, since, timeout)
    return await asyncio.to_thread(_snapshot)


@router.post("/library-request/{request_id}/ack")
def ack_library_request(request_id: str):
    raise HTTPException(status_code=404, detail="Not found")
