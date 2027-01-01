"""Tests for P2-C cloud job rules, shared decode lock, /api/limits, and /api/storage."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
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


def _make_png(
    size: tuple[int, int] = (24, 24), color: tuple[int, int, int] = (20, 40, 60)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _setup_cloud_app(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    moto_endpoint: str,
    *,
    backup_bucket: bool = False,
    gemini_key: str | None = "AIzaFAKE-cloud-jobs-test-1234",
):
    data_dir = tmp_path / "cloud_data"
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<html>Imagen</html>", encoding="utf-8")

    bucket = f"imagen-media-{uuid.uuid4().hex[:10]}"
    _create_bucket(moto_endpoint, bucket)

    monkeypatch.setenv("IMAGEN_MODE", "cloud")
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("IMAGEN_FRONTEND_DIST", str(dist_dir))
    monkeypatch.setenv("IMAGEN_PUBLIC_URL", "https://imagen.example.com")
    monkeypatch.setenv("IMAGEN_S3_ENDPOINT", moto_endpoint)
    monkeypatch.setenv("IMAGEN_S3_REGION", "auto")
    monkeypatch.setenv("IMAGEN_S3_BUCKET", bucket)
    monkeypatch.setenv("IMAGEN_S3_PATH_STYLE", "1")
    monkeypatch.setenv("IMAGEN_S3_ACCESS_KEY_ID", "test-ak-secret-1234")
    monkeypatch.setenv("IMAGEN_S3_SECRET_ACCESS_KEY", "super-secret-s3-key-value")
    monkeypatch.setenv("IMAGEN_SETUP_CODE", "setup-code-at-least-16-chars")
    monkeypatch.setenv("IMAGEN_SERVE_WEB", "1")
    if gemini_key is not None:
        monkeypatch.setenv("IMAGEN_GEMINI_API_KEY", gemini_key)
    else:
        monkeypatch.delenv("IMAGEN_GEMINI_API_KEY", raising=False)

    if backup_bucket:
        b_bucket = f"imagen-backup-{uuid.uuid4().hex[:10]}"
        _create_bucket(moto_endpoint, b_bucket)
        monkeypatch.setenv("IMAGEN_BACKUP_S3_ENDPOINT", moto_endpoint)
        monkeypatch.setenv("IMAGEN_BACKUP_S3_REGION", "auto")
        monkeypatch.setenv("IMAGEN_BACKUP_S3_BUCKET", b_bucket)
        monkeypatch.setenv("IMAGEN_BACKUP_S3_PATH_STYLE", "1")
        monkeypatch.setenv("IMAGEN_BACKUP_S3_ACCESS_KEY_ID", "backup-ak-9999")
        monkeypatch.setenv("IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY", "backup-sk-secret")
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

    monkeypatch.delenv("IMAGEN_CLOUD_DEV", raising=False)
    monkeypatch.delenv("IMAGEN_ACCESS_CODE", raising=False)
    monkeypatch.delenv("IMAGEN_LIBRARY_MODE", raising=False)
    monkeypatch.delenv("IMAGEN_REMOTE_PATH", raising=False)

    import app.blobstore as blobstore
    import app.cloud_config as cloud_config
    import app.db as db
    import app.routes.generate as gen_route
    import app.routes.storage as storage_route

    blobstore.set_blob_store(None)
    cloud_config.set_cloud_config(None)

    db.DATA_DIR = data_dir
    db.IMAGES_DIR = data_dir / "images"
    db.THUMBS_DIR = data_dir / "thumbs"
    db.DB_PATH = data_dir / "app.db"

    importlib.reload(gen_route)
    importlib.reload(storage_route)
    import app.main as main_mod

    importlib.reload(main_mod)
    main_mod._startup()
    return main_mod.app, db, data_dir, bucket


def _setup_local_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    data_dir = tmp_path / "local_data"
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text("<html>Imagen</html>", encoding="utf-8")

    monkeypatch.delenv("IMAGEN_MODE", raising=False)
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("IMAGEN_FRONTEND_DIST", str(dist_dir))
    monkeypatch.delenv("IMAGEN_ACCESS_CODE", raising=False)
    monkeypatch.delenv("IMAGEN_LIBRARY_MODE", raising=False)
    monkeypatch.delenv("IMAGEN_REMOTE_PATH", raising=False)

    import app.blobstore as blobstore
    import app.cloud_config as cloud_config
    import app.db as db
    import app.routes.generate as gen_route
    import app.routes.storage as storage_route

    blobstore.set_blob_store(None)
    cloud_config.set_cloud_config(None)

    db.DATA_DIR = data_dir
    db.IMAGES_DIR = data_dir / "images"
    db.THUMBS_DIR = data_dir / "thumbs"
    db.DB_PATH = data_dir / "app.db"

    importlib.reload(gen_route)
    importlib.reload(storage_route)
    import app.main as main_mod

    importlib.reload(main_mod)
    main_mod._startup()
    return main_mod.app, db, data_dir


def _insert_session(db_mod, token: str, kind: str = "passkey") -> str:
    sid = uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    expires_at = (now + timedelta(days=1)).isoformat(timespec="microseconds")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with db_mod.get_conn() as conn:
        conn.execute(
            """INSERT INTO auth_sessions
               (id, token_hash, kind, passkey_id, name, created_at, expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                sid,
                digest,
                kind,
                "pk-1" if kind == "passkey" else None,
                "Test Browser",
                now.isoformat(timespec="microseconds"),
                expires_at,
            ),
        )
    return sid


