"""Which local library a cloud library takes uploads from (cloud database).

A local library is known only by the ``library_id`` in its ``app.db``: the
folder name and computer name are kept for display, never paths, so the same
library keeps working after it moves to another folder or Mac. The limit to one
source guards against mistakes; it is not a security boundary.
"""
from __future__ import annotations

import json
import sqlite3

from .provider_config import put_setting

BINDING_KEY = "upload_binding"
SINGLE_SOURCE_KEY = "upload_single_source"


def _setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def single_source(conn: sqlite3.Connection) -> bool:
    """On unless it was turned off."""
    return _setting(conn, SINGLE_SOURCE_KEY) != "0"


def set_single_source(conn: sqlite3.Connection, value: bool) -> None:
    put_setting(conn, SINGLE_SOURCE_KEY, "1" if value else "0")


def read_binding(conn: sqlite3.Connection) -> dict | None:
    try:
        data = json.loads(_setting(conn, BINDING_KEY) or "")
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("source_library_id") else None


def public_binding(binding: dict | None, source_library_id: str | None = None) -> dict | None:
    """What clients see. ``mine``: it is the asking library."""
    if binding is None:
        return None
    result = {
        key: binding.get(key)
        for key in ("library_name", "host_name", "first_bound_at", "last_upload_at")
    }
    if source_library_id is not None:
        result["mine"] = binding["source_library_id"] == source_library_id
    return result


def rejects(conn: sqlite3.Connection, source_library_id: str) -> bool:
    binding = read_binding(conn)
    return (
        binding is not None
        and binding["source_library_id"] != source_library_id
        and single_source(conn)
    )


def _clean(name: str) -> str:
    return "".join(c for c in name if c.isprintable()).strip()


def record(
    conn: sqlite3.Connection,
    source_library_id: str,
    library_name: str,
    host_name: str,
    now: str,
    *,
    uploaded: bool,
) -> dict:
    """Make this source the recorded one (after an upload, or on request)."""
    old = read_binding(conn)
    if old is None or old["source_library_id"] != source_library_id:
        old = {}
    binding = {
        "source_library_id": source_library_id,
        "library_name": _clean(library_name),
        "host_name": _clean(host_name),
        "first_bound_at": old.get("first_bound_at") or now,
        "last_upload_at": now if uploaded else old.get("last_upload_at"),
    }
    put_setting(conn, BINDING_KEY, json.dumps(binding))
    return binding
