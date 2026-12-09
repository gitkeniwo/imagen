#!/usr/bin/env python3
"""Start-up checks: migration fast path and the daily library backup.

Everything runs in throwaway directories under $TMPDIR; no provider is called.

    uv run --project backend python desktop/scripts/check_startup.py

1. A database with the oldest known schema migrates fully: same tables,
   columns, indexes and triggers as a fresh library, data repairs applied,
   ``user_version`` stamped.
2. A second start on an up-to-date library (20k generations) never scans
   ``generations``; the repairs that must run every start (interrupted
   requests, legacy notes, odd timestamps written by an older build) still
   happen, through partial indexes.
3. Backups: taken before migrating when the library still needs it, in the
   background otherwise, once per local day either way; a ``.partial`` copy
   never counts; retention keeps the newest 7 and touches nothing else; the
   real desktop entry (``python -m app.desktop``) writes the deferred backup
   after it starts serving.
"""
from __future__ import annotations

import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
ROOT = Path(tempfile.mkdtemp(prefix="imagen-startup-"))
LIB = ROOT / "lib"  # the library app.db is imported against
LIB.mkdir()
os.environ["IMAGEN_DATA_DIR"] = str(LIB)
sys.path.insert(0, str(BACKEND))

from app import db, library  # noqa: E402
from app.schema_version import SCHEMA_VERSION  # noqa: E402

failures: list[str] = []


