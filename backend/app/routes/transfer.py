"""Cloud-side incremental transfer & lossless export API (cloud mode only).

Mounted exclusively when IMAGEN_MODE=cloud, for passkey sessions and access
tokens. Implements append-only merging with
``upload_refs(source_library_id, kind, source_id, fingerprint, target_id, uploaded_at)``
so repeated runs upload only new local items and never overwrite cloud edits or
resurrect permanently deleted items. The local side is ``app.cloud_transfer``.

Flow: ``preview`` (which items are new) or ``begin`` + ``manifest`` (also which
originals are missing) -> ``blob`` / ``thumb`` uploads -> ``stage`` ->
``commit`` (one transaction) or ``cancel``. Sessions live in memory: after a
restart the client just begins again, and originals that already reached the
bucket are not asked for a second time.
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from PIL import Image, UnidentifiedImageError
from pydantic import BaseModel, Field

from .. import db, imported, storage, upload_binding
from ..blobstore import BlobUnavailable, get_blob_store
from ..cloud_gate import require_cloud_auth
from ..db import get_conn, get_library_id, get_library_name, now_timestamp
from ..schema_version import SCHEMA_VERSION
from ..series_order import renumber_if_tight

logger = logging.getLogger("imagen.transfer")


def _require_token_or_passkey(request: Request) -> dict:
    auth = require_cloud_auth(request)
    if auth.get("type") not in ("token", "passkey"):
        raise HTTPException(status_code=403, detail="passkey_required")
    return auth


class _LimitedRoute(APIRoute):
    """Bounds JSON bodies before they are parsed (originals stream separately)."""

    def get_route_handler(self):
        handler = super().get_route_handler()
        has_body = self.body_field is not None

        async def limited(request: Request):
            if has_body:
                too_large = JSONResponse({"detail": "request_too_large"}, status_code=413)
                declared = request.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > _MAX_JSON_BYTES:
                    return too_large
                body = bytearray()
                async for chunk in request.stream():
                    body += chunk
                    if len(body) > _MAX_JSON_BYTES:
                        return too_large
                request._body = bytes(body)
            try:
                return await handler(request)
            except RequestValidationError:
                # The default handler echoes the input, which may not be JSON (Infinity).
                return JSONResponse({"detail": "invalid_request"}, status_code=422)

        return limited


router = APIRouter(
    route_class=_LimitedRoute,
    prefix="/api/transfer",
    tags=["transfer"],
    dependencies=[Depends(_require_token_or_passkey)],
)

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TRANSFER_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")
_ALLOWED_EXTS = frozenset({"png", "jpg", "webp", "gif"})
_EXT_TO_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}
_MIME_TO_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}
# Pillow reports multi-picture JPEGs (phone photos) as MPO, and local libraries
# keep that mime on the row.
_STORABLE_MIMES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif", "image/mpo"})
_HEAD_WORKERS = 8
_MAX_BLOB_BYTES = 50 * 1024 * 1024
_MAX_THUMB_BYTES = 2 * 1024 * 1024
_MAX_PIXELS = 50_000_000
_CHUNK_SIZE = 65536
_SESSION_TTL_S = 2 * 3600.0
_PENDING_DELETE_DAYS = 14
# The cloud container is small: bound what a transfer can hold in memory and on disk.
_MAX_JSON_BYTES = 8 * 1024 * 1024
_MAX_SESSIONS = 4
_MAX_STAGED_BYTES = 128 * 1024 * 1024  # one session
_MAX_STAGED_TOTAL_BYTES = 256 * 1024 * 1024  # all sessions
_MAX_SESSION_UPLOADS = 4  # blobs in flight, each up to 50 MB of temporary disk
_MAX_TOTAL_UPLOADS = 6
_MAX_SERIES_POS = 1e15  # midpoints of larger values could overflow to infinity
_MAX_MANIFEST_ITEMS = 500_000  # one session


# --- Pydantic models --------------------------------------------------------

Kind = Literal["image", "generation", "draft", "tag", "series"]


class ManifestItem(BaseModel):
    kind: Kind
    source_id: int
    fingerprint: str = Field(min_length=1, max_length=512)
    sha256: str | None = None
    ext: str | None = None


class SourceBody(BaseModel):
    """The local library that is uploading. The names are for display only."""

    source_library_id: str = Field(min_length=1, max_length=128)
    source_library_name: str = Field(default="", max_length=255)
    source_host_name: str = Field(default="", max_length=255)


class TransferCheckBody(SourceBody):
    schema_version: int
    items: list[ManifestItem] = Field(default_factory=list)


class TransferManifestBody(BaseModel):
    items: list[ManifestItem] = Field(default_factory=list)


class StageImage(BaseModel):
    id: int
    fingerprint: str = Field(min_length=1, max_length=512)
    sha256: str
    filename: str | None = None
    mime: str | None = None
    width: int | None = None
    height: int | None = None
    byte_size: int | None = None
    source: str | None = "upload"
    ext: str | None = None
    starred: int | None = 0
    note: str | None = None
    created_at: str | None = None
    deleted_at: str | None = None
    tag_ids: list[int] = Field(default_factory=list)


class StageTag(BaseModel):
    id: int
    fingerprint: str = Field(min_length=1, max_length=512)
    name: str | None = None
    color: str | None = None
    cover_image_id: int | None = None
    created_at: str | None = None


class StageMark(BaseModel):
    series_id: int
    image_id: int
    kind: Literal["pick", "reject"]
    created_at: str | None = None


class StageSeries(BaseModel):
    id: int
    fingerprint: str = Field(min_length=1, max_length=512)
    kind: Literal["theme", "series"]
    parent_id: int | None = None
    name: str | None = None
    color: str | None = None
    best_image_id: int | None = None
    archived: int | None = 0
    created_at: str | None = None
    updated_at: str | None = None


class StageGeneration(BaseModel):
    id: int
    fingerprint: str = Field(min_length=1, max_length=512)
    prompt: str | None = None
    model: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    status: Literal["success", "blocked", "error"]
    error_message: str | None = None
    raw_finish: str | None = None
    output_image_id: int | None = None
    created_at: str | None = None
    source: str | None = "vertex"
    client_task_id: str | None = None
    marker_color: str | None = None
    provider: str | None = "vertex"
    duration_ms: int | None = None
    attempts: int | None = None
    series_id: int | None = None
    series_pos: float | None = Field(
        default=None, ge=-_MAX_SERIES_POS, le=_MAX_SERIES_POS, allow_inf_nan=False
    )
    inputs: list[tuple[int, int | None]] = Field(default_factory=list)  # (image id, position)


class StageDraft(BaseModel):
    id: int
    fingerprint: str = Field(min_length=1, max_length=512)
    prompt: str | None = ""
    model: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    output_format: str | None = "image/jpeg"
    skip_if_preceding_succeeds: int | None = 0
    pinned: int | None = 0
    created_at: str | None = None
    updated_at: str | None = None
    provider: str | None = "vertex"
    series_id: int | None = None
    images: list[tuple[int, Literal["input", "output"], int]] = Field(default_factory=list)
    tag_ids: list[int] = Field(default_factory=list)


class StageBatchBody(BaseModel):
    images: list[StageImage] = Field(default_factory=list)
    tags: list[StageTag] = Field(default_factory=list)
    series: list[StageSeries] = Field(default_factory=list)
    generations: list[StageGeneration] = Field(default_factory=list)
    drafts: list[StageDraft] = Field(default_factory=list)
    marks: list[StageMark] = Field(default_factory=list)


# --- Transfer session state -------------------------------------------------

@dataclass
class _TransferSession:
    transfer_id: str
    source_library_id: str
    staging_dir: Path
    created_at: float
    last_active: float
    source_library_name: str = ""
    source_host_name: str = ""
    # (kind, source id) -> fingerprint, from the manifest: which of several
    # uploaded versions of a source id this run's references point at.
    manifest: dict[tuple[str, int], str] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)
    uploaded_blobs: dict[str, tuple[str, int]] = field(default_factory=dict)  # sha -> (ext, size)
    new_objects: set[str] = field(default_factory=set)  # objects this session put
    staged_bytes: int = 0
    uploading: int = 0  # event loop only
    closed: bool = False


_sessions_lock = threading.Lock()
_sessions: dict[str, _TransferSession] = {}
_total_uploading = 0  # event loop only


def _cleanup_staging_dir(path: Path) -> None:
    if not path.exists():
        return
    for entry in path.iterdir():
        with contextlib.suppress(OSError):
            if entry.is_file():
                entry.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        path.rmdir()


def _enqueue_unreferenced_blobs(blobs: dict[str, tuple[str, int]]) -> None:
    if not blobs:
        return
    delete_after = (
        datetime.now(timezone.utc) + timedelta(days=_PENDING_DELETE_DAYS)
    ).isoformat(timespec="microseconds")
    for sha, (ext, byte_size) in blobs.items():
        with storage.sha_lock(sha):
            with get_conn() as conn:
                if conn.execute("SELECT 1 FROM images WHERE sha256 = ?", (sha,)).fetchone():
                    continue
                conn.execute(
                    """INSERT INTO pending_object_deletes (sha256, ext, byte_size, delete_after)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(sha256) DO UPDATE SET
                           ext = excluded.ext,
                           byte_size = excluded.byte_size,
                           delete_after = excluded.delete_after""",
                    (sha, ext, int(byte_size), delete_after),
                )


def _prune_expired_sessions() -> None:
    now = time.monotonic()
    expired: list[_TransferSession] = []
    with _sessions_lock:
        for tid in list(_sessions.keys()):
            sess = _sessions[tid]
            if now - sess.last_active > _SESSION_TTL_S:
                expired.append(_sessions.pop(tid))
    for sess in expired:
        _close_session(sess)


def _close_session(sess: _TransferSession) -> None:
    """Discard an abandoned session that was already removed from ``_sessions``."""
    with sess.lock:
        if not sess.closed:
            sess.closed = True
            with contextlib.suppress(Exception):
                _enqueue_unreferenced_blobs(sess.uploaded_blobs)
            _cleanup_staging_dir(sess.staging_dir)


def purge_staging() -> None:
    """Remove staging left by an earlier process (called at start-up)."""
    with _sessions_lock:
        _sweep_orphan_staging()


def _get_session(transfer_id: str) -> _TransferSession:
    if not _TRANSFER_ID_RE.fullmatch(transfer_id):
        raise HTTPException(status_code=404, detail="transfer_not_found")
    _prune_expired_sessions()
    with _sessions_lock:
        sess = _sessions.get(transfer_id)
    if sess is None or sess.closed:
        raise HTTPException(status_code=404, detail="transfer_not_found")
    sess.last_active = time.monotonic()
    return sess


def clear_all_sessions() -> None:
    """Clear in-memory transfer sessions (test helper)."""
    with _sessions_lock:
        sessions = list(_sessions.values())
        _sessions.clear()
    for sess in sessions:
        with sess.lock:
            sess.closed = True
            _cleanup_staging_dir(sess.staging_dir)


# --- Validation & manifest evaluation ---------------------------------------

def _schema_mismatch_response(client_version: int) -> JSONResponse:
    update_side = "local" if client_version < SCHEMA_VERSION else "cloud"
    return JSONResponse(
        {
            "detail": "schema_version_mismatch",
            "client_schema_version": client_version,
            "server_schema_version": SCHEMA_VERSION,
            "update_side": update_side,
        },
        status_code=409,
    )


def _valid_sha(sha: str | None) -> str:
    if not sha or not _SHA256_RE.fullmatch(sha):
        raise HTTPException(status_code=400, detail="Invalid sha256")
    return sha


def _valid_ext(ext: str | None, mime: str | None = None) -> str:
    if ext:
        clean = ext.strip().lower().lstrip(".")
        if clean == "jpeg":
            clean = "jpg"
        if clean in _ALLOWED_EXTS:
            return clean
        raise HTTPException(status_code=400, detail="Unsupported image extension")
    if mime:
        mapped = _MIME_TO_EXT.get(mime.split(";")[0].strip().lower())
        if mapped:
            return mapped
    return "png"


def _new_items(source_library_id: str, items: list[ManifestItem]) -> list[ManifestItem]:
    """Items never uploaded: unknown source id, or it now means something else."""
    by_kind: dict[str, list[ManifestItem]] = {}
    for item in items:
        if item.kind == "image":
            _valid_sha(item.sha256)
        by_kind.setdefault(item.kind, []).append(item)

    new: list[ManifestItem] = []
    with get_conn() as conn:
        for kind, kind_items in by_kind.items():
            existing: set[tuple[int, str]] = set()
            for part in imported.chunks([it.source_id for it in kind_items]):
                ph = ",".join("?" * len(part))
                for row in conn.execute(
                    f"""SELECT source_id, fingerprint FROM upload_refs
                        WHERE source_library_id = ? AND kind = ? AND source_id IN ({ph})""",
                    (source_library_id, kind, *part),
                ).fetchall():
                    existing.add((row["source_id"], row["fingerprint"]))
            new.extend(it for it in kind_items if (it.source_id, it.fingerprint) not in existing)
    return new


def _group_ids(items: list[ManifestItem]) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {k: [] for k in ("image", "generation", "draft", "tag", "series")}
    for it in items:
        grouped[it.kind].append(it.source_id)
    return grouped


def _image_keys(shas: list[str]) -> dict[str, str]:
    """BlobStore keys of the cloud image rows that already hold these hashes."""
    keys: dict[str, str] = {}
    with get_conn() as conn:
        for part in imported.chunks(shas):
            ph = ",".join("?" * len(part))
            for row in conn.execute(
                f"SELECT sha256, file_path FROM images WHERE sha256 IN ({ph})", part
            ).fetchall():
                keys[row["sha256"]] = storage.blob_key_for(row["file_path"])
    return keys


def _absent_keys(keys: dict[str, str]) -> set[str]:
    """The hashes whose object is not in the bucket (HEAD requests in parallel)."""
    if not keys:
        return set()
    store = get_blob_store()
    try:
        with ThreadPoolExecutor(max_workers=_HEAD_WORKERS) as pool:
            found = list(pool.map(store.exists, keys.values()))
    except BlobUnavailable as exc:
        raise HTTPException(status_code=503, detail="storage_unavailable") from exc
    return {sha for sha, ok in zip(keys, found) if not ok}


def _evaluate_manifest(session: _TransferSession, items: list[ManifestItem]) -> dict[str, Any]:
    with session.lock:
        if len(session.manifest) + len(items) > _MAX_MANIFEST_ITEMS:
            raise HTTPException(status_code=413, detail="manifest_limit")
        session.manifest.update({(it.kind, it.source_id): it.fingerprint for it in items})
    new = _new_items(session.source_library_id, items)
    wanted: dict[str, str] = {}  # sha -> ext
    for it in new:
        if it.kind == "image" and it.sha256 not in session.uploaded_blobs:
            wanted[it.sha256] = _valid_ext(it.ext)
    keys = {sha: f"images/{sha}.{ext}" for sha, ext in wanted.items()}
    keys.update(_image_keys(list(wanted)))
    absent = _absent_keys(keys)
    return {
        "new_ids": _group_ids(new),
        "missing_blobs": [{"sha256": s, "ext": e} for s, e in wanted.items() if s in absent],
    }


# --- Routes: preview / begin / manifest -------------------------------------

def _staging_root() -> Path:
    return db.DATA_DIR / ".transfer_staging"


def _sweep_orphan_staging() -> None:
    """Remove staging left by sessions that did not survive a restart. Lock held."""
    live = {sess.staging_dir.name for sess in _sessions.values()}
    root = _staging_root()
    if not root.is_dir():
        return
    for entry in root.iterdir():
        if entry.is_dir() and entry.name not in live:
            _cleanup_staging_dir(entry)


@router.post("/preview")
def preview_transfer(body: TransferCheckBody):
    """Which of these items are new. Read-only: no session, no bucket requests."""
    if body.schema_version != SCHEMA_VERSION:
        return _schema_mismatch_response(body.schema_version)
    new_ids = _group_ids(_new_items(body.source_library_id, body.items))
    with get_conn() as conn:
        binding = upload_binding.read_binding(conn)
        single = upload_binding.single_source(conn)
        mismatch = upload_binding.rejects(conn, body.source_library_id)
    return {
        "schema_version": SCHEMA_VERSION,
        "new_ids": new_ids,
        "binding": upload_binding.public_binding(binding, body.source_library_id),
        "single_source": single,
        "mismatch": mismatch,
    }


def _library_bound_response(source_library_id: str) -> JSONResponse:
    with get_conn() as conn:
        binding = upload_binding.read_binding(conn)
    return JSONResponse(
        {
            "detail": "library_bound",
            "binding": upload_binding.public_binding(binding, source_library_id),
        },
        status_code=409,
    )


@router.post("/rebind")
def rebind_source(body: SourceBody):
    """Take uploads from this library from now on. Nothing is deleted."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        binding = upload_binding.record(
            conn,
            body.source_library_id,
            body.source_library_name,
            body.source_host_name,
            now_timestamp(),
            uploaded=False,
        )
    return {"binding": upload_binding.public_binding(binding, body.source_library_id)}


