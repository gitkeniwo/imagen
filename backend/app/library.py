"""Desktop-only library safety: validate, lock, and back up the image library.

Nothing in this module imports ``app.db``.  It must run before ``app.main`` is
imported so an invalid or missing library cannot be created as a side effect of
``DATA_DIR``/``init_storage``.
"""
from __future__ import annotations

import fcntl
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from .schema_version import SCHEMA_VERSION

SQLITE_HEADER = b"SQLite format 3\x00"
EXIT_INVALID = 3
EXIT_LOCKED = 4
BACKUP_KEEP = 7
BACKUP_RE = re.compile(r"^app-\d{8}-\d{6}\.db$")
# A backup is written under this name and renamed to its final ``app-….db``
# name only once complete, so an interrupted copy (crash, quit, power loss)
# never counts as a backup. Leftovers of this exact pattern are ours to clear.
PARTIAL_RE = re.compile(r"^app-\d{8}-\d{6}\.db\.partial$")
_LOCK_HANDLE = None
_DEFERRED_BACKUP: Path | None = None


class LibraryError(Exception):
    """A library validation/backup/lock failure with a process exit code."""

    def __init__(self, message: str, code: int = EXIT_INVALID):
        super().__init__(message)
        self.code = code


def _fail(message: str, code: int = EXIT_INVALID) -> None:
    raise LibraryError(message, code)


def _entries(path: Path) -> list[Path]:
    """Directory entries except macOS metadata, which does not make a dir non-empty."""
    return [
        entry
        for entry in path.iterdir()
        if entry.name not in {".DS_Store", ".synthetic"}
    ]


def _read_sqlite_header(db_path: Path) -> None:
    try:
        with db_path.open("rb") as fh:
            header = fh.read(len(SQLITE_HEADER))
    except OSError as exc:
        _fail(f"无法读取 app.db：{exc}")
    if header != SQLITE_HEADER:
        _fail("app.db 的文件头不是 SQLite format 3")


def _check_sqlite_tables(db_path: Path) -> int:
    """Open read-only and require the two core tables.  Never writes/migrates.

    Returns the database's ``user_version`` (see ``app.schema_version``).
    """
    uri = f"file:{quote(str(db_path), safe='/')}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            rows = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name IN ('images', 'generations')"
                )
            }
            user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        _fail(f"无法只读打开 app.db：{exc}")
    missing = sorted({"images", "generations"} - rows)
    if missing:
        _fail(f"app.db 缺少表：{', '.join(missing)}")
    return user_version


def _validate_existing(path: Path) -> tuple[Path, int]:
    try:
        resolved = path.expanduser().resolve(strict=True)
    except OSError:
        _fail(f"图库不可用：目录不存在：{path}")
    if not resolved.is_dir():
        _fail(f"图库不可用：不是目录：{path}")
    db_path = resolved / "app.db"
    if not db_path.exists():
        _fail(f"图库不可用：缺少 app.db：{resolved}")
    if not db_path.is_file():
        _fail(f"图库不可用：app.db 不是普通文件：{db_path}")
    _read_sqlite_header(db_path)
    return resolved, _check_sqlite_tables(db_path)


def _validate_create(path: Path) -> Path:
    path = path.expanduser()
    if path.is_symlink():
        _fail(f"新建图库不能使用软链接：{path}")
    if path.exists():
        if not path.is_dir():
            _fail(f"新建图库路径不是目录：{path}")
        if _entries(path):
            _fail(f"新建图库要求空目录（忽略 .DS_Store / .synthetic 测试标记）：{path}")
        return path.resolve()
    parent = path.parent
    if not parent.is_dir():
        _fail(f"新建图库的父目录不存在：{parent}")
    return path.resolve(strict=False)


def _acquire_lock(path: Path) -> None:
    """Hold LOCK_EX|LOCK_NB for the process lifetime.

    The handle is stored globally so it is not garbage collected.  Creating the
    lock file is the only write this module does before backup/init.
    """
    global _LOCK_HANDLE
    lock_path = path / ".imagen.lock"
    try:
        handle = lock_path.open("a+")
    except OSError as exc:
        _fail(f"无法创建图库锁文件：{exc}")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        _fail("图库正被另一个 Imagen 使用", EXIT_LOCKED)
    except OSError as exc:
        handle.close()
        _fail(f"无法锁定图库：{exc}")
    _LOCK_HANDLE = handle


def _backup_matches(backups: Path) -> list[Path]:
    if not backups.exists():
        return []
    if not backups.is_dir():
        _fail(f"backups 路径不是目录：{backups}")
    return sorted(
        (p for p in backups.iterdir() if p.is_file() and BACKUP_RE.fullmatch(p.name)),
        key=lambda p: p.name,
    )


def _backup_due(path: Path) -> bool:
    """True when today (local calendar day) has no complete backup yet."""
    today = datetime.now().strftime("%Y%m%d")
    return not any(
        p.name.startswith(f"app-{today}-") for p in _backup_matches(path / "backups")
    )


