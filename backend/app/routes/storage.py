"""Storage usage summary, cloud S3 probe, and cloud library rename."""
from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import sqlite3
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictBool

from .. import db, upload_binding
from ..blobstore import BlobError, get_blob_store
from ..cloud_config import get_cloud_config, is_cloud_mode
from ..cloud_gate import require_cloud_auth, require_passkey
from ..db import get_conn, get_library_name, set_library_name
from ..remote_gate import role

router = APIRouter(prefix="/api/storage", tags=["storage"])

MAX_LIBRARY_NAME_LEN = 80
TEST_RATE_LIMIT = 6
TEST_RATE_WINDOW_S = 60.0

_test_rate_lock = threading.Lock()
_test_attempts: deque[float] = deque()


class UploadSourceBody(BaseModel):
    single_source: StrictBool


class LibraryNameBody(BaseModel):
    """Payload for updating the cloud library display name."""

    name: str


def _dir_stats(directory: Path) -> dict[str, int]:
    """Count regular non-hidden, non-temp files and total bytes in ``directory``."""
    count = 0
    total_bytes = 0
    try:
        with os.scandir(directory) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name.endswith((".tmp", ".partial")):
                    continue
                if entry.is_file(follow_symlinks=False):
                    count += 1
                    total_bytes += entry.stat(follow_symlinks=False).st_size
    except OSError:
        return {"count": 0, "bytes": 0}
    return {"count": count, "bytes": total_bytes}


def _db_bytes() -> int:
    try:
        return db.DB_PATH.stat().st_size if db.DB_PATH.is_file() else 0
    except OSError:
        return 0


def _last_write_at() -> str | None:
    """Return the latest mtime of app.db / app.db-wal in UTC ISO-8601, if present."""
    mtimes: list[float] = []
    for path in (db.DB_PATH, Path(f"{db.DB_PATH}-wal")):
        try:
            if path.is_file():
                mtimes.append(path.stat().st_mtime)
        except OSError:
            continue
    if not mtimes:
        return None
    return datetime.fromtimestamp(max(mtimes), tz=timezone.utc).isoformat(
        timespec="seconds"
    )


def get_backup_status(last_write_at: str | None) -> dict:
    """Query cached Litestream object timestamps against DB write activity."""
    from ..cloud_boot import query_backup_status

    return query_backup_status(get_cloud_config(), last_write_at)


def _check_test_rate_limit() -> bool:
    """Allow at most TEST_RATE_LIMIT calls per TEST_RATE_WINDOW_S."""
    now = time.monotonic()
    with _test_rate_lock:
        while _test_attempts and now - _test_attempts[0] >= TEST_RATE_WINDOW_S:
            _test_attempts.popleft()
        if len(_test_attempts) >= TEST_RATE_LIMIT:
            return False
        _test_attempts.append(now)
        return True


def _run_storage_probe() -> int:
    """Write, read back, verify, and delete a ``_check/<hex>`` object."""
    probe_key = f"_check/{secrets.token_hex(16)}"
    payload = secrets.token_bytes(32)
    store = get_blob_store()
    started = time.monotonic()
    put_done = False
    try:
        store.put(probe_key, payload, len(payload), "application/octet-stream")
        put_done = True
        with store.open(probe_key) as reader:
            got = reader.read()
        if got != payload:
            raise BlobError("Storage probe readback mismatch")
        store.delete(probe_key)
        put_done = False
    finally:
        if put_done:
            with contextlib.suppress(BlobError):
                store.delete(probe_key)
    return max(0, round((time.monotonic() - started) * 1000))


@router.get("")
def get_storage(request: Request):
    """Return local or cloud storage breakdown without leaking secrets/paths."""
    if not is_cloud_mode():
        return {
            "kind": "local",
            "path": str(db.DATA_DIR) if role(request.scope) == "owner" else "",
            "originals": _dir_stats(db.IMAGES_DIR),
            "thumbs": _dir_stats(db.THUMBS_DIR),
            "backups": _dir_stats(db.DATA_DIR / "backups"),
            "db_bytes": _db_bytes(),
        }

    require_cloud_auth(request)
    cfg = get_cloud_config()
    with get_conn() as conn:
        orig_row = conn.execute(
            "SELECT COUNT(*) AS c, COALESCE(SUM(byte_size), 0) AS b FROM images"
        ).fetchone()
        originals = {
            "count": int(orig_row["c"]),
            "bytes": int(orig_row["b"]),
        }
        try:
            pd_row = conn.execute(
                "SELECT COUNT(*) AS c, COALESCE(SUM(byte_size), 0) AS b "
                "FROM pending_object_deletes"
            ).fetchone()
            pending_deletes = {
                "count": int(pd_row["c"]),
                "bytes": int(pd_row["b"]),
            }
        except sqlite3.OperationalError:
            pending_deletes = {"count": 0, "bytes": 0}
        upload_source = _upload_source(conn)

    return {
        "kind": "cloud",
        "library_name": get_library_name(),
        "public_url": cfg.public_url,
        "bucket": cfg.s3.bucket,
        "endpoint": cfg.s3.endpoint,
        "region": cfg.s3.region,
        "access_key_last4": cfg.s3.access_key_id[-4:],
        "separate_backup_bucket": cfg.backup_s3 is not None,
        "originals": originals,
        "thumbs": _dir_stats(db.THUMBS_DIR),
        "db_bytes": _db_bytes(),
        "pending_deletes": pending_deletes,
        "backup": get_backup_status(_last_write_at()),
        "upload_source": upload_source,
    }


def _upload_source(conn: sqlite3.Connection) -> dict:
    return {
        "single_source": upload_binding.single_source(conn),
        "binding": upload_binding.public_binding(upload_binding.read_binding(conn)),
    }


def _passkey_or_token(request: Request) -> None:
    if not is_cloud_mode():
        raise HTTPException(status_code=404, detail="Not found")
    if require_cloud_auth(request).get("type") not in ("passkey", "token"):
        raise HTTPException(status_code=403, detail="passkey_required")


@router.put("/upload-source", dependencies=[Depends(_passkey_or_token)])
def put_upload_source(body: UploadSourceBody):
    """Whether uploads are taken from one local library only."""
    with get_conn() as conn:
        upload_binding.set_single_source(conn, body.single_source)
        return _upload_source(conn)


@router.post("/test")
async def test_storage(request: Request):
    """Verify active cloud BlobStore connectivity (passkey only, 6/min, no body)."""
    if not is_cloud_mode():
        raise HTTPException(status_code=404, detail="Not found")
    require_passkey(request)

    raw_body = await request.body()
    if raw_body.strip():
        raise HTTPException(status_code=400, detail="Request body is not allowed")

    if not _check_test_rate_limit():
        raise HTTPException(status_code=429, detail="rate_limited")

    try:
        latency_ms = await asyncio.to_thread(_run_storage_probe)
    except BlobError:
        return JSONResponse({"detail": "storage_unavailable"}, status_code=503)
    return {"ok": True, "latency_ms": latency_ms}


@router.patch("/name")
def patch_storage_name(body: LibraryNameBody, request: Request):
    """Update the cloud library display name (any authenticated cloud user)."""
    if not is_cloud_mode():
        raise HTTPException(status_code=404, detail="Not found")
    require_cloud_auth(request)

    cleaned = body.name.strip()
    if not cleaned or len(cleaned) > MAX_LIBRARY_NAME_LEN:
        raise HTTPException(
            status_code=400,
            detail=f"Library name must be 1-{MAX_LIBRARY_NAME_LEN} characters.",
        )
    updated = set_library_name(cleaned)
    return {"library_name": updated}