def _insert_token(db_mod, token: str, name: str = "Mac Token") -> str:
    tid = uuid.uuid4().hex
    now = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with db_mod.get_conn() as conn:
        conn.execute(
            """INSERT INTO auth_tokens
               (id, token_hash, last4, name, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (tid, digest, token[-4:], name, now),
        )
    return tid


def _set_cloud_capacity(monkeypatch: pytest.MonkeyPatch, capacity: int) -> None:
    """Pin the slot count for scenarios that need more than one running task."""
    from app.routes import generate as gen_route
    from app.routes import limits as limits_route

    monkeypatch.setattr(gen_route, "CLOUD_CONCURRENCY", capacity)
    monkeypatch.setattr(limits_route, "CLOUD_CONCURRENCY", capacity)


def _enable_fake_gemini(monkeypatch: pytest.MonkeyPatch, fake_fn) -> None:
    from app import provider_config, providers

    monkeypatch.setattr(provider_config, "is_enabled", lambda pid: pid == "gemini")
    monkeypatch.setattr(
        providers.gemini_api,
        "status",
        lambda: {"configured": True, "keySource": "env", "keyLast4": "1234", "keyStorage": "env"},
    )
    monkeypatch.setattr(providers.gemini_api, "generate", fake_fn)


def _gen_body(cid: str, *, input_ids: list[int] | None = None, detach: bool = True) -> dict:
    return {
        "prompt": f"prompt-{cid}",
        "provider": "gemini",
        "model": "gemini-3-pro-image",
        "aspectRatio": "1:1",
        "resolution": "1K",
        "outputFormat": "image/png",
        "inputImageIds": input_ids or [],
        "uploadImageIds": [],
        "clientTaskId": cid,
        "detach": detach,
    }


async def _wait_results(
    client: httpx.AsyncClient,
    cids: list[str],
    headers: dict[str, str],
    *,
    timeout: float = 5.0,
) -> dict[str, dict]:
    """Poll /api/generate/wait for uncollected ``cids`` until all finish."""
    collected: dict[str, dict] = {}
    since = -1
    deadline = time.monotonic() + timeout
    while len(collected) < len(cids) and time.monotonic() < deadline:
        pending = [c for c in cids if c not in collected]
        resp = await client.get(
            "/api/generate/wait",
            headers=headers,
            params={"ids": ",".join(pending), "since": since, "timeout": 0.3},
        )
        assert resp.status_code == 200
        body = resp.json()
        collected.update(body["results"])
        since = body["revision"]
        await asyncio.sleep(0.01)
    assert set(collected) == set(cids), f"Timed out waiting for {set(cids) - set(collected)}"
    return collected


# --- 1. Shared decode/transcode lock -----------------------------------------


def test_shared_image_decode_lock_serializes_storage_and_transcode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    _, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    from app import storage
    from app.providers import gemini_api

    assert isinstance(storage.IMAGE_DECODE_LOCK, type(threading.Lock()))

    # While IMAGE_DECODE_LOCK is held by another thread, both store_image and
    # gemini_api.to_jpeg must block until the lock is released.
    png1 = _make_png((32, 32), (10, 20, 30))
    png2 = _make_png((32, 32), (40, 50, 60))

    storage.IMAGE_DECODE_LOCK.acquire()
    done_flags = {"store": False, "jpeg": False}
    try:
        t1 = threading.Thread(
            target=lambda: (
                storage.store_image(png1, "a.png", "image/png", "upload"),
                done_flags.__setitem__("store", True),
            )
        )
        t2 = threading.Thread(
            target=lambda: (
                gemini_api.to_jpeg(png2),
                done_flags.__setitem__("jpeg", True),
            )
        )
        t1.start()
        t2.start()
        time.sleep(0.08)
        assert done_flags["store"] is False
        assert done_flags["jpeg"] is False
    finally:
        storage.IMAGE_DECODE_LOCK.release()

    t1.join(timeout=5)
    t2.join(timeout=5)
    assert done_flags["store"] is True
    assert done_flags["jpeg"] is True

    # ensure_thumbnail also respects IMAGE_DECODE_LOCK when rebuilding from BlobStore
    row = storage.store_image(png2, "b.png", "image/png", "upload")
    thumb_file = db.THUMBS_DIR / f"{row['sha256']}.webp"
    thumb_file.unlink()
    storage.IMAGE_DECODE_LOCK.acquire()
    rebuilt = {"ok": False}
    try:
        t3 = threading.Thread(
            target=lambda: (
                storage.ensure_thumbnail(row["sha256"], row["file_path"]),
                rebuilt.__setitem__("ok", True),
            )
        )
        t3.start()
        time.sleep(0.08)
        assert rebuilt["ok"] is False
    finally:
        storage.IMAGE_DECODE_LOCK.release()
    t3.join(timeout=5)
    assert rebuilt["ok"] is True
    assert thumb_file.is_file()


# --- 2. FIFO concurrency = 2, lazy input read, waiting phase, duration_ms ---


def test_cloud_fifo_concurrency_waiting_phase_lazy_inputs_and_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    app, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    from app import blobstore, providers, storage

    tok = "img_fifo_tok"
    _insert_token(db, tok)
    headers = {"Authorization": f"Bearer {tok}"}

    in1 = storage.store_image(_make_png((20, 20), (1, 2, 3)), "in1.png", "image/png", "upload")
    in2 = storage.store_image(_make_png((20, 20), (4, 5, 6)), "in2.png", "image/png", "upload")
    in3 = storage.store_image(_make_png((20, 20), (7, 8, 9)), "in3.png", "image/png", "upload")
    in4 = storage.store_image(_make_png((20, 20), (10, 11, 12)), "in4.png", "image/png", "upload")
    id_to_key = {
        "c1": storage.blob_key_for(in1["file_path"]),
        "c2": storage.blob_key_for(in2["file_path"]),
        "c3": storage.blob_key_for(in3["file_path"]),
        "c4": storage.blob_key_for(in4["file_path"]),
    }

    opened_keys: list[str] = []
    store = blobstore.get_blob_store()
    orig_open = store.open

    def spy_open(key: str):
        opened_keys.append(key)
        return orig_open(key)

    monkeypatch.setattr(store, "open", spy_open)

    _set_cloud_capacity(monkeypatch, 2)

    async def scenario():
        started_order: list[str] = []
        gates = {f"c{i}": asyncio.Event() for i in range(1, 5)}
        entered = {f"c{i}": asyncio.Event() for i in range(1, 5)}

        async def fake_generate(*, prompt, on_event=None, **_kwargs):
            cid = prompt.removeprefix("prompt-")
            started_order.append(cid)
            if on_event:
                on_event({"phase": "sent", "attempt": 1})
            entered[cid].set()
            await gates[cid].wait()
            return providers.GenResult(
                status="success",
                raw_finish="STOP",
                image_bytes=_make_png((16, 16), (90, 80, 70)),
                image_mime="image/png",
            )

        _enable_fake_gemini(monkeypatch, fake_generate)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://imagen.example.com"
        ) as client:
            # Submit 4 tasks: c1, c2 acquire slots; c3, c4 wait in FIFO order.
            for idx, cid in enumerate(["c1", "c2", "c3", "c4"], start=1):
                img_id = [in1, in2, in3, in4][idx - 1]["id"]
                r = await client.post(
                    "/api/generate",
                    headers=headers,
                    json=_gen_body(cid, input_ids=[img_id]),
                )
                assert r.status_code == 202

            await asyncio.wait_for(entered["c1"].wait(), timeout=2.0)
            await asyncio.wait_for(entered["c2"].wait(), timeout=2.0)
            await asyncio.sleep(0.05)

            assert set(started_order) == {"c1", "c2"}

            # Only c1 and c2 opened their input images; waiting c3/c4 have NOT!
            assert id_to_key["c1"] in opened_keys
            assert id_to_key["c2"] in opened_keys
            assert id_to_key["c3"] not in opened_keys
            assert id_to_key["c4"] not in opened_keys

            # Check live phases and /api/limits
            wait_resp = await client.get(
                "/api/generate/wait",
                headers=headers,
                params={"ids": "c1,c2,c3,c4", "timeout": 0},
            )
            assert wait_resp.status_code == 200
            progress = wait_resp.json()["progress"]
            assert progress["c3"] == {"phase": "waiting"}
            assert progress["c4"] == {"phase": "waiting"}

            limits = (await client.get("/api/limits", headers=headers)).json()
            assert limits["concurrency"] == 2
            assert limits["running"] == 2
            assert limits["waiting"] == 2
            assert limits["used_today"] == 4

            # Hold c3 waiting for ~150 ms so we can verify duration_ms excludes wait time
            await asyncio.sleep(0.15)

            # Finish c1 -> c3 (NOT c4) must start next in FIFO order!
            gates["c1"].set()
            await asyncio.wait_for(entered["c3"].wait(), timeout=2.0)
            assert started_order == ["c1", "c2", "c3"]
            assert id_to_key["c3"] in opened_keys
            assert id_to_key["c4"] not in opened_keys

            # Release c3 immediately (<50 ms runtime), then c2, then c4
            gates["c3"].set()
            await asyncio.wait_for(entered["c4"].wait(), timeout=2.0)
            assert started_order == ["c1", "c2", "c3", "c4"]
            assert id_to_key["c4"] in opened_keys

            gates["c2"].set()
            gates["c4"].set()

            collected = await _wait_results(client, ["c1", "c2", "c3", "c4"], headers)
            for cid in ("c1", "c2", "c3", "c4"):
                assert collected[cid]["status"] == "success"
            # c3 waited >=150ms before starting, then finished immediately -> duration_ms < 120ms
            assert collected["c3"]["generation"]["duration_ms"] < 120

            limits_end = (await client.get("/api/limits", headers=headers)).json()
            assert limits_end["running"] == 0
            assert limits_end["waiting"] == 0
            assert limits_end["used_today"] == 4

    asyncio.run(scenario())


# --- 3. Cancel waiting refunds; cancel running does NOT refund --------------


def test_cloud_cancel_waiting_refunds_but_cancel_running_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    app, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    from app import providers

    tok = "img_cancel_tok"
    _insert_token(db, tok)
    headers = {"Authorization": f"Bearer {tok}"}

    async def scenario():
        gates = {"r1": asyncio.Event(), "r2": asyncio.Event()}
        entered = {"r1": asyncio.Event(), "r2": asyncio.Event()}
        called_cids: list[str] = []

        async def fake_generate(*, prompt, should_abort=None, on_event=None, **_kwargs):
            cid = prompt.removeprefix("prompt-")
            called_cids.append(cid)
            if on_event:
                on_event({"phase": "sent", "attempt": 1})
            entered[cid].set()
            while not gates[cid].is_set():
                if should_abort and should_abort():
                    return providers.GenResult(status="aborted", raw_finish="ABORTED")
                await asyncio.sleep(0.02)
            return providers.GenResult(
                status="success",
                raw_finish="STOP",
                image_bytes=_make_png(),
                image_mime="image/png",
            )

        _enable_fake_gemini(monkeypatch, fake_generate)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://imagen.example.com"
        ) as client:
            for cid in ("r1", "w1", "r2"):
                r = await client.post("/api/generate", headers=headers, json=_gen_body(cid))
                assert r.status_code == 202

            await asyncio.wait_for(entered["r1"].wait(), timeout=2.0)
            # Only one slot: the second and third tasks wait.
            queued = await client.get(
                "/api/generate/wait",
                headers=headers,
                params={"ids": "w1,r2", "timeout": 0},
            )
            assert queued.json()["progress"]["w1"] == {"phase": "waiting"}
            assert queued.json()["progress"]["r2"] == {"phase": "waiting"}
            assert called_cids == ["r1"]
            lim_start = (await client.get("/api/limits", headers=headers)).json()
            assert lim_start["concurrency"] == 1
            assert lim_start["running"] == 1
            assert lim_start["waiting"] == 2
            assert lim_start["used_today"] == 3

            # Cancel w1 while waiting -> finishes immediately, refunds 1
            c_wait = await client.post("/api/generate/cancel/w1", headers=headers)
            assert c_wait.status_code == 200

            w1_done = await _wait_results(client, ["w1"], headers, timeout=2.0)
            assert w1_done["w1"]["status"] == "aborted"
            assert "w1" not in called_cids

            lim_after_w1 = (await client.get("/api/limits", headers=headers)).json()
            assert lim_after_w1["used_today"] == 2
            assert lim_after_w1["waiting"] == 1
            assert lim_after_w1["running"] == 1
            assert not entered["r2"].is_set()

            # Cancel r1 while running -> aborts, does NOT refund
            c_run = await client.post("/api/generate/cancel/r1", headers=headers)
            assert c_run.status_code == 200
            # The aborted task returns its slot to the next waiter.
            await asyncio.wait_for(entered["r2"].wait(), timeout=2.0)
            assert called_cids == ["r1", "r2"]
            gates["r2"].set()

            done = await _wait_results(client, ["r1", "r2"], headers, timeout=3.0)
            assert done["r1"]["status"] == "aborted"
            assert done["r2"]["status"] == "success"
            lim_end = (await client.get("/api/limits", headers=headers)).json()
            assert lim_end["used_today"] == 2
            assert lim_end["running"] == 0
            assert lim_end["waiting"] == 0

    asyncio.run(scenario())


# --- 4. Unfinished job cap (20), daily limit + burst, no credentials --------


def test_cloud_queue_cap_20(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    app, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    from app import providers

    tok = "img_cap_tok"
    _insert_token(db, tok)
    headers = {"Authorization": f"Bearer {tok}"}

    async def scenario_cap():
        release = asyncio.Event()

        async def fake_generate(**_kwargs):
            await release.wait()
            return providers.GenResult(
                status="success",
                raw_finish="STOP",
                image_bytes=_make_png(),
                image_mime="image/png",
            )

        _enable_fake_gemini(monkeypatch, fake_generate)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://imagen.example.com"
        ) as client:
            for i in range(20):
                r = await client.post("/api/generate", headers=headers, json=_gen_body(f"q-{i}"))
                assert r.status_code == 202, r.text

            r21 = await client.post("/api/generate", headers=headers, json=_gen_body("q-20"))
            assert r21.status_code == 429
            assert r21.json() == {"detail": "queue_full"}

            lim = (await client.get("/api/limits", headers=headers)).json()
            assert lim["running"] == 1
            assert lim["waiting"] == 19
            assert lim["used_today"] == 20

            with db.get_conn() as conn:
                count = conn.execute("SELECT COUNT(*) FROM generations").fetchone()[0]
                assert count == 20

            release.set()
            await _wait_results(client, [f"q-{i}" for i in range(20)], headers, timeout=5.0)

    asyncio.run(scenario_cap())


def test_cloud_daily_limit_and_concurrent_burst(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    app, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    from app import providers

    pk_tok = "pk_limit_tok"
    _insert_session(db, pk_tok, kind="passkey")
    api_tok = "img_burst_tok"
    _insert_token(db, api_tok)
    api_headers = {"Authorization": f"Bearer {api_tok}"}

    async def fast_fake_generate(**_kwargs):
        return providers.GenResult(
            status="success",
            raw_finish="STOP",
            image_bytes=_make_png(),
            image_mime="image/png",
        )

    _enable_fake_gemini(monkeypatch, fast_fake_generate)

    with TestClient(app, base_url="https://imagen.example.com") as client:
        client.cookies.set("__Host-imagen", pk_tok)
        set_r = client.put(
            "/api/limits",
            headers={"Origin": "https://imagen.example.com"},
            json={"daily_limit": 3},
        )
        assert set_r.status_code == 200
        assert set_r.json()["daily_limit"] == 3

        def _submit(i: int):
            return client.post(
                "/api/generate",
                headers=api_headers,
                json=_gen_body(f"burst-{i}"),
            )

        with ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(_submit, range(10)))

        accepted = [r for r in responses if r.status_code == 202]
        rejected = [r for r in responses if r.status_code == 429]
        assert len(accepted) == 3
        assert len(rejected) == 7
        for r in rejected:
            body = r.json()
            assert body["detail"] == "daily_limit"
            assert body["used"] == 3
            assert body["limit"] == 3
            assert "T00:00:00+00:00" in body["resets_at"]

        with db.get_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM generations").fetchone()[0] == 3
            usage = conn.execute("SELECT count FROM daily_usage").fetchone()["count"]
            assert usage == 3


def test_cloud_no_credentials_returns_400_without_usage_or_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    app, db, _, _ = _setup_cloud_app(
        monkeypatch, tmp_path, moto_endpoint, gemini_key=None
    )
    tok = "img_nocreds_tok"
    _insert_token(db, tok)
    with TestClient(app, base_url="https://imagen.example.com") as client:
        from app import provider_config

        with db.get_conn() as conn:
            provider_config.put_setting(conn, "provider_gemini_enabled", "1")
        r = client.post(
            "/api/generate",
            headers={"Authorization": f"Bearer {tok}"},
            json=_gen_body("no-creds-1"),
        )
        assert r.status_code == 400
        assert "not set" in r.json()["detail"]
        with db.get_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM generations").fetchone()[0] == 0
            assert conn.execute("SELECT COALESCE(SUM(count), 0) FROM daily_usage").fetchone()[0] == 0


# --- 5. Disconnected / unwatched client does NOT abort cloud task -----------


def test_cloud_disconnect_and_unwatched_detached_do_not_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    app, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    from app import providers
    from app.routes import generate as gen_route

    # Shrink WAIT_LEASE_S drastically to prove cloud ignores it completely
    monkeypatch.setattr(gen_route, "WAIT_LEASE_S", 0.02)

    tok = "img_disconnect_tok"
    _insert_token(db, tok)
    headers = {"Authorization": f"Bearer {tok}"}

    async def scenario():
        abort_checks: list[bool] = []
        started = asyncio.Event()
        finish = asyncio.Event()

        async def fake_generate(*, should_abort=None, **_kwargs):
            started.set()
            while not finish.is_set():
                if should_abort:
                    abort_checks.append(bool(should_abort()))
                await asyncio.sleep(0.02)
            return providers.GenResult(
                status="success",
                raw_finish="STOP",
                image_bytes=_make_png(),
                image_mime="image/png",
            )

        _enable_fake_gemini(monkeypatch, fake_generate)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://imagen.example.com"
        ) as client:
            # Unwatched detached task: never poll /wait for > 5x WAIT_LEASE_S
            r = await client.post("/api/generate", headers=headers, json=_gen_body("unwatched"))
            assert r.status_code == 202
            await asyncio.wait_for(started.wait(), timeout=2.0)
            await asyncio.sleep(0.15)
            finish.set()

            done = await _wait_results(client, ["unwatched"], headers, timeout=3.0)
            assert done["unwatched"]["status"] == "success"
            assert abort_checks and not any(abort_checks)

            # Streaming request where client disconnects mid-flight after first byte
            # (raw ASGI call so Starlette receives a real http.disconnect without
            # httpx.ASGITransport buffering the entire StreamingResponse).
            import json as json_mod

            started.clear()
            finish.clear()
            abort_checks.clear()
            first_byte = asyncio.Event()
            disconnect_ev = asyncio.Event()
            body_bytes = json_mod.dumps(_gen_body("stream-drop", detach=False)).encode("utf-8")
            req_sent = False

            async def asgi_receive():
                nonlocal req_sent
                if not req_sent:
                    req_sent = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}
                await disconnect_ev.wait()
                return {"type": "http.disconnect"}

            resp_status: list[int] = []

            async def asgi_send(msg):
                if msg["type"] == "http.response.start":
                    resp_status.append(msg["status"])
                elif msg["type"] == "http.response.body" and msg.get("body"):
                    first_byte.set()

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "https",
                "path": "/api/generate",
                "raw_path": b"/api/generate",
                "query_string": b"",
                "headers": [
                    (b"host", b"imagen.example.com"),
                    (b"authorization", f"Bearer {tok}".encode("latin-1")),
                    (b"content-type", b"application/json"),
                ],
                "client": ("127.0.0.1", 54321),
                "server": ("imagen.example.com", 443),
            }

            asgi_task = asyncio.create_task(app(scope, asgi_receive, asgi_send))
            await asyncio.wait_for(first_byte.wait(), timeout=2.0)
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert resp_status == [200]
            disconnect_ev.set()
            await asyncio.wait_for(asgi_task, timeout=2.0)
            await asyncio.sleep(0.08)
            finish.set()

            # Wait for background task to finish persisting
            deadline = time.monotonic() + 2.0
            row = None
            while time.monotonic() < deadline:
                with db.get_conn() as conn:
                    row = conn.execute(
                        "SELECT status FROM generations WHERE client_task_id = ?",
                        ("stream-drop",),
                    ).fetchone()
                if row and row["status"] != "running":
                    break
                await asyncio.sleep(0.02)
            assert row is not None and row["status"] == "success"
            assert abort_checks and not any(abort_checks)

    asyncio.run(scenario())


# --- 6. /api/limits & /api/storage routes -----------------------------------


def test_limits_routes_auth_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    app, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    pk_tok = "pk_limits_tok"
    rec_tok = "rec_limits_tok"
    api_tok = "img_limits_tok"
    _insert_session(db, pk_tok, kind="passkey")
    _insert_session(db, rec_tok, kind="recovery")
    _insert_token(db, api_tok)

    with TestClient(app, base_url="https://imagen.example.com") as client:
        # Unauthenticated -> 401
        assert client.get("/api/limits").status_code == 401

        # Token can read /api/limits, but PUT gets 403 passkey_required
        tok_headers = {"Authorization": f"Bearer {api_tok}"}
        r_get = client.get("/api/limits", headers=tok_headers)
        assert r_get.status_code == 200
        body = r_get.json()
        assert body["daily_limit"] == 100
        assert body["used_today"] == 0
        assert body["concurrency"] == 1
        assert body["running"] == 0
        assert body["waiting"] == 0
        assert "T00:00:00+00:00" in body["resets_at"]

        r_tok_put = client.put("/api/limits", headers=tok_headers, json={"daily_limit": 50})
        assert r_tok_put.status_code == 403
        assert r_tok_put.json() == {"detail": "passkey_required"}

        # Recovery session also gets 403 passkey_required on PUT
        client.cookies.set("__Host-imagen", rec_tok)
        r_rec_put = client.put(
            "/api/limits",
            headers={"Origin": "https://imagen.example.com"},
            json={"daily_limit": 50},
        )
        assert r_rec_put.status_code == 403
        assert r_rec_put.json() == {"detail": "passkey_required"}

        # Passkey succeeds for valid range 1..1000, rejects out-of-range and bool
        client.cookies.set("__Host-imagen", pk_tok)
        for bad in (0, -5, 1001, True, False):
            bad_r = client.put(
                "/api/limits",
                headers={"Origin": "https://imagen.example.com"},
                json={"daily_limit": bad},
            )
            assert bad_r.status_code == 422

        ok_r = client.put(
            "/api/limits",
            headers={"Origin": "https://imagen.example.com"},
            json={"daily_limit": 250},
        )
        assert ok_r.status_code == 200
        assert ok_r.json()["daily_limit"] == 250
        assert client.get("/api/limits", headers=tok_headers).json()["daily_limit"] == 250


def test_storage_routes_local_and_cloud_shapes_probe_ratelimit_and_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    # 6a. Local mode: GET /api/storage works, cloud-only endpoints return 404,
    # and /api/limits is not mounted.
    local_app, local_db, local_dir = _setup_local_app(monkeypatch, tmp_path / "local")
    from app import storage as storage_mod

    row = storage_mod.store_image(_make_png((30, 30)), "local.png", "image/png", "upload")
    backups_dir = local_dir / "backups"
    backups_dir.mkdir(exist_ok=True)
    (backups_dir / "app-20261231-000000.db").write_bytes(b"backup-bytes")

    with TestClient(local_app, base_url="http://127.0.0.1") as client:
        r_loc = client.get("/api/storage")
        assert r_loc.status_code == 200
        data = r_loc.json()
        assert data["kind"] == "local"
        assert data["path"] == str(local_dir)
        assert data["originals"]["count"] == 1
        assert data["originals"]["bytes"] == row["byte_size"]
        assert data["thumbs"]["count"] == 1
        assert data["thumbs"]["bytes"] > 0
        assert data["backups"] == {"count": 1, "bytes": len(b"backup-bytes")}
        assert data["db_bytes"] > 0

        assert client.post("/api/storage/test").status_code == 404
        assert client.patch("/api/storage/name", json={"name": "x"}).status_code == 404
        assert client.get("/api/limits").status_code == 404

    # 6b. Cloud mode: shapes, no secret/path leaks, test probe, rate limit, rename
    app, db, data_dir, bucket = _setup_cloud_app(
        monkeypatch, tmp_path / "cloud", moto_endpoint, backup_bucket=True
    )
    pk_tok = "pk_storage_tok"
    api_tok = "img_storage_tok"
    _insert_session(db, pk_tok, kind="passkey")
    _insert_token(db, api_tok)
    tok_headers = {"Authorization": f"Bearer {api_tok}"}
    pk_headers = {"Origin": "https://imagen.example.com"}

    img_row = storage_mod.store_image(_make_png((24, 24)), "cloud.png", "image/png", "upload")
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO pending_object_deletes (sha256, ext, byte_size, delete_after)
               VALUES (?, 'png', 4321, '2027-01-15T00:00:00+00:00')""",
            ("0" * 64,),
        )

    with TestClient(app, base_url="https://imagen.example.com") as client:
        assert client.get("/api/storage").status_code == 401

        r_cloud = client.get("/api/storage", headers=tok_headers)
        assert r_cloud.status_code == 200
        body = r_cloud.json()
        raw_text = r_cloud.text
        assert body["kind"] == "cloud"
        assert body["public_url"] == "https://imagen.example.com"
        assert body["bucket"] == bucket
        assert body["endpoint"] == moto_endpoint
        assert body["region"] == "auto"
        assert body["access_key_last4"] == "1234"
        assert body["separate_backup_bucket"] is True
        assert body["originals"] == {"count": 1, "bytes": img_row["byte_size"]}
        assert body["thumbs"]["count"] == 1
        assert body["thumbs"]["bytes"] > 0
        assert body["db_bytes"] > 0
        assert body["pending_deletes"] == {"count": 1, "bytes": 4321}
        assert body["backup"]["status"] == "unknown"
        assert body["backup"]["last_backup_at"] is None
        assert body["backup"]["last_write_at"] is not None

        # Never expose secrets or container filesystem paths
        for forbidden in (
            str(data_dir),
            "test-ak-secret-1234",
            "super-secret-s3-key-value",
            "backup-ak-9999",
            "backup-sk-secret",
        ):
            assert forbidden not in raw_text

        # PATCH /api/storage/name works for any authenticated user (token + passkey)
        assert client.patch(
            "/api/storage/name", headers=tok_headers, json={"name": "   "}
        ).status_code == 400
        assert client.patch(
            "/api/storage/name", headers=tok_headers, json={"name": "x" * 81}
        ).status_code == 400

        rename_r = client.patch(
            "/api/storage/name", headers=tok_headers, json={"name": "  Studio Cloud  "}
        )
        assert rename_r.status_code == 200
        assert rename_r.json() == {"library_name": "Studio Cloud"}
        assert client.get("/api/storage", headers=tok_headers).json()["library_name"] == "Studio Cloud"

        # POST /api/storage/test: token rejected with 403 passkey_required
        t_tok = client.post("/api/storage/test", headers=tok_headers)
        assert t_tok.status_code == 403
        assert t_tok.json() == {"detail": "passkey_required"}

        # Passkey with custom request body -> 400
        client.cookies.set("__Host-imagen", pk_tok)
        t_body = client.post(
            "/api/storage/test",
            headers=pk_headers,
            json={"endpoint": "https://evil.example", "access_key_id": "x"},
        )
        assert t_body.status_code == 400

        # Empty body succeeds (6 times in 1 minute); 7th hits 429 rate_limited
        for _ in range(6):
            ok_probe = client.post("/api/storage/test", headers=pk_headers)
            assert ok_probe.status_code == 200
            probe_data = ok_probe.json()
            assert probe_data["ok"] is True
            assert isinstance(probe_data["latency_ms"], int)
        # Ensure _check/ object was cleaned up from bucket
        import boto3

        s3_client = boto3.client(
            "s3",
            endpoint_url=moto_endpoint,
            region_name="auto",
            aws_access_key_id="test-ak-secret-1234",
            aws_secret_access_key="super-secret-s3-key-value",
        )
        listed = s3_client.list_objects_v2(Bucket=bucket, Prefix="_check/")
        assert listed.get("KeyCount", 0) == 0

        rate_limited = client.post("/api/storage/test", headers=pk_headers)
        assert rate_limited.status_code == 429

        # Reset rate limit window and verify BlobUnavailable -> 503 storage_unavailable
        import app.routes.storage as storage_route
        from app.blobstore import BlobUnavailable, get_blob_store

        storage_route._test_attempts.clear()

        def _broken_put(*_args, **_kwargs):
            raise BlobUnavailable("s3 down")

        monkeypatch.setattr(get_blob_store(), "put", _broken_put)
        fail_probe = client.post("/api/storage/test", headers=pk_headers)
        assert fail_probe.status_code == 503
        assert fail_probe.json() == {"detail": "storage_unavailable"}