@router.post("/begin")
def begin_transfer(body: TransferCheckBody):
    """Create a transfer session and evaluate an initial manifest batch."""
    if body.schema_version != SCHEMA_VERSION:
        return _schema_mismatch_response(body.schema_version)
    with get_conn() as conn:
        bound_elsewhere = upload_binding.rejects(conn, body.source_library_id)
    if bound_elsewhere:
        return _library_bound_response(body.source_library_id)

    _prune_expired_sessions()
    # A new begin from the same library means its earlier run is over.
    with _sessions_lock:
        superseded = [
            _sessions.pop(tid)
            for tid, old in list(_sessions.items())
            if old.source_library_id == body.source_library_id
        ]
    for old in superseded:
        _close_session(old)

    transfer_id = uuid.uuid4().hex
    with _sessions_lock:
        if len(_sessions) >= _MAX_SESSIONS:
            raise HTTPException(status_code=429, detail="too_many_transfers")
        _sweep_orphan_staging()
        staging_root = _staging_root()
        staging_root.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(dir=staging_root, prefix=f"{transfer_id}-"))
        now = time.monotonic()
        sess = _TransferSession(
            transfer_id=transfer_id,
            source_library_id=body.source_library_id,
            staging_dir=staging_dir,
            created_at=now,
            last_active=now,
            source_library_name=body.source_library_name,
            source_host_name=body.source_host_name,
        )
        _sessions[transfer_id] = sess

    try:
        res = _evaluate_manifest(sess, body.items)
    except BaseException:
        with _sessions_lock:
            _sessions.pop(transfer_id, None)
        _cleanup_staging_dir(staging_dir)
        raise

    return {"transfer_id": transfer_id, "schema_version": SCHEMA_VERSION, **res}


