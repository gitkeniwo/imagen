"""Delayed S3 object deletion for purged cloud images (P4-B)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from datetime import datetime, timezone

from . import db, storage
from .blobstore import BlobError, InvalidBlobKey, get_blob_store

logger = logging.getLogger("imagen.cloud_cleanup")

DEFAULT_BATCH_LIMIT = 500
INITIAL_DELAY_S = 60.0
CLEANUP_INTERVAL_S = 24 * 60 * 60.0

_run_lock = threading.Lock()
_clock_lock = threading.Lock()
_high_water_utc: datetime | None = None

_task_lock = threading.Lock()
_loop_tasks: dict[asyncio.AbstractEventLoop, tuple[asyncio.Task, asyncio.Event]] = {}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def reset_clock_guard() -> None:
    """Reset the in-memory UTC high-water mark (for tests)."""
    global _high_water_utc
    with _clock_lock:
        _high_water_utc = None


def _check_and_advance_clock(now_utc: datetime) -> bool:
    """Return True if ``now_utc`` has not jumped backward behind the high-water mark."""
    global _high_water_utc
    with _clock_lock:
        if _high_water_utc is not None and now_utc < _high_water_utc:
            logger.warning(
                "System clock jumped backward (%s < %s); skipping delayed object cleanup",
                now_utc.isoformat(),
                _high_water_utc.isoformat(),
            )
            return False
        _high_water_utc = now_utc
        return True


def run_pending_deletes_once(
    limit: int = DEFAULT_BATCH_LIMIT,
    *,
    now: datetime | None = None,
) -> dict:
    """Delete up to ``limit`` due blobs from S3 and ``pending_object_deletes``."""
    if limit <= 0:
        raise ValueError("limit must be positive")

    raw_now = now if now is not None else _utc_now()
    now_utc = (
        raw_now.replace(tzinfo=timezone.utc)
        if raw_now.tzinfo is None
        else raw_now.astimezone(timezone.utc)
    )
    if not _check_and_advance_clock(now_utc):
        return {
            "checked": 0,
            "deleted": 0,
            "cancelled": 0,
            "failed": 0,
            "skipped_clock_rollback": True,
        }

    now_iso = now_utc.isoformat(timespec="microseconds")
    with _run_lock:
        with db.get_conn() as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pending_object_deletes'"
            ).fetchone()
            if not has_table:
                return {
                    "checked": 0,
                    "deleted": 0,
                    "cancelled": 0,
                    "failed": 0,
                    "skipped_clock_rollback": False,
                }
            candidates = conn.execute(
                """SELECT sha256, ext, byte_size, delete_after
                   FROM pending_object_deletes
                   WHERE delete_after <= ?
                   ORDER BY delete_after ASC
                   LIMIT ?""",
                (now_iso, limit),
            ).fetchall()

        checked = 0
        deleted = 0
        cancelled = 0
        failed = 0

        for row in candidates:
            sha = row["sha256"]
            checked += 1
            with storage.sha_lock(sha):
                with db.get_conn() as conn:
                    if conn.execute(
                        "SELECT 1 FROM images WHERE sha256 = ?", (sha,)
                    ).fetchone():
                        conn.execute(
                            "DELETE FROM pending_object_deletes WHERE sha256 = ?",
                            (sha,),
                        )
                        cancelled += 1
                        continue

                    current = conn.execute(
                        "SELECT ext, delete_after FROM pending_object_deletes WHERE sha256 = ?",
                        (sha,),
                    ).fetchone()
                    if current is None:
                        continue

                    try:
                        due_at = _parse_utc(current["delete_after"])
                    except ValueError:
                        logger.warning(
                            "Invalid delete_after timestamp for %s; skipping",
                            sha[:12],
                        )
                        failed += 1
                        continue
                    if due_at > now_utc:
                        continue

                    ext = current["ext"]
                    due_raw = current["delete_after"]

                blob_key = f"images/{sha}.{ext}"
                try:
                    get_blob_store().delete(blob_key)
                except (BlobError, InvalidBlobKey) as exc:
                    logger.warning(
                        "Delayed blob delete failed for %s: %s",
                        sha[:12],
                        exc,
                    )
                    failed += 1
                    continue

                with db.get_conn() as conn:
                    conn.execute(
                        "DELETE FROM pending_object_deletes WHERE sha256 = ? AND delete_after = ?",
                        (sha, due_raw),
                    )
                deleted += 1

        return {
            "checked": checked,
            "deleted": deleted,
            "cancelled": cancelled,
            "failed": failed,
            "skipped_clock_rollback": False,
        }


async def _cleanup_loop(stop_event: asyncio.Event) -> None:
    delay = INITIAL_DELAY_S
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
            break
        except asyncio.TimeoutError:
            pass
        delay = CLEANUP_INTERVAL_S
        try:
            summary = await asyncio.to_thread(run_pending_deletes_once)
            if summary["deleted"] or summary["cancelled"] or summary["failed"]:
                logger.info(
                    "Delayed object cleanup finished: deleted=%d cancelled=%d failed=%d",
                    summary["deleted"],
                    summary["cancelled"],
                    summary["failed"],
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Delayed object cleanup failed: %s", type(exc).__name__)


async def startup() -> None:
    """Start the daily delayed-delete background task in cloud mode."""
    loop = asyncio.get_running_loop()
    with _task_lock:
        existing = _loop_tasks.get(loop)
        if existing is not None and not existing[0].done():
            return
        stop_event = asyncio.Event()
        task = asyncio.create_task(
            _cleanup_loop(stop_event), name="storage-cleanup"
        )
        _loop_tasks[loop] = (task, stop_event)


async def shutdown() -> None:
    """Stop the daily delayed-delete background task cleanly."""
    loop = asyncio.get_running_loop()
    with _task_lock:
        entry = _loop_tasks.pop(loop, None)
    if entry is None:
        return
    task, stop_event = entry
    stop_event.set()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
