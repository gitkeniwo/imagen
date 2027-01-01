"""Tests for P4-A cloud container boot flow, Litestream 0.5 config, and backup status."""
from __future__ import annotations

import importlib
import os
import sqlite3
import stat
import sys
import types
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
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


def _s3_client(endpoint: str):
    import boto3

    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id="test-ak-1234",
        aws_secret_access_key="test-sk-secret-5678",
    )


def _setup_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    moto_endpoint: str,
    *,
    separate_backup: bool = True,
    boot_mode: str | None = None,
):
    data_dir = tmp_path / "data"
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<html></html>", encoding="utf-8")

    media_bucket = f"imagen-media-{uuid.uuid4().hex[:10]}"
    s3 = _s3_client(moto_endpoint)
    s3.create_bucket(Bucket=media_bucket)

    backup_bucket = media_bucket
    if separate_backup:
        backup_bucket = f"imagen-backup-{uuid.uuid4().hex[:10]}"
        s3.create_bucket(Bucket=backup_bucket)

    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("IMAGEN_FRONTEND_DIST", str(dist_dir))
    monkeypatch.setenv("IMAGEN_MODE", "cloud")
    monkeypatch.setenv("IMAGEN_PUBLIC_URL", "https://imagen.example.com")
    monkeypatch.setenv("IMAGEN_SETUP_CODE", "setup-code-at-least-16-chars")
    monkeypatch.setenv("IMAGEN_S3_ENDPOINT", moto_endpoint)
    monkeypatch.setenv("IMAGEN_S3_REGION", "auto")
    monkeypatch.setenv("IMAGEN_S3_BUCKET", media_bucket)
    monkeypatch.setenv("IMAGEN_S3_PATH_STYLE", "1")
    monkeypatch.setenv("IMAGEN_S3_ACCESS_KEY_ID", "test-ak-1234")
    monkeypatch.setenv("IMAGEN_S3_SECRET_ACCESS_KEY", "test-sk-secret-5678")
    monkeypatch.delenv("IMAGEN_CLOUD_DEV", raising=False)
    monkeypatch.delenv("IMAGEN_DISABLE_LITESTREAM", raising=False)
    monkeypatch.delenv("IMAGEN_BIND_HOST", raising=False)
    monkeypatch.delenv("IMAGEN_PORT", raising=False)

    if separate_backup:
        monkeypatch.setenv("IMAGEN_BACKUP_S3_ENDPOINT", moto_endpoint)
        monkeypatch.setenv("IMAGEN_BACKUP_S3_REGION", "auto")
        monkeypatch.setenv("IMAGEN_BACKUP_S3_BUCKET", backup_bucket)
        monkeypatch.setenv("IMAGEN_BACKUP_S3_PATH_STYLE", "1")
        monkeypatch.setenv("IMAGEN_BACKUP_S3_ACCESS_KEY_ID", "backup-ak-9999")
        monkeypatch.setenv("IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY", "backup-sk-secret-0000")
    else:
        for var in (
            "IMAGEN_BACKUP_S3_ENDPOINT",
            "IMAGEN_BACKUP_S3_REGION",
            "IMAGEN_BACKUP_S3_BUCKET",
            "IMAGEN_BACKUP_S3_PATH_STYLE",
            "IMAGEN_BACKUP_S3_ACCESS_KEY_ID",
            "IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY",
        ):
            monkeypatch.delenv(var, raising=False)

    if boot_mode is None:
        monkeypatch.delenv("IMAGEN_BOOT", raising=False)
    else:
        monkeypatch.setenv("IMAGEN_BOOT", boot_mode)

    import app.blobstore as blobstore
    import app.cloud_boot as cloud_boot
    import app.cloud_config as cloud_config
    import app.cloud_schema as cloud_schema
    import app.db as db
    import app.schema_version as schema_version

    blobstore.set_blob_store(None)
    cloud_config.set_cloud_config(None)
    cloud_boot.clear_backup_status_cache()

    db.DATA_DIR = data_dir
    db.IMAGES_DIR = data_dir / "images"
    db.THUMBS_DIR = data_dir / "thumbs"
    db.DB_PATH = data_dir / "app.db"

    return data_dir, media_bucket, backup_bucket, s3, db, cloud_boot


