"""Tests for P4-B delayed S3 object deletion (cloud_cleanup.py)."""
from __future__ import annotations

import hashlib
import importlib
import io
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(scope="module", autouse=True)
def _isolate_sys_modules():
    """Keep app/boto3 imports isolated from sibling test modules."""
    pre_existing = set(sys.modules.keys())
    yield
    if "app.blobstore" in sys.modules:
        sys.modules["app.blobstore"].set_blob_store(None)
    if "app.cloud_config" in sys.modules:
        sys.modules["app.cloud_config"].set_cloud_config(None)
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


def _create_bucket(endpoint: str, bucket: str) -> None:
    import boto3

    boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="test-ak",
        aws_secret_access_key="test-sk",
    ).create_bucket(Bucket=bucket)


def _make_png(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(buf, format="PNG")
    return buf.getvalue()


def _setup_cloud_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    moto_endpoint: str,
):
    data_dir = tmp_path / "cloud_data"
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<html></html>", encoding="utf-8")

    bucket = f"imagen-media-{uuid.uuid4().hex[:10]}"
    _create_bucket(moto_endpoint, bucket)

    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("IMAGEN_FRONTEND_DIST", str(dist_dir))
    monkeypatch.setenv("IMAGEN_MODE", "cloud")
    monkeypatch.setenv("IMAGEN_PUBLIC_URL", "https://imagen.example.com")
    monkeypatch.setenv("IMAGEN_SETUP_CODE", "setup-code-at-least-16-chars")
    monkeypatch.setenv("IMAGEN_S3_ENDPOINT", moto_endpoint)
    monkeypatch.setenv("IMAGEN_S3_REGION", "auto")
    monkeypatch.setenv("IMAGEN_S3_BUCKET", bucket)
    monkeypatch.setenv("IMAGEN_S3_PATH_STYLE", "1")
    monkeypatch.setenv("IMAGEN_S3_ACCESS_KEY_ID", "test-ak-1234")
    monkeypatch.setenv("IMAGEN_S3_SECRET_ACCESS_KEY", "test-sk-secret")

    import app.blobstore as blobstore
    import app.cloud_cleanup as cloud_cleanup
    import app.cloud_config as cloud_config
    import app.cloud_schema as cloud_schema
    import app.db as db
    import app.routes.images as images_route
    import app.storage as storage

    blobstore.set_blob_store(None)
    cloud_config.set_cloud_config(None)

    db.DATA_DIR = data_dir
    db.IMAGES_DIR = data_dir / "images"
    db.THUMBS_DIR = data_dir / "thumbs"
    db.DB_PATH = data_dir / "app.db"

    db.init_storage()
    cloud_schema.init_cloud_schema()
    cloud_cleanup.reset_clock_guard()

    store = blobstore.S3BlobStore(
        endpoint=moto_endpoint,
        region="auto",
        bucket=bucket,
        access_key_id="test-ak-1234",
        secret_access_key="test-sk-secret",
        path_style=True,
    )
    blobstore.set_blob_store(store)
    return db, storage, blobstore, cloud_cleanup, store


def test_due_deletes_removed_from_s3_and_table_while_not_due_preserved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db, storage, _blobstore, cloud_cleanup, store = _setup_cloud_env(
        monkeypatch, tmp_path, moto_endpoint
    )

    due_img = storage.store_image(_make_png((10, 20, 30)), "due.png", "image/png", "upload")
    future_img = storage.store_image(
        _make_png((40, 50, 60)), "future.png", "image/png", "upload"
    )

    import app.main as main_mod

    importlib.reload(main_mod)
    with TestClient(main_mod.app, base_url="https://imagen.example.com"):
        pass

    # Purge both images directly via routes/images._purge_locked
    from app.routes.images import _purge_locked

    assert _purge_locked(due_img) is True
    assert _purge_locked(future_img) is True

    now = datetime(2027, 1, 20, 12, 0, 0, tzinfo=timezone.utc)
    past_due = (now - timedelta(hours=1)).isoformat(timespec="microseconds")
    still_future = (now + timedelta(days=13)).isoformat(timespec="microseconds")
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE pending_object_deletes SET delete_after = ? WHERE sha256 = ?",
            (past_due, due_img["sha256"]),
        )
        conn.execute(
            "UPDATE pending_object_deletes SET delete_after = ? WHERE sha256 = ?",
            (still_future, future_img["sha256"]),
        )

    summary = cloud_cleanup.run_pending_deletes_once(now=now)
    assert summary == {
        "checked": 1,
        "deleted": 1,
        "cancelled": 0,
        "failed": 0,
        "skipped_clock_rollback": False,
    }

    assert not store.exists(storage.blob_key_for(due_img["file_path"]))
    assert store.exists(storage.blob_key_for(future_img["file_path"]))

    with db.get_conn() as conn:
        rows = conn.execute("SELECT sha256 FROM pending_object_deletes").fetchall()
    assert [r["sha256"] for r in rows] == [future_img["sha256"]]


