"""Imported ⇄ Uploaded conversion and bare "Imported" records.

An *Imported* image is the output of at least one ``generations`` row with
``source='manual'``. These helpers create the minimal record (empty prompt,
no inputs, composer defaults, ``created_at`` = now) used by drag-to-import and
"Convert to Imported", and remove/restore manual records for "Convert to
Uploaded" + its Undo.
"""
from . import series_marks, series_order
from .db import now_timestamp

# Same defaults as a fresh composer workspace (frontend composerDraft.ts).
DEFAULT_PROVIDER = "vertex"
DEFAULT_MODEL = "gemini-3-pro-image"
DEFAULT_ASPECT_RATIO = "1:1"
DEFAULT_RESOLUTION = "1K"


def create_bare_record(conn, image_id: int) -> int:
    """Insert an empty successful manual record outputting ``image_id`` and
    mark the image generated. Returns the new generation id."""
    cur = conn.execute(
        """INSERT INTO generations
           (prompt, model, aspect_ratio, resolution, status, output_image_id,
            created_at, source, provider)
           VALUES ('', ?, ?, ?, 'success', ?, ?, 'manual', ?)""",
        (DEFAULT_MODEL, DEFAULT_ASPECT_RATIO, DEFAULT_RESOLUTION, image_id,
         now_timestamp(), DEFAULT_PROVIDER),
    )
    conn.execute("UPDATE images SET source = 'generated' WHERE id = ?", (image_id,))
    return cur.lastrowid


# Bound on ids per IN (...) list.
CHUNK = 500


def chunks(ids: list[int], size: int = CHUNK):
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def record_kinds(conn, image_ids: list[int]) -> dict[int, dict]:
    """``{image_id: {"total": n, "manual": m}}`` over records outputting it."""
    out: dict[int, dict] = {}
    for part in chunks(image_ids):
        ph = ",".join("?" * len(part))
        for r in conn.execute(
            f"""SELECT output_image_id AS id, COUNT(*) AS total,
                       SUM(source = 'manual' AND status != 'note') AS manual
                FROM generations WHERE output_image_id IN ({ph})
                GROUP BY output_image_id""",
            part,
        ).fetchall():
            out[r["id"]] = {"total": r["total"], "manual": r["manual"] or 0}
    return out


def latest_records(conn, image_ids: list[int], sort_at: str) -> dict[int, int]:
    """``{image_id: newest record id}`` (History order, notes excluded)."""
    out: dict[int, int] = {}
    for part in chunks(image_ids):
        ph = ",".join("?" * len(part))
        for r in conn.execute(
            f"""SELECT output_image_id AS img, id FROM (
                    SELECT output_image_id, id, ROW_NUMBER() OVER (
                        PARTITION BY output_image_id
                        ORDER BY {sort_at} DESC, id DESC) AS rn
                    FROM generations
                    WHERE output_image_id IN ({ph}) AND status != 'note')
                WHERE rn = 1""",
            part,
        ).fetchall():
            out[r["img"]] = r["id"]
    return out


def live_ids(conn, image_ids: list[int]) -> set[int]:
    out: set[int] = set()
    for part in chunks(image_ids):
        ph = ",".join("?" * len(part))
        out.update(r["id"] for r in conn.execute(
            f"SELECT id FROM images WHERE id IN ({ph})", part
        ).fetchall())
    return out


def _generation_columns(conn) -> list[str]:
    return [r["name"] for r in conn.execute("PRAGMA table_info(generations)").fetchall()]