def _write_backup(path: Path) -> Path:
    """Copy app.db to ``backups/app-<stamp>.db`` via a ``.partial`` name.

    The copy is a scratch file, so it skips journaling and per-page syncing;
    a single fsync before the rename makes the final name durable. Raises
    OSError/sqlite3.Error; the partial file is removed on failure.
    """
    backups = path / "backups"
    backups.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backups / f"app-{stamp}.db"
    while target.exists():
        time.sleep(1)
        target = backups / f"app-{datetime.now():%Y%m%d-%H%M%S}.db"
    partial = target.with_name(target.name + ".partial")

    source = None
    destination = None
    try:
        partial.unlink(missing_ok=True)
        source = sqlite3.connect(
            f"file:{quote(str(path / 'app.db'), safe='/')}?mode=ro",
            uri=True,
            timeout=30,
        )
        destination = sqlite3.connect(partial)
        destination.execute("PRAGMA journal_mode=OFF")
        destination.execute("PRAGMA synchronous=OFF")
        # One step: a single read transaction gives a consistent snapshot even
        # while the server writes (WAL), and is never restarted by those writes.
        source.backup(destination)
        destination.commit()
        destination.close()
        destination = None
        fd = os.open(partial, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(partial, target)
    except BaseException:
        if destination is not None:
            destination.close()
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        if source is not None:
            source.close()
    return target


def _prune_backups(path: Path) -> None:
    """Keep the newest BACKUP_KEEP backups; clear our own stale partial files.

    Re-scans so a concurrent/hand-made file is classified by the same rule.
    Never touches any other file.
    """
    backups = path / "backups"
    matches = _backup_matches(backups)
    for old in matches[:-BACKUP_KEEP]:
        try:
            old.unlink()
        except OSError as exc:
            _fail(f"无法清理旧备份 {old.name}：{exc}")
    if backups.is_dir():
        for stale in backups.iterdir():
            if stale.is_file() and PARTIAL_RE.fullmatch(stale.name):
                try:
                    stale.unlink()
                except OSError:
                    pass


def _backup_database(path: Path) -> Path | None:
    """Back up once per local calendar day, then keep only the newest 7 files."""
    target = None
    if _backup_due(path):
        try:
            target = _write_backup(path)
        except (OSError, sqlite3.Error) as exc:
            _fail(f"图库备份失败：{exc}")
    _prune_backups(path)
    return target


def _run_deferred_backup(path: Path) -> None:
    try:
        target = _backup_database(path)
    except Exception as exc:  # noqa: BLE001 — a background backup must never crash the server
        print(f"imagen-backend: background backup failed: {exc}", file=sys.stderr, flush=True)
        return
    if target is not None:
        print(f"imagen-backend: backup written: {target.name}", file=sys.stderr, flush=True)


def start_deferred_backup() -> threading.Thread | None:
    """Run the backup that ``prepare_library(defer_backup=True)`` postponed.

    A daemon thread, so quitting mid-copy just leaves a ``.partial`` file that
    is never counted and is cleared by the next backup; the day's backup is
    then simply retried on the next start.
    """
    global _DEFERRED_BACKUP
    path, _DEFERRED_BACKUP = _DEFERRED_BACKUP, None
    if path is None:
        return None
    thread = threading.Thread(
        target=_run_deferred_backup, args=(path,), name="imagen-backup", daemon=True
    )
    thread.start()
    return thread


def prepare_library(
    raw_path: str, raw_mode: str, *, defer_backup: bool = False
) -> tuple[Path, str]:
    """Validate and prepare the library before importing app.db.

    Returns ``(resolved_path, mode)``.  Raises :class:`LibraryError` on any
    condition that must stop startup.  Existing mode never creates a directory
    or app.db; create mode only creates an empty selected directory.

    An existing library gets its daily backup here, before any migration.
    With ``defer_backup`` and a library already at ``SCHEMA_VERSION`` (no
    data migration pending) the copy is postponed: the caller starts it with
    :func:`start_deferred_backup` once the server is up.
    """
    global _DEFERRED_BACKUP
    user_version = 0
    path = Path(raw_path).expanduser()
    mode = (raw_mode or "").strip().lower()
    if mode == "auto":
        mode = "existing" if (path / "app.db").exists() else "create"
    if mode not in {"existing", "create"}:
        _fail(f"IMAGEN_LIBRARY_MODE 无效：{raw_mode!r}（只能是 existing/create/auto）")

    if mode == "existing":
        resolved, user_version = _validate_existing(path)
    else:
        resolved = _validate_create(path)
        try:
            resolved.mkdir()
        except FileExistsError:
            pass
        except OSError as exc:
            _fail(f"无法创建图库目录：{exc}")

    _acquire_lock(resolved)
    if mode == "existing":
        if defer_backup and user_version >= SCHEMA_VERSION:
            _DEFERRED_BACKUP = resolved if _backup_due(resolved) else None
            if _DEFERRED_BACKUP is None:
                _prune_backups(resolved)
        else:
            _backup_database(resolved)
    return resolved, mode