@router.post("/{transfer_id}/manifest")
def check_manifest_batch(transfer_id: str, body: TransferManifestBody):
    """Evaluate an additional manifest batch within an open transfer session."""
    return _evaluate_manifest(_get_session(transfer_id), body.items)


# --- Routes: blob / thumb upload --------------------------------------------

def _inspect_image_file(path: Path) -> str:
    """Verify image header and pixel limit without decoding full pixels."""
    try:
        with Image.open(path, formats=storage._FORMATS) as img:
            w, h = img.size
            fmt = img.format
    except Image.DecompressionBombError as exc:
        raise HTTPException(status_code=413, detail="Image exceeds 50,000,000 pixels") from exc
    except (UnidentifiedImageError, OSError) as exc:
        raise HTTPException(status_code=400, detail="Unsupported or corrupt image file") from exc
    if w * h > _MAX_PIXELS:
        raise HTTPException(status_code=413, detail="Image exceeds 50,000,000 pixels")
    if fmt:
        return Image.MIME.get(fmt, "image/png")
    return "image/png"


@router.put("/{transfer_id}/blob/{sha256}")
async def upload_blob(
    transfer_id: str,
    sha256: str,
    request: Request,
    ext: str | None = Query(default=None),
):
    """Stream original image bytes, verify sha256/size, and upload to BlobStore."""
    global _total_uploading
    # Looking a session up takes thread locks: never on the event loop.
    sess = await asyncio.to_thread(_get_session, transfer_id)
    clean_sha = _valid_sha(sha256)
    if sess.uploading >= _MAX_SESSION_UPLOADS or _total_uploading >= _MAX_TOTAL_UPLOADS:
        raise HTTPException(status_code=429, detail="too_many_uploads")
    sess.uploading += 1
    _total_uploading += 1
    try:
        return await _receive_blob(sess, clean_sha, ext, request)
    finally:
        sess.uploading -= 1
        _total_uploading -= 1