def _write_fake_litestream(script_path: Path, body: str) -> str:
    script_path.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    script_path.chmod(0o755)
    return str(script_path)


def test_missing_db_without_imagen_boot_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, _bb, _s3, db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode=None
    )

    with pytest.raises(cloud_boot.BootError) as exc_info:
        cloud_boot.prepare_cloud_boot(config_dir=tmp_path)

    msg = str(exc_info.value)
    assert "IMAGEN_BOOT=restore" in msg
    assert "IMAGEN_BOOT=new" in msg
    assert not (data_dir / "app.db").exists()


def test_missing_db_invalid_imagen_boot_refuses_to_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, _bb, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode="overwrite"
    )

    with pytest.raises(cloud_boot.BootError, match="Invalid IMAGEN_BOOT"):
        cloud_boot.prepare_cloud_boot(config_dir=tmp_path)
    assert not (data_dir / "app.db").exists()


@pytest.mark.parametrize(
    ("target", "prefix"),
    [
        ("backup", "litestream/0001.ltx"),
        ("backup", "pre-upgrade/app-20261231-000000.db"),
        ("backup", "manual/app-manual.db"),
        ("media", f"images/{'a' * 64}.png"),
    ],
)
def test_boot_new_refuses_when_bucket_not_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_endpoint: str,
    target: str,
    prefix: str,
) -> None:
    data_dir, media_bucket, backup_bucket, s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, separate_backup=True, boot_mode="new"
    )
    bucket = backup_bucket if target == "backup" else media_bucket
    s3.put_object(Bucket=bucket, Key=prefix, Body=b"existing")

    with pytest.raises(cloud_boot.BootError, match="Refusing IMAGEN_BOOT=new"):
        cloud_boot.prepare_cloud_boot(config_dir=tmp_path)
    assert not (data_dir / "app.db").exists()


def test_boot_new_on_empty_bucket_initializes_fresh_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, media_bucket, _bb, _s3, db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode="new"
    )

    cfg, cfg_path, bind = cloud_boot.prepare_cloud_boot(config_dir=tmp_path)
    assert bind == ("0.0.0.0", "8000")
    assert cfg_path is not None and cfg_path.is_file()
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert (data_dir / "app.db").is_file()

    with db.get_conn() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {"images", "generations", "auth_passkeys", "pending_object_deletes"} <= tables
        mb_val = conn.execute(
            "SELECT value FROM settings WHERE key = 'media_bucket'"
        ).fetchone()["value"]
        assert mb_val == f"{moto_endpoint}|{media_bucket}"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert cfg.s3.bucket == media_bucket


def test_boot_new_without_setup_code_fails_before_creating_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, _bb, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode="new"
    )
    monkeypatch.delenv("IMAGEN_SETUP_CODE", raising=False)

    with pytest.raises(cloud_boot.BootError, match="IMAGEN_SETUP_CODE"):
        cloud_boot.prepare_cloud_boot(config_dir=tmp_path)
    assert not (data_dir / "app.db").exists()


def test_boot_restore_missing_backup_fails_without_creating_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, _bb, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode="restore"
    )
    fake_ls = _write_fake_litestream(
        tmp_path / "fake_litestream.py",
        # Simulate `litestream restore -if-replica-exists` when no replica exists:
        # exits 0 without writing the output file.
        "import sys\nsys.exit(0)",
    )

    with pytest.raises(cloud_boot.BootError, match="No Litestream backup found"):
        cloud_boot.prepare_cloud_boot(litestream_bin=fake_ls, config_dir=tmp_path)
    assert not (data_dir / "app.db").exists()