def test_cloud_waiter_grant_then_cancel_race_does_not_leak_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    app, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    from app import providers
    from app.routes import generate as gen_route

    tok = "img_race_tok"
    _insert_token(db, tok)
    headers = {"Authorization": f"Bearer {tok}"}

    _set_cloud_capacity(monkeypatch, 2)

    async def scenario():
        gates = {
            "r1": asyncio.Event(),
            "r2": asyncio.Event(),
            "n1": asyncio.Event(),
            "n2": asyncio.Event(),
        }
        entered = {k: asyncio.Event() for k in gates}
        called: list[str] = []

        async def fake_generate(*, prompt, on_event=None, **_kwargs):
            cid = prompt.removeprefix("prompt-")
            called.append(cid)
            if on_event:
                on_event({"phase": "sent", "attempt": 1})
            entered[cid].set()
            await gates[cid].wait()
            return providers.GenResult(
                status="success",
                raw_finish="STOP",
                image_bytes=_make_png(),
                image_mime="image/png",
            )

        _enable_fake_gemini(monkeypatch, fake_generate)

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="https://imagen.example.com"
        ) as client:
            for cid in ("r1", "r2", "w1"):
                r = await client.post("/api/generate", headers=headers, json=_gen_body(cid))
                assert r.status_code == 202

            await asyncio.wait_for(entered["r1"].wait(), timeout=2.0)
            await asyncio.wait_for(entered["r2"].wait(), timeout=2.0)
            assert len(gen_route._cloud_waiters) == 1
            w1_waiter = gen_route._cloud_waiters[0]

            orig_release = gen_route._release_cloud_slot
            race_triggered = False

            def racing_release():
                nonlocal race_triggered
                orig_release()
                if not race_triggered:
                    race_triggered = True
                    # Simulate concurrent cancel landing after slot grant but before w1 resumes.
                    assert w1_waiter.granted is True
                    w1_waiter.cancelled = True
                    with gen_route._CANCEL_LOCK:
                        gen_route.CANCELLED["w1"] = time.monotonic()

            monkeypatch.setattr(gen_route, "_release_cloud_slot", racing_release)

            gates["r1"].set()
            w1_done = await _wait_results(client, ["w1"], headers, timeout=3.0)
            assert race_triggered is True
            assert w1_done["w1"]["status"] == "aborted"
            assert "w1" not in called

            gates["r2"].set()
            await _wait_results(client, ["r1", "r2"], headers, timeout=3.0)

            assert gen_route._cloud_running == 0
            assert len(gen_route._cloud_waiters) == 0
            lim_mid = (await client.get("/api/limits", headers=headers)).json()
            assert lim_mid["running"] == 0
            assert lim_mid["waiting"] == 0

            # Subsequent tasks must acquire both slots and run normally.
            for cid in ("n1", "n2"):
                r = await client.post("/api/generate", headers=headers, json=_gen_body(cid))
                assert r.status_code == 202

            await asyncio.wait_for(entered["n1"].wait(), timeout=2.0)
            await asyncio.wait_for(entered["n2"].wait(), timeout=2.0)
            gates["n1"].set()
            gates["n2"].set()

            done_next = await _wait_results(client, ["n1", "n2"], headers, timeout=3.0)
            assert done_next["n1"]["status"] == "success"
            assert done_next["n2"]["status"] == "success"
            assert gen_route._cloud_running == 0

    asyncio.run(scenario())