async def _receive_blob(
    sess: _TransferSession, clean_sha: str, ext: str | None, request: Request
) -> dict:
    resolved_ext = _valid_ext(ext, request.headers.get("content-type"))
    expected_len_hdr = request.headers.get("content-length")
    expected_len: int | None = None
    if expected_len_hdr is not None:
        try:
            expected_len = int(expected_len_hdr)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc
        if expected_len > _MAX_BLOB_BYTES:
            raise HTTPException(status_code=413, detail="File exceeds 50 MB limit")

    fd, tmp_name = tempfile.mkstemp(dir=sess.staging_dir, prefix=f".blob-{clean_sha[:8]}-")
    tmp_path = Path(tmp_name)
    hasher = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as fh:
            async for chunk in request.stream():
                if not chunk:
                    continue
                total += len(chunk)
                if total > _MAX_BLOB_BYTES:
                    raise HTTPException(status_code=413, detail="File exceeds 50 MB limit")
                hasher.update(chunk)
                fh.write(chunk)
            fh.flush()

        if total == 0:
            raise HTTPException(status_code=400, detail="Empty blob")
        if expected_len is not None and total != expected_len:
            raise HTTPException(status_code=400, detail="content_length_mismatch")
        if hasher.hexdigest() != clean_sha:
            raise HTTPException(status_code=400, detail="sha256_mismatch")

        detected_mime = await asyncio.to_thread(_inspect_image_file, tmp_path)
        if ext is None:
            resolved_ext = _valid_ext(None, detected_mime)
        mime = _EXT_TO_MIME[resolved_ext]

        def _put_and_uncancel() -> None:
            with storage.sha_lock(clean_sha):
                # An existing cloud row keeps its own key (it may differ in extension).
                blob_key = _image_keys([clean_sha]).get(
                    clean_sha, f"images/{clean_sha}.{resolved_ext}"
                )
                store = get_blob_store()
                if not store.exists(blob_key):
                    with tmp_path.open("rb") as reader:
                        store.put(blob_key, reader, total, mime)
                    sess.new_objects.add(clean_sha)
                with get_conn() as conn:
                    storage._cancel_pending_delete(conn, clean_sha)

        try:
            await asyncio.to_thread(_put_and_uncancel)
        except BlobUnavailable as exc:
            raise HTTPException(status_code=503, detail="storage_unavailable") from exc
    except OSError as exc:
        if sess.closed:  # cancelled meanwhile, and its staging removed
            raise HTTPException(status_code=404, detail="transfer_not_found") from exc
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise HTTPException(status_code=507, detail="disk_full") from exc
        raise
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)

    def _register() -> None:
        with sess.lock:
            if sess.closed:
                _enqueue_unreferenced_blobs({clean_sha: (resolved_ext, total)})
                raise HTTPException(status_code=404, detail="transfer_not_found")
            sess.uploaded_blobs[clean_sha] = (resolved_ext, total)

    await asyncio.to_thread(_register)
    return {"ok": True, "sha256": clean_sha, "ext": resolved_ext, "byte_size": total}


def _save_validated_thumb(raw: bytes, sha256: str) -> None:
    try:
        with storage.IMAGE_DECODE_LOCK:
            with Image.open(io.BytesIO(raw), formats=("WEBP",)) as img:
                w, h = img.size
                if img.format != "WEBP" or max(w, h) > storage.THUMB_MAX:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Thumbnail must be WebP <= {storage.THUMB_MAX}px",
                    )
    except HTTPException:
        raise
    except (UnidentifiedImageError, OSError) as exc:
        raise HTTPException(status_code=400, detail="Invalid WebP thumbnail") from exc

    with storage.sha_lock(sha256):
        if _image_keys([sha256]):
            raise HTTPException(status_code=409, detail="image_exists")
        _write_new_thumb(raw, db.THUMBS_DIR / f"{sha256}.webp")