def test_boot_restore_corrupt_db_fails_without_creating_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, _bb, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode="restore"
    )
    fake_ls = _write_fake_litestream(
        tmp_path / "fake_litestream.py",
        """
import sys
from pathlib import Path
out = sys.argv[sys.argv.index("-o") + 1]
Path(out).write_bytes(b"not a valid sqlite database at all" * 10)
""",
    )

    with pytest.raises(cloud_boot.BootError):
        cloud_boot.prepare_cloud_boot(litestream_bin=fake_ls, config_dir=tmp_path)
    assert not (data_dir / "app.db").exists()
    # Temp restore files must be cleaned up.
    assert not list(data_dir.glob(".app-restore-*.db*"))


def test_boot_restore_nonzero_exit_fails_without_creating_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, _bb, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode="restore"
    )
    fake_ls = _write_fake_litestream(
        tmp_path / "fake_litestream.py",
        "import sys\nsys.exit(2)",
    )

    with pytest.raises(cloud_boot.BootError, match="exited with status 2"):
        cloud_boot.prepare_cloud_boot(litestream_bin=fake_ls, config_dir=tmp_path)
    assert not (data_dir / "app.db").exists()


def test_boot_restore_valid_backup_clears_sessions_and_tokens_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, _bb, _s3, db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode="restore"
    )

    # Build a valid source backup DB in a separate path, then remove app.db.
    source_backup = tmp_path / "backup_source.db"
    db.init_storage()
    from app.cloud_schema import init_cloud_schema

    init_cloud_schema()
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO images (sha256, filename, mime, width, height, byte_size, source, file_path, thumb_path, created_at)
               VALUES (?, 'kept.png', 'image/png', 10, 10, 123, 'upload', ?, 'thumbs/x.webp', '2026-12-31T00:00:00+00:00')""",
            ("b" * 64, f"images/{'b' * 64}.png"),
        )
        conn.execute(
            """INSERT INTO auth_passkeys (id, credential_id, public_key, sign_count, name, backed_up, created_at)
               VALUES ('pk1', X'0102', X'0304', 0, 'MacBook', 1, '2026-12-31T00:00:00+00:00')"""
        )
        conn.execute(
            """INSERT INTO auth_sessions (id, token_hash, kind, passkey_id, name, created_at, expires_at)
               VALUES ('sess1', 'hash1', 'passkey', 'pk1', 'Old Browser', '2026-12-31T00:00:00+00:00', '2027-01-31T00:00:00+00:00')"""
        )
        conn.execute(
            """INSERT INTO auth_tokens (id, token_hash, last4, name, created_at)
               VALUES ('tok1', 'tokhash1', 'abcd', 'Revoked Mac Token', '2026-12-31T00:00:00+00:00')"""
        )
        conn.execute(
            "UPDATE auth_state SET recovery_hash = 'rec_hash_keep', setup_done = 1 WHERE id = 1"
        )

    # Snapshot to source_backup and remove live data_dir/app.db*
    src = sqlite3.connect(data_dir / "app.db")
    dst = sqlite3.connect(source_backup)
    src.backup(dst)
    dst.close()
    src.close()
    for p in data_dir.glob("app.db*"):
        p.unlink()

    # Place stale WAL/SHM/journal sidecars next to target app.db (while app.db itself is absent)
    # and ensure the backup itself had WAL mode enabled with a session/token to scrub.
    (data_dir / "app.db-wal").write_bytes(b"stale-wal-bytes")
    (data_dir / "app.db-shm").write_bytes(b"stale-shm-bytes")
    (data_dir / "app.db-journal").write_bytes(b"stale-journal-bytes")

    fake_ls = _write_fake_litestream(
        tmp_path / "fake_litestream.py",
        f"""
