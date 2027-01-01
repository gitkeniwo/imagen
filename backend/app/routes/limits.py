"""Cloud generation daily limits and concurrency queue status."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field, field_validator

from ..cloud_gate import require_cloud_auth, require_passkey
from ..cloud_schema import init_cloud_schema
from ..db import get_conn

router = APIRouter(prefix="/api", tags=["limits"])

DEFAULT_DAILY_LIMIT = 100
MIN_DAILY_LIMIT = 1
MAX_DAILY_LIMIT = 1000
# One at a time: two concurrent 4K PNG-to-JPEG generations peak above the memory
# budget of a 512 MB container.
CLOUD_CONCURRENCY = 1


class LimitsBody(BaseModel):
    """Payload for updating the cloud daily generation limit."""

    daily_limit: int = Field(ge=MIN_DAILY_LIMIT, le=MAX_DAILY_LIMIT)

    @field_validator("daily_limit", mode="before")
    @classmethod
    def _reject_bool(cls, value):
        if isinstance(value, bool):
            raise ValueError("daily_limit must be an integer")
        return value


def utc_day_and_reset(now: datetime | None = None) -> tuple[str, str]:
    """Return ``(YYYY-MM-DD, next_utc_midnight_iso8601)`` in UTC."""
    now_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    day = now_utc.strftime("%Y-%m-%d")
    next_midnight = datetime(
        now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc
    ) + timedelta(days=1)
    return day, next_midnight.isoformat()


def get_daily_limit(conn: sqlite3.Connection) -> int:
    """Read the configured daily limit from ``settings`` (default 100)."""
    row = conn.execute(
        "SELECT value FROM settings WHERE key = 'daily_limit'"
    ).fetchone()
    if row and row["value"] is not None:
        try:
            parsed = int(row["value"])
        except (TypeError, ValueError):
            parsed = DEFAULT_DAILY_LIMIT
        if MIN_DAILY_LIMIT <= parsed <= MAX_DAILY_LIMIT:
            return parsed
    return DEFAULT_DAILY_LIMIT


def set_daily_limit(conn: sqlite3.Connection, limit: int) -> int:
    """Persist ``daily_limit`` into ``settings``."""
    conn.execute(
        """INSERT INTO settings (key, value) VALUES ('daily_limit', ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
        (str(limit),),
    )
    return limit


def get_daily_usage(conn: sqlite3.Connection, day: str) -> int:
    """Return today's consumed generation count from ``daily_usage``."""
    try:
        row = conn.execute(
            "SELECT count FROM daily_usage WHERE day = ?", (day,)
        ).fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row["count"]) if row and row["count"] is not None else 0


def consume_daily_limit() -> tuple[bool, int, int, str, str]:
    """Atomically check and increment today's UTC ``daily_usage`` counter.

    Returns ``(allowed, used, limit, resets_at, day)``. When ``allowed`` is
    False, the transaction is rolled back and ``used`` is the current count
    before any increment.
    """
    day, resets_at = utc_day_and_reset()
    with get_conn() as conn:
        for attempt in range(2):
            conn.execute("BEGIN IMMEDIATE")
            try:
                limit = get_daily_limit(conn)
                used = get_daily_usage_strict(conn, day)
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if attempt == 0 and "no such table" in str(exc).lower():
                    init_cloud_schema(conn)
                    conn.commit()
                    continue
                raise
            if used >= limit:
                conn.rollback()
                return False, used, limit, resets_at, day
            conn.execute(
                """INSERT INTO daily_usage (day, count) VALUES (?, 1)
                   ON CONFLICT(day) DO UPDATE SET count = count + 1""",
                (day,),
            )
            conn.commit()
            return True, used + 1, limit, resets_at, day
    raise RuntimeError("Failed to check daily_usage")


def get_daily_usage_strict(conn: sqlite3.Connection, day: str) -> int:
    """Read ``daily_usage`` without swallowing missing-table errors."""
    row = conn.execute(
        "SELECT count FROM daily_usage WHERE day = ?", (day,)
    ).fetchone()
    return int(row["count"]) if row and row["count"] is not None else 0


def refund_daily_limit(day: str) -> None:
    """Decrement ``daily_usage`` by 1 for ``day`` (floored at 0)."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE daily_usage SET count = MAX(0, count - 1) WHERE day = ?",
                (day,),
            )
            conn.commit()
        except sqlite3.OperationalError:
            conn.rollback()


def _limits_snapshot() -> dict:
    from .generate import cloud_queue_counts

    day, resets_at = utc_day_and_reset()
    with get_conn() as conn:
        limit = get_daily_limit(conn)
        used = get_daily_usage(conn, day)
    running, waiting = cloud_queue_counts()
    return {
        "daily_limit": limit,
        "used_today": used,
        "resets_at": resets_at,
        "concurrency": CLOUD_CONCURRENCY,
        "running": running,
        "waiting": waiting,
    }


@router.get("/limits")
def get_limits(_auth: dict = Depends(require_cloud_auth)):
    """Return daily limit, today's UTC usage, reset time, and queue counts."""
    return _limits_snapshot()


@router.put("/limits")
def put_limits(body: LimitsBody, _auth: dict = Depends(require_passkey)):
    """Update the cloud daily generation limit (passkey session only)."""
    with get_conn() as conn:
        set_daily_limit(conn, body.daily_limit)
        conn.commit()
    return _limits_snapshot()
