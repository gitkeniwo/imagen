"""Download a cloud library as an ordinary local library.

    python -m app.cloud_export --url https://imagen.example.com --out <empty folder>

The access token is read from standard input. The database is written under a
temporary name and renamed at the very end, so an interrupted export is never
mistaken for a library.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import os
import re
import sqlite3
import sys
from pathlib import Path

import httpx
from PIL import Image

from . import cloud_libraries
from .schema_version import SCHEMA_VERSION

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
_FORMATS = ("PNG", "JPEG", "WEBP", "GIF")
_PARTIAL = "app.db.partial"
_ATTEMPTS = 3
# Parents before children.
_TABLES = (
    "images", "tags", "image_tags", "series", "series_marks", "generations",
    "generation_inputs", "drafts", "draft_images", "draft_tags",
)


class ExportError(Exception):
    pass


def _read_token() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("Access token: ").strip()
    return sys.stdin.readline().strip()


def _check_out(out: Path) -> None:
    if out.exists():
        if not out.is_dir():
            raise ExportError("--out is not a folder")
        if any(entry.name != ".DS_Store" for entry in out.iterdir()):
            raise ExportError("--out must be an empty folder")
    out.mkdir(parents=True, exist_ok=True)


def _download(client: httpx.Client, image_id: int, sha: str, target: Path) -> bool:
    """Fetch one original and verify it; False when the server cannot provide it."""
    partial = target.with_name(target.name + ".partial")
    for _ in range(_ATTEMPTS):
        digest = hashlib.sha256()
        try:
            with client.stream("GET", f"/api/images/{image_id}/file") as res:
                if res.status_code == 404:
                    return False
                if res.status_code != 200:
                    continue
                with partial.open("wb") as fh:
                    for chunk in res.iter_bytes():
                        digest.update(chunk)
                        fh.write(chunk)
        except httpx.TransportError:
            continue
        if digest.hexdigest() == sha:
            os.replace(partial, target)
            return True
    partial.unlink(missing_ok=True)
    return False


def _image_format(path: Path) -> str | None:
    """The format of a downloaded original, or None if it is not an allowed image."""
    try:
        with Image.open(path, formats=_FORMATS) as img:
            return img.format
    except Exception:  # noqa: BLE001 - anything unreadable is rejected
        return None


def _insert(conn: sqlite3.Connection, table: str, rows: list[dict]) -> None:
    columns = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    for row in rows:
        names = [c for c in columns if c in row]
        conn.execute(
            f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
            [row[c] for c in names],
        )


def _write_database(payload: dict) -> None:
    """Create the library database in ``db.DATA_DIR`` with the cloud's ids."""
    from . import db, storage

    final = db.DATA_DIR / "app.db"
    db.DB_PATH = db.DATA_DIR / _PARTIAL
    db.init_storage()

    for row in payload["images"]:
        row["file_path"] = str(db.IMAGES_DIR / f"{row['sha256']}.{row['ext']}")
        row["thumb_path"] = str(db.THUMBS_DIR / f"{row['sha256']}.webp")

    # A plain connection: foreign keys stay off so rows are copied as they are.
    conn = sqlite3.connect(db.DB_PATH)
    try:
        with conn:
            for table in _TABLES:
                _insert(conn, table, payload[table])
            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) VALUES ('library_name', ?)",
                (payload["library_name"],),
            )
        conn.execute("PRAGMA journal_mode=DELETE")  # folds the WAL into the file
    finally:
        conn.close()
    os.replace(db.DB_PATH, final)
    db.DB_PATH = final

    for row in payload["images"]:
        try:
            storage.ensure_thumbnail(row["sha256"], row["file_path"])
        except Exception:  # noqa: BLE001 - the app rebuilds thumbnails on demand
            pass


def export(url: str, token: str, out: Path) -> int:
    """Write the library to ``out``; return how many originals were unavailable."""
    try:
        base = cloud_libraries.normalize_cloud_url(url)
    except cloud_libraries.InvalidCloudUrl as exc:
        raise ExportError(str(exc)) from exc
    check = cloud_libraries.check_cloud_connection(base, token)
    if check["status"] != "ok":
        raise ExportError(f"cannot connect: {check['status']}")
    _check_out(out)

    # app.db reads these when first imported.
    os.environ["IMAGEN_DATA_DIR"] = str(out)
    os.environ.pop("IMAGEN_MODE", None)
    os.environ.pop("IMAGEN_LIBRARY_MODE", None)
    images_dir = out / "images"
    images_dir.mkdir()

    with httpx.Client(
        base_url=base,
        headers={"Authorization": f"Bearer {token}"},
        follow_redirects=False,
        trust_env=False,
        timeout=httpx.Timeout(30.0, read=600.0),
    ) as client:
        res = client.get("/api/transfer/export")
        if res.status_code != 200:
            raise ExportError(f"export failed (HTTP {res.status_code})")
        payload = res.json()
        if payload["schema_version"] != SCHEMA_VERSION:
            side = "this program" if payload["schema_version"] > SCHEMA_VERSION else "the server"
            raise ExportError(f"database versions differ: update {side} first")

        missing = 0
        total = len(payload["images"])
        for index, row in enumerate(payload["images"], 1):
            # Both become part of a local path.
            if not _SHA_RE.fullmatch(row["sha256"] or "") or row["ext"] not in _MIME:
                raise ExportError("the server sent an invalid image record")
            target = images_dir / f"{row['sha256']}.{row['ext']}"
            found = _download(client, row["id"], row["sha256"], target)
            detected = _image_format(target) if found else None
            if found and detected is None:
                target.unlink()
            if detected is None:
                missing += 1
            # The local app serves originals under this mime: never take the
            # server's word for it. MPO (a phone JPEG) is kept when it is one.
            mpo = detected == "MPO" and row.get("mime") == "image/mpo"
            row["mime"] = "image/mpo" if mpo else _MIME[row["ext"]]
            if index % 25 == 0 or index == total:
                print(f"{index}/{total} images", file=sys.stderr, flush=True)

    _write_database(payload)
    return missing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cloud_export", description=__doc__)
    parser.add_argument("--url", required=True, help="address of the cloud library")
    parser.add_argument("--out", required=True, type=Path, help="empty folder to write into")
    args = parser.parse_args(argv)
    try:
        missing = export(args.url, _read_token(), args.out.expanduser().resolve())
    except (ExportError, httpx.HTTPError, OSError, sqlite3.Error) as exc:
        print(f"export failed: {exc}", file=sys.stderr)
        return 1
    if missing:
        print(f"finished, but {missing} original(s) could not be downloaded", file=sys.stderr)
        return 2
    print("finished", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