import shutil, sys
out = sys.argv[sys.argv.index("-o") + 1]
shutil.copy2({str(source_backup)!r}, out)
""",
    )

    _cfg, _cfg_path, _bind = cloud_boot.prepare_cloud_boot(
        litestream_bin=fake_ls, config_dir=tmp_path
    )
    assert (data_dir / "app.db").is_file()
    assert not (data_dir / "app.db-wal").exists()
    assert not (data_dir / "app.db-shm").exists()
    assert not (data_dir / "app.db-journal").exists()

    # Verify via raw read-only open (no WAL replay) that main DB file has scrubbed tokens.
    with sqlite3.connect(f"file:{data_dir / 'app.db'}?mode=ro", uri=True) as ro:
        assert ro.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] == 0
        assert ro.execute("SELECT COUNT(*) FROM auth_tokens").fetchone()[0] == 0

    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM auth_passkeys").fetchone()[0] == 1
        assert (
            conn.execute("SELECT recovery_hash FROM auth_state WHERE id = 1").fetchone()[0]
            == "rec_hash_keep"
        )
        assert conn.execute("SELECT COUNT(*) FROM auth_sessions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM auth_tokens").fetchone()[0] == 0


def test_existing_db_ignores_imagen_boot_and_checks_schema_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str, caplog
) -> None:
    data_dir, _mb, backup_bucket, s3, db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode="new"
    )
    db.init_storage()
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO images (sha256, filename, mime, width, height, byte_size, source, file_path, thumb_path, created_at)
               VALUES (?, 'existing.png', 'image/png', 10, 10, 50, 'upload', ?, 'thumbs/c.webp', '2026-12-31T00:00:00+00:00')""",
            ("c" * 64, f"images/{'c' * 64}.png"),
        )

    # Even though IMAGEN_BOOT=new and DB exists, it warns and leaves DB intact.
    cloud_boot.prepare_cloud_boot(config_dir=tmp_path)
    assert "ignoring IMAGEN_BOOT=new" in caplog.text
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM images").fetchone()[0] == 1
    assert s3.list_objects_v2(Bucket=backup_bucket, Prefix="pre-upgrade/").get("KeyCount", 0) == 0

    # Newer user_version > SCHEMA_VERSION refuses to start.
    with sqlite3.connect(data_dir / "app.db") as raw_conn:
        raw_conn.execute("PRAGMA user_version = 999")
    with pytest.raises(cloud_boot.BootError, match="newer than application version"):
        cloud_boot.prepare_cloud_boot(config_dir=tmp_path)


def test_existing_db_rejects_empty_non_sqlite_and_non_imagen_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, _bb, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode=None
    )
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "app.db"

    # 1. 0-byte file
    db_path.write_bytes(b"")
    with pytest.raises(cloud_boot.BootError, match="empty \\(0 bytes\\)"):
        cloud_boot.prepare_cloud_boot(config_dir=tmp_path)

    # 2. Non-SQLite file
    db_path.write_bytes(b"not a sqlite file" * 4)
    with pytest.raises(cloud_boot.BootError, match="valid SQLite format 3"):
        cloud_boot.prepare_cloud_boot(config_dir=tmp_path)

    # 3. Valid SQLite file without Imagen tables
    db_path.unlink()
    with sqlite3.connect(db_path) as foreign:
        foreign.execute("CREATE TABLE other (x INTEGER)")
    with pytest.raises(cloud_boot.BootError, match="missing required tables"):
        cloud_boot.prepare_cloud_boot(config_dir=tmp_path)