def test_cloud_generate_error_does_not_leak_raw_exception_or_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    moto_endpoint: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    app, db, _, _ = _setup_cloud_app(monkeypatch, tmp_path, moto_endpoint)
    from app import providers, storage

    tok = "img_err_leak_tok"
    _insert_token(db, tok)
    headers = {"Authorization": f"Bearer {tok}"}

    async def fake_ok(**_kwargs):
        return providers.GenResult(
            status="success",
            raw_finish="STOP",
            image_bytes=_make_png(),
            image_mime="image/png",
        )

    _enable_fake_gemini(monkeypatch, fake_ok)

    def broken_store_image(*_args, **_kwargs):
        raise OSError("/data/thumbs/secret.webp: disk full")

    monkeypatch.setattr(storage, "store_image", broken_store_image)

    with caplog.at_level("ERROR", logger="imagen.generate"):
        with TestClient(app, base_url="https://imagen.example.com") as client:
            r = client.post("/api/generate", headers=headers, json=_gen_body("leak-store"))
            assert r.status_code == 202
            since = -1
            res = None
            w_text = ""
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                w = client.get(
                    "/api/generate/wait",
                    headers=headers,
                    params={"ids": "leak-store", "since": since, "timeout": 0.5},
                )
                assert w.status_code == 200
                body = w.json()
                since = body["revision"]
                if "leak-store" in body["results"]:
                    res = body["results"]["leak-store"]
                    w_text = w.text
                    break
            assert res is not None
            assert res["status"] == "error"
            assert res["message"] == "Image generated but could not be stored."
            assert "/data" not in w_text
            assert "secret.webp" not in w_text
            assert "disk full" not in w_text

            hist = client.get("/api/generations", headers=headers)
            assert hist.status_code == 200
            assert "/data" not in hist.text
            assert "secret.webp" not in hist.text
            rows = hist.json()["generations"]
            assert rows[0]["error_message"] == "Image generated but could not be stored."

            # Also verify provider crash handler and non-detached streaming path hide raw paths.
            async def fake_boom(**_kwargs):
                raise RuntimeError("/data/private/cred.json unreadable")

            _enable_fake_gemini(monkeypatch, fake_boom)
            stream_r = client.post(
                "/api/generate",
                headers=headers,
                json=_gen_body("leak-crash", detach=False),
            )
            assert stream_r.status_code == 200
            assert "/data" not in stream_r.text
            assert "cred.json" not in stream_r.text
            stream_json = stream_r.json()
            assert stream_json["status"] == "error"
            assert stream_json["message"] == "Unexpected backend error."

    assert "OSError" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "/data" not in caplog.text
