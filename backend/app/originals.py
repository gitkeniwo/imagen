"""Find originals edited after they were stored, and bring their rows up to date.

Rotating a file inside the library folder, for one, leaves the recorded hash,
size and thumbnail behind. A refresh describes the file as it is now. The old
file stays, so earlier database backups still find it.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

from PIL import Image, ImageOps

from . import db, storage


def _describe(data: bytes):
    """(mime, width, height, thumbnail) of a sound image, upright; else None."""
    try:
        with Image.open(io.BytesIO(data), formats=storage._FORMATS) as img:
            mime = Image.MIME[img.format]
            img.load()  # a truncated file is damage, not an edit
            upright = ImageOps.exif_transpose(img)
            width, height = upright.size
            return mime, width, height, storage._make_thumb(upright)
    except (OSError, ValueError, SyntaxError, KeyError, Image.DecompressionBombError):
        return None


def _path(row) -> Path:
    # By name: the library folder may have moved since the row was written.
    return db.IMAGES_DIR / Path(row["file_path"] or "").name


def _read_changed(row) -> tuple[str, bytes | None]:
    """("same" | "changed" | "broken", the bytes of a changed file)."""
    try:
        data = _path(row).read_bytes()
    except OSError:
        return "broken", None
    if hashlib.sha256(data).hexdigest() == row["sha256"]:
        return "same", None
    return ("changed", data) if _describe(data) else ("broken", None)


SCAN_BATCH = 100


def scan(after: int = 0) -> dict:
    """Which of the next originals no longer match. Changes nothing.

    One batch per call, so a large library neither outlives the webview's idle
    timeout nor runs without showing progress.
    """
    with db.get_conn() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, sha256, filename, file_path FROM images WHERE id > ? "
            "ORDER BY id LIMIT ?", (after, SCAN_BATCH))]
        total = conn.execute("SELECT COUNT(*) FROM images").fetchone()[0]
    result: dict = {
        "total": total,
        "checked": len(rows),
        "next": rows[-1]["id"] if len(rows) == SCAN_BATCH else None,
        "changed": [],
        "broken": [],
    }
    for row in rows:
        state, _ = _read_changed(row)
        if state != "same":
            name = _path(row).name
            result[state].append({"id": row["id"], "name": row["filename"] or name, "file": name})
    return result


def refresh(ids: list[int]) -> dict:
    """Re-describe the changed files among ``ids``."""
    refreshed, duplicates = 0, 0
    for image_id in ids:
        with db.get_conn() as conn:
            found = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
        if found is None:
            continue
        state, data = _read_changed(found)
        if state != "changed":
            continue
        mime, width, height, thumb = _describe(data)
        sha = hashlib.sha256(data).hexdigest()
        path = db.IMAGES_DIR / f"{sha}.{storage._EXT[mime]}"
        thumb_path = db.THUMBS_DIR / f"{sha}.webp"
        with storage.sha_lock(sha):
            with db.get_conn() as conn:
                # One row per content: an identical image is left for the user.
                if conn.execute("SELECT 1 FROM images WHERE sha256 = ?", (sha,)).fetchone():
                    duplicates += 1
                    continue
            if not path.is_file():
                partial = path.with_name(f".{path.name}.partial")
                partial.write_bytes(data)
                partial.replace(path)
            storage._save_thumb_atomic(thumb, thumb_path)
            with db.get_conn() as conn:
                conn.execute(
                    "UPDATE images SET sha256 = ?, mime = ?, width = ?, height = ?, "
                    "byte_size = ?, file_path = ?, thumb_path = ? WHERE id = ?",
                    (sha, mime, width, height, len(data), str(path), str(thumb_path), image_id),
                )
        refreshed += 1
    return {"refreshed": refreshed, "duplicates": duplicates}
