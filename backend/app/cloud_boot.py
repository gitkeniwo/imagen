"""Cloud container boot sequence, Litestream 0.5 config, pre-upgrade backup, and status."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from . import db
from .cloud_config import (
    MIN_SETUP_CODE_LEN,
    CloudConfig,
    CloudConfigError,
    S3Config,
    check_dev_bind_host,
    load_cloud_config,
    materialize_google_credentials,
    set_cloud_config,
    verify_media_bucket,
)
from .cloud_schema import init_cloud_schema
from .schema_version import SCHEMA_VERSION

logger = logging.getLogger("imagen.cloud_boot")

PRE_UPGRADE_KEEP = 7
BACKUP_STATUS_CACHE_TTL_S = 30.0
BACKUP_LAGGING_THRESHOLD = timedelta(minutes=5)

_PRE_UPGRADE_KEY_RE = re.compile(r"^pre-upgrade/app-\d{8}-\d{6}\.db$")
_BIND_HOST_RE = re.compile(r"^[A-Za-z0-9.\-:]+$")
_SQLITE_HEADER = b"SQLite format 3\x00"
_REQUIRED_TABLES = frozenset({"images", "generations"})

_backup_status_lock = threading.Lock()
# Cache key: (endpoint, bucket) -> (monotonic_ts, last_backup_dt, query_ok)
_backup_status_cache: dict[tuple[str, str], tuple[float, datetime | None, bool]] = {}
# Tracks earliest unbacked write observed per (endpoint, bucket) & backup timestamp:
# (endpoint, bucket) -> (for_newest_dt, first_unbacked_at)
_unbacked_since: dict[tuple[str, str], tuple[datetime, datetime]] = {}


class BootError(RuntimeError):
    """Raised when cloud startup invariants fail and booting must abort."""


def clear_backup_status_cache() -> None:
    """Clear the cached S3 backup status (primarily for tests)."""
    with _backup_status_lock:
        _backup_status_cache.clear()
        _unbacked_since.clear()


def backup_s3_config(cfg: CloudConfig) -> S3Config:
    """Return the S3 configuration used for Litestream and pre-upgrade backups."""
    return cfg.backup_s3 if cfg.backup_s3 is not None else cfg.s3


def _make_s3_client(s3_cfg: S3Config):
    """Create a boto3 S3 client configured for S3-compatible / R2 endpoints."""
    import boto3
    from botocore.config import Config

    config = Config(
        connect_timeout=10.0,
        read_timeout=60.0,
        retries={"max_attempts": 3, "mode": "standard"},
        max_pool_connections=4,
        s3={"addressing_style": "path" if s3_cfg.path_style else "auto"},
        request_checksum_calculation="when_required",
        response_checksum_validation="when_required",
    )
    return boto3.client(
        "s3",
        endpoint_url=s3_cfg.endpoint,
        region_name=s3_cfg.region,
        aws_access_key_id=s3_cfg.access_key_id,
        aws_secret_access_key=s3_cfg.secret_access_key,
        config=config,
    )


def _chown_if_needed(path: Path, uid: int, gid: int) -> None:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise BootError(f"Failed to stat {path}: {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        return
    if st.st_uid != uid or st.st_gid != gid:
        try:
            os.chown(path, uid, gid, follow_symlinks=False)
        except OSError as exc:
            raise BootError(f"Failed to chown {path}: {exc}") from exc


def drop_privileges_if_root(data_dir: Path, username: str = "imagen") -> None:
    """Fix ownership of ``data_dir`` and drop root privileges to ``username``."""
    if os.geteuid() != 0:
        return

    import pwd

    try:
        pw = pwd.getpwnam(username)
    except KeyError as exc:
        raise BootError(f"Non-root user {username!r} does not exist") from exc

    data_dir.mkdir(parents=True, exist_ok=True)
    _chown_if_needed(data_dir, pw.pw_uid, pw.pw_gid)
    for root, dirs, files in os.walk(data_dir, followlinks=False):
        dirs[:] = [d for d in dirs if d != "lost+found"]
        root_path = Path(root)
        for name in dirs:
            _chown_if_needed(root_path / name, pw.pw_uid, pw.pw_gid)
        for name in files:
            if name == "lost+found":
                continue
            _chown_if_needed(root_path / name, pw.pw_uid, pw.pw_gid)

    os.initgroups(username, pw.pw_gid)
    os.setgid(pw.pw_gid)
    os.setuid(pw.pw_uid)
    os.environ["HOME"] = pw.pw_dir
    os.environ["USER"] = username


def _duration(name: str, value: str) -> str:
    text = value.strip()
    if not re.fullmatch(r"[1-9][0-9]*(s|m|h)", text):
        raise BootError(f"{name} must look like 10s, 5m or 1h, not {value!r}")
    return text


def _interval(name: str, default: str) -> str:
    return _duration(name, os.environ.get(name) or default)


def render_litestream_config(db_path: Path, backup_s3: S3Config) -> str:
    """Render a Litestream 0.5.x YAML configuration without enabling metrics."""
    # Every check lists the bucket, even when nothing was written, and some
    # stores bill those calls. The defaults (L0 check every 15 s, L1 every
    # 30 s) come to thousands a day for an idle database.
    sync = _interval("IMAGEN_LITESTREAM_SYNC_INTERVAL", "10s")
    l0_check = _interval("IMAGEN_LITESTREAM_L0_CHECK_INTERVAL", "1h")
    levels = (os.environ.get("IMAGEN_LITESTREAM_COMPACTION") or "5m,1h,6h").split(",")
    levels = [_duration("IMAGEN_LITESTREAM_COMPACTION", v) for v in levels]
    if len(levels) > 8:
        raise BootError("IMAGEN_LITESTREAM_COMPACTION takes at most 8 intervals")
    lines = [
        f"sync-interval: {sync}",
        f"l0-retention-check-interval: {l0_check}",
        "levels:",
        *[f"  - interval: {level}" for level in levels],
        "snapshot:",
        "  interval: 24h",
        "  retention: 168h",
        "dbs:",
        f"  - path: {json.dumps(str(db_path))}",
        "    replica:",
        "      type: s3",
        f"      bucket: {json.dumps(backup_s3.bucket)}",
        "      path: litestream",
        f"      endpoint: {json.dumps(backup_s3.endpoint)}",
        f"      region: {json.dumps(backup_s3.region)}",
        f"      force-path-style: {'true' if backup_s3.path_style else 'false'}",
        f"      access-key-id: {json.dumps(backup_s3.access_key_id)}",
        f"      secret-access-key: {json.dumps(backup_s3.secret_access_key)}",
    ]
    return "\n".join(lines) + "\n"


def write_litestream_config(
    db_path: Path,
    backup_s3: S3Config,
    *,
    directory: Path | None = None,
) -> Path:
    """Write the Litestream config to a 0600 file in memory/temp storage."""
    if directory is not None:
        cfg_dir = str(directory)
    else:
        shm = Path("/dev/shm")
        cfg_dir = (
            str(shm)
            if shm.is_dir() and os.access(shm, os.W_OK | os.X_OK)
            else None
        )

    fd, tmp_name = tempfile.mkstemp(
        dir=cfg_dir, prefix="litestream-", suffix=".yml"
    )
    cfg_path = Path(tmp_name)
    content = render_litestream_config(db_path, backup_s3)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
        os.chmod(cfg_path, 0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            cfg_path.unlink(missing_ok=True)
        raise
    return cfg_path


def _unlink_sqlite_variants(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        with contextlib.suppress(OSError):
            Path(f"{path}{suffix}").unlink(missing_ok=True)


def _check_integrity(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA integrity_check").fetchall()
    if len(rows) != 1 or rows[0][0] != "ok":
        raise BootError("SQLite integrity_check failed")


def restore_database_from_litestream(
    db_path: Path,
    cfg_path: Path,
    *,
    litestream_bin: str = "litestream",
) -> None:
    """Restore ``db_path`` from Litestream backup, verify, scrub sessions, and replace."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = db_path.parent / f".app-restore-{os.getpid()}.db"
    _unlink_sqlite_variants(tmp_db)

    try:
        cmd = [
            litestream_bin,
            "restore",
            "-if-replica-exists",
            "-config",
            str(cfg_path),
            "-no-expand-env",
            "-o",
            str(tmp_db),
            str(db_path),
        ]
        try:
            proc = subprocess.run(cmd, check=False)
        except OSError as exc:
            raise BootError(f"Failed to run litestream restore: {exc}") from exc
        if proc.returncode != 0:
            raise BootError(
                f"litestream restore exited with status {proc.returncode}"
            )
        if not tmp_db.is_file() or tmp_db.stat().st_size == 0:
            raise BootError(
                "No Litestream backup found to restore; refusing to create an empty database"
            )

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(tmp_db)
            _check_integrity(conn)
            user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if user_version > SCHEMA_VERSION:
                raise BootError(
                    f"Restored database schema version ({user_version}) is newer than "
                    f"supported version ({SCHEMA_VERSION})"
                )

            existing_tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            for table in ("auth_sessions", "auth_tokens"):
                if table in existing_tables:
                    conn.execute(f"DELETE FROM {table}")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error as exc:
            raise BootError(f"Restored database validation failed: {exc}") from exc
        finally:
            if conn is not None:
                conn.close()

        for suffix in ("-wal", "-shm", "-journal"):
            with contextlib.suppress(OSError):
                Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        os.replace(tmp_db, db_path)
        for suffix in ("-wal", "-shm", "-journal"):
            with contextlib.suppress(OSError):
                Path(f"{tmp_db}{suffix}").unlink(missing_ok=True)
    except BaseException:
        _unlink_sqlite_variants(tmp_db)
        raise