def check(cond: bool, label: str) -> None:
    print(("ok   " if cond else "FAIL ") + label)
    if not cond:
        failures.append(label)


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def schema_of(path: Path) -> dict:
    conn = connect(path)
    try:
        objs = conn.execute(
            "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        ).fetchall()
        tables = {r["name"] for r in objs if r["type"] == "table"}
        return {
            "columns": {
                t: {r["name"] for r in conn.execute(f"PRAGMA table_info({t})")} for t in tables
            },
            "indexes": {r["name"] for r in objs if r["type"] == "index"},
            "triggers": {r["name"] for r in objs if r["type"] == "trigger"},
        }
    finally:
        conn.close()


def user_version(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


OLDEST_SCHEMA = """
CREATE TABLE images (
    id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT UNIQUE, filename TEXT,
    mime TEXT, width INTEGER, height INTEGER, byte_size INTEGER, source TEXT,
    file_path TEXT, thumb_path TEXT, starred INTEGER DEFAULT 0, created_at TEXT
);
CREATE TABLE generations (
    id INTEGER PRIMARY KEY AUTOINCREMENT, prompt TEXT, model TEXT,
    aspect_ratio TEXT, resolution TEXT, status TEXT, error_message TEXT,
    raw_finish TEXT, output_image_id INTEGER REFERENCES images(id), created_at TEXT
);
CREATE TABLE generation_inputs (
    generation_id INTEGER REFERENCES generations(id) ON DELETE CASCADE,
    image_id INTEGER REFERENCES images(id), position INTEGER,
    PRIMARY KEY (generation_id, image_id)
);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE tags (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, color TEXT,
    cover_image_id INTEGER REFERENCES images(id) ON DELETE SET NULL, created_at TEXT);
CREATE TABLE image_tags (image_id INTEGER REFERENCES images(id) ON DELETE CASCADE,
    tag_id INTEGER REFERENCES tags(id) ON DELETE CASCADE, created_at TEXT,
    PRIMARY KEY (image_id, tag_id));
CREATE INDEX idx_generations_created_at ON generations(created_at);
"""


def seed_oldest(lib: Path) -> None:
    """The oldest schema the migration knows: no deleted_at/note, no source,
    provider, series or drafts; legacy notes, a running row, odd timestamps."""
    (lib / "images").mkdir(exist_ok=True)
    (lib / "thumbs").mkdir(exist_ok=True)
    conn = sqlite3.connect(lib / "app.db")
    conn.executescript(OLDEST_SCHEMA)
    for i in (1, 2, 3):
        conn.execute(
            "INSERT INTO images (sha256, filename, mime, source, file_path, thumb_path, created_at) "
            "VALUES (?, ?, 'image/png', 'upload', ?, ?, '2025-01-01T00:00:00+00:00')",
            (f"{i:064d}", f"i{i}.png", f"images/{i}.png", f"thumbs/{i}.webp"),
        )
    rows = [
        ("ok", "success", 1, "2025-01-02T10:00:00.000000+00:00"),
        ("zulu", "success", 2, "2025-01-02T10:00:00Z"),
        ("no micro", "blocked", None, "2025-01-02T11:00:00+00:00"),
        ("offset", "error", None, "2025-01-02T12:00:00.5+02:00"),
        ("junk", "error", None, "not-a-date"),
        ("null", "error", None, None),
        ("in flight", "running", None, "2025-01-02T13:00:00.000000+00:00"),
        ("a note", "note", 3, "2025-01-02T14:00:00.000000+00:00"),
    ]
    for prompt, status, out, at in rows:
        conn.execute(
            "INSERT INTO generations (prompt, model, aspect_ratio, resolution, status, output_image_id, created_at) "
            "VALUES (?, 'gemini-3-pro-image-preview', '1:1', '1K', ?, ?, ?)",
            (prompt, status, out, at),
        )
    conn.execute("INSERT INTO generation_inputs VALUES (8, 1, 0), (8, 2, 1)")
    conn.commit()
    conn.close()


def release_lock() -> None:
    """prepare_library holds the library lock for the process lifetime."""
    if library._LOCK_HANDLE is not None:
        library._LOCK_HANDLE.close()
        library._LOCK_HANDLE = None


def prepare(defer: bool = True) -> None:
    release_lock()
    library.prepare_library(str(LIB), "existing", defer_backup=defer)


def backups(lib: Path = LIB) -> list[str]:
    d = lib / "backups"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def today_backups() -> list[str]:
    today = datetime.now().strftime("%Y%m%d")
    return [n for n in backups() if library.BACKUP_RE.fullmatch(n) and n.startswith(f"app-{today}-")]


def age_backups() -> None:
    """Pretend every backup was taken on an earlier day (one day older each)."""
    for i, name in enumerate(sorted(today_backups(), reverse=True)):
        stamp = (datetime.now() - timedelta(days=1 + i)).strftime("%Y%m%d-%H%M%S")
        (LIB / "backups" / name).rename(LIB / "backups" / f"app-{stamp}.db")


def trace_init_storage() -> list[str]:
    """Run init_storage and return every statement it executed."""
    statements: list[str] = []
    real = db.get_conn

    def traced():
        cm = real()

        class Wrap:
            def __enter__(self):
                conn = cm.__enter__()
                conn.set_trace_callback(statements.append)
                return conn

            def __exit__(self, *exc):
                return cm.__exit__(*exc)

        return Wrap()

    db.get_conn = traced
    try:
        db.init_storage()
    finally:
        db.get_conn = real
    return statements


def full_scans_of_generations(statements: list[str]) -> list[str]:
    conn = connect(db.DB_PATH)
    bad = []
    try:
        for sql in statements:
            head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
            if head not in {"SELECT", "UPDATE", "DELETE", "INSERT", "WITH"}:
                continue
            for row in conn.execute("EXPLAIN QUERY PLAN " + sql):
                if re.fullmatch(r"SCAN (generations|g)( AS \w+)?", row["detail"]):
                    bad.append(f"{row['detail']}: {sql[:90]}")
    finally:
        conn.close()
    return bad


# --- 1. the oldest schema migrates fully ---------------------------------------
print("== migration of the oldest schema")
fresh = ROOT / "fresh"
fresh.mkdir()
subprocess.run(
    [sys.executable, "-c", "from app import db; db.init_storage()"],
    cwd=BACKEND, env={**os.environ, "IMAGEN_DATA_DIR": str(fresh)}, check=True,
)
seed_oldest(LIB)
check(user_version(LIB / "app.db") == 0, "old library starts at user_version 0")

prepare()  # migration day: the backup is taken now, before init_storage
taken = today_backups()
check(len(taken) == 1, f"migration day: backup taken synchronously, before migrating ({taken})")
check(library.start_deferred_backup() is None, "migration day: nothing deferred")
if taken:
    bk = LIB / "backups" / taken[0]
    check("drafts" not in schema_of(bk)["columns"] and user_version(bk) == 0,
          "migration-day backup holds the pre-migration database")

db.init_storage()
db.init_storage()
want, got = schema_of(fresh / "app.db"), schema_of(LIB / "app.db")
check(got["columns"] == want["columns"], "every table and column of a fresh library exists")
check(got["indexes"] == want["indexes"], f"indexes match a fresh library (diff {got['indexes'] ^ want['indexes']})")
check(got["triggers"] == want["triggers"], "triggers match a fresh library")
check(user_version(LIB / "app.db") == SCHEMA_VERSION, f"user_version stamped {SCHEMA_VERSION}")
with db.get_conn() as conn:
    ts = {r["prompt"]: r["created_at"] for r in conn.execute("SELECT prompt, created_at FROM generations")}
    check(ts["zulu"] == "2025-01-02T10:00:00.000000+00:00"
          and ts["no micro"] == "2025-01-02T11:00:00.000000+00:00"
          and ts["offset"] == "2025-01-02T10:00:00.500000+00:00",
          "odd timestamps canonicalized")
    check(ts["junk"] == "not-a-date" and ts["null"] is None, "unparsable / NULL timestamps left alone")
    st = conn.execute("SELECT status, raw_finish FROM generations WHERE prompt = 'in flight'").fetchone()
    check(tuple(st) == ("error", "INTERRUPTED"), "interrupted request marked as error")
    drafts = conn.execute("SELECT id, model, legacy_generation_id FROM drafts").fetchall()
    check(len(drafts) == 1 and drafts[0]["legacy_generation_id"] == 8
          and drafts[0]["model"] == "gemini-3-pro-image", "legacy note copied to drafts once")
    imgs = conn.execute("SELECT role, image_id FROM draft_images ORDER BY role, position").fetchall()
    check([tuple(r) for r in imgs] == [("input", 1), ("input", 2), ("output", 3)],
          "note inputs/output copied")

# --- 2. second start on a 20k library: no scans, repairs still run --------------
print("== fast path on an up-to-date library")
N = 20_000
with db.get_conn() as conn:
    conn.executemany(
        "INSERT INTO generations (prompt, model, status, created_at) VALUES (?, 'm', ?, ?)",
        ((f"p{i}", "success" if i % 7 else "blocked",
          f"2025-02-{1 + i % 28:02d}T10:{i % 60:02d}:00.{i % 999999:06d}+00:00") for i in range(N)),
    )
statements = trace_init_storage()
bad = full_scans_of_generations(statements)
check(not bad, "second start never scans generations" + (f": {bad}" if bad else ""))
times = []
for _ in range(5):
    t0 = time.perf_counter()
    db.init_storage()
    times.append((time.perf_counter() - t0) * 1000)
print(f"     init_storage on {N + 8} generations: median {sorted(times)[2]:.1f} ms")

# An older build (e.g. a Docker image sharing the library) writes rows the
# repairs fix; they must still be fixed on the next start.
with db.get_conn() as conn:
    conn.execute("INSERT INTO generations (prompt, model, status, created_at) VALUES ('late run', 'm', 'running', ?)",
                 (db.now_timestamp(),))
    conn.execute("INSERT INTO generations (prompt, model, status, created_at) VALUES ('late zulu', 'm', 'success', '2025-03-01T00:00:00Z')")
    conn.execute("INSERT INTO generations (prompt, model, status, created_at) VALUES ('late note', 'm', 'note', ?)",
                 (db.now_timestamp(),))
statements = trace_init_storage()
check(not full_scans_of_generations(statements), "repairs on an up-to-date library still avoid full scans")
with db.get_conn() as conn:
    r = {x["prompt"]: x for x in conn.execute(
        "SELECT prompt, status, created_at FROM generations WHERE prompt LIKE 'late %'")}
    check(r["late run"]["status"] == "error", "every start still aborts interrupted requests")
    check(r["late zulu"]["created_at"] == "2025-03-01T00:00:00.000000+00:00",
          "every start still canonicalizes timestamps written by an older build")
    check(conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 2,
          "every start still copies legacy notes written by an older build")

# --- 3. daily backups -----------------------------------------------------------
print("== daily backup")
prepare()
check(len(today_backups()) == 1 and library.start_deferred_backup() is None,
      "same day, second start: no new backup")

age_backups()  # next day, nothing to migrate
prepare()
check(today_backups() == [], "normal day: start does not wait for the backup")
thread = library.start_deferred_backup()
check(thread is not None and thread.daemon, "normal day: backup runs in a background daemon thread")
if thread:
    thread.join(60)
taken = today_backups()
check(len(taken) == 1, f"normal day: one backup after the background copy ({taken})")
if taken:
    bk = LIB / "backups" / taken[0]
    c = sqlite3.connect(f"file:{bk}?mode=ro", uri=True)
    ok = c.execute("PRAGMA integrity_check").fetchone()[0]
    n = c.execute("SELECT COUNT(*) FROM generations").fetchone()[0]
    c.close()
    check(ok == "ok" and n == N + 11 and user_version(bk) == SCHEMA_VERSION,
          "background backup is a complete, consistent copy")
prepare()
check(len(today_backups()) == 1 and library.start_deferred_backup() is None,
      "normal day, second start: no new backup")

# A half-written copy never counts, and a later backup clears it.
age_backups()
today = datetime.now().strftime("%Y%m%d")
partial = LIB / "backups" / f"app-{today}-000000.db.partial"
partial.write_bytes(b"SQLite format 3\x00 truncated")
prepare()
thread = library.start_deferred_backup()
check(thread is not None, "a .partial file from an interrupted backup does not count as today's backup")
if thread:
    thread.join(60)
check(len(today_backups()) == 1 and not partial.exists(), "the next backup replaces it and clears the partial file")

# Retention: newest 7 matching files; everything else untouched.
for d in range(10, 20):
    (LIB / "backups" / f"app-{(datetime.now() - timedelta(days=d)):%Y%m%d}-120000.db").write_bytes(b"x")
others = ["notes.txt", "app-manual.db", "app-20200101-000000.db.bak", "app-20200101-000000.db-wal"]
for name in others:
    (LIB / "backups" / name).write_bytes(b"keep")
age_backups()
prepare()
thread = library.start_deferred_backup()
if thread:
    thread.join(60)
kept = [n for n in backups() if library.BACKUP_RE.fullmatch(n)]
check(len(kept) == 7 and kept[-1] in today_backups(), f"retention keeps the newest 7 backups ({len(kept)})")
check(all((LIB / "backups" / n).exists() for n in others), "retention never touches other files")

# Callers that do not opt in (e2e_fake_backend) still back up synchronously.
age_backups()
prepare(defer=False)
check(len(today_backups()) == 1 and library._DEFERRED_BACKUP is None,
      "without defer_backup the backup stays synchronous")
release_lock()

# --- 4. the real desktop entry ---------------------------------------------------
print("== desktop entry (python -m app.desktop)")


def free_port() -> int:
    for port in range(47940, 48000):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
        finally:
            s.close()
    raise SystemExit("no free port in 47940-47999")


def run_desktop(lib: Path) -> tuple[float, str]:
    """Start, wait for health, wait for the backup log line, close stdin."""
    port = free_port()
    log = ROOT / f"desktop-{port}.log"
    env = {**os.environ, "IMAGEN_DATA_DIR": str(lib), "IMAGEN_PORT": str(port),
           "IMAGEN_LIBRARY_MODE": "existing", "IMAGEN_PARENT_WATCH": "1",
           "IMAGEN_CONFIG_PATH": str(ROOT / "cfg" / "desktop.json")}
    t0 = time.perf_counter()
    with log.open("w") as err:
        proc = subprocess.Popen([sys.executable, "-m", "app.desktop"], cwd=BACKEND, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=err)
    healthy = None
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as r:
                    if r.status == 200:
                        healthy = (time.perf_counter() - t0) * 1000
                        break
            except OSError:
                time.sleep(0.02)
        while time.monotonic() < deadline and "backup written" not in log.read_text():
            time.sleep(0.05)
    finally:
        proc.stdin.close()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    return healthy, log.read_text()


age_backups()
healthy, log = run_desktop(LIB)
check(healthy is not None, f"desktop backend became healthy ({healthy and round(healthy)} ms)")
check("backup written" in log and len(today_backups()) == 1,
      "desktop backend writes the deferred backup after starting")

old = ROOT / "oldlib"
old.mkdir()
seed_oldest(old)
healthy, log = run_desktop(old)
bk = [n for n in backups(old) if library.BACKUP_RE.fullmatch(n)]
check(healthy is not None and len(bk) == 1 and user_version(old / "backups" / bk[0]) == 0
      and user_version(old / "app.db") == SCHEMA_VERSION,
      "desktop backend on an old library: pre-migration backup, then migrated")

print()
if failures:
    print(f"STARTUP CHECK FAIL ({len(failures)}): {ROOT}")
    sys.exit(1)
subprocess.run(["trash", str(ROOT)], check=False)
print("STARTUP CHECK PASS")
