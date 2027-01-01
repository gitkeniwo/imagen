"""End-to-end tests for "copy to cloud" (P7-A) and the command-line export.

Real processes on synthetic data: a cloud server (moto as the bucket) and a
desktop backend with its own temporary library, driven only over HTTP. Faults
are injected by a wrapper that patches the server from flag files.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from PIL import Image

BACKEND = Path(__file__).resolve().parents[1]
PORTS = range(47960, 47980)
MODEL = "gemini-3-pro-image"

# Patches applied inside the server processes, switched by files in $FAULTS.
WRAPPER = textwrap.dedent(
    """
    import errno, os, sqlite3, sys, time
    from pathlib import Path

    faults = Path(os.environ["FAULTS"])

    if os.environ.get("IMAGEN_MODE") == "cloud":
        import uvicorn
        from app.main import app
        from app.routes import transfer

        inspect, upsert = transfer._inspect_image_file, transfer._upsert_upload_ref

        def slow_or_full(path):
            with (faults / "puts.log").open("a") as fh:
                fh.write("put\\n")
            if (faults / "slow").exists():
                time.sleep(0.4)
            if (faults / "blob_disk_full").exists():
                raise OSError(errno.ENOSPC, "No space left on device")
            return inspect(path)

        def failing_upsert(conn, lib, kind, *rest):
            if kind == "draft" and (faults / "commit_crash").exists():
                raise RuntimeError("injected")
            if kind == "draft" and (faults / "commit_disk_full").exists():
                raise sqlite3.OperationalError("database or disk is full")
            upsert(conn, lib, kind, *rest)

        for name in ("_MAX_STAGED_BYTES", "_MAX_STAGED_TOTAL_BYTES"):
            if "TEST" + name in os.environ:
                setattr(transfer, name, int(os.environ["TEST" + name]))
        # Sleeps while the session lock is held, before the database is locked.
        commit_staged = transfer._commit_staged

        def slow_commit(sess):
            if (faults / "slow_commit").exists():
                (faults / "committing").touch()
                time.sleep(3)
            return commit_staged(sess)

        transfer._commit_staged = slow_commit
        transfer._inspect_image_file = slow_or_full
        transfer._upsert_upload_ref = failing_upsert
        uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    else:
        from app import cloud_transfer

        backup = cloud_transfer._backup_database

        def full_backup(target):
            if (faults / "local_disk_full").exists():
                raise OSError(errno.ENOSPC, "No space left on device")
            backup(target)

        cloud_transfer._backup_database = full_backup
        from app.desktop import main

        sys.exit(main())
    """
)


def _free_port(taken: set[int]) -> int:
    for port in PORTS:
        if port in taken:
            continue
        with closing(socket.socket()) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
        taken.add(port)
        return port
    pytest.fail("no free port in 47960-47979")


def _png(color: tuple[int, int, int], size=(40, 30), fmt="PNG") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    return buf.getvalue()


def _mpo() -> bytes:
    """A multi-picture JPEG, as phone cameras write them."""
    buf = io.BytesIO()
    first, second = Image.new("RGB", (40, 30), (9, 9, 9)), Image.new("RGB", (40, 30), (8, 8, 8))
    first.save(buf, format="MPO", save_all=True, append_images=[second])
    return buf.getvalue()


class Server:
    def __init__(self, root: Path, name: str, port: int, env: dict, headers: dict, host: str):
        self.root, self.name, self.port, self.env = root, name, port, env
        self.proc: subprocess.Popen | None = None
        self.log = root / f"{name}.log"
        self.client = httpx.Client(
            base_url=f"http://{host}:{port}", headers=headers, trust_env=False, timeout=60
        )

    def start(self) -> None:
        args = [sys.executable, str(self.root / "wrapper.py"), str(self.port)]
        with self.log.open("a") as log:
            self.proc = subprocess.Popen(
                args, cwd=BACKEND, env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log
            )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                break
            try:
                if self.client.get("/api/health").status_code == 200:
                    return
            except httpx.TransportError:
                time.sleep(0.1)
        pytest.fail(f"{self.name} did not start:\n{self.log.read_text()}")

    def kill(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait(10)

    # -- API helpers, the same for both sides --

    def ok(self, method: str, path: str, **kwargs):
        res = self.client.request(method, path, **kwargs)
        assert res.status_code < 300, f"{self.name} {method} {path}: {res.status_code} {res.text}"
        return res.json()

    def image(self, data: bytes, name: str, mime="image/png") -> int:
        return self.ok("POST", "/api/images", files=[("files", (name, data, mime))])["images"][0]["id"]

    def record(self, **fields) -> int:
        status = "success" if fields.get("outputImageId") else "blocked"
        body = {"prompt": "", "model": MODEL, "status": status, **fields}
        return self.ok("POST", "/api/generations/manual", json=body)["id"]

    def series(self, name: str, kind="series", parent=None) -> int:
        body = {"name": name, "kind": kind, "parentId": parent, "color": "#123456"}
        return self.ok("POST", "/api/series", json=body)["id"]

    def tag(self, name: str, color: str) -> int:
        return self.ok("POST", "/api/tags", json={"name": name, "color": color})["id"]


class World:
    def __init__(self, root: Path, moto: str):
        self.root = root
        self.faults = root / "faults"
        self.faults.mkdir()
        (root / "wrapper.py").write_text(WRAPPER)
        taken: set[int] = set()
        base_env = {
            k: v for k, v in os.environ.items() if not k.startswith(("IMAGEN_", "AWS_"))
        }
        base_env.update(FAULTS=str(self.faults), PYTHONPATH=str(BACKEND))

        cloud_port = _free_port(taken)
        self.url = f"http://localhost:{cloud_port}"
        self.token = "img_" + secrets.token_urlsafe(32)
        self.bucket = f"imagen-media-{uuid.uuid4().hex[:10]}"
        # Plain HTTP: importing boto3 here would leak into the local-mode tests.
        httpx.put(f"{moto}/{self.bucket}", trust_env=False).raise_for_status()
        self.cloud_dir = root / "cloud"
        self.cloud = Server(root, "cloud", cloud_port, {
            **base_env,
            "IMAGEN_MODE": "cloud",
            "IMAGEN_CLOUD_DEV": "1",
            "IMAGEN_PUBLIC_URL": self.url,
            "IMAGEN_DATA_DIR": str(self.cloud_dir),
            "IMAGEN_SETUP_CODE": "setup-code-at-least-16-chars",
            "IMAGEN_SERVE_WEB": "0",
            "IMAGEN_S3_ENDPOINT": moto,
            "IMAGEN_S3_BUCKET": self.bucket,
            "IMAGEN_S3_PATH_STYLE": "1",
            "IMAGEN_S3_ACCESS_KEY_ID": "test-ak",
            "IMAGEN_S3_SECRET_ACCESS_KEY": "test-sk",
        }, {"Authorization": f"Bearer {self.token}"}, "localhost")

        self.config_dir = root / "config"
        self.config_dir.mkdir()
        self.local_dir = root / "library"
        local_port = _free_port(taken)
        self.local = Server(root, "local", local_port, {
            **base_env,
            "IMAGEN_DATA_DIR": str(self.local_dir),
            "IMAGEN_LIBRARY_MODE": "auto",
            "IMAGEN_PORT": str(local_port),
            "IMAGEN_CLOUD_PATH": str(self.config_dir / "cloud.json"),
            "IMAGEN_SECRETS_PATH": str(self.config_dir / "secrets.json"),
            "IMAGEN_REMOTE_PATH": str(self.config_dir / "remote.json"),
            "IMAGEN_CACHE_DIR": str(root / "cache"),
            "IMAGEN_GATEWAY_ALLOW_HTTP": "1",
        }, {}, "127.0.0.1")
        self.library_id = ""

    def start(self) -> None:
        self.cloud.start()
        with closing(sqlite3.connect(self.cloud_dir / "app.db")) as conn, conn:
            conn.execute(
                "INSERT INTO auth_tokens (id, token_hash, last4, name, created_at) "
                "VALUES ('t', ?, ?, 'test', '2026-01-01T00:00:00+00:00')",
                (hashlib.sha256(self.token.encode()).hexdigest(), self.token[-4:]),
            )
        self.local.start()
        self.library_id = self.local.ok(
            "POST", "/api/cloud-libraries", json={"url": self.url, "token": self.token}
        )["id"]

    def stop(self) -> None:
        for server in (self.local, self.cloud):
            server.kill()
            server.client.close()

    def fault(self, name: str, on: bool = True) -> None:
        path = self.faults / name
        if on:
            path.touch()
        else:
            path.unlink(missing_ok=True)

    def puts(self) -> int:
        log = self.faults / "puts.log"
        return len(log.read_text().splitlines()) if log.exists() else 0

    # -- upload --

    def preview(self) -> dict:
        return self.local.ok("POST", "/api/cloud-upload/preview", json={"library_id": self.library_id})

    def begin_upload(self) -> dict:
        return self.local.ok("POST", "/api/cloud-upload", json={"library_id": self.library_id})

    def wait(self, until=lambda s: s["state"] != "running", timeout=60) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            status = self.local.ok("GET", "/api/cloud-upload")
            if until(status):
                return status
            assert time.monotonic() < deadline, status
            time.sleep(0.05)

    def upload(self, expect="done") -> dict:
        self.begin_upload()
        status = self.wait()
        assert status["state"] == expect, status
        return status


@pytest.fixture(scope="module")
def moto_endpoint():
    # Its own process, so this module leaves sys.modules of the others alone.
    port = _free_port(set())
    proc = subprocess.Popen(
        [sys.executable, "-m", "moto.server", "-H", "127.0.0.1", "-p", str(port)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 30
    while True:
        try:
            httpx.get(url, trust_env=False, timeout=2)
            break
        except httpx.TransportError:
            assert time.monotonic() < deadline and proc.poll() is None, "moto did not start"
            time.sleep(0.1)
    yield url
    proc.kill()
    proc.wait(10)


@pytest.fixture()
def world(tmp_path: Path, moto_endpoint: str):
    w = World(tmp_path, moto_endpoint)
    try:
        w.start()
        yield w
    finally:
        w.stop()


# --- the synthetic library ----------------------------------------------------

def build_library(local: Server) -> dict:
    """Custom series order, marks, drafts, bin, Chinese names, GIF, record states."""
    ids = {
        "in": local.image(_png((200, 10, 10)), "输入 图片.png"),
        "out1": local.image(_png((10, 200, 10)), "成品一.png"),
        "out2": local.image(_png((10, 10, 200)), "out two.jpg", "image/jpeg"),
        "gif": local.image(_png((90, 90, 0), fmt="GIF"), "动图.gif", "image/gif"),
        "binned": local.image(_png((1, 2, 3)), "回收站里的.png"),
    }
    red = local.tag("红色", "#ff0000")
    local.ok("POST", "/api/tags/batch", json={"imageIds": [ids["in"], ids["gif"]], "tagIds": [red], "op": "add"})
    local.ok("PATCH", f"/api/tags/{red}", json={"coverImageId": ids["gif"]})
    local.ok("PATCH", f"/api/images/{ids['out1']}", json={"starred": True, "note": "备注"})
    local.ok("DELETE", f"/api/images/{ids['binned']}")

    theme = local.series("主题", kind="theme")
    series = local.series("系列甲", parent=theme)
    gens = [
        local.record(
            prompt=f"第 {n} 次\u2028尝试", seriesId=series, inputImageIds=[ids["in"]] + extra,
            outputImageId=out, status=state, errorMessage=None if state == "success" else "原因",
            createdAt=f"2026-03-0{n}T10:00:00+00:00", provider="gemini" if n == 2 else "vertex",
        )
        for n, (out, state, extra) in enumerate(
            [
                (ids["out1"], "success", []),
                (ids["out2"], "success", [ids["gif"]]),
                (None, "blocked", []),
            ],
            1,
        )
    ]
    # A custom order that differs from time order.
    local.ok("POST", f"/api/series/{series}/reorder", json={"generationIds": [gens[2]], "before": gens[0]})
    local.ok("PUT", f"/api/series/{series}/marks/{ids['out2']}", json={"kind": "pick"})
    local.ok("PUT", f"/api/series/{series}/marks/{ids['out1']}", json={"kind": "reject"})
    local.ok("PATCH", f"/api/series/{series}", json={"coverImageId": ids["out1"]})
    local.record(prompt="无系列", createdAt="2026-03-09T10:00:00+00:00")
    local.ok("POST", "/api/drafts", json={
        "prompt": "草稿", "pinned": True, "inputImageIds": [ids["gif"], ids["in"]],
        "outputImageIds": [ids["out1"]], "tagIds": [red], "seriesId": series,
    })
    ids.update(tag=red, theme=theme, series=series, gens=gens)
    return ids


# --- comparing libraries by content ------------------------------------------

def content(data_dir: Path) -> dict:
    """The library with every id replaced by what it points at."""
    with closing(sqlite3.connect(f"file:{data_dir / 'app.db'}?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row

        def rows(sql):
            return [dict(r) for r in conn.execute(sql)]

        shas = {r["id"]: r["sha256"] for r in rows("SELECT id, sha256 FROM images")}
        tags = {r["id"]: r["name"] for r in rows("SELECT id, name FROM tags")}
        series = {r["id"]: r for r in rows("SELECT * FROM series")}

        def path_of(sid):
            if sid is None:
                return None
            row = series[sid]
            parent = row["parent_id"]
            return (series[parent]["name"] if parent else "") + "/" + row["name"]

        def linked(sql, key):
            return [tuple(r) for r in conn.execute(sql, (key,))]

        out: dict = {"images": {}, "tags": {}, "series": {}, "generations": [], "drafts": [], "order": {}}
        for r in rows("SELECT * FROM images"):
            names = sorted(
                tags[t] for (t,) in linked("SELECT tag_id FROM image_tags WHERE image_id = ?", r["id"])
            )
            for key in ("file_path", "thumb_path"):
                r.pop(key)
            r.pop("id")
            out["images"][r["sha256"]] = {**r, "tags": names}
        for r in rows("SELECT * FROM tags"):
            out["tags"][r["name"]] = (r["color"], shas.get(r["cover_image_id"]), r["created_at"])
        for sid, r in series.items():
            marks = sorted(
                (shas[i], kind) for i, kind in
                linked("SELECT image_id, kind FROM series_marks WHERE series_id = ?", sid)
            )
            out["series"][path_of(sid)] = (
                r["kind"], r["color"], shas.get(r["best_image_id"]), r["archived"], r["created_at"], marks,
            )
            out["order"][path_of(sid)] = [
                p for (p,) in linked(
                    "SELECT prompt FROM generations WHERE series_id = ? ORDER BY series_pos, id", sid
                )
            ]
        for r in rows("SELECT * FROM generations"):
            r["inputs"] = [
                (shas[i], pos) for i, pos in linked(
                    "SELECT image_id, position FROM generation_inputs WHERE generation_id = ? "
                    "ORDER BY position", r.pop("id"),
                )
            ]
            r["output_image_id"] = shas.get(r["output_image_id"])
            r["series_id"] = path_of(r["series_id"])
            r.pop("series_pos")
            out["generations"].append(r)
        for r in rows("SELECT * FROM drafts"):
            did = r.pop("id")
            r["images"] = [
                (role, pos, shas[i]) for role, pos, i in linked(
                    "SELECT role, position, image_id FROM draft_images WHERE draft_id = ? "
                    "ORDER BY role, position", did,
                )
            ]
            r["tags"] = sorted(
                tags[t] for (t,) in linked("SELECT tag_id FROM draft_tags WHERE draft_id = ?", did)
            )
            r["series_id"] = path_of(r["series_id"])
            r.pop("legacy_generation_id")
            out["drafts"].append(r)
    for key in ("generations", "drafts"):
        out[key].sort(key=lambda r: (r["created_at"], r["prompt"] or ""))
    return out


def dump(data_dir: Path) -> str:
    """Every user-visible row of a database, ids included."""
    tables = (
        "images", "tags", "image_tags", "series", "series_marks", "generations",
        "generation_inputs", "drafts", "draft_images", "draft_tags", "upload_refs",
    )
    with closing(sqlite3.connect(f"file:{data_dir / 'app.db'}?mode=ro", uri=True)) as conn:
        return json.dumps(
            {t: sorted(map(repr, conn.execute(f"SELECT * FROM {t}").fetchall())) for t in tables}
        )


def file_hashes(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file() and (p.name == "app.db" or p.parent.name in ("images", "thumbs"))
    }


def scalar(data_dir: Path, sql: str):
    with closing(sqlite3.connect(f"file:{data_dir / 'app.db'}?mode=ro", uri=True)) as conn:
        return conn.execute(sql).fetchone()[0]


NOTHING = {"images": 0, "tags": 0, "series": 0, "generations": 0, "drafts": 0}


# --- tests ---------------------------------------------------------------------

def test_first_upload_repeat_and_export(world: World, tmp_path: Path):
    build_library(world.local)
    before = file_hashes(world.local_dir)

    preview = world.preview()
    assert preview["counts"] == {"images": 5, "tags": 1, "series": 2, "generations": 4, "drafts": 1}
    assert preview["bytes"] > 0 and not preview["up_to_date"]
    assert preview["first"] and preview["since"] is None
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM images") == 0  # preview changes nothing

    status = world.upload()
    assert status["counts"] == preview["counts"]
    assert status["files_done"] == status["files_total"] == 5
    assert status["bytes_done"] == status["bytes_total"] == preview["bytes"]
    assert content(world.cloud_dir) == content(world.local_dir)
    assert file_hashes(world.local_dir) == before  # the library was only read
    assert len(list((world.cloud_dir / "thumbs").glob("*.webp"))) == 5
    assert not list((world.cloud_dir / ".transfer_staging").iterdir())
    assert not list((world.config_dir / "upload-tmp").iterdir())
    assert world.token not in (world.config_dir / "cloud_upload.json").read_text()

    # Again: nothing is new and the cloud database does not change.
    snapshot = dump(world.cloud_dir)
    preview = world.preview()
    assert preview["up_to_date"] and preview["counts"] == NOTHING
    assert not preview["first"] and preview["since"] == status["finished_at"]
    assert world.upload()["counts"] == NOTHING
    assert dump(world.cloud_dir) == snapshot

    # Export, then open the result as an ordinary library.
    out = tmp_path / "exported"
    result = _export(world, out)
    assert result.returncode == 0, result.stderr
    assert world.token not in result.stdout + result.stderr
    assert content(out) == content(world.cloud_dir)
    for sha in content(out)["images"]:
        (original,) = (out / "images").glob(f"{sha}.*")
        assert hashlib.sha256(original.read_bytes()).hexdigest() == sha
        assert (out / "thumbs" / f"{sha}.webp").is_file()
    assert not (out / "app.db.partial").exists()
    assert scalar(out, "SELECT COUNT(*) FROM settings WHERE key = 'media_bucket'") == 0
    assert _export(world, out).returncode == 1  # not empty any more

    world.local.kill()
    world.local.env["IMAGEN_DATA_DIR"] = str(out)
    world.local.env["IMAGEN_LIBRARY_MODE"] = "existing"
    world.local.start()
    assert len(world.local.ok("GET", "/api/images/ids")["ids"]) == 4  # one is in the bin
    assert content(out) == content(world.cloud_dir)


def _export(world: World, out: Path) -> subprocess.CompletedProcess:
    env = {k: v for k, v in world.local.env.items() if not k.startswith("IMAGEN_")}
    env["IMAGEN_GATEWAY_ALLOW_HTTP"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "app.cloud_export", "--url", world.url, "--out", str(out)],
        input=world.token + "\n", capture_output=True, text=True, cwd=BACKEND, env=env, timeout=120,
    )


def test_cloud_edits_survive_and_new_items_map_correctly(world: World):
    cloud, local = world.cloud, world.local
    # The cloud is not empty: its ids 1.. already mean other things.
    own = cloud.image(_png((250, 250, 250)), "cloud own.png")
    cloud_tag = cloud.tag("Cloud only", "#000000")
    cloud.tag("红色", "#00ff00")  # same name as a local tag, its own colour
    cloud_series = cloud.series("云端系列")
    cloud.record(prompt="云端记录", outputImageId=own, seriesId=cloud_series)
    # The same bytes as a local image, uploaded here first and binned.
    twin = cloud.image(_png((10, 10, 200)), "cloud name.png")
    cloud.ok("DELETE", f"/api/images/{twin}")

    ids = build_library(local)
    world.upload()
    after = content(world.cloud_dir)
    mine = content(world.local_dir)
    assert after["tags"]["红色"][0] == "#00ff00"  # merged by name, colour kept
    twin_sha = hashlib.sha256(_png((10, 10, 200))).hexdigest()
    assert after["images"][twin_sha]["filename"] == "cloud name.png"
    assert after["images"][twin_sha]["deleted_at"]
    assert after["series"]["/云端系列"][0] == "series"
    for generation in mine["generations"]:
        assert generation in after["generations"]  # no crossed images or links
    assert [d for d in after["drafts"]] == mine["drafts"]

    # Edits in the cloud ...
    by_name = {r["filename"]: r["id"] for r in cloud.ok("GET", "/api/images")["images"]}
    cloud.ok("PATCH", f"/api/images/{by_name['输入 图片.png']}", json={"starred": True})
    cloud.ok("POST", "/api/tags/batch", json={
        "imageIds": [by_name["成品一.png"]], "tagIds": [cloud_tag], "op": "add"})
    new_cloud = cloud.image(_png((7, 7, 7)), "added in cloud.png")
    cloud.record(prompt="上传之后在云端手动建", outputImageId=new_cloud)
    series_id = scalar(world.cloud_dir, "SELECT id FROM series WHERE name = '系列甲'")
    cloud.ok("PUT", f"/api/series/{series_id}/marks/{by_name['成品一.png']}", json={"kind": None})
    gone_draft = scalar(world.cloud_dir, "SELECT id FROM drafts WHERE prompt = '草稿'")
    cloud.ok("DELETE", f"/api/drafts/{gone_draft}")
    cloud.ok("DELETE", f"/api/images/{by_name['动图.gif']}")
    cloud.ok("DELETE", f"/api/images/{by_name['动图.gif']}/purge")
    cloud_before = content(world.cloud_dir)

    # ... and new work on the Mac, including an image that reuses the purged one.
    added = local.image(_png((123, 45, 67)), "新图.png")
    local.record(
        prompt="新记录", seriesId=ids["series"], outputImageId=added,
        inputImageIds=[ids["out1"], ids["gif"]], createdAt="2026-03-02T12:00:00+00:00",
    )
    # Editing an uploaded record on the Mac must not upload it a second time.
    local.ok("PATCH", f"/api/generations/{ids['gens'][0]}", json={
        "prompt": "改过了", "model": MODEL, "createdAt": "2026-03-01T10:00:00.000Z",
        "inputImageIds": [ids["in"]], "outputImageId": ids["out1"]})
    assert world.preview()["counts"] == {**NOTHING, "images": 1, "generations": 1}
    world.upload()

    after = content(world.cloud_dir)
    gif_sha = hashlib.sha256(_png((90, 90, 0), fmt="GIF")).hexdigest()
    assert gif_sha not in after["images"]  # the purged image stays gone
    assert after["drafts"] == []  # so does the deleted draft
    added_sha = hashlib.sha256(_png((123, 45, 67))).hexdigest()
    out1_sha = hashlib.sha256(_png((10, 200, 10))).hexdigest()
    (new,) = [g for g in after["generations"] if g["prompt"] == "新记录"]
    assert new["output_image_id"] == added_sha
    assert new["inputs"] == [(out1_sha, 0)]
    assert new["series_id"] == "主题/系列甲"
    # Everything that was there before is untouched.
    assert [g for g in after["generations"] if g["prompt"] != "新记录"] == cloud_before["generations"]
    assert {k: v for k, v in after["images"].items() if k != added_sha} == cloud_before["images"]
    assert after["tags"] == cloud_before["tags"] and after["series"] == cloud_before["series"]
    assert after["drafts"] == cloud_before["drafts"]
    # Placed by time inside the existing series; the others keep their order.
    order = after["order"]["主题/系列甲"]
    assert [p for p in order if p != "新记录"] == cloud_before["order"]["主题/系列甲"]
    # 03-02 12:00 goes right after the furthest-placed older record (the 2nd try).
    assert order.index("新记录") == order.index("第 2 次\u2028尝试") + 1


def test_restored_library_reusing_ids_uploads_new_items(world: World):
    local = world.local
    first = local.image(_png((11, 11, 11)), "first.png")
    local.record(prompt="一", outputImageId=first, createdAt="2026-01-01T00:00:00+00:00")
    world.upload()

    backup = world.root / "backup.db"
    _copy_db(world.local_dir / "app.db", backup)
    second = local.image(_png((22, 22, 22)), "second.png")
    lost = local.record(prompt="二", outputImageId=second, createdAt="2026-01-02T00:00:00+00:00")
    world.upload()

    local.kill()
    _copy_db(backup, world.local_dir / "app.db")
    local.start()
    third = local.image(_png((33, 33, 33)), "third.png")
    reused = local.record(prompt="三", outputImageId=third, createdAt="2026-01-03T00:00:00+00:00")
    assert (third, reused) == (second, lost)  # the same ids, different things

    assert world.preview()["counts"] == {**NOTHING, "images": 1, "generations": 1}
    world.upload()
    after = content(world.cloud_dir)
    assert {g["prompt"]: g["output_image_id"] for g in after["generations"]} == {
        name: hashlib.sha256(_png((n, n, n))).hexdigest()
        for name, n in (("一", 11), ("二", 22), ("三", 33))
    }


def _copy_db(source: Path, target: Path) -> None:
    with closing(sqlite3.connect(source)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)


def _many_images(local: Server, count: int) -> None:
    for n in range(count):
        image = local.image(_png((n, 128, 255 - n)), f"{n}.png")
        local.record(prompt=f"p{n}", outputImageId=image)
    local.ok("POST", "/api/drafts", json={"prompt": "d"})


def _assert_complete(world: World) -> None:
    assert content(world.cloud_dir) == content(world.local_dir)
    assert world.preview()["up_to_date"]


def test_cancel_queues_uploaded_objects_and_can_be_resumed(world: World):
    _many_images(world.local, 12)
    world.fault("slow")
    world.begin_upload()
    again = world.local.client.post("/api/cloud-upload", json={"library_id": world.library_id})
    assert (again.status_code, again.json()["detail"]) == (409, "upload_running")
    world.wait(lambda s: s["files_done"] >= 2)
    world.local.ok("DELETE", "/api/cloud-upload")
    assert world.wait()["state"] == "cancelled"
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM images") == 0
    time.sleep(1)  # requests that were in flight finish on the server
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM pending_object_deletes") >= 2

    world.fault("slow", False)
    puts = world.puts()
    world.upload()
    assert world.puts() - puts < 12  # what had arrived is not sent again
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM pending_object_deletes") == 0
    _assert_complete(world)


def test_killed_app_resumes(world: World):
    _many_images(world.local, 12)
    world.fault("slow")
    world.begin_upload()
    world.wait(lambda s: s["files_done"] >= 3)
    time.sleep(1.1)  # progress is saved at most once a second
    world.local.kill()
    world.fault("slow", False)
    world.local.start()
    status = world.local.ok("GET", "/api/cloud-upload")
    assert status["state"] == "interrupted" and status["library_id"] == world.library_id
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM images") == 0
    puts = world.puts()
    world.upload()
    assert world.puts() - puts < 12
    _assert_complete(world)


def test_network_loss_resumes(world: World):
    _many_images(world.local, 12)
    world.fault("slow")
    world.begin_upload()
    world.wait(lambda s: s["files_done"] >= 3)
    world.cloud.kill()
    status = world.wait()
    assert status["state"] == "error" and status["error"]["code"] == "cloud_unreachable", status
    res = world.local.client.post("/api/cloud-upload", json={"library_id": world.library_id})
    assert (res.status_code, res.json()["detail"]) == (502, "cloud_unreachable")

    world.fault("slow", False)
    world.cloud.start()  # the transfer session is gone; the bucket keeps the objects
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM images") == 0
    world.upload()
    _assert_complete(world)
    assert not list((world.cloud_dir / ".transfer_staging").iterdir())


def test_disk_full_and_failed_commit_leave_the_cloud_unchanged(world: World):
    build_library(world.local)
    world.cloud.record(prompt="cloud")
    untouched = dump(world.cloud_dir)
    cases = (
        ("local_disk_full", "disk_full"),
        ("blob_disk_full", "cloud_disk_full"),
        ("commit_disk_full", "cloud_disk_full"),
        ("commit_crash", "upload_failed"),
    )
    for fault, code in cases:
        world.fault(fault)
        status = world.upload(expect="error")
        assert status["error"]["code"] == code, (fault, status)
        assert dump(world.cloud_dir) == untouched, fault
        world.fault(fault, False)
    world.upload()
    after = content(world.cloud_dir)
    assert len(after["generations"]) == 5 and len(after["drafts"]) == 1


def test_unusable_original_holds_back_its_records_only(world: World):
    local = world.local
    good = local.image(_mpo(), "IMG_0001.jpg", "image/jpeg")
    assert scalar(world.local_dir, "SELECT mime FROM images") == "image/mpo"
    broken = local.image(_png((100, 1, 1)), "broken.png")
    local.record(prompt="ok", outputImageId=good)
    local.record(prompt="waits", inputImageIds=[broken])
    (original,) = (world.local_dir / "images").glob(
        f"{hashlib.sha256(_png((100, 1, 1))).hexdigest()}.*"
    )
    data = original.read_bytes()
    original.write_bytes(b"damaged")

    status = world.upload()
    assert status["skipped"] == {"images": 1, "generations": 1, "drafts": 0}
    assert status["skipped_files"] == [
        {"id": broken, "name": "broken.png", "file": original.name, "reason": "refused"}
    ]
    assert status["counts"] == {**NOTHING, "images": 1, "generations": 1}

    original.write_bytes(data)
    assert world.upload()["counts"] == {**NOTHING, "images": 1, "generations": 1}
    assert content(world.cloud_dir) == content(world.local_dir)


def test_original_rotated_after_storing_is_sent_as_it_is_now(world: World):
    local = world.local
    turned = local.image(_png((9, 9, 9), (40, 20)), "turned.png")
    local.record(prompt="kept", outputImageId=turned)
    (original,) = (world.local_dir / "images").iterdir()
    edited = _png((9, 9, 9), (20, 40))
    original.write_bytes(edited)

    status = world.upload()
    assert status["skipped"] == {"images": 0, "generations": 0, "drafts": 0}
    assert status["counts"] == {**NOTHING, "images": 1, "generations": 1}
    sha = hashlib.sha256(edited).hexdigest()
    assert scalar(world.cloud_dir, "SELECT sha256 FROM images") == sha
    assert scalar(world.cloud_dir, "SELECT width FROM images") == 20
    assert scalar(world.cloud_dir, "SELECT height FROM images") == 40
    assert original.read_bytes() == edited  # the local library is not touched
    assert scalar(world.local_dir, "SELECT width FROM images") == 40
    assert world.upload()["counts"] == NOTHING


def test_refresh_brings_an_edited_original_up_to_date(world: World):
    local = world.local
    turned = local.image(_png((9, 9, 9), (40, 20)), "turned.png")
    local.image(_png((1, 2, 3)), "same.png")
    before = scalar(world.local_dir, f"SELECT file_path FROM images WHERE id = {turned}")
    edited = _png((9, 9, 9), (20, 40))
    with open(before, "wb") as fh:
        fh.write(edited)

    found = local.ok("POST", "/api/originals/scan")
    assert found["checked"] == 2 and not found["broken"]
    assert [i["id"] for i in found["changed"]] == [turned]
    assert local.ok("POST", "/api/originals/refresh", json={"ids": [turned]}) == {
        "refreshed": 1, "duplicates": 0,
    }

    sha = hashlib.sha256(edited).hexdigest()
    where = f"FROM images WHERE id = {turned}"
    assert scalar(world.local_dir, f"SELECT sha256 {where}") == sha
    assert scalar(world.local_dir, f"SELECT width {where}") == 20
    assert scalar(world.local_dir, f"SELECT height {where}") == 40
    assert (world.local_dir / "thumbs" / f"{sha}.webp").is_file()
    assert (world.local_dir / "images" / f"{sha}.png").read_bytes() == edited
    assert Path(before).is_file()  # kept for earlier database backups
    assert local.ok("POST", "/api/originals/scan")["changed"] == []


def test_purged_object_awaiting_deletion_is_sent_again(world: World):
    """An original the cloud queued for deletion, then removed, comes back."""
    world.local.image(_png((5, 6, 7)), "a.png")
    mine = world.cloud.image(_png((5, 6, 7)), "a.png")
    world.cloud.ok("DELETE", f"/api/images/{mine}")
    world.cloud.ok("DELETE", f"/api/images/{mine}/purge")
    # The cloud cleaner has not run yet: the object is queued but still there.
    with closing(sqlite3.connect(world.cloud_dir / "app.db")) as conn, conn:
        sha = hashlib.sha256(_png((5, 6, 7))).hexdigest()
        conn.execute(
            "INSERT OR REPLACE INTO pending_object_deletes VALUES (?, 'png', 1, '2099-01-01T00:00:00+00:00')",
            (sha,),
        )
    world.upload()
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM pending_object_deletes") == 0
    assert world.cloud.client.get("/api/images/2/file").content == _png((5, 6, 7))


def test_errors_and_access(world: World):
    local, cloud = world.local, world.cloud
    res = local.client.post("/api/cloud-upload/preview", json={"library_id": "nope"})
    assert (res.status_code, res.json()["detail"]) == (404, "library_not_found")
    assert local.ok("GET", "/api/cloud-upload")["state"] == "idle"

    body = {"schema_version": 0, "source_library_id": "x", "items": []}
    for path in ("/api/transfer/preview", "/api/transfer/begin"):
        res = cloud.client.post(path, json=body)
        assert res.status_code == 409 and res.json()["update_side"] == "local"
    assert cloud.client.post("/api/transfer/begin", json={**body, "schema_version": 99}).json()[
        "update_side"] == "cloud"

    # A transfer may not replace a thumbnail or accept bytes under a wrong hash.
    session = cloud.ok("POST", "/api/transfer/begin", json={**body, "schema_version": 1})["transfer_id"]
    base = f"/api/transfer/{session}"
    assert cloud.client.put(f"{base}/thumb/{'a' * 64}", content=b"x").status_code == 409
    res = cloud.client.put(f"{base}/blob/{'a' * 64}?ext=png", content=_png((1, 1, 1)))
    assert (res.status_code, res.json()["detail"]) == (400, "sha256_mismatch")

    # The token stops working: never a 401 towards the app.
    with closing(sqlite3.connect(world.cloud_dir / "app.db")) as conn, conn:
        conn.execute("DELETE FROM auth_tokens")
    res = local.client.post("/api/cloud-upload", json={"library_id": world.library_id})
    assert (res.status_code, res.json()["detail"]) == (502, "cloud_token_invalid")
    assert local.client.post(
        "/api/cloud-upload", json={"library_id": world.library_id},
        headers={"Origin": "https://evil.example"},
    ).status_code == 403


# --- hardening -------------------------------------------------------------------

def _begin(cloud: Server, source="someone") -> str:
    body = {"schema_version": 1, "source_library_id": source, "items": []}
    return cloud.ok("POST", "/api/transfer/begin", json=body)["transfer_id"]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _webp() -> bytes:
    return _png((255, 0, 255), size=(100, 100), fmt="WEBP")


def test_export_does_not_trust_server_mime_or_content(tmp_path: Path):
    html = b"<!doctype html><script>alert(1)</script>"
    originals = {1: html, 2: _png((4, 4, 4)), 3: _mpo(), 4: _png((3, 3, 3))}
    claimed = {1: ("png", "text/html"), 2: ("png", "text/html"),
               3: ("png", "image/mpo"), 4: ("png", "image/mpo")}
    payload = {"schema_version": 1, "library_id": "x", "library_name": "x"}
    payload["images"] = [
        {"id": i, "sha256": _sha(data), "ext": claimed[i][0], "mime": claimed[i][1],
         "filename": f"{i}.png", "source": "upload", "created_at": "2026-01-01T00:00:00+00:00"}
        for i, data in originals.items()
    ]
    for table in ("tags", "image_tags", "series", "series_marks", "generations",
                  "generation_inputs", "drafts", "draft_images", "draft_tags"):
        payload[table] = []

    class Hostile(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/api/session":
                body = json.dumps({"kind": "cloud", "library_id": "x", "library_name": "x"}).encode()
            elif self.path == "/api/transfer/export":
                body = json.dumps(payload).encode()
            else:
                body = originals[int(self.path.split("/")[3])]
            self.send_response(200)
            self.send_header("x-imagen-api", "1")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    port = _free_port(set())
    server = ThreadingHTTPServer(("127.0.0.1", port), Hostile)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    env = {k: v for k, v in os.environ.items() if not k.startswith("IMAGEN_")}
    env["IMAGEN_GATEWAY_ALLOW_HTTP"] = "1"
    out = tmp_path / "out"
    try:
        result = subprocess.run(
            [sys.executable, "-m", "app.cloud_export", "--url", f"http://127.0.0.1:{port}",
             "--out", str(out)],
            input="img_abc\n", capture_output=True, text=True, cwd=BACKEND, env=env, timeout=60,
        )
    finally:
        server.shutdown()
        server.server_close()
    assert result.returncode == 2, result.stderr  # the HTML "original" is refused
    assert not list((out / "images").glob(f"{_sha(html)}*"))
    with closing(sqlite3.connect(out / "app.db")) as conn:
        mimes = dict(conn.execute("SELECT id, mime FROM images"))
    assert mimes == {1: "image/png", 2: "image/png", 3: "image/mpo", 4: "image/png"}


def test_transfer_limits(world: World):
    cloud = world.cloud
    session = _begin(cloud)
    base = f"/api/transfer/{session}"
    huge = {"tags": [{"id": 1, "fingerprint": "f", "name": "n" * (9 * 1024 * 1024)}]}
    assert cloud.client.post(f"{base}/stage", json=huge).status_code == 413
    # Chunked, so there is no Content-Length to reject up front.
    chunks = (b" " * (1024 * 1024) for _ in range(9))
    assert cloud.client.post(f"{base}/stage", content=chunks).status_code == 413

    # A new begin from the same library replaces its session; others are capped.
    again = _begin(cloud)
    assert cloud.client.post(f"{base}/stage", json={}).status_code == 404
    for n in range(3):
        _begin(cloud, f"other{n}")
    body = {"schema_version": 1, "source_library_id": "fifth", "items": []}
    res = cloud.client.post("/api/transfer/begin", json=body)
    assert (res.status_code, res.json()["detail"]) == (429, "too_many_transfers")

    # Parallel originals in one session.
    world.fault("slow")
    codes: list[int] = []

    def put(n):
        data = _png((n, 0, 0))
        codes.append(cloud.client.put(
            f"/api/transfer/{again}/blob/{_sha(data)}?ext=png", content=data).status_code)

    threads = [threading.Thread(target=put, args=(n,)) for n in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(codes) == {200, 429}
    assert put(11) is None and codes[-1] == 200  # the slots are released

    # Staged bytes, and what a dead process left behind.
    left = world.cloud_dir / ".transfer_staging" / "dead"
    left.mkdir()
    (left / "tags.jsonl").write_text("{}")
    cloud.kill()
    cloud.env["TEST_MAX_STAGED_BYTES"] = "2000"
    cloud.env["TEST_MAX_STAGED_TOTAL_BYTES"] = "3000"
    cloud.start()
    assert not list((world.cloud_dir / ".transfer_staging").iterdir())
    rows = {"tags": [{"id": 1, "fingerprint": "f", "name": "n" * 1500}]}
    first, second = _begin(cloud, "a"), _begin(cloud, "b")
    cloud.ok("POST", f"/api/transfer/{first}/stage", json=rows)
    for session in (first, second):  # over the session's and the total limit
        res = cloud.client.post(f"/api/transfer/{session}/stage", json=rows)
        assert (res.status_code, res.json()["detail"]) == (413, "staging_limit")


def test_library_larger_than_one_request_still_uploads(world: World):
    for n in range(24):
        world.local.record(prompt=f"{n} " + "x" * 400_000)
    world.upload()
    assert content(world.cloud_dir) == content(world.local_dir)


def test_thumbnail_of_an_existing_image_cannot_be_planted(world: World):
    cloud = world.cloud
    original = _png((5, 5, 5))
    image = cloud.image(original, "mine.png")
    (world.cloud_dir / "thumbs" / f"{_sha(original)}.webp").unlink()
    base = f"/api/transfer/{_begin(cloud)}"
    assert cloud.client.put(f"{base}/blob/{_sha(original)}", content=original).status_code == 200
    assert cloud.client.put(f"{base}/thumb/{_sha(original)}", content=_webp()).status_code == 409
    assert cloud.client.get(f"/api/images/{image}/thumb").content != _webp()

    # An object that was already in the bucket gets no thumbnail either.
    other = _png((6, 5, 5))
    assert cloud.client.put(f"{base}/blob/{_sha(other)}", content=other).status_code == 200
    base = f"/api/transfer/{_begin(cloud)}"
    assert cloud.client.put(f"{base}/blob/{_sha(other)}", content=other).status_code == 200
    assert cloud.client.put(f"{base}/thumb/{_sha(other)}", content=_webp()).status_code == 409


def test_commit_refuses_a_row_whose_extension_was_not_uploaded(world: World):
    cloud = world.cloud
    data = _png((6, 6, 6))
    base = f"/api/transfer/{_begin(cloud)}"
    assert cloud.client.put(f"{base}/blob/{_sha(data)}?ext=png", content=data).status_code == 200
    cloud.ok("POST", f"{base}/stage", json={"images": [
        {"id": 1, "fingerprint": "f", "sha256": _sha(data), "ext": "gif"}]})
    res = cloud.client.post(f"{base}/commit")
    assert (res.status_code, res.json()["missing_blobs"]) == (409, [_sha(data)])
    assert scalar(world.cloud_dir, "SELECT COUNT(*) FROM images") == 0


@pytest.mark.parametrize("position", ["Infinity", "-Infinity", "NaN", "1e308"])
def test_series_position_must_be_finite(world: World, position: str):
    cloud = world.cloud
    base = f"/api/transfer/{_begin(cloud)}"
    body = (
        '{"generations":[{"id":7,"fingerprint":"g","status":"blocked","series_pos":%s}]}' % position
    )
    res = cloud.client.post(
        f"{base}/stage", content=body, headers={"content-type": "application/json"}
    )
    assert res.status_code == 422, res.text
    cloud.ok("POST", f"{base}/commit")
    assert cloud.client.get("/api/transfer/export").status_code == 200


def test_upload_during_commit_does_not_stall_the_server(world: World):
    cloud = world.cloud
    base = f"/api/transfer/{_begin(cloud)}"
    cloud.ok("POST", f"{base}/stage", json={"drafts": [{"id": 1, "fingerprint": "d"}]})
    world.fault("slow_commit")
    commit = threading.Thread(target=lambda: cloud.client.post(f"{base}/commit"))
    commit.start()
    deadline = time.monotonic() + 10
    while not (world.faults / "committing").exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    data = _png((8, 8, 8))
    upload = threading.Thread(
        target=lambda: cloud.client.put(f"{base}/blob/{_sha(data)}", content=data)
    )
    upload.start()  # waits for the session lock held by the commit
    time.sleep(0.5)
    started = time.monotonic()
    assert cloud.client.get("/api/health").status_code == 200
    assert time.monotonic() - started < 1.0
    commit.join()
    upload.join()