def _bucket_has_existing_objects(
    cfg: CloudConfig, *, s3_client_factory=None
) -> tuple[str, str] | None:
    """Return ``(bucket, prefix)`` if any cloud prefix already contains objects."""
    factory = s3_client_factory or _make_s3_client
    b_cfg = backup_s3_config(cfg)
    checks: list[tuple[S3Config, tuple[str, ...]]] = [
        (b_cfg, ("litestream/", "pre-upgrade/", "manual/")),
        (cfg.s3, ("images/",)),
    ]
    for s3_cfg, prefixes in checks:
        try:
            client = factory(s3_cfg)
            for prefix in prefixes:
                resp = client.list_objects_v2(
                    Bucket=s3_cfg.bucket, Prefix=prefix, MaxKeys=1
                )
                if resp.get("KeyCount", 0) > 0 or resp.get("Contents"):
                    return (s3_cfg.bucket, prefix)
        except Exception as exc:
            raise BootError(
                f"Failed to check S3 bucket {s3_cfg.bucket!r} before IMAGEN_BOOT=new "
                f"({type(exc).__name__})"
            ) from exc
    return None


def _validate_existing_db(db_path: Path) -> int:
    """Validate an existing SQLite database file and return ``PRAGMA user_version``."""
    if not db_path.is_file():
        raise BootError(f"Database path {db_path} exists but is not a regular file")
    try:
        size = db_path.stat().st_size
    except OSError as exc:
        raise BootError(f"Cannot stat existing database {db_path.name}: {exc}") from exc
    if size == 0:
        raise BootError(
            f"Existing database {db_path.name} is empty (0 bytes); refusing to start"
        )
    try:
        with db_path.open("rb") as fh:
            header = fh.read(len(_SQLITE_HEADER))
    except OSError as exc:
        raise BootError(f"Cannot read existing database {db_path.name}: {exc}") from exc
    if header != _SQLITE_HEADER:
        raise BootError(
            f"Existing {db_path.name} is not a valid SQLite format 3 database"
        )

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(
            f"file:{quote(str(db_path), safe='/')}?mode=ro",
            uri=True,
            timeout=30,
        )
        present = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name IN ('images', 'generations')"
            ).fetchall()
        }
        missing = sorted(_REQUIRED_TABLES - present)
        if missing:
            raise BootError(
                f"Existing {db_path.name} is missing required tables ({', '.join(missing)})"
            )
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    except sqlite3.Error as exc:
        raise BootError(f"Cannot read existing database {db_path.name}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()


def _pre_upgrade_backup(
    db_path: Path, cfg: CloudConfig, *, s3_client_factory=None
) -> str:
    """Create, integrity-check, upload, and prune a pre-upgrade DB backup."""
    factory = s3_client_factory or _make_s3_client
    b_cfg = backup_s3_config(cfg)
    fd, tmp_name = tempfile.mkstemp(prefix="imagen-pre-upgrade-", suffix=".db")
    os.close(fd)
    tmp_path = Path(tmp_name)

    src: sqlite3.Connection | None = None
    dst: sqlite3.Connection | None = None
    try:
        try:
            src = sqlite3.connect(
                f"file:{quote(str(db_path), safe='/')}?mode=ro",
                uri=True,
                timeout=30,
            )
            dst = sqlite3.connect(tmp_path)
            src.backup(dst)
            dst.commit()
            _check_integrity(dst)
        except sqlite3.Error as exc:
            raise BootError(f"Pre-upgrade SQLite backup failed: {exc}") from exc
        finally:
            if dst is not None:
                dst.close()
            if src is not None:
                src.close()

        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        key = f"pre-upgrade/app-{stamp}.db"
        try:
            client = factory(b_cfg)
            with tmp_path.open("rb") as fh:
                client.put_object(
                    Bucket=b_cfg.bucket,
                    Key=key,
                    Body=fh,
                    ContentType="application/x-sqlite3",
                )

            keys: list[str] = []
            paginator = client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=b_cfg.bucket, Prefix="pre-upgrade/"):
                for obj in page.get("Contents", ()):
                    obj_key = obj.get("Key", "")
                    if _PRE_UPGRADE_KEY_RE.fullmatch(obj_key):
                        keys.append(obj_key)
            keys.sort()
            for stale_key in keys[:-PRE_UPGRADE_KEEP]:
                client.delete_object(Bucket=b_cfg.bucket, Key=stale_key)
        except Exception as exc:
            raise BootError(
                f"Pre-upgrade backup upload failed ({type(exc).__name__}); "
                "aborting migration and startup"
            ) from exc
        return key
    finally:
        _unlink_sqlite_variants(tmp_path)


