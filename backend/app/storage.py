"""Image file persistence: sha256 dedup, thumbnails, DB rows."""
import contextlib
import hashlib
import io
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

from PIL import Image, UnidentifiedImageError

from . import blobstore, db

THUMB_MAX = 384  # longest edge of thumbnail in px

# Map common mime types to file extensions for stored originals.
_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
_FORMATS = ("PNG", "JPEG", "WEBP", "GIF")

_sha_locks_guard = threading.Lock()
_sha_locks: dict[str, list] = {}  # sha256 -> [threading.Lock(), refcount]
_thumb_rebuild_lock = threading.Lock()
# Shared across thumbnail decode/rebuild (storage.py) and local PNG->JPEG
# transcoding (providers/gemini_api.py) to bound peak Pillow RAM on small
# containers.
IMAGE_DECODE_LOCK = threading.Lock()


def _is_cloud_mode() -> bool:
    return os.environ.get("IMAGEN_MODE") == "cloud"


def blob_key_for(file_path_or_name: str | Path) -> str:
    """Return the BlobStore key ``images/<sha>.<ext>`` for a path or filename."""
    return f"images/{Path(file_path_or_name).name}"


@contextlib.contextmanager
def sha_lock(sha256: str) -> Iterator[None]:
    """In-process per-sha256 mutex with ref-counted cleanup."""
    with _sha_locks_guard:
        entry = _sha_locks.get(sha256)
        if entry is None:
            entry = [threading.Lock(), 0]
            _sha_locks[sha256] = entry
        entry[1] += 1
    lock = entry[0]
    try:
        with lock:
            yield
    finally:
        with _sha_locks_guard:
            entry[1] -= 1
            if entry[1] == 0 and _sha_locks.get(sha256) is entry:
                _sha_locks.pop(sha256, None)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _row_to_dict(row) -> dict:
    return {k: row[k] for k in row.keys()}


# Local filesystem locations are backend-only. They are still needed inside the
# app (file serving, purge, backups), but every API response must use
# ``public_image`` so a library path never reaches a browser — including the
# owner's. The frontend builds URLs from an image id.
_PRIVATE_IMAGE_COLUMNS = ("file_path", "thumb_path")


def public_image(row) -> dict:
    """Return an image row without local filesystem paths, for API responses."""
    data = _row_to_dict(row) if hasattr(row, "keys") else dict(row)
    for column in _PRIVATE_IMAGE_COLUMNS:
        data.pop(column, None)
    return data


def public_images(rows) -> list[dict]:
    return [public_image(row) for row in rows]


def get_image(conn, image_id: int) -> Optional[dict]:
    row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
    return _row_to_dict(row) if row else None


def file_on_disk(row, thumb: bool = False) -> Path:
    """On-disk path for an image's original (or thumbnail), resolved by basename
    within the *current* data dir.

    The DB may hold absolute paths from another host/mount (the data dir gets
    moved or bind-mounted into a container at a different prefix), so we never
    trust the stored prefix — only the ``<sha>.<ext>`` filename, which is stable.
    """
    base = db.THUMBS_DIR if thumb else db.IMAGES_DIR
    col = "thumb_path" if thumb else "file_path"
    return base / Path(row[col]).name


def _save_thumb_atomic(thumb: Image.Image, thumb_path: Path) -> None:
    """Write a WebP thumbnail atomically via a temporary file and os.replace."""
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=thumb_path.parent, prefix=".thumb-", suffix=".webp.tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            thumb.save(fh, format="WEBP", quality=82)
            fh.flush()
        os.replace(tmp_path, thumb_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _cancel_pending_delete(conn, sha256: str) -> None:
    """Remove any delayed-delete entry for ``sha256`` if the table exists."""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pending_object_deletes'"
    ).fetchone():
        conn.execute("DELETE FROM pending_object_deletes WHERE sha256 = ?", (sha256,))


