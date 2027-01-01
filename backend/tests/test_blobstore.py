"""Contract and unit tests for blobstore, library identity, and /api/session."""
from __future__ import annotations

import hashlib
import io
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.blobstore import (  # noqa: E402
    BlobError,
    BlobNotFound,
    BlobReader,
    BlobStore,
    BlobUnavailable,
    InvalidBlobKey,
    LocalBlobStore,
    S3BlobStore,
    get_blob_store,
    set_blob_store,
    validate_blob_key,
)

VALID_SHA_A = "a" * 64
VALID_SHA_B = "b" * 64
VALID_IMAGE_KEY = f"images/{VALID_SHA_A}.png"
VALID_IMAGE_KEY_JPG = f"images/{VALID_SHA_B}.jpg"
VALID_CHECK_KEY = "_check/0123456789abcdef"

INVALID_KEYS = [
    "",
    "   ",
    "../images/" + VALID_SHA_A + ".png",
    "images/../" + VALID_SHA_A + ".png",
    "/images/" + VALID_SHA_A + ".png",
    "thumbs/" + VALID_SHA_A + ".webp",
    "images/" + ("A" * 64) + ".png",
    "images/" + ("a" * 63) + ".png",
    "images/" + ("a" * 65) + ".png",
    "images/" + VALID_SHA_A + ".jpeg",
    "images/" + VALID_SHA_A + ".svg",
    "images/" + VALID_SHA_A + ".png\n",
    "images/" + VALID_SHA_A + ".png ",
    "_check/",
    "_check/" + ("a" * 65),
    "_check/ABCDEF",
    "_check/hello_world",
    "images/not-hex.png",
]


@pytest.fixture(scope="module", autouse=True)
def _isolate_sys_modules():
    """Remove app/boto3 modules imported during this module so test_smoke stays isolated."""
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


@pytest.fixture(params=["local", "s3"])
def blob_store(request, tmp_path: Path, moto_endpoint: str) -> BlobStore:
    if request.param == "local":
        return LocalBlobStore(tmp_path / "blobs")

    import boto3

    bucket = f"imagen-test-{uuid.uuid4().hex[:12]}"
    access_key = "test-access-key-123"
    secret_key = "test-secret-key-456"
    client = boto3.client(
        "s3",
        endpoint_url=moto_endpoint,
        region_name="us-east-1",
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
    )
    client.create_bucket(Bucket=bucket)
    return S3BlobStore(
        endpoint=moto_endpoint,
        region="us-east-1",
        bucket=bucket,
        access_key_id=access_key,
        secret_access_key=secret_key,
        path_style=True,
    )


def _configure_isolated_db(monkeypatch: pytest.MonkeyPatch, data_dir: Path):
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    from app import db

    monkeypatch.setattr(db, "DATA_DIR", data_dir)
    monkeypatch.setattr(db, "IMAGES_DIR", data_dir / "images")
    monkeypatch.setattr(db, "THUMBS_DIR", data_dir / "thumbs")
    monkeypatch.setattr(db, "DB_PATH", data_dir / "app.db")
    return db


# --- Shared contract tests (LocalBlobStore & S3BlobStore) --------------------


def test_put_bytes_open_read_and_exists(blob_store: BlobStore) -> None:
    payload = b"\x89PNG\r\n\x1a\nfake-png-payload"
    assert blob_store.exists(VALID_IMAGE_KEY) is False

    blob_store.put(VALID_IMAGE_KEY, payload, len(payload), "image/png")
    assert blob_store.exists(VALID_IMAGE_KEY) is True

    with blob_store.open(VALID_IMAGE_KEY) as reader:
        assert isinstance(reader, BlobReader)
        assert reader.size == len(payload)
        assert reader.read() == payload


def test_put_binary_io_and_check_key(blob_store: BlobStore) -> None:
    payload = b"probe-data-12345"
    stream = io.BytesIO(payload)
    blob_store.put(VALID_CHECK_KEY, stream, len(payload), "application/octet-stream")
    assert blob_store.exists(VALID_CHECK_KEY) is True

    with blob_store.open(VALID_CHECK_KEY) as reader:
        assert reader.size == len(payload)
        assert reader.read() == payload