def _resolve_bind_params(cfg: CloudConfig) -> tuple[str, str]:
    bind_host = (os.environ.get("IMAGEN_BIND_HOST") or "").strip() or (
        "127.0.0.1" if cfg.dev_mode else "0.0.0.0"
    )
    if not _BIND_HOST_RE.fullmatch(bind_host):
        raise CloudConfigError("IMAGEN_BIND_HOST contains invalid characters")
    check_dev_bind_host(cfg, bind_host)

    port_raw = (os.environ.get("IMAGEN_PORT") or "").strip() or "8000"
    try:
        port_num = int(port_raw)
    except ValueError as exc:
        raise CloudConfigError("IMAGEN_PORT must be an integer") from exc
    if not (1 <= port_num <= 65535):
        raise CloudConfigError("IMAGEN_PORT must be between 1 and 65535")
    return bind_host, str(port_num)


def prepare_cloud_boot(
    *,
    data_dir: Path | None = None,
    s3_client_factory=None,
    litestream_bin: str = "litestream",
    config_dir: Path | None = None,
) -> tuple[CloudConfig, Path | None, tuple[str, str]]:
    """Run all pre-exec cloud boot checks, restore/init/backup, and write config."""
    os.environ["IMAGEN_MODE"] = "cloud"
    cfg = load_cloud_config()
    set_cloud_config(cfg)
    bind_host, port = _resolve_bind_params(cfg)
    materialize_google_credentials()

    target_dir = data_dir if data_dir is not None else db.DATA_DIR
    db_path = target_dir / "app.db"
    boot_mode = (os.environ.get("IMAGEN_BOOT") or "").strip()

    skip_litestream = cfg.dev_mode and os.environ.get("IMAGEN_DISABLE_LITESTREAM") == "1"
    cfg_path: Path | None = None

    def _ensure_cfg() -> Path:
        nonlocal cfg_path
        if cfg_path is None:
            cfg_path = write_litestream_config(
                db_path, backup_s3_config(cfg), directory=config_dir
            )
        return cfg_path

    try:
        if not db_path.exists():
            if not boot_mode:
                raise BootError(
                    f"Database {db_path} does not exist and IMAGEN_BOOT is unset. "
                    "Set IMAGEN_BOOT=restore to restore from backup or IMAGEN_BOOT=new "
                    "to initialize a brand-new empty library."
                )
            if boot_mode == "restore":
                restore_cfg = _ensure_cfg()
                restore_database_from_litestream(
                    db_path, restore_cfg, litestream_bin=litestream_bin
                )
            elif boot_mode == "new":
                if not cfg.setup_code or len(cfg.setup_code) < MIN_SETUP_CODE_LEN:
                    raise BootError(
                        f"IMAGEN_SETUP_CODE (length >= {MIN_SETUP_CODE_LEN}) is required "
                        "for IMAGEN_BOOT=new"
                    )
                existing = _bucket_has_existing_objects(
                    cfg, s3_client_factory=s3_client_factory
                )
                if existing is not None:
                    bucket, prefix = existing
                    raise BootError(
                        f"Refusing IMAGEN_BOOT=new: bucket {bucket!r} already contains "
                        f"objects under prefix {prefix!r}"
                    )
                db.init_storage()
                init_cloud_schema()
                verify_media_bucket(cfg)
            else:
                raise BootError(
                    f"Invalid IMAGEN_BOOT={boot_mode!r}; expected 'restore' or 'new'"
                )
        else:
            if boot_mode:
                logger.warning(
                    "Existing database %s found; ignoring IMAGEN_BOOT=%s",
                    db_path.name,
                    boot_mode,
                )
            user_version = _validate_existing_db(db_path)
            if user_version > SCHEMA_VERSION:
                raise BootError(
                    f"Database schema version ({user_version}) is newer than "
                    f"application version ({SCHEMA_VERSION}); refusing to start"
                )
            if user_version < SCHEMA_VERSION:
                uploaded_key = _pre_upgrade_backup(
                    db_path, cfg, s3_client_factory=s3_client_factory
                )
                logger.info("Uploaded pre-upgrade database backup: %s", uploaded_key)

        if not skip_litestream:
            _ensure_cfg()
        return cfg, cfg_path, (bind_host, port)
    except BaseException:
        if cfg_path is not None:
            with contextlib.suppress(OSError):
                cfg_path.unlink(missing_ok=True)
        raise


