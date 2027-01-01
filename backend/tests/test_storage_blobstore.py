"""Tests for P1-B storage, route, and generation BlobStore refactoring."""
from __future__ import annotations

import hashlib
import io
import os
import sys
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.blobstore import (  # noqa: E402
    BlobNotFound,
    BlobReader,
    BlobStore,
    BlobUnavailable,
    LocalBlobStore,
    S3BlobStore,
    set_blob_store,
)


@pytest.fixture(scope="module", autouse=True)
def _isolate_sys_modules():
    """Keep app/boto3 imports isolated from sibling test modules."""
    pre_existing = set(sys.modules.keys())
    yield
    set_blob_store(None)
    prefixes = ("app", "boto3", "botocore", "s3transfer")
    app_pkg = sys.modules.get("app")
    for name in list(sys.modules.keys()):
        if name in pre_existing:
            continue
        if any(name == p or name.startswith(p + ".") for p in prefixes):
            sys.modules.pop(name, None)
            if app_pkg is not None and name.startswith("app."):
                attr = name.split(".", 1)[1]
                if "." not in attr and hasattr(app_pkg, attr):
                    delattr(app_pkg, attr)


@pytest.fixture(scope="module")
def moto_endpoint(_isolate_sys_modules):
    from moto.server import ThreadedMotoServer

    server = ThreadedMotoServer(port=0)
    server.start()
    port = server._server.port
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.stop()