def test_pre_upgrade_backup_uploads_prunes_to_7_and_aborts_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, backup_bucket, s3, db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, separate_backup=True, boot_mode=None
    )
    db.init_storage()
    with sqlite3.connect(data_dir / "app.db") as raw_conn:
        raw_conn.execute("PRAGMA user_version = 0")

    # Seed 8 existing pre-upgrade backups + 1 unrelated object under pre-upgrade/
    existing_keys = [
        f"pre-upgrade/app-2026120{i}-000000.db" for i in range(1, 9)
    ]
    for k in existing_keys:
        s3.put_object(Bucket=backup_bucket, Key=k, Body=b"old-backup")
    s3.put_object(Bucket=backup_bucket, Key="pre-upgrade/notes.txt", Body=b"keep-me")

    cloud_boot.prepare_cloud_boot(config_dir=tmp_path)

    listed = s3.list_objects_v2(Bucket=backup_bucket, Prefix="pre-upgrade/")
    keys = sorted(obj["Key"] for obj in listed.get("Contents", []))
    app_backups = [k for k in keys if k.endswith(".db")]
    assert len(app_backups) == 7
    # Oldest 2 (20261201 and 20261202) were pruned; newest 6 + newly uploaded remain.
    assert existing_keys[0] not in app_backups
    assert existing_keys[1] not in app_backups
    assert existing_keys[2] in app_backups
    assert "pre-upgrade/notes.txt" in keys

    # Verify uploaded backup passes SQLite integrity_check.
    newest_key = app_backups[-1]
    downloaded = tmp_path / "downloaded_pre_upgrade.db"
    downloaded.write_bytes(
        s3.get_object(Bucket=backup_bucket, Key=newest_key)["Body"].read()
    )
    with sqlite3.connect(downloaded) as check_conn:
        assert check_conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]

    # Upload failure aborts without touching app.db (user_version stays 0).
    def _broken_s3(_cfg):
        client = MagicMock()
        client.put_object.side_effect = RuntimeError("bucket unreachable")
        return client

    with pytest.raises(cloud_boot.BootError, match="aborting migration and startup"):
        cloud_boot.prepare_cloud_boot(
            s3_client_factory=_broken_s3, config_dir=tmp_path
        )
    with sqlite3.connect(data_dir / "app.db") as check_raw:
        assert check_raw.execute("PRAGMA user_version").fetchone()[0] == 0


def test_litestream_05_config_and_exec_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, backup_bucket, _s3, db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, separate_backup=True, boot_mode="new"
    )

    cfg, cfg_path, (bind_host, port) = cloud_boot.prepare_cloud_boot(config_dir=tmp_path)
    assert cfg_path is not None
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    parsed = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert "addr" not in parsed
    assert parsed["snapshot"] == {"interval": "24h", "retention": "168h"}
    assert len(parsed["dbs"]) == 1
    db_entry = parsed["dbs"][0]
    assert db_entry["path"] == str(data_dir / "app.db")
    replica = db_entry["replica"]
    assert replica == {
        "type": "s3",
        "bucket": backup_bucket,
        "path": "litestream",
        "endpoint": moto_endpoint,
        "region": "auto",
        "force-path-style": True,
        "access-key-id": "backup-ak-9999",
        "secret-access-key": "backup-sk-secret-0000",
    }

    argv = cloud_boot.build_exec_command(cfg, cfg_path, bind_host=bind_host, port=port)
    assert argv[:4] == ["litestream", "replicate", "-config", str(cfg_path)]
    assert "-no-expand-env" in argv
    assert "-exec" in argv
    exec_cmd = argv[argv.index("-exec") + 1]
    assert "uvicorn app.main:app --host 0.0.0.0 --port 8000" in exec_cmd
    assert "--timeout-graceful-shutdown" in exec_cmd

    # Dev override disables litestream only when IMAGEN_CLOUD_DEV=1
    monkeypatch.setenv("IMAGEN_CLOUD_DEV", "1")
    monkeypatch.setenv("IMAGEN_PUBLIC_URL", "http://localhost:8000")
    monkeypatch.setenv("IMAGEN_DISABLE_LITESTREAM", "1")
    dev_cfg = cloud_boot.load_cloud_config()
    dev_argv = cloud_boot.build_exec_command(dev_cfg, None, bind_host="127.0.0.1", port="8000")
    assert dev_argv[0] == "uvicorn"
    assert "--host" in dev_argv and "127.0.0.1" in dev_argv


