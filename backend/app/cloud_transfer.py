"""Local side of "copy to cloud": append-only upload of the open library.

The library is only ever read: a SQLite backup of ``app.db`` is taken through a
read-only connection and everything else comes from that snapshot and the
image files. The cloud (``routes/transfer.py``) keeps the correspondence
between local and cloud ids, so running again sends only what is new, and an
interrupted run simply starts over without re-sending originals that arrived.

Progress is kept next to ``cloud.json`` so it survives a restart of the app.
"""
from __future__ import annotations

import contextlib
import copy
import errno
import io
import hashlib
import json
import logging
import os
import queue
import re
import sqlite3
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import httpx
from PIL import Image, ImageOps

from . import cloud_libraries, db, remote, storage
from .schema_version import SCHEMA_VERSION

logger = logging.getLogger("imagen.cloud_transfer")

CONCURRENCY = 3
MAX_SKIPPED_LISTED = 200
MANIFEST_BATCH = 500
PREVIEW_BATCH = 2000
STAGE_BATCH = 500
MAX_BATCH_BYTES = 4 * 1024 * 1024  # the server takes 8 MB
ATTEMPTS = 3
RETRY_DELAY_S = 1.0
MAX_BLOB_BYTES = 50 * 1024 * 1024
MAX_THUMB_BYTES = 2 * 1024 * 1024
_CHUNK = 65536
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_EXTS = frozenset({"png", "jpg", "webp", "gif"})
_KINDS = (
    ("image", "images"),
    ("tag", "tags"),
    ("series", "series"),
    ("generation", "generations"),
    ("draft", "drafts"),
)


class UploadError(Exception):
    """A failure with a stable code for the UI. ``status`` is the HTTP status."""

    def __init__(self, code: str, status: int = 502, **extra) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.extra = extra

    def as_dict(self) -> dict:
        return {"code": self.code, **self.extra}


class _Cancelled(Exception):
    pass


class _BadFile(Exception):
    """One local original cannot be uploaded; the rest of the transfer goes on.

    The message is a reason code: missing, unreadable, too_large or refused.
    """


# --- snapshot ---------------------------------------------------------------

@dataclass
class _Snapshot:
    library_id: str
    # kind -> {local id: payload as the server stages it}
    rows: dict[str, dict[int, dict]]
    files: dict[str, Path]  # sha -> original
    # sha -> thumbnail to send instead of the (outdated) one in the library
    thumbs: dict[str, bytes] = field(default_factory=dict)
    marks: dict[tuple[int, int], dict] = field(default_factory=dict)

    def manifest(self) -> list[dict]:
        items = []
        for kind, _ in _KINDS:
            for source_id, row in self.rows[kind].items():
                item = {"kind": kind, "source_id": source_id, "fingerprint": row["fingerprint"]}
                if kind == "image":
                    item["sha256"], item["ext"] = row["sha256"], row["ext"]
                items.append(item)
        return items


def _config_dir() -> Path | None:
    raw = (os.environ.get("IMAGEN_CLOUD_PATH") or "").strip()
    return Path(raw).parent if raw else None


def _is_disk_full(exc: BaseException) -> bool:
    if isinstance(exc, OSError):
        return exc.errno in (errno.ENOSPC, errno.EDQUOT)
    return isinstance(exc, sqlite3.OperationalError) and "full" in str(exc)