def _write_new_thumb(raw: bytes, thumb_path: Path) -> None:
    if thumb_path.is_file():
        return
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=thumb_path.parent, prefix=".thumb-", suffix=".webp.tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
        os.replace(tmp_path, thumb_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


@router.put("/{transfer_id}/thumb/{sha256}")
async def upload_thumb(transfer_id: str, sha256: str, request: Request):
    """Accept an optional pre-rendered WebP thumbnail (<= 384px).

    Only for an original this transfer added to the bucket and that no cloud
    image uses yet: a transfer must not change what the cloud already shows.
    """
    sess = await asyncio.to_thread(_get_session, transfer_id)
    clean_sha = _valid_sha(sha256)
    if clean_sha not in sess.uploaded_blobs or clean_sha not in sess.new_objects:
        raise HTTPException(status_code=409, detail="blob_not_uploaded")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > _MAX_THUMB_BYTES:
            raise HTTPException(status_code=413, detail="Thumbnail exceeds 2 MB limit")
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        raise HTTPException(status_code=400, detail="Empty thumbnail")
    await asyncio.to_thread(_save_validated_thumb, raw, clean_sha)
    return {"ok": True, "sha256": clean_sha}


# --- Routes: stage / commit / cancel ----------------------------------------

_STAGE_NAMES = ("images", "tags", "series", "generations", "drafts", "marks")


def _read_stage_file(staging_dir: Path, name: str) -> Iterator[dict]:
    """One staged row at a time: a large library does not fit in memory at once."""
    target = staging_dir / f"{name}.jsonl"
    if not target.is_file():
        return
    with target.open("r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


@router.post("/{transfer_id}/stage")
def stage_records(transfer_id: str, body: StageBatchBody):
    """Stage batched metadata records for atomic import on commit."""
    sess = _get_session(transfer_id)
    for img in body.images:
        _valid_sha(img.sha256)
    with sess.lock:
        if sess.closed:
            raise HTTPException(status_code=404, detail="transfer_not_found")
        # ASCII escapes: a prompt may hold line separators such as U+2028.
        lines = {
            name: "".join(json.dumps(item.model_dump()) + "\n" for item in getattr(body, name))
            for name in _STAGE_NAMES
        }
        size = sum(map(len, lines.values()))
        with _sessions_lock:
            total = sum(s.staged_bytes for s in _sessions.values())
            if (
                sess.staged_bytes + size > _MAX_STAGED_BYTES
                or total + size > _MAX_STAGED_TOTAL_BYTES
            ):
                raise HTTPException(status_code=413, detail="staging_limit")
            sess.staged_bytes += size
        try:
            for name, text in lines.items():
                if text:
                    with (sess.staging_dir / f"{name}.jsonl").open("a", encoding="utf-8") as fh:
                        fh.write(text)
        except OSError as exc:
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise HTTPException(status_code=507, detail="disk_full") from exc
            raise
    return {"ok": True}


def _upsert_upload_ref(
    conn: sqlite3.Connection,
    source_library_id: str,
    kind: str,
    source_id: int,
    fingerprint: str,
    target_id: int,
    uploaded_at: str,
) -> None:
    conn.execute(
        """INSERT INTO upload_refs
           (source_library_id, kind, source_id, fingerprint, target_id, uploaded_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(source_library_id, kind, source_id, fingerprint) DO UPDATE SET
               target_id = excluded.target_id,
               uploaded_at = excluded.uploaded_at""",
        (source_library_id, kind, source_id, fingerprint, target_id, uploaded_at),
    )


class _LibraryBound(Exception):
    pass


class _MissingBlobs(Exception):
    def __init__(self, shas: list[str]) -> None:
        self.shas = shas


def _commit_staged(sess: _TransferSession) -> dict[str, int]:
    """Verify blobs and import all staged records in ONE atomic transaction."""
    wanted = {
        (img["sha256"], _valid_ext(img.get("ext"), img.get("mime")))
        for img in _read_stage_file(sess.staging_dir, "images")
    }
    new_shas = {sha for sha, _ in wanted}

    # The delayed-delete cleaner removes an object under its sha lock; holding
    # those locks keeps a queued object from vanishing between the existence
    # check and the insert that cancels its deletion.
    queued: list[str] = []
    with get_conn() as conn:
        for part in imported.chunks(sorted(new_shas)):
            ph = ",".join("?" * len(part))
            queued += [
                r["sha256"]
                for r in conn.execute(
                    f"SELECT sha256 FROM pending_object_deletes WHERE sha256 IN ({ph})", part
                ).fetchall()
            ]
    with contextlib.ExitStack() as locks:
        for sha in sorted(queued):
            locks.enter_context(storage.sha_lock(sha))
        # Network checks happen before the write transaction opens. Objects put
        # by this session need no second look (unless they were queued again).
        rows = _image_keys(sorted(new_shas))
        keys: dict[str, str] = {}
        mismatched: set[str] = set()
        for sha, ext in wanted:
            uploaded = sess.uploaded_blobs.get(sha)
            if sha in rows:
                if uploaded is None or sha in queued:
                    keys[sha] = rows[sha]
            elif uploaded is None:
                if sha in keys and keys[sha] != f"images/{sha}.{ext}":
                    mismatched.add(sha)  # one image staged under two extensions
                keys[sha] = f"images/{sha}.{ext}"
            elif uploaded[0] != ext:
                # The row would name a key that was never written.
                mismatched.add(sha)
            elif sha in queued:
                keys[sha] = f"images/{sha}.{ext}"
        absent = _absent_keys(keys) | mismatched
        if absent:
            for sha in absent:
                sess.uploaded_blobs.pop(sha, None)
            raise _MissingBlobs(sorted(absent))
        return _import_staged(sess)


def _import_staged(sess: _TransferSession) -> dict[str, int]:
    # Rows arrive in the client's id order, themes before series.
    def staged(name: str) -> Iterator[dict]:
        return _read_stage_file(sess.staging_dir, name)

    now = now_timestamp()
    lib_id = sess.source_library_id
    stats = {"images": 0, "tags": 0, "series": 0, "generations": 0, "drafts": 0}

    with get_conn() as conn:
        # Take the write lock first: everything below reads, then writes.
        conn.execute("BEGIN IMMEDIATE")
        # Checked again here: another library may have committed since begin.
        if upload_binding.rejects(conn, lib_id):
            raise _LibraryBound
        # Load existing upload_refs for this source library. A source id can
        # have several versions (diverged copies of one library share an id);
        # ``refs`` holds the version that this run's references mean.
        known: dict[tuple[str, int, str], int] = {}
        refs: dict[tuple[str, int], tuple[str, int]] = {}
        for row in conn.execute(
            "SELECT kind, source_id, fingerprint, target_id FROM upload_refs "
            "WHERE source_library_id = ? ORDER BY uploaded_at",
            (lib_id,),
        ).fetchall():
            key = (row["kind"], int(row["source_id"]))
            known[(*key, row["fingerprint"])] = int(row["target_id"])
            refs[key] = (row["fingerprint"], int(row["target_id"]))
        for key, fingerprint in sess.manifest.items():
            if (*key, fingerprint) in known:
                refs[key] = (fingerprint, known[(*key, fingerprint)])
            else:
                refs.pop(key, None)

        live_images = {r["id"] for r in conn.execute("SELECT id FROM images").fetchall()}
        live_tags = {r["id"] for r in conn.execute("SELECT id FROM tags").fetchall()}
        live_themes = {
            r["id"] for r in conn.execute("SELECT id FROM series WHERE kind = 'theme'").fetchall()
        }
        live_series = {
            r["id"] for r in conn.execute("SELECT id FROM series WHERE kind = 'series'").fetchall()
        }

        def resolve_id(kind: str, source_id: int | None, live_set: set[int]) -> int | None:
            if source_id is None:
                return None
            ref = refs.get((kind, int(source_id)))
            if ref is None:
                return None
            target = ref[1]
            return target if target in live_set else None

        # --- Tags (case-insensitive merge by name; preserve cloud color) ---
        cloud_tags_lower = {
            " ".join(str(r["name"]).split()).lower(): int(r["id"])
            for r in conn.execute("SELECT id, name FROM tags").fetchall()
        }
        new_tags_for_cover: list[tuple[int, int]] = []  # (cloud_tag_id, source_cover_img_id)
        for tag in staged("tags"):
            sid = int(tag["id"])
            fp = tag["fingerprint"]
            if ("tag", sid, fp) in known:
                refs[("tag", sid)] = (fp, known[("tag", sid, fp)])
                continue
            clean_name = " ".join(str(tag.get("name") or "").split()) or f"tag {sid}"
            existing_tid = cloud_tags_lower.get(clean_name.lower())
            if existing_tid is not None:
                target_id = existing_tid
            else:
                cur = conn.execute(
                    "INSERT INTO tags (name, color, cover_image_id, created_at) VALUES (?, ?, NULL, ?)",
                    (clean_name, tag.get("color"), tag.get("created_at") or now),
                )
                target_id = int(cur.lastrowid)
                cloud_tags_lower[clean_name.lower()] = target_id
                live_tags.add(target_id)
                if tag.get("cover_image_id") is not None:
                    new_tags_for_cover.append((target_id, int(tag["cover_image_id"])))
            refs[("tag", sid)] = (fp, target_id)
            _upsert_upload_ref(conn, lib_id, "tag", sid, fp, target_id, now)
            stats["tags"] += 1

        # --- Images (dedup by sha256; never alter existing cloud image rows) ---
        cloud_images_by_sha = {
            r["sha256"]: int(r["id"])
            for r in conn.execute("SELECT id, sha256 FROM images").fetchall()
        }
        for img in staged("images"):
            sid = int(img["id"])
            fp = img["fingerprint"]
            if ("image", sid, fp) in known:
                refs[("image", sid)] = (fp, known[("image", sid, fp)])
                continue
            sha = _valid_sha(img["sha256"])
            ext = _valid_ext(img.get("ext"), img.get("mime"))
            existing_iid = cloud_images_by_sha.get(sha)
            if existing_iid is not None:
                target_id = existing_iid
            else:
                cur = conn.execute(
                    """INSERT INTO images
                       (sha256, filename, mime, width, height, byte_size, source,
                        file_path, thumb_path, starred, note, created_at, deleted_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        sha,
                        img.get("filename"),
                        img["mime"] if img.get("mime") in _STORABLE_MIMES else _EXT_TO_MIME[ext],
                        img.get("width"),
                        img.get("height"),
                        img.get("byte_size"),
                        img.get("source") or "upload",
                        f"images/{sha}.{ext}",
                        f"thumbs/{sha}.webp",
                        int(bool(img.get("starred"))),
                        img.get("note"),
                        img.get("created_at") or now,
                        img.get("deleted_at"),
                    ),
                )
                target_id = int(cur.lastrowid)
                cloud_images_by_sha[sha] = target_id
                live_images.add(target_id)
                storage._cancel_pending_delete(conn, sha)
                for src_tag_id in img.get("tag_ids") or []:
                    ctag_id = resolve_id("tag", src_tag_id, live_tags)
                    if ctag_id is not None:
                        conn.execute(
                            "INSERT OR IGNORE INTO image_tags (image_id, tag_id, created_at) "
                            "VALUES (?, ?, ?)",
                            (target_id, ctag_id, img.get("created_at") or now),
                        )
            refs[("image", sid)] = (fp, target_id)
            _upsert_upload_ref(conn, lib_id, "image", sid, fp, target_id, now)
            stats["images"] += 1

        # Patch cover_image_id on newly created tags now that new images exist.
        for ctag_id, src_cover_id in new_tags_for_cover:
            cimg_id = resolve_id("image", src_cover_id, live_images)
            if cimg_id is not None:
                conn.execute(
                    "UPDATE tags SET cover_image_id = ? WHERE id = ?",
                    (cimg_id, ctag_id),
                )

        # --- Themes & Series ---
        cloud_themes_by_name = {
            " ".join(str(r["name"]).split()).lower(): int(r["id"])
            for r in conn.execute("SELECT id, name FROM series WHERE kind = 'theme'").fetchall()
        }
        cloud_series_by_key = {
            (
                int(r["parent_id"]) if r["parent_id"] is not None else None,
                " ".join(str(r["name"]).split()).lower(),
            ): int(r["id"])
            for r in conn.execute(
                "SELECT id, parent_id, name FROM series WHERE kind = 'series'"
            ).fetchall()
        }
        newly_created_series_ids: set[int] = set()

        for theme in (s for s in staged("series") if s.get("kind") == "theme"):
            sid = int(theme["id"])
            fp = theme["fingerprint"]
            if ("series", sid, fp) in known:
                refs[("series", sid)] = (fp, known[("series", sid, fp)])
                continue
            clean_name = " ".join(str(theme.get("name") or "").split()) or f"theme {sid}"
            existing_th = cloud_themes_by_name.get(clean_name.lower())
            if existing_th is not None:
                target_id = existing_th
            else:
                cur = conn.execute(
                    """INSERT INTO series
                       (kind, parent_id, name, color, best_image_id, archived, created_at, updated_at)
                       VALUES ('theme', NULL, ?, ?, NULL, ?, ?, ?)""",
                    (
                        clean_name,
                        theme.get("color"),
                        int(bool(theme.get("archived"))),
                        theme.get("created_at") or now,
                        theme.get("updated_at") or now,
                    ),
                )
                target_id = int(cur.lastrowid)
                cloud_themes_by_name[clean_name.lower()] = target_id
                live_themes.add(target_id)
            refs[("series", sid)] = (fp, target_id)
            _upsert_upload_ref(conn, lib_id, "series", sid, fp, target_id, now)
            stats["series"] += 1

        for sitem in (s for s in staged("series") if s.get("kind") == "series"):
            sid = int(sitem["id"])
            fp = sitem["fingerprint"]
            if ("series", sid, fp) in known:
                refs[("series", sid)] = (fp, known[("series", sid, fp)])
                continue
            clean_name = " ".join(str(sitem.get("name") or "").split()) or f"series {sid}"
            cloud_parent = resolve_id("series", sitem.get("parent_id"), live_themes)
            existing_sr = cloud_series_by_key.get((cloud_parent, clean_name.lower()))
            if existing_sr is not None:
                target_id = existing_sr
            else:
                best_img = resolve_id("image", sitem.get("best_image_id"), live_images)
                cur = conn.execute(
                    """INSERT INTO series
                       (kind, parent_id, name, color, best_image_id, archived, created_at, updated_at)
                       VALUES ('series', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        cloud_parent,
                        clean_name,
                        sitem.get("color"),
                        best_img,
                        int(bool(sitem.get("archived"))),
                        sitem.get("created_at") or now,
                        sitem.get("updated_at") or now,
                    ),
                )
                target_id = int(cur.lastrowid)
                cloud_series_by_key[(cloud_parent, clean_name.lower())] = target_id
                live_series.add(target_id)
                newly_created_series_ids.add(target_id)
            refs[("series", sid)] = (fp, target_id)
            _upsert_upload_ref(conn, lib_id, "series", sid, fp, target_id, now)
            stats["series"] += 1

        # --- Generations ---
        existing_client_task_ids = {
            r["client_task_id"]
            for r in conn.execute(
                "SELECT client_task_id FROM generations WHERE client_task_id IS NOT NULL"
            ).fetchall()
        }
        touched_existing_series: set[int] = set()
        new_outputs: set[tuple[int, int]] = set()  # (cloud series, cloud image)

        for gen in staged("generations"):
            sid = int(gen["id"])
            fp = gen["fingerprint"]
            if ("generation", sid, fp) in known:
                refs[("generation", sid)] = (fp, known[("generation", sid, fp)])
                continue

            out_img_id = resolve_id("image", gen.get("output_image_id"), live_images)
            cloud_series_id = resolve_id("series", gen.get("series_id"), live_series)
            # Newly created series preserve source custom series_pos; existing
            # cloud series get NULL so db's insert trigger places by time rule.
            if cloud_series_id is not None and cloud_series_id in newly_created_series_ids:
                series_pos = gen.get("series_pos")
            else:
                series_pos = None
                if cloud_series_id is not None:
                    touched_existing_series.add(cloud_series_id)

            ctid = gen.get("client_task_id")
            if ctid and ctid in existing_client_task_ids:
                ctid = None
            elif ctid:
                existing_client_task_ids.add(ctid)

            cur = conn.execute(
                """INSERT INTO generations
                   (prompt, model, aspect_ratio, resolution, status, error_message,
                    raw_finish, output_image_id, created_at, source, client_task_id,
                    marker_color, provider, duration_ms, attempts, series_id, series_pos)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    gen.get("prompt"),
                    gen.get("model"),
                    gen.get("aspect_ratio"),
                    gen.get("resolution"),
                    gen.get("status"),
                    gen.get("error_message"),
                    gen.get("raw_finish"),
                    out_img_id,
                    gen.get("created_at") or now,
                    gen.get("source") or "vertex",
                    ctid,
                    gen.get("marker_color"),
                    gen.get("provider") or "vertex",
                    gen.get("duration_ms"),
                    gen.get("attempts"),
                    cloud_series_id,
                    series_pos,
                ),
            )
            target_id = int(cur.lastrowid)
            if cloud_series_id is not None and out_img_id is not None:
                new_outputs.add((cloud_series_id, out_img_id))
            for src_in_id, pos in gen.get("inputs") or []:
                cin_id = resolve_id("image", src_in_id, live_images)
                if cin_id is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO generation_inputs (generation_id, image_id, position) "
                        "VALUES (?, ?, ?)",
                        (target_id, cin_id, pos),
                    )
            refs[("generation", sid)] = (fp, target_id)
            _upsert_upload_ref(conn, lib_id, "generation", sid, fp, target_id, now)
            stats["generations"] += 1

        for csid in touched_existing_series:
            renumber_if_tight(conn, csid)

        # Marks travel with a record's first upload only, and never replace one.
        for mark in staged("marks"):
            csid = resolve_id("series", mark["series_id"], live_series)
            cimg = resolve_id("image", mark["image_id"], live_images)
            if csid is None or cimg is None or (csid, cimg) not in new_outputs:
                continue
            conn.execute(
                """INSERT OR IGNORE INTO series_marks (series_id, image_id, kind, created_at)
                   VALUES (?, ?, ?, ?)""",
                (csid, cimg, mark["kind"], mark.get("created_at") or now),
            )

        # --- Drafts ---
        for draft in staged("drafts"):
            sid = int(draft["id"])
            fp = draft["fingerprint"]
            if ("draft", sid, fp) in known:
                refs[("draft", sid)] = (fp, known[("draft", sid, fp)])
                continue

            cloud_series_id = resolve_id("series", draft.get("series_id"), live_series)

            cur = conn.execute(
                """INSERT INTO drafts
                   (prompt, model, aspect_ratio, resolution, output_format,
                    skip_if_preceding_succeeds, pinned,
                    created_at, updated_at, provider, series_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    draft.get("prompt") or "",
                    draft.get("model") or "gemini-3-pro-image",
                    draft.get("aspect_ratio"),
                    draft.get("resolution"),
                    draft.get("output_format") or "image/jpeg",
                    int(bool(draft.get("skip_if_preceding_succeeds"))),
                    int(bool(draft.get("pinned"))),
                    draft.get("created_at") or now,
                    draft.get("updated_at") or now,
                    draft.get("provider") or "vertex",
                    cloud_series_id,
                ),
            )
            target_id = int(cur.lastrowid)
            for src_image_id, role, pos in draft.get("images") or []:
                cimg = resolve_id("image", src_image_id, live_images)
                if cimg is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO draft_images (draft_id, image_id, role, position) "
                        "VALUES (?, ?, ?, ?)",
                        (target_id, cimg, role, pos),
                    )
            for src_tid in draft.get("tag_ids") or []:
                ctag_id = resolve_id("tag", src_tid, live_tags)
                if ctag_id is not None:
                    conn.execute(
                        "INSERT OR IGNORE INTO draft_tags (draft_id, tag_id) VALUES (?, ?)",
                        (target_id, ctag_id),
                    )
            refs[("draft", sid)] = (fp, target_id)
            _upsert_upload_ref(conn, lib_id, "draft", sid, fp, target_id, now)
            stats["drafts"] += 1

        upload_binding.record(
            conn, lib_id, sess.source_library_name, sess.source_host_name, now, uploaded=True
        )

    return stats


@router.post("/{transfer_id}/commit")
def commit_transfer(transfer_id: str):
    """Verify staged blobs and import all staged records in one atomic SQLite txn."""
    sess = _get_session(transfer_id)
    with sess.lock:
        if sess.closed:
            raise HTTPException(status_code=404, detail="transfer_not_found")
        try:
            counts = _commit_staged(sess)
        except _LibraryBound:
            return _library_bound_response(sess.source_library_id)
        except _MissingBlobs as exc:
            # The session stays open: upload these and commit again.
            return JSONResponse(
                {"detail": "missing_blobs", "missing_blobs": exc.shas}, status_code=409
            )
        except sqlite3.OperationalError as exc:
            if "full" in str(exc):
                raise HTTPException(status_code=507, detail="disk_full") from exc
            raise
        sess.closed = True
        with _sessions_lock:
            _sessions.pop(transfer_id, None)
        _cleanup_staging_dir(sess.staging_dir)
    return {"committed": True, **counts}


@router.post("/{transfer_id}/cancel")
def cancel_transfer(transfer_id: str):
    """Discard staging and enqueue unreferenced uploaded blobs for delayed deletion."""
    sess = _get_session(transfer_id)
    with sess.lock:
        if sess.closed:
            return {"cancelled": True}
        sess.closed = True
        with _sessions_lock:
            _sessions.pop(transfer_id, None)
        blobs = dict(sess.uploaded_blobs)
        _cleanup_staging_dir(sess.staging_dir)
    _enqueue_unreferenced_blobs(blobs)
    return {"cancelled": True}


# --- Route: lossless export for cloud_export.py -----------------------------

def _export_image_row(row: sqlite3.Row) -> dict:
    d = dict(row)
    fp = d.pop("file_path", None) or ""
    d.pop("thumb_path", None)
    ext = Path(fp).suffix.lstrip(".").lower()
    if ext == "jpeg":
        ext = "jpg"
    if ext not in _ALLOWED_EXTS:
        ext = _MIME_TO_EXT.get((d.get("mime") or "").lower(), "png")
    d["ext"] = ext
    return d


_EXPORT_QUERIES = {
    "images": ("SELECT * FROM images ORDER BY id", _export_image_row),
    "tags": ("SELECT * FROM tags ORDER BY id", dict),
    "image_tags": ("SELECT image_id, tag_id, created_at FROM image_tags ORDER BY image_id, tag_id", dict),
    "series": ("SELECT * FROM series ORDER BY CASE WHEN kind = 'theme' THEN 0 ELSE 1 END, id", dict),
    "series_marks": (
        "SELECT series_id, image_id, kind, created_at FROM series_marks ORDER BY series_id, image_id",
        dict,
    ),
    "generations": ("SELECT * FROM generations ORDER BY id", dict),
    "generation_inputs": (
        "SELECT generation_id, image_id, position FROM generation_inputs ORDER BY generation_id, position",
        dict,
    ),
    "drafts": ("SELECT * FROM drafts ORDER BY id", dict),
    "draft_images": (
        "SELECT draft_id, image_id, role, position FROM draft_images ORDER BY draft_id, role, position",
        dict,
    ),
    "draft_tags": ("SELECT draft_id, tag_id FROM draft_tags ORDER BY draft_id, tag_id", dict),
}


@router.get("/export")
def export_library():
    """Every library record in one consistent read (never secrets, logins or upload_refs)."""
    lib_id = get_library_id()
    lib_name = get_library_name()
    with get_conn() as conn:
        conn.execute("BEGIN")
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "library_id": lib_id,
            "library_name": lib_name,
        }
        for name, (sql, mapper) in _EXPORT_QUERIES.items():
            payload[name] = [mapper(r) for r in conn.execute(sql).fetchall()]
        return payload
