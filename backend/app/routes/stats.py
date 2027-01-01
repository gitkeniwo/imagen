"""Usage statistics: read-only aggregates over generations / images / tags.

Everything is scoped by a time window (day / week / month / year / all) so the
whole dashboard — counts, status & model breakdowns, storage AND the cost
estimate — switches together. All windows are precomputed in one response
(single-user scale is tiny) so the UI can toggle instantly without refetching.

Cost is NOT computed here — the app cannot see real provider billing, so the
frontend multiplies the per-period success counts (cost_basis) by
user-configurable unit prices and labels it an estimate.
"""
from datetime import date, datetime, timedelta

from fastapi import APIRouter

from ..db import get_conn

router = APIRouter(prefix="/api/stats", tags=["stats"])

PERIODS = ["day", "week", "month", "year", "all"]


def _parse_dt(ts):
    """Parse a stored timestamp into local time.

    The windows below compare against ``date.today()`` (local), so the rows
    must be bucketed by local date too; otherwise, just after UTC midnight,
    a UTC-dated row falls outside the local "today" window while the chart
    still counts it in the wider periods.
    """
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return dt.astimezone() if dt.tzinfo else dt


def _in_window(d: date, period: str, today: date) -> bool:
    if period == "all":
        return True
    if period == "day":
        return d == today
    if period == "week":
        return d >= today - timedelta(days=6)
    if period == "month":
        return d >= today - timedelta(days=29)
    if period == "year":
        return d >= today - timedelta(days=364)
    return False


def _series_from(rows, ordered_keys, keyfn):
    """Aggregate generation rows into ordered buckets.

    Each bucket carries its own ``cost_basis`` (same shape as the period-level
    one) so the chart tooltip can price a single day/hour/month with the user's
    unit prices without a second request, plus success/blocked/error/aborted
    counts for the stacked bars. ``other`` keeps every bucket's segments equal
    to ``total`` if a future status is introduced.
    """
    agg = {
        k: {"total": 0, "success": 0, "blocked": 0, "error": 0, "aborted": 0, "other": 0}
        for k, _ in ordered_keys
    }
    cost = {k: {} for k, _ in ordered_keys}
    for dt, st, model, res, _rf, _msg, provider in rows:
        k = keyfn(dt)
        if k in agg:
            agg[k]["total"] += 1
            if st in ("success", "blocked", "error", "aborted"):
                agg[k][st] += 1
            else:
                agg[k]["other"] += 1
            if st == "success":
                ck = (provider, model, res)
                cost[k][ck] = cost[k].get(ck, 0) + 1
    return [
        {
            "label": lbl,
            **agg[k],
            "cost_basis": _cost_rows(cost[k]),
        }
        for k, lbl in ordered_keys
    ]


def _cost_rows(cost: dict) -> list[dict]:
    return [
        {"provider": p, "model": m, "resolution": r, "count": c}
        for (p, m, r), c in cost.items()
    ]