def test_drop_privileges_if_root_chowns_data_dir_and_switches_uid_gid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    _data_dir, _mb, _bb, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint
    )
    vol = tmp_path / "mounted_data"
    (vol / "thumbs").mkdir(parents=True)
    (vol / "lost+found").mkdir(parents=True)
    (vol / "lost+found" / "orphan").write_bytes(b"x")
    db_file = vol / "app.db"
    db_file.write_bytes(b"sqlite")

    chown_calls: list[tuple[Path, int, int]] = []
    calls: list[tuple[str, object]] = []

    monkeypatch.setattr(os, "geteuid", lambda: 0)

    real_lstat = os.lstat

    def _fake_lstat(path):
        real = real_lstat(path)
        return types.SimpleNamespace(st_uid=0, st_gid=0, st_mode=real.st_mode)

    def _fake_chown(path, uid, gid, follow_symlinks=True):
        chown_calls.append((Path(path), uid, gid))

    monkeypatch.setattr(os, "lstat", _fake_lstat)
    monkeypatch.setattr(os, "chown", _fake_chown)
    monkeypatch.setattr(os, "initgroups", lambda user, gid: calls.append(("initgroups", (user, gid))))
    monkeypatch.setattr(os, "setgid", lambda gid: calls.append(("setgid", gid)))
    monkeypatch.setattr(os, "setuid", lambda uid: calls.append(("setuid", uid)))

    fake_pwd = types.SimpleNamespace(
        getpwnam=lambda name: types.SimpleNamespace(
            pw_uid=1000, pw_gid=1000, pw_dir="/app"
        )
    )
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)

    cloud_boot.drop_privileges_if_root(vol, username="imagen")
    assert (vol, 1000, 1000) in chown_calls
    assert (vol / "thumbs", 1000, 1000) in chown_calls
    assert (db_file, 1000, 1000) in chown_calls
    assert (vol / "lost+found", 1000, 1000) not in chown_calls
    assert (vol / "lost+found" / "orphan", 1000, 1000) not in chown_calls
    assert calls == [
        ("initgroups", ("imagen", 1000)),
        ("setgid", 1000),
        ("setuid", 1000),
    ]

    # chown OSError surfaces cleanly as BootError
    monkeypatch.setattr(
        os, "chown", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("denied"))
    )
    with pytest.raises(cloud_boot.BootError, match="Failed to chown"):
        cloud_boot.drop_privileges_if_root(vol, username="imagen")