def _backup_database(target: Path) -> None:
    """Copy the live database through a read-only connection."""
    source = sqlite3.connect(db.DB_PATH.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        dest = sqlite3.connect(target)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()


@contextlib.contextmanager
def _snapshot_file():
    """A temporary database copy outside the library, removed afterwards."""
    base = _config_dir()
    directory = base / "upload-tmp" if base else Path(tempfile.gettempdir())
    path: Path | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if base:  # leftovers of a killed app
            for stale in directory.glob("snapshot-*.db*"):
                with contextlib.suppress(OSError):
                    if time.time() - stale.stat().st_mtime > 3600:
                        stale.unlink()
        fd, name = tempfile.mkstemp(dir=directory, prefix="snapshot-", suffix=".db")
        os.close(fd)
        path = Path(name)
        _backup_database(path)
        yield path
    except (OSError, sqlite3.Error) as exc:
        if _is_disk_full(exc):
            raise UploadError("disk_full", 507) from exc
        raise
    finally:
        if path is not None:
            for suffix in ("", "-journal", "-wal", "-shm"):
                with contextlib.suppress(OSError):
                    Path(f"{path}{suffix}").unlink()


def _minute(created_at: str | None) -> str:
    """A record's time as far as editing it in the app preserves it."""
    if not created_at:
        return ""
    try:
        return db.canonical_timestamp(created_at)[:16]
    except ValueError:
        return created_at


def _grouped(conn: sqlite3.Connection, sql: str) -> dict[int, list]:
    out: dict[int, list] = {}
    for row in conn.execute(sql):
        values = tuple(row)
        out.setdefault(values[0], []).append(values[1:])
    return out


def _read_snapshot(path: Path) -> _Snapshot:
    """Load what can be uploaded. Running and legacy ``note`` rows stay local."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        library_id = conn.execute(
            "SELECT value FROM settings WHERE key = 'library_id'"
        ).fetchone()["value"]
        rows: dict[str, dict[int, dict]] = {kind: {} for kind, _ in _KINDS}
        files: dict[str, Path] = {}
        image_tags = _grouped(conn, "SELECT image_id, tag_id FROM image_tags")
        for r in conn.execute("SELECT * FROM images ORDER BY id"):
            row = dict(r)
            sha = row["sha256"] or ""
            file_name = Path(row.pop("file_path") or "").name
            row.pop("thumb_path", None)
            ext = Path(file_name).suffix.lstrip(".").lower().replace("jpeg", "jpg")
            if not _SHA_RE.fullmatch(sha) or ext not in _EXTS:
                logger.warning("image %s has no usable original; not uploaded", row["id"])
                continue
            files[sha] = db.IMAGES_DIR / file_name
            row["ext"] = ext
            row["fingerprint"] = f"{row['created_at']}|{sha}"
            row["tag_ids"] = [t[0] for t in image_tags.get(row["id"], [])]
            rows["image"][row["id"]] = row
        for r in conn.execute("SELECT * FROM tags ORDER BY id"):
            row = dict(r)
            row["fingerprint"] = row["created_at"] or f"tag:{row['name']}"
            rows["tag"][row["id"]] = row
        # Themes first, so a series' parent is always staged before it.
        for r in conn.execute("SELECT * FROM series ORDER BY kind != 'theme', id"):
            row = dict(r)
            row["fingerprint"] = f"{row['created_at']}|{row['kind']}"
            rows["series"][row["id"]] = row
        inputs = _grouped(
            conn,
            "SELECT generation_id, image_id, position FROM generation_inputs "
            "ORDER BY generation_id, position",
        )
        for r in conn.execute(
            "SELECT * FROM generations "
            "WHERE status IN ('success', 'blocked', 'error') ORDER BY id"
        ):
            row = dict(r)
            # client_task_id never changes; without one only the time identifies
            # a record, and the editor keeps it to the minute.
            task = row["client_task_id"]
            row["fingerprint"] = f"task:{task}" if task else f"at:{_minute(row['created_at'])}"
            row["inputs"] = inputs.get(row["id"], [])
            rows["generation"][row["id"]] = row
        attached = _grouped(
            conn,
            "SELECT draft_id, image_id, role, position FROM draft_images "
            "ORDER BY draft_id, role, position",
        )
        draft_tags = _grouped(conn, "SELECT draft_id, tag_id FROM draft_tags")
        for r in conn.execute("SELECT * FROM drafts ORDER BY id"):
            row = dict(r)
            row.pop("legacy_generation_id", None)
            row["fingerprint"] = row["created_at"]
            row["images"] = attached.get(row["id"], [])
            row["tag_ids"] = [t[0] for t in draft_tags.get(row["id"], [])]
            rows["draft"][row["id"]] = row
        marks = {
            (r["series_id"], r["image_id"]): dict(r)
            for r in conn.execute("SELECT series_id, image_id, kind, created_at FROM series_marks")
        }
    finally:
        conn.close()
    return _Snapshot(library_id=library_id, rows=rows, files=files, marks=marks)


def _file_size(path: Path) -> int | None:
    return None if _file_problem(path) else path.stat().st_size


def _file_problem(path: Path) -> str | None:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    if not path.is_file() or not size:
        return "unreadable"
    return "too_large" if size > MAX_BLOB_BYTES else None


def _skipped_files(snapshot: _Snapshot, bad: dict[int, str]) -> list[dict]:
    """Which images were left out and why, by name only."""
    return [
        {
            "id": i,
            "name": snapshot.rows["image"][i].get("filename") or f"#{i}",
            # The name in the library's images folder, to find it in Finder.
            "file": snapshot.files[snapshot.rows["image"][i]["sha256"]].name,
            "reason": reason,
        }
        for i, reason in sorted(bad.items())[:MAX_SKIPPED_LISTED]
    ]


def _select(snapshot: _Snapshot, new_ids: dict[str, set[int]], bad_images: set[int]) -> tuple[dict, dict]:
    """The rows to send, and how many are held back because an original is unusable.

    A record or draft that uses a held-back image waits too, so that it is
    never uploaded with that link silently missing.
    """
    send: dict[str, list] = {}
    for kind, name in _KINDS:
        send[name] = [row for i, row in snapshot.rows[kind].items() if i in new_ids[kind]]
    skipped = {"images": 0, "generations": 0, "drafts": 0}

    def hold(name: str, uses) -> None:
        kept = [row for row in send[name] if not uses(row) & bad_images]
        skipped[name] = len(send[name]) - len(kept)
        send[name] = kept

    hold("images", lambda row: {row["id"]})
    hold("generations", lambda row: {row["output_image_id"]} | {i for i, _ in row["inputs"]})
    hold("drafts", lambda row: {i for i, _, _ in row["images"]})
    send["marks"] = list(
        {
            key: snapshot.marks[key]
            for key in ((g["series_id"], g["output_image_id"]) for g in send["generations"])
            if key in snapshot.marks
        }.values()
    )
    return send, skipped


def _counts(send: dict) -> dict:
    return {name: len(send[name]) for _, name in _KINDS}


def _batches(items: list, size: int):
    """Split by count and by JSON size (prompts can be long)."""
    batch, used = [], 0
    for item in items:
        length = len(json.dumps(item))
        if batch and (len(batch) >= size or used + length > MAX_BATCH_BYTES):
            yield batch
            batch, used = [], 0
        batch.append(item)
        used += length
    if batch:
        yield batch


# --- cloud connection -------------------------------------------------------

@dataclass
class _Cloud:
    library_id: str
    name: str
    url: str
    client: httpx.Client


def _connect(library_id: str) -> _Cloud:
    entry = cloud_libraries.get_library(library_id)
    if entry is None:
        raise UploadError("library_not_found", 404)
    token = cloud_libraries.get_token(entry["id"])
    if not token:
        raise UploadError("cloud_token_invalid")
    try:
        url = cloud_libraries.normalize_cloud_url(entry["url"])
    except cloud_libraries.InvalidCloudUrl as exc:
        raise UploadError("cloud_unreachable") from exc
    check = cloud_libraries.check_cloud_connection(url, token)
    status = check["status"]
    if status == "unauthorized":
        raise UploadError("cloud_token_invalid")
    if status in ("app_too_old", "server_too_old"):
        raise UploadError(
            "cloud_version_mismatch", 409,
            update_side="local" if status == "app_too_old" else "cloud",
        )
    if status != "ok":
        raise UploadError("cloud_unreachable")
    if check["library_id"] != entry["id"]:
        raise UploadError("cloud_library_mismatch", 409)
    client = httpx.Client(
        base_url=f"{url}/api/transfer",
        headers={"Authorization": f"Bearer {token}"},
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(30.0, read=600.0, write=600.0),
    )
    return _Cloud(entry["id"], check["library_name"] or entry["name"], url, client)


def _source(library_id: str) -> dict:
    """How the cloud knows this library: its id, plus names to show. No path."""
    return {
        "source_library_id": library_id,
        "source_library_name": db.DATA_DIR.resolve().name[:255],
        "source_host_name": remote.host_name()[:255],
    }


def _response_error(res: httpx.Response) -> UploadError:
    try:
        body = res.json()
    except ValueError:
        body = {}
    detail = body.get("detail") if isinstance(body, dict) else None
    if res.status_code in (401, 403):
        return UploadError("cloud_token_invalid")
    if detail == "library_bound":
        return UploadError("library_bound", 409, binding=body.get("binding"))
    if detail == "schema_version_mismatch":
        return UploadError("schema_version_mismatch", 409, update_side=body.get("update_side"))
    if res.status_code == 429:
        return UploadError("cloud_busy", 429)
    if res.status_code == 413:
        return UploadError("upload_too_large", 413)
    if detail == "transfer_not_found":
        return UploadError("transfer_expired")
    if res.status_code == 404:  # a server without the transfer API
        return UploadError("cloud_version_mismatch", 409, update_side="cloud")
    if res.status_code == 507:
        return UploadError("cloud_disk_full", 507)
    if detail == "storage_unavailable":
        return UploadError("storage_unavailable", 503)
    return UploadError("upload_failed", http_status=res.status_code)


def _call(client: httpx.Client, path: str, body: dict | None = None) -> dict:
    """POST to the transfer API, retrying only what can be repeated safely."""
    error = UploadError("cloud_unreachable")
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(RETRY_DELAY_S * attempt)
        try:
            res = client.post(path, json=body)
        except httpx.TransportError:
            error = UploadError("cloud_unreachable")
        else:
            if res.status_code == 200:
                return res.json()
            error = _response_error(res)
            if res.status_code not in (502, 503, 504):
                break
        # A repeated stage would append its rows twice, and a repeated begin
        # would open a second session: give up and let the user run it again.
        if path.endswith(("/stage", "/begin")):
            break
    raise error


# --- the job ----------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _idle_status() -> dict:
    return {
        "state": "idle",
        "phase": None,
        "library_id": None,
        "library_name": None,
        "counts": None,
        "files_total": 0,
        "files_done": 0,
        "bytes_total": 0,
        "bytes_done": 0,
        "skipped": {"images": 0, "generations": 0, "drafts": 0},
        "skipped_files": [],
        "error": None,
        "started_at": None,
        "finished_at": None,
    }


_lock = threading.RLock()
_status: dict | None = None  # the job of this process
_status_key: str | None = None  # the local library it belongs to
_thread: threading.Thread | None = None
_starting = False
_cancel = threading.Event()
_last_saved = 0.0


def _progress_path() -> Path | None:
    base = _config_dir()
    return base / "cloud_upload.json" if base else None


def _load_saved(section: str = "libraries") -> dict:
    """``libraries``: last status per local library; ``uploaded``: last success per target."""
    path = _progress_path()
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data[section] if isinstance(data.get(section), dict) else {}
    except (OSError, ValueError, KeyError, AttributeError):
        return {}


def _save(force: bool = False) -> None:
    """Persist the current status (best effort, at most once a second)."""
    global _last_saved
    path = _progress_path()
    with _lock:
        if path is None or _status is None:
            return
        if not force and time.monotonic() - _last_saved < 1.0:
            return
        _last_saved = time.monotonic()
        libraries = _load_saved()
        libraries[_status_key] = _status
        uploaded = _load_saved("uploaded")
        if _status["state"] == "done":
            targets = uploaded.setdefault(_status_key, {})
            targets[_status["library_id"]] = _status["finished_at"]
        try:
            cloud_libraries._atomic_write_json(
                path, {"version": 1, "libraries": libraries, "uploaded": uploaded}
            )
        except OSError as exc:
            logger.warning("could not save upload progress: %s", type(exc).__name__)


def _update(force: bool = True, **changes) -> None:
    with _lock:
        _status.update(changes)
        _save(force)


def _running() -> bool:
    return _starting or (_thread is not None and _thread.is_alive())


def status() -> dict:
    """The upload of the open library: live, or what the last run left behind."""
    key = db.library_key()
    with _lock:
        if _status is not None and _status_key == key:
            return copy.deepcopy(_status)
        saved = _load_saved().get(key)
    if not isinstance(saved, dict):
        return _idle_status()
    result = {**_idle_status(), **saved}
    if result["state"] == "running":  # the process that ran it is gone
        result.update(state="interrupted", phase=None)
    return result


def preview(library_id: str) -> dict:
    """Count what a run would add to ``library_id`` without changing anything."""
    cloud = _connect(library_id)
    with cloud.client:
        with _snapshot_file() as path:
            snapshot = _read_snapshot(path)
        new_ids: dict[str, set[int]] = {kind: set() for kind, _ in _KINDS}
        items = snapshot.manifest()
        source = _source(snapshot.library_id)
        for batch in list(_batches(items, PREVIEW_BATCH)) or [[]]:
            res = _call(cloud.client, "/preview", {
                "schema_version": SCHEMA_VERSION,
                **source,
                "items": batch,
            })
            for kind, ids in res["new_ids"].items():
                new_ids[kind].update(ids)
    bad = {
        i: problem
        for i in new_ids["image"]
        if (problem := _file_problem(snapshot.files[snapshot.rows["image"][i]["sha256"]]))
    }
    send, skipped = _select(snapshot, new_ids, set(bad))
    counts = _counts(send)
    since = _load_saved("uploaded").get(db.library_key(), {}).get(cloud.library_id)
    return {
        "library_id": cloud.library_id,
        "library_name": cloud.name,
        # Nothing of this library has reached the target yet.
        "first": all(len(new_ids[kind]) == len(snapshot.rows[kind]) for kind, _ in _KINDS),
        "since": since,
        "counts": counts,
        "bytes": sum(
            _file_size(snapshot.files[row["sha256"]]) or 0 for row in send["images"]
        ),
        "up_to_date": not any(counts.values()),
        "skipped": skipped,
        "skipped_files": _skipped_files(snapshot, bad),
        "binding": res.get("binding"),
        "single_source": res.get("single_source", True),
        "mismatch": res.get("mismatch", False),
    }


def rebind(library_id: str) -> dict:
    """Have the cloud library take uploads from the open library from now on."""
    with _lock:
        if _running():
            raise UploadError("upload_running", 409)
    cloud = _connect(library_id)
    with cloud.client:
        return _call(cloud.client, "/rebind", _source(db.get_library_id()))


def uploading() -> bool:
    """Whether closing this library now would interrupt an upload."""
    with _lock:
        return _running()


def start(library_id: str) -> dict:
    """Check the target, then upload in the background."""
    global _thread, _starting, _status, _status_key
    with _lock:
        if _running():
            raise UploadError("upload_running", 409)
        _starting = True
    try:
        cloud = _connect(library_id)
        with _lock:
            _cancel.clear()
            _status_key = db.library_key()
            _status = {
                **_idle_status(),
                "state": "running",
                "phase": "preparing",
                "library_id": cloud.library_id,
                "library_name": cloud.name,
                "started_at": _now(),
            }
            _save(force=True)
            result = copy.deepcopy(_status)
            # Daemon threads: quitting the app must not wait for an upload.
            _thread = threading.Thread(target=_run, args=(cloud,), name="cloud-upload", daemon=True)
            _thread.start()
    finally:
        _starting = False
    return result


def cancel() -> dict:
    with _lock:
        if _status is not None and _status["state"] == "running":
            if _status["phase"] == "committing":
                raise UploadError("upload_committing", 409)
            _cancel.set()
    return status()


def _run(cloud: _Cloud) -> None:
    session: str | None = None
    try:
        with cloud.client:
            try:
                with _snapshot_file() as path:
                    snapshot = _read_snapshot(path)
                session, new_ids, missing = _begin(cloud.client, snapshot)
                _adopt_changed(cloud.client, session, snapshot, new_ids, missing)
                _transfer(cloud.client, session, snapshot, new_ids, missing)
            except BaseException:
                if session is not None:
                    with contextlib.suppress(Exception):
                        cloud.client.post(f"/{session}/cancel", timeout=10.0)
                raise
    except _Cancelled:
        _update(state="cancelled", phase=None, finished_at=_now())
    except UploadError as exc:
        logger.warning("cloud upload failed: %s", exc.code)
        _update(state="error", phase=None, error=exc.as_dict(), finished_at=_now())
    except Exception as exc:  # noqa: BLE001 - the UI needs a final state
        logger.exception("cloud upload failed: %s", type(exc).__name__)
        code = "disk_full" if _is_disk_full(exc) else "upload_failed"
        _update(state="error", phase=None, error={"code": code}, finished_at=_now())


def _check_cancel() -> None:
    if _cancel.is_set():
        raise _Cancelled


def _begin(client: httpx.Client, snapshot: _Snapshot):
    items = snapshot.manifest()
    batches = list(_batches(items, MANIFEST_BATCH)) or [[]]
    new_ids: dict[str, set[int]] = {kind: set() for kind, _ in _KINDS}
    missing: dict[str, str] = {}
    session = None
    source = _source(snapshot.library_id)
    for batch in batches:
        _check_cancel()
        if session is None:
            res = _call(client, "/begin", {
                "schema_version": SCHEMA_VERSION,
                **source,
                "items": batch,
            })
            session = res["transfer_id"]
        else:
            res = _call(client, f"/{session}/manifest", {"items": batch})
        for kind, ids in res["new_ids"].items():
            new_ids[kind].update(ids)
        missing.update({b["sha256"]: b["ext"] for b in res["missing_blobs"]})
    return session, new_ids, missing


def _adopt_changed(client, session: str, snapshot: _Snapshot, new_ids, missing) -> None:
    """Send originals edited after they were stored as what they are now.

    Rotating an image in Quick Look, for one, rewrites the file, so its bytes no
    longer match the recorded hash, size and thumbnail. The local library is
    left as it is; only what goes to the cloud is described again.
    """
    changed = []
    for source_id in sorted(new_ids["image"]):
        _check_cancel()
        row = snapshot.rows["image"][source_id]
        recorded = row["sha256"]
        path = snapshot.files[recorded]
        current = _describe_if_changed(path, recorded)
        if current is None:
            continue
        sha, size, width, height, thumb = current
        row.update(sha256=sha, byte_size=size, width=width, height=height)
        snapshot.files[sha] = path
        snapshot.thumbs[sha] = thumb
        missing.pop(recorded, None)
        # Same fingerprint as before, so the next run knows it was sent.
        changed.append({
            "kind": "image", "source_id": source_id,
            "fingerprint": row["fingerprint"], "sha256": sha, "ext": row["ext"],
        })
    for batch in _batches(changed, MANIFEST_BATCH):
        res = _call(client, f"/{session}/manifest", {"items": batch})
        missing.update({b["sha256"]: b["ext"] for b in res["missing_blobs"]})


def _describe_if_changed(path: Path, recorded: str):
    """(sha, size, width, height, thumbnail) if the file is a changed, sound image."""
    if _file_problem(path):
        return None
    try:
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if sha == recorded:
            return None
        with Image.open(io.BytesIO(data), formats=storage._FORMATS) as img:
            img.load()  # a truncated file is damage, not an edit
            upright = ImageOps.exif_transpose(img)
            width, height = upright.size
            buf = io.BytesIO()
            storage._make_thumb(upright).save(buf, "WEBP")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None  # left as it was: the server refuses it and it gets listed
    return sha, len(data), width, height, buf.getvalue()


def _transfer(client, session: str, snapshot: _Snapshot, new_ids, missing) -> None:
    bad_shas = _upload(client, session, snapshot, missing)
    by_sha = {row["sha256"]: i for i, row in snapshot.rows["image"].items()}
    bad = {by_sha[sha]: reason for sha, reason in bad_shas.items()}
    send, skipped = _select(snapshot, new_ids, set(bad))
    counts = _counts(send)
    _update(counts=counts, skipped=skipped, skipped_files=_skipped_files(snapshot, bad))
    if not any(counts.values()):
        _check_cancel()
        _call(client, f"/{session}/cancel")
        _update(state="done", phase=None, finished_at=_now())
        return

    for name in ("images", "tags", "series", "generations", "drafts", "marks"):
        for batch in _batches(send[name], STAGE_BATCH):
            _check_cancel()
            _call(client, f"/{session}/stage", {name: batch})

    with _lock:
        _check_cancel()
        _update(phase="committing")
    result = _commit(client, session, snapshot)
    _update(
        state="done",
        phase=None,
        counts={name: result[name] for _, name in _KINDS},
        finished_at=_now(),
    )


def _commit(client: httpx.Client, session: str, snapshot: _Snapshot) -> dict:
    for _ in range(2):
        try:
            res = client.post(f"/{session}/commit")
        except httpx.TransportError as exc:
            raise UploadError("cloud_unreachable") from exc
        if res.status_code == 200:
            return res.json()
        body = res.json() if res.status_code == 409 else {}
        if body.get("detail") != "missing_blobs":
            raise _response_error(res)
        # An original the cloud had queued for deletion is gone: send it again.
        exts = {row["sha256"]: row["ext"] for row in snapshot.rows["image"].values()}
        if _upload(client, session, snapshot, {s: exts[s] for s in body["missing_blobs"]}):
            break
        _update(phase="committing")
    raise UploadError("upload_failed")


def _upload(client, session: str, snapshot: _Snapshot, missing: dict[str, str]) -> dict[str, str]:
    """Send the missing originals; return why each unsent hash could not be sent."""
    pending: queue.SimpleQueue = queue.SimpleQueue()
    total = 0
    for sha, ext in missing.items():
        pending.put((sha, ext))
        total += _file_size(snapshot.files[sha]) or 0
    _update(phase="uploading", files_total=len(missing), files_done=0,
            bytes_total=total, bytes_done=0)
    bad: dict[str, str] = {}
    errors: list[BaseException] = []
    stop = threading.Event()

    def worker() -> None:
        while not stop.is_set():
            try:
                sha, ext = pending.get_nowait()
            except queue.Empty:
                return
            path = snapshot.files[sha]
            try:
                _check_cancel()
                _put_blob(client, session, sha, ext, path, stop)
                _put_thumb(client, session, sha, snapshot.thumbs.get(sha))
            except _BadFile as exc:
                logger.warning("original %s not uploaded: %s", sha[:12], exc)
                bad[sha] = str(exc)
            except BaseException as exc:  # noqa: BLE001 - re-raised by the caller
                errors.append(exc)
                stop.set()
                return
            with _lock:
                _status["files_done"] += 1
                _save()

    workers = [threading.Thread(target=worker, daemon=True) for _ in range(CONCURRENCY)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join()
    _check_cancel()
    if errors:
        raise errors[0]
    _save(force=True)
    return bad


def _put_blob(client, session: str, sha: str, ext: str, path: Path, stop) -> None:
    error = UploadError("cloud_unreachable")
    for attempt in range(ATTEMPTS):
        if attempt and stop.wait(RETRY_DELAY_S * attempt):
            break
        problem = _file_problem(path)
        if problem:
            raise _BadFile(problem)
        size = path.stat().st_size
        sent = [0]

        def body():
            try:
                with path.open("rb") as fh:
                    while chunk := fh.read(_CHUNK):
                        _check_cancel()
                        sent[0] += len(chunk)
                        with _lock:
                            _status["bytes_done"] += len(chunk)
                        yield chunk
            except OSError as exc:
                raise _BadFile("unreadable") from exc

        try:
            res = client.put(
                f"/{session}/blob/{sha}",
                params={"ext": ext},
                content=body(),
                headers={"Content-Length": str(size)},
            )
        except httpx.TransportError:
            error = UploadError("cloud_unreachable")
        else:
            if res.status_code == 200:
                return
            if res.status_code in (400, 413):  # wrong hash, not an image, too large
                raise _BadFile("refused")
            error = _response_error(res)
            if res.status_code == 507 or (res.status_code < 500 and res.status_code != 429):
                raise error
        with _lock:
            _status["bytes_done"] -= sent[0]
    raise error


def _put_thumb(client, session: str, sha: str, fresh: bytes | None = None) -> None:
    """Send the local thumbnail so the server need not decode the original."""
    if fresh is not None:
        with contextlib.suppress(httpx.TransportError):
            client.put(f"/{session}/thumb/{sha}", content=fresh)
        return
    path = db.THUMBS_DIR / f"{sha}.webp"
    try:
        if path.stat().st_size > MAX_THUMB_BYTES:
            return
        with Image.open(path, formats=("WEBP",)) as img:
            if max(img.size) > storage.THUMB_MAX:
                return
        client.put(f"/{session}/thumb/{sha}", content=path.read_bytes())
    except (OSError, ValueError, httpx.TransportError):
        pass  # optional: the cloud rebuilds a missing thumbnail on demand
