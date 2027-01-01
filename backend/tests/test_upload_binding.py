"""One cloud library takes uploads from one local library, and what follows.

Same processes as ``test_cloud_transfer``; copies of the synthetic library stand
in for "the same library on another Mac" and for diverged duplicates.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from test_cloud_transfer import (  # noqa: F401 - pytest fixtures
    BACKEND,
    World,
    _png,
    dump,
    moto_endpoint,
    scalar,
    world,
)


sys.path.insert(0, str(BACKEND))


def _switch_to(world: World, directory: Path) -> None:
    """Restart the desktop backend on another library folder."""
    world.local.kill()
    world.local_dir = directory
    world.local.env["IMAGEN_DATA_DIR"] = str(directory)
    world.local.start()


def _copy_library(world: World, name: str) -> Path:
    world.local.kill()
    target = world.root / name
    shutil.copytree(world.local_dir, target, ignore=shutil.ignore_patterns(".imagen.lock"))
    world.local.start()
    return target


def _new_identity(directory: Path) -> None:
    with closing(sqlite3.connect(directory / "app.db")) as conn, conn:
        conn.execute(
            "UPDATE settings SET value = '11111111-2222-3333-4444-555555555555' "
            "WHERE key = 'library_id'"
        )


def _add(world: World, color: int, prompt: str) -> None:
    # A record without a client task id is told apart by its minute.
    image = world.local.image(_png((color, 20, 30)), f"{prompt}.png")
    world.local.record(
        prompt=prompt, outputImageId=image, createdAt=f"2026-03-01T10:{color:02d}:00+00:00"
    )


def _preview(world: World) -> dict:
    return world.local.ok("POST", "/api/cloud-upload/preview", json={"library_id": world.library_id})


def _upload(world: World) -> dict:
    """Run to the end, whatever the end is."""
    world.begin_upload()
    return world.wait()


def _source(world: World) -> dict:
    return world.cloud.ok("GET", "/api/storage")["upload_source"]


def _counts(world: World) -> tuple[int, int]:
    return (
        scalar(world.cloud_dir, "SELECT COUNT(*) FROM images"),
        scalar(world.cloud_dir, "SELECT COUNT(*) FROM generations"),
    )


def test_first_upload_binds_and_a_second_library_is_refused_until_rebound(world: World):
    _add(world, 1, "first")
    assert _source(world) == {"single_source": True, "binding": None}
    assert _preview(world)["binding"] is None
    assert _upload(world)["state"] == "done"

    binding = _source(world)["binding"]
    assert binding["library_name"] == "library"
    assert binding["host_name"]
    assert binding["first_bound_at"] == binding["last_upload_at"]
    # Names only: no path reaches the cloud.
    stored = scalar(world.cloud_dir, "SELECT value FROM settings WHERE key = 'upload_binding'")
    assert str(world.root) not in stored

    # The same library moved to another folder (or Mac) is the same source.
    moved = _copy_library(world, "Moved Studio")
    _switch_to(world, moved)
    preview = _preview(world)
    assert preview["mismatch"] is False and preview["binding"]["mine"] is True
    assert preview["up_to_date"] is True
    _add(world, 2, "from the new place")
    assert _upload(world)["state"] == "done"
    after = _source(world)["binding"]
    assert after["library_name"] == "Moved Studio"
    assert after["first_bound_at"] == binding["first_bound_at"]
    assert after["last_upload_at"] >= binding["last_upload_at"]

    other = _copy_library(world, "Other")
    _new_identity(other)
    _switch_to(world, other)
    before = dump(world.cloud_dir)
    preview = _preview(world)
    assert preview["mismatch"] is True and preview["binding"]["mine"] is False
    assert preview["binding"]["library_name"] == "Moved Studio"
    status = _upload(world)
    assert status["state"] == "error"
    assert status["error"]["code"] == "library_bound"
    assert status["error"]["binding"]["library_name"] == "Moved Studio"
    assert dump(world.cloud_dir) == before

    refs = scalar(world.cloud_dir, "SELECT COUNT(*) FROM upload_refs")
    world.local.ok("POST", "/api/cloud-upload/rebind", json={"library_id": world.library_id})
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM upload_refs") == refs
    rebound = _source(world)["binding"]
    assert rebound["library_name"] == "Other" and rebound["last_upload_at"] is None
    assert _preview(world)["mismatch"] is False
    assert _upload(world)["state"] == "done"


def test_with_the_limit_off_sources_merge_and_the_last_one_is_recorded(world: World):
    _add(world, 1, "first")
    assert _upload(world)["state"] == "done"
    assert world.cloud.client.put(
        "/api/storage/upload-source", json={"single_source": "no"}
    ).status_code == 422
    assert world.cloud.ok(
        "PUT", "/api/storage/upload-source", json={"single_source": False}
    )["single_source"] is False

    other = _copy_library(world, "Other")
    _new_identity(other)
    _switch_to(world, other)
    preview = _preview(world)
    assert preview["mismatch"] is False and preview["single_source"] is False
    assert preview["binding"]["mine"] is False and preview["first"] is True
    assert _upload(world)["state"] == "done"
    assert _source(world)["binding"]["library_name"] == "Other"
    assert _counts(world) == (1, 2)


def test_commit_checks_the_binding_again(world: World):
    """Two libraries both begin on an unbound cloud; only one may commit."""
    def begin(source: str) -> str:
        return world.cloud.ok("POST", "/api/transfer/begin", json={
            "schema_version": _schema_version(), "source_library_id": source,
            "source_library_name": source, "items": [],
        })["transfer_id"]

    first, second = begin("one"), begin("two")
    for transfer, name in ((first, "one"), (second, "two")):
        world.cloud.ok("POST", f"/api/transfer/{transfer}/stage", json={"tags": [
            {"id": 1, "fingerprint": f"fp-{name}", "name": name},
        ]})
    world.cloud.ok("POST", f"/api/transfer/{first}/commit")
    res = world.cloud.client.post(f"/api/transfer/{second}/commit")
    assert res.status_code == 409 and res.json()["detail"] == "library_bound"
    assert res.json()["binding"]["library_name"] == "one"
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM tags") == 1
    refused = world.cloud.client.post("/api/transfer/begin", json={
        "schema_version": _schema_version(), "source_library_id": "two", "items": [],
    })
    assert refused.status_code == 409 and refused.json()["detail"] == "library_bound"


def _schema_version() -> int:
    from app.schema_version import SCHEMA_VERSION

    return SCHEMA_VERSION


def test_diverged_copies_of_one_library_do_not_keep_duplicating(world: World):
    _add(world, 1, "shared")
    original = world.local_dir
    assert _upload(world)["state"] == "done"
    fork = _copy_library(world, "fork")

    # Same library id, same new source ids, different content on each side.
    _add(world, 2, "original only")
    _switch_to(world, fork)
    _add(world, 3, "fork only")

    seen = []
    for _ in range(3):
        for directory in (original, fork):
            _switch_to(world, directory)
            assert _upload(world)["state"] in ("done", "idle")
            seen.append(_counts(world))
    assert seen == [(2, 2)] + [(3, 3)] * 5
    # Each side's record still points at its own image.
    with closing(sqlite3.connect(world.cloud_dir / "app.db")) as conn:
        pairs = conn.execute(
            "SELECT g.prompt, i.filename FROM generations g "
            "JOIN images i ON i.id = g.output_image_id ORDER BY g.prompt"
        ).fetchall()
    assert pairs == [(p, f"{p}.png") for p in ("fork only", "original only", "shared")]


def test_originals_still_in_icloud_are_skipped_without_failing(world: World):
    for color, name in ((1, "ok"), (2, "evicted"), (3, "unreadable")):
        world.local.image(_png((color, 2, 3)), f"{name}.png")
    with closing(sqlite3.connect(world.local_dir / "app.db")) as conn:
        paths = dict(conn.execute("SELECT filename, file_path FROM images").fetchall())
    images = world.local_dir / "images"
    # Older macOS leaves a hidden placeholder instead of the file.
    evicted = images / Path(paths["evicted.png"]).name
    os.rename(evicted, images / f".{evicted.name}.icloud")
    # A dataless file that cannot be fetched: it has a size but reading fails.
    unreadable = images / Path(paths["unreadable.png"]).name
    unreadable.chmod(0)
    try:
        status = _upload(world)
    finally:
        unreadable.chmod(0o644)
    assert status["state"] == "done", status
    assert status["skipped"]["images"] == 2
    assert _counts(world) == (1, 0)


def test_library_in_icloud_drive_is_flagged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from app.routes.settings import _in_icloud_drive

    monkeypatch.setenv("HOME", str(tmp_path))
    drive = tmp_path / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "Studio"
    drive.mkdir(parents=True)
    assert _in_icloud_drive(drive.resolve())
    assert not _in_icloud_drive((tmp_path / "Pictures").resolve())


def test_old_development_table_is_rebuilt_with_its_rows(tmp_path: Path):
    script = """
import sqlite3
from app.cloud_schema import init_cloud_schema
conn = sqlite3.connect(":memory:")
conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
conn.execute("CREATE TABLE upload_refs (source_library_id TEXT NOT NULL, kind TEXT NOT NULL, "
             "source_id INTEGER NOT NULL, fingerprint TEXT NOT NULL, target_id INTEGER NOT NULL, "
             "uploaded_at TEXT NOT NULL, PRIMARY KEY (source_library_id, kind, source_id))")
conn.execute("INSERT INTO upload_refs VALUES ('a', 'image', 1, 'x', 7, 'now')")
init_cloud_schema(conn)
init_cloud_schema(conn)
conn.execute("INSERT INTO upload_refs VALUES ('a', 'image', 1, 'y', 8, 'now')")
assert conn.execute("SELECT COUNT(*) FROM upload_refs").fetchone()[0] == 2
assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'upload_refs_old'").fetchone()
"""
    env = {**os.environ, "IMAGEN_DATA_DIR": str(tmp_path)}
    subprocess.run([sys.executable, "-c", script], cwd=BACKEND, env=env, check=True)