def build_exec_command(
    cfg: CloudConfig,
    cfg_path: Path | None,
    *,
    bind_host: str = "0.0.0.0",
    port: str = "8000",
    litestream_bin: str = "litestream",
) -> list[str]:
    """Build the argv list for ``os.execvp``."""
    if cfg.dev_mode and os.environ.get("IMAGEN_DISABLE_LITESTREAM") == "1":
        return [
            "uvicorn",
            "app.main:app",
            "--host",
            bind_host,
            "--port",
            port,
            "--timeout-graceful-shutdown",
            "20",
        ]
    if cfg_path is None:
        raise BootError("Litestream config path is required")
    uvicorn_cmd = (
        f"uvicorn app.main:app --host {bind_host} --port {port} "
        "--timeout-graceful-shutdown 20"
    )
    return [
        litestream_bin,
        "replicate",
        "-config",
        str(cfg_path),
        "-no-expand-env",
        "-exec",
        uvicorn_cmd,
    ]


def _parse_utc_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fetch_latest_litestream_timestamp(
    backup_s3: S3Config, *, s3_client_factory=None
) -> tuple[datetime | None, bool]:
    """Query S3 for the newest ``LastModified`` under ``litestream/`` (cached 30s)."""
    cache_key = (backup_s3.endpoint, backup_s3.bucket)
    now_mono = time.monotonic()
    with _backup_status_lock:
        cached = _backup_status_cache.get(cache_key)
        if cached is not None and (now_mono - cached[0]) < BACKUP_STATUS_CACHE_TTL_S:
            return cached[1], cached[2]

    factory = s3_client_factory or _make_s3_client
    newest: datetime | None = None
    ok = True
    try:
        client = factory(backup_s3)
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=backup_s3.bucket, Prefix="litestream/"):
            for obj in page.get("Contents", ()):
                lm = obj.get("LastModified")
                if not isinstance(lm, datetime):
                    continue
                lm_utc = (
                    lm.replace(tzinfo=timezone.utc)
                    if lm.tzinfo is None
                    else lm.astimezone(timezone.utc)
                )
                if newest is None or lm_utc > newest:
                    newest = lm_utc
    except Exception as exc:
        logger.warning("Failed to query Litestream backup status: %s", type(exc).__name__)
        ok = False
        newest = None

    with _backup_status_lock:
        _backup_status_cache[cache_key] = (time.monotonic(), newest, ok)
    return newest, ok