def test_reupload_and_live_reference_cancel_delete_and_preserve_s3_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db, storage, _blobstore, cloud_cleanup, store = _setup_cloud_env(
        monkeypatch, tmp_path, moto_endpoint
    )
    from app.routes.images import _purge_locked

    png1 = _make_png((11, 22, 33))
    row1 = storage.store_image(png1, "reupload.png", "image/png", "upload")
    assert _purge_locked(row1) is True

    # Re-uploading via store_image cancels pending_object_deletes immediately.
    restored = storage.store_image(png1, "reupload.png", "image/png", "upload")
    assert restored["sha256"] == row1["sha256"]
    with db.get_conn() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM pending_object_deletes WHERE sha256 = ?",
                (row1["sha256"],),
            ).fetchone()
            is None
        )

    # Also test defensive re-check when a due row coexists with a live images row.
    png2 = _make_png((77, 88, 99))
    row2 = storage.store_image(png2, "live.png", "image/png", "upload")
    now = datetime(2027, 1, 20, 12, 0, 0, tzinfo=timezone.utc)
    past_due = (now - timedelta(hours=2)).isoformat(timespec="microseconds")
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO pending_object_deletes (sha256, ext, byte_size, delete_after)
               VALUES (?, 'png', ?, ?)""",
            (row2["sha256"], row2["byte_size"], past_due),
        )

    summary = cloud_cleanup.run_pending_deletes_once(now=now)
    assert summary == {
        "checked": 1,
        "deleted": 0,
        "cancelled": 1,
        "failed": 0,
        "skipped_clock_rollback": False,
    }
    assert store.exists(storage.blob_key_for(row2["file_path"]))
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_object_deletes").fetchone()[0] == 0


def test_batch_cap_500_processes_oldest_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db, _storage, blobstore, cloud_cleanup, _store = _setup_cloud_env(
        monkeypatch, tmp_path, moto_endpoint
    )

    deleted_keys: list[str] = []

    class _TrackingStore:
        def delete(self, key: str) -> None:
            deleted_keys.append(key)

    blobstore.set_blob_store(_TrackingStore())

    base = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(505):
        sha = hashlib.sha256(f"item-{i}".encode()).hexdigest()
        due = (base + timedelta(minutes=i)).isoformat(timespec="microseconds")
        rows.append((sha, "png", 100 + i, due))

    with db.get_conn() as conn:
        conn.executemany(
            "INSERT INTO pending_object_deletes (sha256, ext, byte_size, delete_after) VALUES (?, ?, ?, ?)",
            rows,
        )

    run_now = base + timedelta(days=1)
    first = cloud_cleanup.run_pending_deletes_once(now=run_now)
    assert first == {
        "checked": 500,
        "deleted": 500,
        "cancelled": 0,
        "failed": 0,
        "skipped_clock_rollback": False,
    }
    assert len(deleted_keys) == 500
    assert deleted_keys[0] == f"images/{rows[0][0]}.png"
    assert deleted_keys[-1] == f"images/{rows[499][0]}.png"

    with db.get_conn() as conn:
        remaining = conn.execute(
            "SELECT sha256 FROM pending_object_deletes ORDER BY delete_after ASC"
        ).fetchall()
    assert [r["sha256"] for r in remaining] == [r[0] for r in rows[500:]]

    second = cloud_cleanup.run_pending_deletes_once(now=run_now + timedelta(seconds=1))
    assert second == {
        "checked": 5,
        "deleted": 5,
        "cancelled": 0,
        "failed": 0,
        "skipped_clock_rollback": False,
    }
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_object_deletes").fetchone()[0] == 0


def test_s3_failure_retains_row_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db, storage, blobstore, cloud_cleanup, store = _setup_cloud_env(
        monkeypatch, tmp_path, moto_endpoint
    )
    from app.routes.images import _purge_locked

    r1 = storage.store_image(_make_png((1, 2, 3)), "fail.png", "image/png", "upload")
    r2 = storage.store_image(_make_png((4, 5, 6)), "ok.png", "image/png", "upload")
    assert _purge_locked(r1) is True
    assert _purge_locked(r2) is True

    now = datetime(2027, 1, 20, 12, 0, 0, tzinfo=timezone.utc)
    due1 = (now - timedelta(hours=2)).isoformat(timespec="microseconds")
    due2 = (now - timedelta(hours=1)).isoformat(timespec="microseconds")
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE pending_object_deletes SET delete_after = ? WHERE sha256 = ?",
            (due1, r1["sha256"]),
        )
        conn.execute(
            "UPDATE pending_object_deletes SET delete_after = ? WHERE sha256 = ?",
            (due2, r2["sha256"]),
        )

    fail_key = storage.blob_key_for(r1["file_path"])
    real_delete = store.delete

    def _flaky_delete(key: str) -> None:
        if key == fail_key:
            raise blobstore.BlobUnavailable("temporary S3 outage")
        real_delete(key)

    monkeypatch.setattr(store, "delete", _flaky_delete)
    first = cloud_cleanup.run_pending_deletes_once(now=now)
    assert first == {
        "checked": 2,
        "deleted": 1,
        "cancelled": 0,
        "failed": 1,
        "skipped_clock_rollback": False,
    }
    assert store.exists(fail_key)
    assert not store.exists(storage.blob_key_for(r2["file_path"]))
    with db.get_conn() as conn:
        remaining = conn.execute("SELECT sha256 FROM pending_object_deletes").fetchall()
    assert [r["sha256"] for r in remaining] == [r1["sha256"]]

    # Retry succeeds once S3 recovers.
    monkeypatch.setattr(store, "delete", real_delete)
    retry = cloud_cleanup.run_pending_deletes_once(now=now + timedelta(minutes=1))
    assert retry == {
        "checked": 1,
        "deleted": 1,
        "cancelled": 0,
        "failed": 0,
        "skipped_clock_rollback": False,
    }
    assert not store.exists(fail_key)
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_object_deletes").fetchone()[0] == 0


def test_clock_rollback_guard_refuses_premature_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    db, storage, _blobstore, cloud_cleanup, store = _setup_cloud_env(
        monkeypatch, tmp_path, moto_endpoint
    )
    from app.routes.images import _purge_locked

    row = storage.store_image(_make_png((9, 8, 7)), "clock.png", "image/png", "upload")
    assert _purge_locked(row) is True

    # Set delete_after beyond t_high initially, advance high-water clock to Jan 20.
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE pending_object_deletes SET delete_after = ? WHERE sha256 = ?",
            ("2027-01-25T00:00:00.000000+00:00", row["sha256"]),
        )
    t_high = datetime(2027, 1, 20, 12, 0, 0, tzinfo=timezone.utc)
    initial = cloud_cleanup.run_pending_deletes_once(now=t_high)
    assert initial["skipped_clock_rollback"] is False
    assert initial["deleted"] == 0

    # Set delete_after to Jan 16, then simulate wall clock jumping backward to Jan 18
    # (which is >= delete_after, so only the high-water guard stops premature deletion).
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE pending_object_deletes SET delete_after = ? WHERE sha256 = ?",
            ("2027-01-16T00:00:00.000000+00:00", row["sha256"]),
        )

    t_rolled_back = datetime(2027, 1, 18, 12, 0, 0, tzinfo=timezone.utc)
    blocked = cloud_cleanup.run_pending_deletes_once(now=t_rolled_back)
    assert blocked == {
        "checked": 0,
        "deleted": 0,
        "cancelled": 0,
        "failed": 0,
        "skipped_clock_rollback": True,
    }
    assert store.exists(storage.blob_key_for(row["file_path"]))
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pending_object_deletes").fetchone()[0] == 1

    # Once clock catches up past the high-water mark (even with a naive UTC datetime),
    # deletion proceeds.
    t_recovered = datetime(2027, 1, 20, 12, 5, 0)
    resumed = cloud_cleanup.run_pending_deletes_once(now=t_recovered)
    assert resumed == {
        "checked": 1,
        "deleted": 1,
        "cancelled": 0,
        "failed": 0,
        "skipped_clock_rollback": False,
    }
    assert not store.exists(storage.blob_key_for(row["file_path"]))


def test_background_task_starts_and_stops_cleanly_in_cloud_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    _db, _storage, _blobstore, cloud_cleanup, _store = _setup_cloud_env(
        monkeypatch, tmp_path, moto_endpoint
    )
    import app.main as main_mod

    importlib.reload(main_mod)
    assert len(cloud_cleanup._loop_tasks) == 0
    with TestClient(main_mod.app, base_url="https://imagen.example.com"):
        assert len(cloud_cleanup._loop_tasks) == 1
    assert len(cloud_cleanup._loop_tasks) == 0