def _failure_reasons(rows, limit: int = 5):
    """Most common blocked/error causes, keyed by raw_finish (a code the
    frontend localizes) and falling back to the stored message."""
    counts = {}
    for _, st, _m, _r, raw_finish, message, _p in rows:
        if st not in ("blocked", "error"):
            continue
        key = (raw_finish or None, None if raw_finish else (message or "").strip()[:200] or None)
        counts[key] = counts.get(key, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
    return [{"code": c, "message": m, "count": n} for (c, m), n in ranked]


def _all_buckets(rows, first: date, last: date):
    """Pick a readable unit for an unbounded window.

    A four-month library used to draw one lone "2026" bar. Match the bucket to
    the data span instead: days for under a month, weeks for under two months,
    months for under two years, and years beyond that.
    """
    span = (last - first).days
    if span <= 31:  # by day
        days = [first + timedelta(days=i) for i in range(span + 1)]
        return (
            "day",
            _series_from(
                rows,
                [(d.isoformat(), d.strftime("%m-%d")) for d in days],
                lambda dt: dt.date().isoformat(),
            ),
        )
    if span <= 60:  # by week (Monday-start)
        start = first - timedelta(days=first.weekday())
        weeks = []
        d = start
        while d <= last:
            weeks.append(d)
            d += timedelta(days=7)
        return (
            "week",
            _series_from(
                rows,
                [(d.isoformat(), d.strftime("%m-%d")) for d in weeks],
                lambda dt: (dt.date() - timedelta(days=dt.date().weekday())).isoformat(),
            ),
        )
    if span <= 730:  # by month
        months, y, m = [], first.year, first.month
        while (y, m) <= (last.year, last.month):
            months.append((y, m))
            m += 1
            if m == 13:
                m, y = 1, y + 1
        return (
            "month",
            _series_from(
                rows,
                [(f"{yy}-{mm:02d}", f"{yy}-{mm:02d}") for yy, mm in months],
                lambda dt: f"{dt.year}-{dt.month:02d}",
            ),
        )
    return (
        "year",
        _series_from(
            rows,
            [(str(yy), str(yy)) for yy in range(first.year, last.year + 1)],
            lambda dt: str(dt.year),
        ),
    )


def _chart(rows, period: str, today: date):
    """Trend bars for the window, sub-bucketed by a natural unit."""
    if period == "day":  # by hour
        keys = [(f"{h:02d}", f"{h:02d}") for h in range(24)]
        return "hour", _series_from(rows, keys, lambda dt: f"{dt.hour:02d}")
    if period in ("week", "month"):  # by day
        n = 7 if period == "week" else 30
        days = [today - timedelta(days=i) for i in range(n - 1, -1, -1)]
        return (
            "day",
            _series_from(
                rows,
                [(d.isoformat(), d.strftime("%m-%d")) for d in days],
                lambda dt: dt.date().isoformat(),
            ),
        )
    if period == "year":  # by month, last 12
        months, y, m = [], today.year, today.month
        for _ in range(12):
            months.append((y, m))
            m -= 1
            if m == 0:
                m, y = 12, y - 1
        months.reverse()
        return (
            "month",
            _series_from(
                rows,
                [(f"{yy}-{mm:02d}", f"{yy}-{mm:02d}") for yy, mm in months],
                lambda dt: f"{dt.year}-{dt.month:02d}",
            ),
        )
    # all → unit follows the actual data span
    dates = [r[0].date() for r in rows]
    if not dates:
        return "day", []
    return _all_buckets(rows, min(dates), max(dates))


def _period_range(period: str, today: date, gens) -> dict | None:
    """Calendar bounds of the selected window (or the data span for "all")."""
    if period == "all":
        dates = [g[0].date() for g in gens]
        if not dates:
            return None
        return {"from": min(dates).isoformat(), "to": max(dates).isoformat()}
    days = {"day": 0, "week": 6, "month": 29, "year": 364}[period]
    return {"from": (today - timedelta(days=days)).isoformat(), "to": today.isoformat()}


@router.get("")
def get_stats():
    with get_conn() as conn:
        gens = [
            (
                _parse_dt(r["created_at"]), r["status"], r["model"], r["resolution"],
                r["raw_finish"], r["error_message"], r["provider"],
            )
            for r in conn.execute(
                "SELECT created_at, status, model, resolution, raw_finish, error_message, provider "
                "FROM generations "
                "WHERE status NOT IN ('note', 'running')"
            )
        ]
        gens = [g for g in gens if g[0] is not None]
        imgs = [
            (_parse_dt(r["created_at"]), r["byte_size"] or 0, r["source"])
            for r in conn.execute(
                "SELECT created_at, byte_size, source FROM images "
                "WHERE deleted_at IS NULL"
            )
        ]
        imgs = [i for i in imgs if i[0] is not None]
        tags = conn.execute("SELECT COUNT(*) c FROM tags").fetchone()["c"]

    today = date.today()
    periods = {}
    for p in PERIODS:
        gsub = [g for g in gens if _in_window(g[0].date(), p, today)]
        isub = [i for i in imgs if _in_window(i[0].date(), p, today)]

        by_status, by_model, by_provider, cost = {}, {}, {}, {}
        for _, st, model, res, _rf, _msg, provider in gsub:
            by_status[st] = by_status.get(st, 0) + 1
            by_model[model] = by_model.get(model, 0) + 1
            by_provider[provider] = by_provider.get(provider, 0) + 1
            if st == "success":
                ck = (provider, model, res)
                cost[ck] = cost.get(ck, 0) + 1

        by_source, bytes_sum = {}, 0
        for _, bs, src in isub:
            by_source[src] = by_source.get(src, 0) + 1
            bytes_sum += bs

        unit, chart = _chart(gsub, p, today)
        periods[p] = {
            "total": len(gsub),
            "by_status": by_status,
            "by_model": by_model,
            "by_provider": by_provider,
            "cost_basis": _cost_rows(cost),
            "images": {"total": len(isub), "by_source": by_source, "bytes": bytes_sum},
            "chart": chart,
            "chart_unit": unit,
            "range": _period_range(p, today, gens),
            "failures": _failure_reasons(gsub),
        }

    dts = [g[0] for g in gens]
    return {
        "periods": periods,
        "tags": tags,
        "first_at": min(dts).isoformat() if dts else None,
        "last_at": max(dts).isoformat() if dts else None,
    }