def test_put_overwrite_replaces_content_and_size(blob_store: BlobStore) -> None:
    blob_store.put(VALID_IMAGE_KEY_JPG, b"first-version", 13, "image/jpeg")
    blob_store.put(VALID_IMAGE_KEY_JPG, b"second", 6, "image/jpeg")

    with blob_store.open(VALID_IMAGE_KEY_JPG) as reader:
        assert reader.size == 6
        assert reader.read() == b"second"


def test_delete_existing_and_missing_idempotent(blob_store: BlobStore) -> None:
    payload = b"to-be-deleted"
    blob_store.put(VALID_IMAGE_KEY, payload, len(payload), "image/png")
    assert blob_store.exists(VALID_IMAGE_KEY) is True

    blob_store.delete(VALID_IMAGE_KEY)
    assert blob_store.exists(VALID_IMAGE_KEY) is False
    with pytest.raises(BlobNotFound):
        blob_store.open(VALID_IMAGE_KEY)

    # Deleting a missing key must succeed without raising.
    blob_store.delete(VALID_IMAGE_KEY)


def test_open_missing_raises_blob_not_found(blob_store: BlobStore) -> None:
    missing = f"images/{'f' * 64}.webp"
    assert blob_store.exists(missing) is False
    with pytest.raises(BlobNotFound) as exc_info:
        blob_store.open(missing)
    assert isinstance(exc_info.value, BlobError)


def test_large_file_streaming_iter_chunks(blob_store: BlobStore) -> None:
    # > 1 MB payload streamed in small chunks
    payload = (b"0123456789abcdef" * 80000) + b"tail"
    assert len(payload) > 1_000_000

    blob_store.put(VALID_IMAGE_KEY, io.BytesIO(payload), len(payload), "image/png")
    with blob_store.open(VALID_IMAGE_KEY) as reader:
        assert reader.size == len(payload)
        chunks = list(reader.iter_chunks(chunk_size=16384))
        assert len(chunks) > 1
        assert all(len(c) <= 16384 for c in chunks)
        assert b"".join(chunks) == payload


@pytest.mark.parametrize("bad_key", INVALID_KEYS)
def test_invalid_keys_rejected(blob_store: BlobStore, bad_key: str) -> None:
    with pytest.raises(InvalidBlobKey):
        validate_blob_key(bad_key)
    with pytest.raises(InvalidBlobKey):
        blob_store.put(bad_key, b"x", 1, "image/png")
    with pytest.raises(InvalidBlobKey):
        blob_store.open(bad_key)
    with pytest.raises(InvalidBlobKey):
        blob_store.exists(bad_key)
    with pytest.raises(InvalidBlobKey):
        blob_store.delete(bad_key)


# --- LocalBlobStore-specific behavior --------------------------------------


def test_local_blob_store_leaves_no_temp_files(tmp_path: Path) -> None:
    store = LocalBlobStore(tmp_path)
    store.put(VALID_IMAGE_KEY, b"abc", 3, "image/png")
    files = list((tmp_path / "images").iterdir())
    assert [f.name for f in files] == [f"{VALID_SHA_A}.png"]


def test_get_and_set_blob_store_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = _configure_isolated_db(monkeypatch, tmp_path)
    set_blob_store(None)
    default_store = get_blob_store()
    assert isinstance(default_store, LocalBlobStore)
    assert default_store.root == db.DATA_DIR

    custom = LocalBlobStore(tmp_path / "custom")
    set_blob_store(custom)
    assert get_blob_store() is custom

    set_blob_store(None)
    reset_store = get_blob_store()
    assert isinstance(reset_store, LocalBlobStore)
    assert reset_store.root == db.DATA_DIR


# --- S3BlobStore error translation, config & secret sanitization -----------


