"""Shared per-day timeline queries for virtual collections."""
from __future__ import annotations

from collections.abc import Sequence

from .db import get_conn

MAX_IDS_LIMIT = 5000


def query_timeline(
    *,
    source: str,
    where: str,
    params: Sequence[object],
    order: str,
    date_expr: str,
    tz: int,
) -> dict:
    """Return days/runs/total for one list order.

    ``source`` is the FROM expression, ``where`` includes its own WHERE, and
    ``date_expr`` takes one ``?`` (minutes east of UTC). ``first_index`` is a
    ROW_NUMBER over the exact same ``order`` as the list endpoint; ``runs`` is
    the day at every position where it changes. Neither assumes dates follow
    the id order.
    """
    ordered = f"""
        WITH ordered AS (
            SELECT {date_expr} AS day,
                   ROW_NUMBER() OVER (ORDER BY {order}) - 1 AS idx
            FROM {source} {where}
        )
    """
    runs_sql = ordered + """
        , marked AS (
            SELECT idx, day,
                   LAG(day) OVER (ORDER BY idx) AS prev,
                   COUNT(*) OVER () AS total
            FROM ordered
        )
        SELECT idx, day, total FROM marked
        WHERE idx = 0 OR day IS NOT prev
        ORDER BY idx
    """
    args = (f"{tz:+d} minutes", *params)
    with get_conn() as conn:
        rows = conn.execute(runs_sql, args).fetchall()
    runs = [[row["idx"], row["day"] or "unknown"] for row in rows]
    total = rows[0]["total"] if rows else 0
    # Every day field follows from the runs: a day's count is the sum of its
    # run lengths and its first_index is where its first run starts (a day's
    # minimum index is always a run start).
    by_day: dict[str, dict] = {}
    for i, (start, day) in enumerate(runs):
        end = runs[i + 1][0] if i + 1 < len(runs) else total
        entry = by_day.get(day)
        if entry is None:
            by_day[day] = {"day": day, "count": end - start, "first_index": start}
        else:
            entry["count"] += end - start
    # Newest day first, rows without a parseable date ("unknown") last.
    days = sorted(
        (d for d in by_day.values() if d["day"] != "unknown"),
        key=lambda d: d["day"],
        reverse=True,
    )
    if "unknown" in by_day:
        days.append(by_day["unknown"])
    return {"days": days, "runs": runs, "total": total}