def ensure_thumbnail(sha256: str, file_path: str) -> Path:
    """Return the local thumbnail path, rebuilding it from BlobStore if missing.

    Uses a global rebuild lock plus double-check so at most one thumbnail
    rebuild runs at a time and concurrent requests for the same missing
    thumbnail only fetch the original blob once.
    """
    thumb_path = db.THUMBS_DIR / f"{sha256}.webp"
    if thumb_path.is_file():
        return thumb_path

    with _thumb_rebuild_lock:
        if thumb_path.is_file():
            return thumb_path
        key = blob_key_for(file_path)
        with blobstore.get_blob_store().open(key) as reader:
            raw = reader.read()
        try:
            with IMAGE_DECODE_LOCK:
                with Image.open(io.BytesIO(raw), formats=_FORMATS) as img:
                    thumb = _make_thumb(img)
                    _save_thumb_atomic(thumb, thumb_path)
        except (UnidentifiedImageError, OSError) as exc:
            raise ValueError("Unsupported or corrupt image file") from exc
        return thumb_path


def store_image(
    data: bytes,
    filename: str,
    mime: str,
    source: str,
    *,
    post_insert: Callable[[object, dict], None] | None = None,
) -> dict:
    """Persist image bytes (dedup by sha256) and return the images row as a dict.

    Runs in three phases so network blob I/O never holds a SQLite write lock:
    1. Decode image (format allowlist) and generate local WebP thumbnail.
    2. Under ``sha_lock(sha)`` and without any SQLite connection, ensure the
       original exists in ``BlobStore`` (calling ``put`` if needed).
    3. Under ``sha_lock(sha)``, open a SQLite transaction to insert, dedup, or
       restore the ``images`` row (plus optional ``post_insert`` hook).
    """
    sha = hashlib.sha256(data).hexdigest()

    # Phase 1: Decode dimensions + mime, validate stream, build thumbnail.
    # For JPEG, Pillow's thumbnail() uses draft() to decode at reduced scale.
    # Only the formats we store are tried (no EPS/Ghostscript).
    thumb_path = db.THUMBS_DIR / f"{sha}.webp"
    try:
        with IMAGE_DECODE_LOCK:
            with Image.open(io.BytesIO(data), formats=_FORMATS) as img:
                width, height = img.size
                if img.format:
                    mime = Image.MIME.get(img.format, mime)
                thumb = _make_thumb(img)
                if not thumb_path.is_file():
                    _save_thumb_atomic(thumb, thumb_path)
    except (UnidentifiedImageError, OSError):
        raise ValueError("Unsupported or corrupt image file")

    ext = _EXT.get(mime, "png")
    blob_key = blob_key_for(f"{sha}.{ext}")
    cloud = _is_cloud_mode()
    file_path_val = blob_key if cloud else str(db.IMAGES_DIR / f"{sha}.{ext}")
    thumb_path_val = f"thumbs/{sha}.webp" if cloud else str(thumb_path)

    # Phase 2 & 3: Serialized per sha256; put runs outside any SQLite txn.
    with sha_lock(sha):
        store = blobstore.get_blob_store()
        if not store.exists(blob_key):
            store.put(blob_key, data, len(data), mime)

        with db.get_conn() as conn:
            existing = conn.execute(
                "SELECT * FROM images WHERE sha256 = ?", (sha,)
            ).fetchone()
            if existing:
                # Re-adding an image that's sitting in the recycle bin restores it.
                if existing["deleted_at"] is not None:
                    conn.execute(
                        "UPDATE images SET deleted_at = NULL WHERE id = ?",
                        (existing["id"],),
                    )
                    if cloud:
                        _cancel_pending_delete(conn, sha)
                    conn.commit()
                    return get_image(conn, existing["id"])
                return _row_to_dict(existing)

            cur = conn.execute(
                """INSERT INTO images
                   (sha256, filename, mime, width, height, byte_size, source,
                    file_path, thumb_path, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    sha,
                    filename,
                    mime,
                    width,
                    height,
                    len(data),
                    source,
                    file_path_val,
                    thumb_path_val,
                    _now(),
                ),
            )
            if cloud:
                _cancel_pending_delete(conn, sha)
            row = get_image(conn, cur.lastrowid)
            if post_insert is not None and row is not None:
                post_insert(conn, row)
                row = get_image(conn, row["id"])
            conn.commit()
            return row


def _make_thumb(img: Image.Image) -> Image.Image:
    """Downscale in place (no full-size copy) and return an RGB/RGBA image."""
    img.thumbnail((THUMB_MAX, THUMB_MAX))
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA")
    return img