def test_s3_config_settings(moto_endpoint: str) -> None:
    store = S3BlobStore(
        endpoint=moto_endpoint,
        region="auto",
        bucket="imagen-media",
        access_key_id="AKIAEXAMPLEKEY",
        secret_access_key="SECRETEXAMPLEKEY",
        path_style=False,
        connect_timeout=7.5,
        read_timeout=42.0,
    )
    cfg = store._client.meta.config
    assert cfg.connect_timeout == 7.5
    assert cfg.read_timeout == 42.0
    assert cfg.retries == {"total_max_attempts": 4, "mode": "standard"}
    assert cfg.max_pool_connections == 10
    assert cfg.s3 == {"addressing_style": "auto"}
    assert cfg.request_checksum_calculation == "when_required"
    assert cfg.response_checksum_validation == "when_required"


def test_s3_unreachable_endpoint_raises_unavailable_without_leaking_secrets() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]

    access_key = "AKIA-SECRET-ACCESS-ID-999"
    secret_key = "super-secret-s3-key-value-999"
    store = S3BlobStore(
        endpoint=f"http://127.0.0.1:{closed_port}",
        region="auto",
        bucket="imagen-media",
        access_key_id=access_key,
        secret_access_key=secret_key,
        connect_timeout=0.3,
        read_timeout=0.3,
    )

    for action in (
        lambda: store.put(VALID_IMAGE_KEY, b"data", 4, "image/png"),
        lambda: store.open(VALID_IMAGE_KEY),
        lambda: store.exists(VALID_IMAGE_KEY),
        lambda: store.delete(VALID_IMAGE_KEY),
    ):
        with pytest.raises(BlobUnavailable) as exc_info:
            action()
        msg = str(exc_info.value)
        assert access_key not in msg
        assert secret_key not in msg


def test_s3_timeout_and_500_sanitize_secrets() -> None:
    access_key = "AKIA-LEAK-CHECK-123"
    secret_key = "SECRET-LEAK-CHECK-456"

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if "slow" in self.path or True:
                if self.headers.get("X-Mode") == "500":
                    self.send_response(500)
                    self.end_headers()
                    return
                time.sleep(0.5)
                self.send_response(500)
                self.end_headers()

        def do_PUT(self):  # noqa: N802
            body = (
                f"<Error><Code>InternalError</Code>"
                f"<Message>echo {access_key} {secret_key}</Message></Error>"
            ).encode()
            self.send_response(500)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            return

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        endpoint = f"http://127.0.0.1:{srv.server_port}"
        store = S3BlobStore(
            endpoint=endpoint,
            region="auto",
            bucket="imagen-media",
            access_key_id=access_key,
            secret_access_key=secret_key,
            connect_timeout=0.5,
            read_timeout=0.15,
        )
        with pytest.raises(BlobUnavailable) as put_exc:
            store.put(VALID_IMAGE_KEY, b"abc", 3, "image/png")
        assert access_key not in str(put_exc.value)
        assert secret_key not in str(put_exc.value)

        with pytest.raises(BlobUnavailable) as open_exc:
            store.open(VALID_IMAGE_KEY)
        assert access_key not in str(open_exc.value)
        assert secret_key not in str(open_exc.value)
    finally:
        srv.shutdown()
        srv.server_close()


# --- Lazy import check in fresh subprocess ---------------------------------