def test_backup_status_idle_syncing_lagging_unavailable_and_30s_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    _data_dir, _mb, backup_bucket, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, separate_backup=True
    )
    from app.cloud_config import load_cloud_config

    cfg = load_cloud_config()
    now = datetime(2027, 1, 10, 12, 0, 0, tzinfo=timezone.utc)

    # Mock paginated list_objects_v2 so we can control LastModified & count S3 queries.
    pages_payload = [{"Contents": []}]
    list_calls = 0

    class _FakePaginator:
        def paginate(self, **_kwargs):
            nonlocal list_calls
            list_calls += 1
            return list(pages_payload)

    fake_client = MagicMock()
    fake_client.get_paginator.return_value = _FakePaginator()
    factory = lambda _s3_cfg: fake_client

    # 1. Empty litestream/ -> unknown
    res_empty = cloud_boot.query_backup_status(
        cfg, now.isoformat(timespec="seconds"), s3_client_factory=factory, now=now
    )
    assert res_empty["status"] == "unknown"
    assert res_empty["last_backup_at"] is None
    assert list_calls == 1

    # 2. Cached within 30s -> no extra S3 call
    res_cached = cloud_boot.query_backup_status(
        cfg, now.isoformat(timespec="seconds"), s3_client_factory=factory, now=now
    )
    assert res_cached["status"] == "unknown"
    assert list_calls == 1

    # 3. Idle library: backup is 10 days old, last write was 11 days ago -> up_to_date
    cloud_boot.clear_backup_status_cache()
    backup_10d_ago = now - timedelta(days=10)
    write_11d_ago = (now - timedelta(days=11)).isoformat(timespec="seconds")
    pages_payload = [
        {"Contents": [{"Key": "litestream/0001.ltx", "LastModified": backup_10d_ago}]}
    ]
    res_idle = cloud_boot.query_backup_status(
        cfg, write_11d_ago, s3_client_factory=factory, now=now
    )
    assert res_idle["status"] == "up_to_date"
    assert res_idle["last_backup_at"] == backup_10d_ago.isoformat(timespec="seconds")
    assert list_calls == 2

    # 4. Idle > 10 min (even 10 days!) + fresh write 1 min ago -> syncing (NOT lagging!)
    write_1m_ago = (now - timedelta(minutes=1)).isoformat(timespec="seconds")
    res_idle_then_fresh = cloud_boot.query_backup_status(
        cfg, write_1m_ago, s3_client_factory=factory, now=now
    )
    assert res_idle_then_fresh["status"] == "syncing"
    assert res_idle_then_fresh["last_backup_at"] == backup_10d_ago.isoformat(timespec="seconds")

    # Continuous fresh writes without backup advancing still flag lagging once > 5 min elapse
    # since the first unbacked write.
    later = now + timedelta(minutes=6)
    write_later = (later - timedelta(seconds=10)).isoformat(timespec="seconds")
    res_still_unbacked = cloud_boot.query_backup_status(
        cfg, write_later, s3_client_factory=factory, now=later
    )
    assert res_still_unbacked["status"] == "lagging"

    # 5. Unbacked write > 5 min ago -> lagging immediately
    cloud_boot.clear_backup_status_cache()
    backup_10m_ago = now - timedelta(minutes=10)
    write_6m_ago = (now - timedelta(minutes=6)).isoformat(timespec="seconds")
    pages_payload = [
        {"Contents": [{"Key": "litestream/0002.ltx", "LastModified": backup_10m_ago}]}
    ]
    res_lagging = cloud_boot.query_backup_status(
        cfg, write_6m_ago, s3_client_factory=factory, now=now
    )
    assert res_lagging["status"] == "lagging"
    assert res_lagging["last_backup_at"] == backup_10m_ago.isoformat(timespec="seconds")

    # 6. Cache expires after 30s -> S3 queried again
    mono_vals = iter([1000.0, 1000.0, 1031.0, 1031.0, 1060.0, 1060.0])
    monkeypatch.setattr(cloud_boot.time, "monotonic", lambda: next(mono_vals))
    cloud_boot.clear_backup_status_cache()
    before_calls = list_calls
    cloud_boot.query_backup_status(cfg, write_1m_ago, s3_client_factory=factory, now=now)
    assert list_calls == before_calls + 1
    cloud_boot.query_backup_status(cfg, write_1m_ago, s3_client_factory=factory, now=now)
    assert list_calls == before_calls + 2

    # 7. S3 error -> unavailable
    cloud_boot.clear_backup_status_cache()

    def _failing_factory(_s3_cfg):
        raise RuntimeError("s3 timeout")

    res_err = cloud_boot.query_backup_status(
        cfg, write_1m_ago, s3_client_factory=_failing_factory, now=now
    )
    assert res_err == {
        "status": "unavailable",
        "last_backup_at": None,
        "last_write_at": write_1m_ago,
    }