def query_backup_status(
    cfg: CloudConfig,
    last_write_at: str | None,
    *,
    s3_client_factory=None,
    now: datetime | None = None,
) -> dict:
    """Compute cloud backup status from cached ``litestream/`` object timestamps."""
    b_cfg = backup_s3_config(cfg)
    cache_key = (b_cfg.endpoint, b_cfg.bucket)
    newest, ok = _fetch_latest_litestream_timestamp(
        b_cfg, s3_client_factory=s3_client_factory
    )
    if not ok:
        return {
            "status": "unavailable",
            "last_backup_at": None,
            "last_write_at": last_write_at,
        }
    if newest is None:
        return {
            "status": "unknown",
            "last_backup_at": None,
            "last_write_at": last_write_at,
        }

    last_backup_iso = newest.isoformat(timespec="seconds")
    last_write_dt = _parse_utc_iso(last_write_at)
    if last_write_dt is None or last_write_dt <= newest:
        with _backup_status_lock:
            _unbacked_since.pop(cache_key, None)
        status = "up_to_date"
    else:
        now_utc = (
            now.replace(tzinfo=timezone.utc)
            if (now is not None and now.tzinfo is None)
            else (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        )
        with _backup_status_lock:
            recorded = _unbacked_since.get(cache_key)
            if recorded is None or recorded[0] != newest:
                first_unbacked_at = last_write_dt
            else:
                first_unbacked_at = min(recorded[1], last_write_dt)
            _unbacked_since[cache_key] = (newest, first_unbacked_at)
        if (now_utc - first_unbacked_at) > BACKUP_LAGGING_THRESHOLD:
            status = "lagging"
        else:
            status = "syncing"

    return {
        "status": status,
        "last_backup_at": last_backup_iso,
        "last_write_at": last_write_at,
    }


def main() -> int:
    """Container entrypoint: drop root, prepare DB/config, and exec Litestream."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        drop_privileges_if_root(db.DATA_DIR)
        cfg, cfg_path, (bind_host, port) = prepare_cloud_boot()
        argv = build_exec_command(cfg, cfg_path, bind_host=bind_host, port=port)
    except (BootError, CloudConfigError) as exc:
        logger.error("%s", exc)
        return 1
    os.execvp(argv[0], argv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