def test_local_mode_imports_do_not_load_boto3(tmp_path: Path) -> None:
    env = os.environ.copy()
    env["IMAGEN_DATA_DIR"] = str(tmp_path)
    env.pop("IMAGEN_MODE", None)
    code = (
        "import sys; "
        "import app.blobstore; "
        "import app.db; "
        "import app.main; "
        "app.db.init_storage(); "
        "assert 'boto3' not in sys.modules, 'boto3 imported'; "
        "assert 'botocore' not in sys.modules, 'botocore imported'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "OK"


# --- db.py library_id / library_name / library_key tests -------------------


def test_library_id_persistence_and_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lib_dir = tmp_path / "studio-lib"
    db = _configure_isolated_db(monkeypatch, lib_dir)
    db.init_storage()

    first_id = db.get_library_id()
    parsed = uuid.UUID(first_id)
    assert parsed.version == 4

    # Re-initializing storage must preserve the existing library_id.
    db.init_storage()
    assert db.get_library_id() == first_id

    # Default name comes from DATA_DIR.name.
    assert db.get_library_name() == "studio-lib"

    # Fallback when DATA_DIR.name is empty (e.g. root path).
    monkeypatch.setattr(db, "DATA_DIR", Path("/"))
    assert db.get_library_name() == "Imagen"
    monkeypatch.setattr(db, "DATA_DIR", lib_dir)

    assert db.set_library_name("  Studio Cloud  ") == "Studio Cloud"
    assert db.get_library_name() == "Studio Cloud"

    with pytest.raises(ValueError):
        db.set_library_name("   ")


def test_library_key_local_vs_cloud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lib_dir = tmp_path / "my-lib"
    db = _configure_isolated_db(monkeypatch, lib_dir)
    db.init_storage()

    monkeypatch.delenv("IMAGEN_MODE", raising=False)
    expected_local = hashlib.sha256(str(lib_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    assert db.library_key() == expected_local

    monkeypatch.setenv("IMAGEN_MODE", "cloud")
    expected_cloud = hashlib.sha256(db.get_library_id().encode("utf-8")).hexdigest()[:16]
    assert db.library_key() == expected_cloud
    assert expected_cloud != expected_local


# --- GET /api/session shape tests ------------------------------------------


def test_session_response_shape_local_and_lan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_dir = tmp_path / "session-lib"
    db = _configure_isolated_db(monkeypatch, lib_dir)
    db.init_storage()
    db.set_library_name("Local Studio")

    from app import remote
    from app.api_version import API_VERSION
    from app.main import DIST, app
    from app.routes import remote as remote_routes

    # Confirm DIST is present in this test (or at least never shadows /api/session).
    monkeypatch.delenv("IMAGEN_LIBRARY_MODE", raising=False)
    monkeypatch.delenv("IMAGEN_ACCESS_CODE", raising=False)
    base_url = f"http://127.0.0.1:{remote.loopback_port()}"

    # 1. Plain non-desktop local/Docker mode: /api/session is mounted (not shadowed by SPA),
    # and capabilities are empty.
    with TestClient(app, base_url=base_url) as client:
        resp = client.get("/api/session")
    assert resp.status_code == 200
    assert resp.json() == {
        "remote": False,
        "host_name": None,
        "device": None,
        "role": "owner",
        "library_key": db.library_key(),
        "kind": "local",
        "api_version": API_VERSION,
        "library_name": "Local Studio",
        "public_url": None,
        "capabilities": [],
        "auth": None,
    }
    if DIST.exists():
        # Sanity check that SPA catch-all did not intercept /api/session.
        assert resp.headers["content-type"].startswith("application/json")

    # 2. Local desktop owner mode: capabilities include desktop actions.
    monkeypatch.setattr(remote, "is_desktop", lambda: True)
    with TestClient(app, base_url=base_url) as client:
        desktop_resp = client.get("/api/session")
    assert desktop_resp.status_code == 200
    desktop_data = desktop_resp.json()
    assert desktop_data == {
        "remote": False,
        "host_name": None,
        "device": None,
        "role": "owner",
        "library_key": db.library_key(),
        "kind": "local",
        "api_version": API_VERSION,
        "library_name": "Local Studio",
        "public_url": None,
        "capabilities": ["reveal_path", "open_library", "lan_access", "upload_to_cloud"],
        "auth": None,
    }

    # 3. LAN view (calling route handler with a LAN-marked Request scope).
    from starlette.requests import Request

    monkeypatch.setattr(remote, "host_name", lambda: "MacBook")
    monkeypatch.setattr(remote, "session_role", lambda sid: "member")
    monkeypatch.setattr(remote, "find_session_by_id", lambda sid: None)
    lan_scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/session",
        "headers": [],
        "state": {"remote": True, "remote_session": None},
    }
    lan_data = remote_routes.session(Request(lan_scope))
    assert lan_data == {
        "remote": True,
        "host_name": "MacBook",
        "device": None,
        "role": "member",
        "library_key": db.library_key(),
        "kind": "local",
        "api_version": API_VERSION,
        "library_name": "Local Studio",
        "public_url": None,
        "capabilities": [],
        "auth": None,
    }