def _make_png(color: tuple[int, int, int] = (12, 34, 56), size: tuple[int, int] = (16, 12)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_jpg(color: tuple[int, int, int] = (200, 100, 50), size: tuple[int, int] = (20, 16)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def _setup_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, cloud: bool = False):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    if cloud:
        monkeypatch.setenv("IMAGEN_MODE", "cloud")
    else:
        monkeypatch.delenv("IMAGEN_MODE", raising=False)

    from app import db

    monkeypatch.setattr(db, "DATA_DIR", data_dir)
    monkeypatch.setattr(db, "IMAGES_DIR", data_dir / "images")
    monkeypatch.setattr(db, "THUMBS_DIR", data_dir / "thumbs")
    monkeypatch.setattr(db, "DB_PATH", data_dir / "app.db")
    db.init_storage()
    return db


def _make_s3_store(moto_endpoint: str) -> S3BlobStore:
    import boto3

    bucket = f"imagen-p1b-{uuid.uuid4().hex[:12]}"
    ak = "test-ak"
    sk = "test-sk"
    boto3.client(
        "s3",
        endpoint_url=moto_endpoint,
        region_name="us-east-1",
        aws_access_key_id=ak,
        aws_secret_access_key=sk,
    ).create_bucket(Bucket=bucket)
    return S3BlobStore(
        endpoint=moto_endpoint,
        region="us-east-1",
        bucket=bucket,
        access_key_id=ak,
        secret_access_key=sk,
        path_style=True,
    )


@pytest.fixture(autouse=True)
def _reset_blob_store():
    yield
    set_blob_store(None)


class _MemoryBlobStore:
    """Thread-safe in-memory BlobStore with optional hooks for concurrency/fault tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.blobs: dict[str, tuple[bytes, str]] = {}
        self.open_calls: list[str] = []
        self.put_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.on_put = None
        self.on_open = None
        self.on_delete = None

    def put(self, key: str, data, size: int, mime: str) -> None:
        raw = data if isinstance(data, bytes) else data.read()
        with self._lock:
            self.put_calls.append(key)
        if self.on_put is not None:
            self.on_put(key, raw, size, mime)
        with self._lock:
            self.blobs[key] = (raw, mime)

    def open(self, key: str) -> BlobReader:
        with self._lock:
            self.open_calls.append(key)
            entry = self.blobs.get(key)
        if self.on_open is not None:
            self.on_open(key)
        if entry is None:
            raise BlobNotFound(key)
        raw, _ = entry
        return _MemoryBlobReader(raw)

    def exists(self, key: str) -> bool:
        with self._lock:
            return key in self.blobs

    def delete(self, key: str) -> None:
        with self._lock:
            self.delete_calls.append(key)
        if self.on_delete is not None:
            self.on_delete(key)
        with self._lock:
            self.blobs.pop(key, None)


class _MemoryBlobReader:
    def __init__(self, raw: bytes) -> None:
        self._raw = raw
        self._pos = 0
        self.closed = False

    @property
    def size(self) -> int:
        return len(self._raw)

    def iter_chunks(self, chunk_size: int = 65536):
        pos = 0
        while pos < len(self._raw):
            yield self._raw[pos : pos + chunk_size]
            pos += chunk_size

    def read(self) -> bytes:
        return self._raw

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


# --- Unit & concurrency tests -----------------------------------------------


def test_blob_key_for_variants() -> None:
    from app import storage

    sha = "a" * 64
    assert storage.blob_key_for(f"images/{sha}.png") == f"images/{sha}.png"
    assert storage.blob_key_for(f"/tmp/some-lib/images/{sha}.jpg") == f"images/{sha}.jpg"
    assert storage.blob_key_for(f"{sha}.webp") == f"images/{sha}.webp"
    assert storage.blob_key_for(Path(f"/var/data/{sha}.gif")) == f"images/{sha}.gif"


def test_put_failure_leaves_no_db_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _setup_env(monkeypatch, tmp_path)
    from app import storage

    mem = _MemoryBlobStore()

    def _fail_put(*_args):
        raise BlobUnavailable("simulated s3 outage")

    mem.on_put = _fail_put
    set_blob_store(mem)

    png = _make_png((1, 2, 3))
    with pytest.raises(BlobUnavailable):
        storage.store_image(png, "fail.png", "image/png", source="upload")

    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 0

    # Also verify HTTP /api/images returns 503 and leaves DB empty.
    from app.main import app

    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.post(
            "/api/images",
            files=[("files", ("fail.png", png, "image/png"))],
        )
    assert resp.status_code == 503
    assert resp.json()["detail"] == "storage_unavailable"
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 0


def test_put_succeeds_db_fails_then_retry_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _setup_env(monkeypatch, tmp_path)
    from app import storage

    mem = _MemoryBlobStore()
    set_blob_store(mem)
    png = _make_png((9, 8, 7))
    sha = hashlib.sha256(png).hexdigest()
    key = f"images/{sha}.png"

    def _boom(_conn, _row):
        raise RuntimeError("simulated DB failure after put")

    with pytest.raises(RuntimeError, match="simulated DB failure"):
        storage.store_image(png, "retry.png", "image/png", source="upload", post_insert=_boom)

    # Blob succeeded and exists in BlobStore, DB rolled back cleanly.
    assert mem.exists(key) is True
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 0

    # Retry succeeds cleanly (idempotent put/exists check + DB insert).
    row = storage.store_image(png, "retry.png", "image/png", source="upload")
    assert row["sha256"] == sha
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1


def test_no_sqlite_write_lock_held_during_put(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _setup_env(monkeypatch, tmp_path)
    from app import storage

    mem = _MemoryBlobStore()
    put_entered = threading.Event()
    allow_put_finish = threading.Event()

    def _slow_put(*_args):
        put_entered.set()
        assert allow_put_finish.wait(timeout=5.0)

    mem.on_put = _slow_put
    set_blob_store(mem)

    png = _make_png((44, 55, 66))
    result_holder: list[dict] = []
    err_holder: list[BaseException] = []

    def _upload():
        try:
            result_holder.append(
                storage.store_image(png, "slow.png", "image/png", source="upload")
            )
        except BaseException as exc:  # pragma: no cover
            err_holder.append(exc)

    t = threading.Thread(target=_upload)
    t.start()
    assert put_entered.wait(timeout=5.0)

    # While put() is blocked, another SQLite connection MUST write immediately.
    t0 = time.monotonic()
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO tags (name, created_at) VALUES (?, ?)",
            ("concurrent-tag", db.now_timestamp()),
        )
        conn.commit()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0

    allow_put_finish.set()
    t.join(timeout=5.0)
    assert not err_holder
    assert len(result_holder) == 1
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1
        assert conn.execute("SELECT name FROM tags").fetchone()[0] == "concurrent-tag"


def test_concurrent_same_image_uploads_create_single_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _setup_env(monkeypatch, tmp_path)
    from app import storage

    mem = _MemoryBlobStore()
    set_blob_store(mem)
    png = _make_png((77, 88, 99))
    sha = hashlib.sha256(png).hexdigest()

    def _worker(_idx: int) -> dict:
        return storage.store_image(png, "dup.png", "image/png", source="upload")

    with ThreadPoolExecutor(max_workers=8) as pool:
        rows = list(pool.map(_worker, range(8)))

    assert len({r["id"] for r in rows}) == 1
    assert all(r["sha256"] == sha for r in rows)
    assert len(mem.put_calls) == 1
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1
    # Ref-counted sha_lock dictionary must clean up after all threads exit.
    assert storage._sha_locks == {}


def test_sha_lock_prevents_upload_purge_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _setup_env(monkeypatch, tmp_path)
    from app import storage
    from app.routes.images import _purge_locked

    mem = _MemoryBlobStore()
    set_blob_store(mem)
    png = _make_png((123, 45, 67))
    row = storage.store_image(png, "race.png", "image/png", source="upload")
    key = storage.blob_key_for(row["file_path"])

    delete_entered = threading.Event()
    allow_delete_finish = threading.Event()

    def _slow_delete(_key):
        delete_entered.set()
        assert allow_delete_finish.wait(timeout=5.0)

    mem.on_delete = _slow_delete

    purge_done = threading.Event()

    def _run_purge():
        try:
            assert _purge_locked(row) is True
        finally:
            purge_done.set()

    t_purge = threading.Thread(target=_run_purge)
    t_purge.start()
    assert delete_entered.wait(timeout=5.0)

    # Start re-uploading the exact same image while purge is deleting the blob.
    reupload_holder: list[dict] = []

    def _run_reupload():
        reupload_holder.append(
            storage.store_image(png, "race.png", "image/png", source="upload")
        )

    t_reupload = threading.Thread(target=_run_reupload)
    t_reupload.start()
    # Give re-upload a moment to hit sha_lock; it must wait until purge finishes.
    time.sleep(0.05)
    assert not reupload_holder

    allow_delete_finish.set()
    t_purge.join(timeout=5.0)
    t_reupload.join(timeout=5.0)

    # After both finish, the DB row AND blob must both exist (blob was NOT lost).
    assert len(reupload_holder) == 1
    assert mem.exists(key) is True
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1
    assert storage._sha_locks == {}


# --- Missing thumbnail rebuild ----------------------------------------------


def test_missing_thumbnail_rebuilt_once_under_concurrency_from_s3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db = _setup_env(monkeypatch, tmp_path, cloud=True)
    from app import storage

    s3 = _make_s3_store(moto_endpoint)
    open_calls = 0
    open_lock = threading.Lock()
    orig_open = s3.open

    def _counting_open(key: str):
        nonlocal open_calls
        with open_lock:
            open_calls += 1
        time.sleep(0.05)
        return orig_open(key)

    monkeypatch.setattr(s3, "open", _counting_open)
    set_blob_store(s3)

    png = _make_png((250, 10, 10), size=(64, 48))
    row = storage.store_image(png, "thumb-test.png", "image/png", source="upload")
    thumb_path = db.THUMBS_DIR / f"{row['sha256']}.webp"
    assert thumb_path.is_file()

    # Delete local thumbnail to simulate an empty cache / container restart.
    thumb_path.unlink()
    assert not thumb_path.exists()

    with ThreadPoolExecutor(max_workers=6) as pool:
        paths = list(
            pool.map(
                lambda _: storage.ensure_thumbnail(row["sha256"], row["file_path"]),
                range(6),
            )
        )

    assert all(p == thumb_path for p in paths)
    assert thumb_path.is_file()
    assert open_calls == 1
    with Image.open(thumb_path) as im:
        assert im.format == "WEBP"


# --- Cloud streaming _serve & batch ZIP download ----------------------------


def test_cloud_serve_headers_streaming_304_and_thumb_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db = _setup_env(monkeypatch, tmp_path, cloud=True)
    from app import storage
    from app.main import app

    s3 = _make_s3_store(moto_endpoint)
    set_blob_store(s3)

    jpg = _make_jpg((180, 90, 40), size=(32, 24))
    row = storage.store_image(jpg, "My Photo.jpeg", "image/jpeg", source="upload")
    sha = row["sha256"]
    assert row["file_path"] == f"images/{sha}.jpg"

    # Remove local thumbnail so GET /thumb exercises rebuild from S3.
    (db.THUMBS_DIR / f"{sha}.webp").unlink()

    with TestClient(app, base_url="http://127.0.0.1") as client:
        # 1. Serve original without ?v= -> no-cache, ETag, Content-Length, filename
        r1 = client.get(f"/api/images/{row['id']}/file")
        assert r1.status_code == 200
        assert r1.content == jpg
        assert r1.headers["content-length"] == str(len(jpg))
        assert r1.headers["content-type"].startswith("image/jpeg")
        assert r1.headers["cache-control"] == "private, no-cache"
        assert r1.headers["etag"] == f'"{sha}"'
        assert "filename*=UTF-8''My%20Photo.jpeg" in r1.headers["content-disposition"]

        # 2. Serve original with matching ?v=<16+> -> immutable
        r2 = client.get(f"/api/images/{row['id']}/file?v={sha[:16]}")
        assert r2.status_code == 200
        assert r2.headers["cache-control"] == "private, max-age=31536000, immutable"
        assert r2.headers["etag"] == f'"{sha}"'
        assert r2.headers["content-length"] == str(len(jpg))

        # 3. 304 Not Modified when If-None-Match matches ETag
        r3 = client.get(
            f"/api/images/{row['id']}/file?v={sha[:16]}",
            headers={"If-None-Match": f'"{sha}"'},
        )
        assert r3.status_code == 304
        assert r3.content == b""
        assert r3.headers["etag"] == f'"{sha}"'
        assert r3.headers["cache-control"] == "private, max-age=31536000, immutable"

        # 4. Serve missing thumbnail -> rebuilt from S3 as WebP
        rt = client.get(f"/api/images/{row['id']}/thumb?v={sha[:16]}")
        assert rt.status_code == 200
        assert rt.headers["content-type"].startswith("image/webp")
        assert rt.headers["cache-control"] == "private, max-age=31536000, immutable"
        assert rt.headers["etag"].startswith(f'"{sha}-t')
        with Image.open(io.BytesIO(rt.content)) as im:
            assert im.format == "WEBP"


def test_cloud_batch_zip_streams_without_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    import tempfile

    _setup_env(monkeypatch, tmp_path, cloud=True)
    from app import storage
    from app.main import app

    s3 = _make_s3_store(moto_endpoint)
    set_blob_store(s3)

    img1 = _make_png((10, 20, 30))
    img2 = _make_jpg((40, 50, 60))
    r1 = storage.store_image(img1, "first.png", "image/png", source="upload")
    r2 = storage.store_image(img2, "../../escape.jpg", "image/jpeg", source="upload")

    # Guard against any temporary file creation during cloud batch download.
    def _no_temp_file(*_args, **_kwargs):
        raise AssertionError("NamedTemporaryFile must not be called in cloud batch_download")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", _no_temp_file)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.get(f"/api/images/batch-download?ids={r1['id']},{r2['id']},999999")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert resp.headers["content-disposition"] == "attachment; filename=images.zip"

    with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
        names = zf.namelist()
        assert names == [f"{r1['id']}_first.png", f"{r2['id']}_escape.jpg"]
        assert zf.read(names[0]) == img1
        assert zf.read(names[1]) == img2


# --- Purge (local vs cloud) & re-upload cancellation ------------------------


def test_local_purge_commits_db_before_deleting_blob(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _setup_env(monkeypatch, tmp_path, cloud=False)
    from app import storage
    from app.main import app

    mem = _MemoryBlobStore()
    db_row_seen_during_delete: list[bool] = []

    def _check_db_committed(key: str):
        with db.get_conn() as conn:
            exists = bool(conn.execute("SELECT 1 FROM images").fetchone())
            db_row_seen_during_delete.append(exists)

    mem.on_delete = _check_db_committed
    set_blob_store(mem)

    png = _make_png((5, 6, 7))
    row = storage.store_image(png, "purge-local.png", "image/png", source="upload")
    key = storage.blob_key_for(row["file_path"])
    thumb = db.THUMBS_DIR / f"{row['sha256']}.webp"
    assert mem.exists(key)
    assert thumb.is_file()

    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.delete(f"/api/images/{row['id']}/purge")
    assert resp.status_code == 200
    assert db_row_seen_during_delete == [False]
    assert mem.exists(key) is False
    assert not thumb.exists()


def test_cloud_purge_queues_pending_delete_and_reupload_cancels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db = _setup_env(monkeypatch, tmp_path, cloud=True)
    from app import storage
    from app.main import app

    s3 = _make_s3_store(moto_endpoint)
    set_blob_store(s3)

    png = _make_png((15, 25, 35))
    row = storage.store_image(png, "cloud-purge.png", "image/png", source="upload")
    sha = row["sha256"]
    key = storage.blob_key_for(row["file_path"])
    thumb = db.THUMBS_DIR / f"{sha}.webp"

    before = datetime.now(timezone.utc)
    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.delete(f"/api/images/{row['id']}/purge")
    assert resp.status_code == 200

    # S3 object MUST NOT be deleted immediately; local thumb is removed.
    assert s3.exists(key) is True
    assert not thumb.exists()

    with db.get_conn() as conn:
        assert conn.execute("SELECT 1 FROM images WHERE id = ?", (row["id"],)).fetchone() is None
        pending = conn.execute(
            "SELECT * FROM pending_object_deletes WHERE sha256 = ?", (sha,)
        ).fetchone()
    assert pending is not None
    assert pending["ext"] == "png"
    assert pending["byte_size"] == len(png)
    delete_after = datetime.fromisoformat(pending["delete_after"])
    delta = delete_after - before
    assert timedelta(days=13, hours=23) < delta < timedelta(days=14, minutes=5)

    # Re-uploading the same image in cloud mode cancels the pending delete.
    re_row = storage.store_image(png, "cloud-reupload.png", "image/png", source="upload")
    assert re_row["sha256"] == sha
    with db.get_conn() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM pending_object_deletes WHERE sha256 = ?", (sha,)
            ).fetchone()
            is None
        )


def test_cloud_empty_bin_queues_pending_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db = _setup_env(monkeypatch, tmp_path, cloud=True)
    from app import storage
    from app.main import app

    s3 = _make_s3_store(moto_endpoint)
    set_blob_store(s3)

    r1 = storage.store_image(_make_png((1, 1, 1)), "a.png", "image/png", source="upload")
    r2 = storage.store_image(_make_png((2, 2, 2)), "b.png", "image/png", source="upload")

    with TestClient(app, base_url="http://127.0.0.1") as client:
        assert client.delete(f"/api/images/{r1['id']}").status_code == 200
        assert client.delete(f"/api/images/{r2['id']}").status_code == 200
        resp = client.post("/api/images/bin/empty")
    assert resp.status_code == 200
    assert resp.json() == {"purged": 2}

    with db.get_conn() as conn:
        count = conn.execute("SELECT COUNT(*) FROM pending_object_deletes").fetchone()[0]
    assert count == 2
    assert s3.exists(storage.blob_key_for(r1["file_path"]))
    assert s3.exists(storage.blob_key_for(r2["file_path"]))


# --- Import atomicity & one-by-one streaming --------------------------------


def test_import_atomicity_and_upload_streaming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db = _setup_env(monkeypatch, tmp_path, cloud=True)
    from app import imported, storage
    from app.main import app

    s3 = _make_s3_store(moto_endpoint)
    set_blob_store(s3)

    png1 = _make_png((101, 102, 103))
    png2 = _make_png((201, 202, 203))

    with TestClient(app, base_url="http://127.0.0.1") as client:
        tag = client.post("/api/tags", json={"name": "batch"}).json()

        # Simulate failure inside imported.create_bare_record -> whole txn rolls back!
        def _fail_record(*_args, **_kwargs):
            raise RuntimeError("record failed")

        monkeypatch.setattr(imported, "create_bare_record", _fail_record)
        with pytest.raises(RuntimeError, match="record failed"):
            client.post(
                "/api/images/import",
                files=[("files", ("a.png", png1, "image/png"))],
                data={"tagId": str(tag["id"])},
            )
        with db.get_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM generations").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM image_tags").fetchone()[0] == 0

        monkeypatch.undo()
        # Re-establish setup after undo
        db = _setup_env(monkeypatch, tmp_path, cloud=True)
        set_blob_store(s3)
        r_imp = client.post(
            "/api/images/import",
            files=[
                ("files", ("a.png", png1, "image/png")),
                ("files", ("b.png", png2, "image/png")),
            ],
            data={"tagId": str(tag["id"])},
        )
        assert r_imp.status_code == 200
        assert r_imp.json()["imported"] == 2


# --- generate._read_inputs & _persist with BlobStore ------------------------


def test_generate_reads_inputs_and_persists_with_blobstore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db = _setup_env(monkeypatch, tmp_path, cloud=True)
    from app import provider_config, providers, storage
    from app.main import app

    s3 = _make_s3_store(moto_endpoint)
    set_blob_store(s3)

    inp_bytes = _make_png((33, 66, 99))
    inp_row = storage.store_image(inp_bytes, "in.png", "image/png", source="upload")
    out_bytes = _make_jpg((210, 120, 30))

    # Remove local original copy if any existed, proving _read_inputs reads via BlobStore.
    local_orig = db.IMAGES_DIR / f"{inp_row['sha256']}.png"
    assert not local_orig.exists()

    monkeypatch.setattr(provider_config, "is_enabled", lambda pid: pid == "vertex")
    monkeypatch.setattr(providers.vertex, "status", lambda: {"configured": True})

    seen_inputs: list[bytes] = []

    async def _fake_generate(*, images, **_kwargs):
        seen_inputs.extend(i.data for i in images)
        return providers.GenResult(
            status="success",
            raw_finish="STOP",
            image_bytes=out_bytes,
            image_mime="image/jpeg",
            text="done",
        )

    monkeypatch.setattr(providers.vertex, "generate", _fake_generate)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp = client.post(
            "/api/generate",
            json={
                "prompt": "test prompt",
                "provider": "vertex",
                "model": "gemini-3-pro-image",
                "inputImageIds": [inp_row["id"]],
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "success"
    assert seen_inputs == [inp_bytes]
    out_img = body["outputImage"]
    assert out_img is not None
    assert s3.exists(f"images/{out_img['sha256']}.jpg")

    # Now make BlobStore.put fail during _persist: generation history MUST still be recorded!
    mem = _MemoryBlobStore()
    mem.blobs[storage.blob_key_for(inp_row["file_path"])] = (inp_bytes, "image/png")

    def _fail_put(*_args):
        raise BlobUnavailable("bucket down")

    mem.on_put = _fail_put
    set_blob_store(mem)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        resp_fail = client.post(
            "/api/generate",
            json={
                "prompt": "put fails prompt",
                "provider": "vertex",
                "model": "gemini-3-pro-image",
                "inputImageIds": [inp_row["id"]],
            },
        )
    assert resp_fail.status_code == 200
    fail_body = resp_fail.json()
    assert fail_body["status"] == "error"
    assert "could not be stored" in (fail_body["message"] or "")
    assert fail_body["outputImage"] is None
    assert fail_body["generation"] is not None
    assert fail_body["generation"]["status"] == "error"
    assert fail_body["generation"]["output_image_id"] is None

    with db.get_conn() as conn:
        gen_row = conn.execute(
            "SELECT * FROM generations WHERE id = ?", (fail_body["generation"]["id"],)
        ).fetchone()
        assert gen_row is not None
        assert gen_row["prompt"] == "put fails prompt"
        assert gen_row["status"] == "error"
        assert gen_row["output_image_id"] is None