def test_storage_endpoint_reports_litestream_backup_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _mb, backup_bucket, s3, db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, separate_backup=True, boot_mode="new"
    )
    cloud_boot.prepare_cloud_boot(config_dir=tmp_path)

    import app.cloud_auth as cloud_auth
    import app.main as main_mod

    importlib.reload(cloud_auth)
    importlib.reload(main_mod)

    tok = cloud_auth.create_access_token("Mac", None)["token"]

    with TestClient(main_mod.app, base_url="https://imagen.example.com") as client:
        # Warm up auth token last_used_at write, then backdate DB mtime and upload
        # a newer Litestream object so the test is deterministic across second boundaries.
        assert client.get("/api/session", headers={"Authorization": f"Bearer {tok}"}).status_code == 200
        past_ts = datetime.now(timezone.utc).timestamp() - 10
        for p in (data_dir / "app.db", data_dir / "app.db-wal"):
            if p.exists():
                os.utime(p, (past_ts, past_ts))
        s3.put_object(Bucket=backup_bucket, Key="litestream/00000001.ltx", Body=b"ltx")
        cloud_boot.clear_backup_status_cache()

        r = client.get("/api/storage", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 200
        backup = r.json()["backup"]
        assert backup["status"] == "up_to_date"
        assert backup["last_backup_at"] is not None
        assert "backup-sk-secret-0000" not in r.text


def test_main_entrypoint_handles_errors_and_execs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    _data_dir, _mb, _bb, _s3, _db, cloud_boot = _setup_env(
        monkeypatch, tmp_path, moto_endpoint, boot_mode=None
    )

    # Error path returns exit code 1 without calling execvp.
    exec_calls: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(os, "execvp", lambda file, args: exec_calls.append((file, list(args))))
    assert cloud_boot.main() == 1
    assert exec_calls == []

    # Success path calls os.execvp with litestream replicate.
    monkeypatch.setenv("IMAGEN_BOOT", "new")
    monkeypatch.setattr(cloud_boot, "drop_privileges_if_root", lambda *_a, **_kw: None)
    assert cloud_boot.main() == 0
    assert len(exec_calls) == 1
    exe, argv = exec_calls[0]
    assert exe == "litestream"
    assert argv[0:3] == ["litestream", "replicate", "-config"]


def test_dockerfile_stages_checksums_and_privacy() -> None:
    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    stages = [
        line.split()[-1]
        for line in dockerfile.splitlines()
        if line.strip().upper().startswith("FROM ") and " AS " in line.upper()
    ]
    assert stages == ["frontend", "base", "cloud", "runtime"]
    assert "ghcr.io/astral-sh/uv:latest" not in dockerfile
    assert "0.5.22" in dockerfile
    assert "6e2fc603fd43f5d25ec6a2f713223f49b3538e3993c2846423b72f2791b445a2" in dockerfile
    assert "de56caec7099680adaf9984104215d2a9e7505f7fe66a2b53b134fdd024c6ac2" in dockerfile
    assert "sha256sum -c -" in dockerfile
    assert "uv sync --frozen --no-dev --group cloud" in dockerfile
    assert "useradd" in dockerfile and "imagen" in dockerfile
    assert "python" in dockerfile and "app.cloud_boot" in dockerfile
    assert "http://127.0.0.1:8000/api/health" in dockerfile
    assert "fly" not in dockerfile.lower()


def test_litestream_intervals_can_be_set_by_environment(monkeypatch, tmp_path):
    cloud_boot = importlib.import_module("app.cloud_boot")

    class S3:
        bucket, endpoint, region, path_style = "b", "http://x", "r", True
        access_key_id = secret_access_key = "x"

    text = cloud_boot.render_litestream_config(tmp_path / "app.db", S3())
    assert "sync-interval: 10s" in text and "l0-retention-check-interval: 1h" in text

    monkeypatch.setenv("IMAGEN_LITESTREAM_SYNC_INTERVAL", "1m")
    monkeypatch.setenv("IMAGEN_LITESTREAM_COMPACTION", "10m, 2h")
    text = cloud_boot.render_litestream_config(tmp_path / "app.db", S3())
    assert "sync-interval: 1m" in text
    assert "levels:\n  - interval: 10m\n  - interval: 2h\nsnapshot:" in text

    monkeypatch.setenv("IMAGEN_LITESTREAM_L0_CHECK_INTERVAL", "0s")
    with pytest.raises(cloud_boot.BootError):
        cloud_boot.render_litestream_config(tmp_path / "app.db", S3())