def remove_manual_records(conn, image_id: int) -> dict:
    """Delete every (manual) record outputting ``image_id``, flip the image to
    ``upload``, and return a snapshot that ``restore_snapshot`` rebuilds."""
    gens = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM generations WHERE output_image_id = ? ORDER BY id",
            (image_id,),
        ).fetchall()
    ]
    for g in gens:
        g["inputs"] = [
            {"image_id": r["image_id"], "position": r["position"]}
            for r in conn.execute(
                "SELECT image_id, position FROM generation_inputs "
                "WHERE generation_id = ? ORDER BY position",
                (g["id"],),
            ).fetchall()
        ]
    series_ids = {g["series_id"] for g in gens if g["series_id"] is not None}
    marks = []
    for sid in series_ids:
        row = conn.execute(
            "SELECT series_id, image_id, kind, created_at FROM series_marks "
            "WHERE series_id = ? AND image_id = ?",
            (sid, image_id),
        ).fetchone()
        if row:
            marks.append(dict(row))
    ids = [g["id"] for g in gens]
    if ids:
        ph = ",".join("?" * len(ids))
        # generation_inputs cascade on delete.
        conn.execute(f"DELETE FROM generations WHERE id IN ({ph})", ids)
        series_marks.cleanup_detached_outputs(conn, [(sid, image_id) for sid in series_ids])
    prev = conn.execute("SELECT source FROM images WHERE id = ?", (image_id,)).fetchone()
    conn.execute("UPDATE images SET source = 'upload' WHERE id = ?", (image_id,))
    return {
        "image_id": image_id,
        "image_source": prev["source"] if prev else "generated",
        "generations": gens,
        "marks": marks,
    }


def restore_snapshot(conn, snap: dict) -> int:
    """Rebuild the records removed by ``remove_manual_records``. Keeps the
    original ids when free. Returns how many records were restored."""
    image_id = int(snap["image_id"])
    if not conn.execute("SELECT 1 FROM images WHERE id = ?", (image_id,)).fetchone():
        return 0
    columns = set(_generation_columns(conn))
    restored = 0
    touched_series: set[int] = set()
    for g in snap.get("generations") or []:
        if int(g.get("output_image_id") or 0) != image_id:
            continue  # only the snapshot's own image
        row = {k: g[k] for k in g if k in columns}
        if row.get("id") is not None and conn.execute(
            "SELECT 1 FROM generations WHERE id = ?", (row["id"],)
        ).fetchone():
            row.pop("id")
        if row.get("client_task_id") and conn.execute(
            "SELECT 1 FROM generations WHERE client_task_id = ?", (row["client_task_id"],)
        ).fetchone():
            row["client_task_id"] = None
        sid = row.get("series_id")
        if sid is not None and not conn.execute(
            "SELECT 1 FROM series WHERE id = ? AND kind = 'series'", (sid,)
        ).fetchone():
            # The series was deleted meanwhile: keep the record, unfiled.
            row["series_id"] = None
            row["series_pos"] = None
        cols = list(row)
        cur = conn.execute(
            f"INSERT INTO generations ({', '.join(cols)}) "
            f"VALUES ({', '.join('?' * len(cols))})",
            [row[c] for c in cols],
        )
        gen_id = cur.lastrowid
        for inp in sorted(g.get("inputs") or [], key=lambda i: i["position"]):
            if conn.execute(
                "SELECT 1 FROM images WHERE id = ?", (inp["image_id"],)
            ).fetchone():
                conn.execute(
                    "INSERT OR IGNORE INTO generation_inputs "
                    "(generation_id, image_id, position) VALUES (?, ?, ?)",
                    (gen_id, inp["image_id"], inp["position"]),
                )
        if row.get("series_id") is not None:
            touched_series.add(row["series_id"])
        restored += 1
    for m in snap.get("marks") or []:
        if m.get("series_id") in touched_series and int(m.get("image_id") or 0) == image_id:
            conn.execute(
                "INSERT OR IGNORE INTO series_marks (series_id, image_id, kind, created_at) "
                "VALUES (?, ?, ?, ?)",
                (m["series_id"], image_id, m["kind"], m.get("created_at")),
            )
    if restored:
        source = snap.get("image_source")
        conn.execute(
            "UPDATE images SET source = ? WHERE id = ?",
            (source if source in ("upload", "generated") else "generated", image_id),
        )
    for sid in touched_series:
        series_order.renumber_if_tight(conn, sid)
    return restored
