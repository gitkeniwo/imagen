"""Tests for P5-A cloud gateway, cloud library manifest, secrets preservation, and media cache."""
from __future__ import annotations

import hashlib
import http.server
import importlib
import json
import logging
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


@pytest.fixture(scope="module", autouse=True)
def _isolate_sys_modules():
    """Keep app imports isolated from sibling test modules."""
    pre_existing = set(sys.modules.keys())
    yield
    if "app.remote" in sys.modules:
        sys.modules["app.remote"]._cfg = None
    if "app.gateway.proxy" in sys.modules:
        sys.modules["app.gateway.proxy"].set_test_transport(None)
    if "app.gateway.cache" in sys.modules:
        sys.modules["app.gateway.cache"]._cache_instance = None
    app_pkg = sys.modules.get("app")
    for name in list(sys.modules.keys()):
        if name in pre_existing:
            continue
        if name == "app" or name.startswith("app."):
            sys.modules.pop(name, None)
            if app_pkg is not None and name.startswith("app."):
                attr = name.split(".", 1)[1]
                if "." not in attr and hasattr(app_pkg, attr):
                    delattr(app_pkg, attr)


from app.api_version import API_VERSION  # noqa: E402


# --- helpers ----------------------------------------------------------------


def _make_synthetic_dist(root: Path) -> Path:
    dist = root / "dist"
    (dist / "assets").mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text(
        "<html><body>Local Bundled Frontend</body></html>", encoding="utf-8"
    )
    (dist / "assets" / "app.js").write_text("console.log('bundled');", encoding="utf-8")
    return dist


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeCloudState:
    def __init__(
        self,
        *,
        library_id: str,
        library_name: str,
        expected_token: str,
        api_version: int | str | None = API_VERSION,
    ) -> None:
        self.library_id = library_id
        self.library_name = library_name
        self.expected_token = expected_token
        self.api_version = api_version
        self.requests: list[dict] = []
        self.images: dict[tuple[int, str], dict] = {}
        self.next_response_override: dict | None = None
        self.redirect_target: str | None = None
        self.set_cookie_header: str | None = None
        self.session_capabilities = ["manage_access", "edit_limits"]
        self.library_stats = {"images": 12, "bytes": 4096, "history": 5}


class _FakeCloudServer:
    """Thread-backed local HTTP server simulating a cloud Imagen instance."""

    def __init__(self, state: _FakeCloudState) -> None:
        self.state = state
        self._server = self._build_server()
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def _build_server(self) -> http.server.ThreadingHTTPServer:
        state = self.state

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):  # noqa: A002
                return

            def _send(
                self,
                code: int,
                body: bytes,
                *,
                content_type: str = "application/json",
                headers: dict[str, str] | None = None,
                include_lib: bool = True,
                omit_api_header: bool = False,
            ) -> None:
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                if not omit_api_header and state.api_version is not None:
                    self.send_header("X-Imagen-Api", str(state.api_version))
                if include_lib:
                    self.send_header("X-Imagen-Library", state.library_id)
                if state.set_cookie_header:
                    self.send_header("Set-Cookie", state.set_cookie_header)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _handle(self) -> None:
                parsed = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or "0")
                raw_body = self.rfile.read(length) if length > 0 else b""
                rec = {
                    "method": self.command,
                    "path": parsed.path,
                    "query": parsed.query,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": raw_body,
                }
                state.requests.append(rec)

                if state.next_response_override is not None:
                    ov = state.next_response_override
                    state.next_response_override = None
                    if ov.get("truncate"):
                        self.send_response(200)
                        self.send_header("Content-Type", "image/png")
                        self.send_header("Content-Length", "1000")
                        self.send_header("X-Imagen-Api", str(state.api_version))
                        self.send_header("X-Imagen-Library", state.library_id)
                        self.end_headers()
                        self.wfile.write(b"partial-bytes")
                        self.wfile.flush()
                        self.close_connection = True
                        return
                    self._send(
                        ov.get("status", 200),
                        ov.get("body", b"{}"),
                        content_type=ov.get("content_type", "application/json"),
                        headers=ov.get("headers"),
                        include_lib=ov.get("include_lib", True),
                        omit_api_header=ov.get("omit_api_header", False),
                    )
                    return

                if state.redirect_target:
                    self.send_response(302)
                    self.send_header("Location", state.redirect_target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                auth = self.headers.get("Authorization") or ""
                if auth != f"Bearer {state.expected_token}":
                    self._send(
                        401,
                        json.dumps({"detail": "auth_required"}).encode("utf-8"),
                        include_lib=False,
                    )
                    return

                if parsed.path == "/api/session":
                    payload = {
                        "kind": "cloud",
                        "api_version": state.api_version,
                        "library_id": state.library_id,
                        "library_name": state.library_name,
                        "public_url": f"http://127.0.0.1:{self.server.server_address[1]}",
                        "capabilities": list(state.session_capabilities),
                        "auth": {"type": "token", "id": "tok1", "name": "Mac"},
                    }
                    self._send(200, json.dumps(payload).encode("utf-8"))
                    return

                if parsed.path == "/api/settings/library":
                    payload = {
                        "path": "",
                        "name": state.library_name,
                        "desktop": False,
                        "images": state.library_stats["images"],
                        "bytes": state.library_stats["bytes"],
                        "history": state.library_stats["history"],
                        "key": hashlib.sha256(state.library_id.encode()).hexdigest()[:16],
                        "recent": [],
                    }
                    self._send(200, json.dumps(payload).encode("utf-8"))
                    return

                if parsed.path.startswith("/api/images/") and parsed.path.endswith(("/file", "/thumb")):
                    parts = parsed.path.strip("/").split("/")
                    img_id = int(parts[2])
                    kind = parts[3]
                    entry = state.images.get((img_id, kind))
                    if entry is None:
                        self._send(404, b'{"detail":"Image not found"}')
                        return
                    extra_headers = {"ETag": entry.get("etag", f'"{entry["sha"]}"')}
                    if entry.get("disposition"):
                        extra_headers["Content-Disposition"] = entry["disposition"]
                    self._send(
                        200,
                        entry["bytes"],
                        content_type=entry["mime"],
                        headers=extra_headers,
                    )
                    return

                if parsed.path == "/api/generate" and self.command == "POST":
                    self._send(200, b' {"id": 99, "status": "success"}')
                    return

                if parsed.path.startswith("/api/"):
                    payload = {
                        "ok": True,
                        "method": self.command,
                        "path": parsed.path,
                        "query": parse_qs(parsed.query),
                    }
                    self._send(200, json.dumps(payload).encode("utf-8"))
                    return

                self._send(200, b"<html><body>Upstream HTML</body></html>", content_type="text/html")

            def do_GET(self):  # noqa: N802
                self._handle()

            def do_POST(self):  # noqa: N802
                self._handle()

            def do_PUT(self):  # noqa: N802
                self._handle()

            def do_PATCH(self):  # noqa: N802
                self._handle()

            def do_DELETE(self):  # noqa: N802
                self._handle()

            def do_HEAD(self):  # noqa: N802
                self._handle()

        return http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def start(self) -> "_FakeCloudServer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=3)


def _setup_gateway_env(
    monkeypatch,
    tmp_path: Path,
    *,
    port: int,
    cloud_id: str | None = None,
    dist: Path | None = None,
) -> dict[str, Path]:
    cloud_path = tmp_path / "cloud.json"
    secrets_path = tmp_path / "secrets.json"
    cache_dir = tmp_path / "cache"
    ui_path = tmp_path / "ui.json"
    monkeypatch.setenv("IMAGEN_LIBRARY_MODE", "cloud")
    monkeypatch.setenv("IMAGEN_PORT", str(port))
    monkeypatch.setenv("IMAGEN_CLOUD_PATH", str(cloud_path))
    monkeypatch.setenv("IMAGEN_SECRETS_PATH", str(secrets_path))
    monkeypatch.setenv("IMAGEN_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("IMAGEN_UI_PATH", str(ui_path))
    monkeypatch.setenv("IMAGEN_GATEWAY_ALLOW_HTTP", "1")
    monkeypatch.setenv("IMAGEN_INSTANCE_TOKEN", "inst-tok-test")
    monkeypatch.delenv("IMAGEN_MODE", raising=False)
    monkeypatch.delenv("IMAGEN_DATA_DIR", raising=False)
    if cloud_id:
        monkeypatch.setenv("IMAGEN_CLOUD_ID", cloud_id)
    else:
        monkeypatch.delenv("IMAGEN_CLOUD_ID", raising=False)
    if dist is not None:
        monkeypatch.setenv("IMAGEN_FRONTEND_DIST", str(dist))
    return {
        "cloud_path": cloud_path,
        "secrets_path": secrets_path,
        "cache_dir": cache_dir,
        "ui_path": ui_path,
    }


def _reload_gateway():
    from app.gateway import cache as cache_mod
    from app.gateway import main as gw_main
    from app.gateway import proxy as gw_proxy

    gw_proxy.set_test_transport(None)
    cache_mod._cache_instance = None
    return importlib.reload(gw_main)


# --- 1. Subprocess isolation (NEVER imports app.db) -------------------------


def test_gateway_never_imports_app_db(tmp_path: Path):
    """Importing app.gateway.main in a clean subprocess never loads app.db."""
    env = {
        **os.environ,
        "IMAGEN_LIBRARY_MODE": "cloud",
        "IMAGEN_CLOUD_PATH": str(tmp_path / "cloud.json"),
        "IMAGEN_SECRETS_PATH": str(tmp_path / "secrets.json"),
        "IMAGEN_CACHE_DIR": str(tmp_path / "cache"),
        "IMAGEN_FRONTEND_DIST": str(_make_synthetic_dist(tmp_path)),
    }
    env.pop("IMAGEN_DATA_DIR", None)
    env.pop("IMAGEN_MODE", None)

    code = (
        "import sys, app.gateway.main; "
        "loaded = sorted(m for m in sys.modules if m.startswith('app.')); "
        "assert 'app.db' not in sys.modules, f'app.db imported: {loaded}'; "
        "print('LOADED:' + ','.join(loaded))"
    )
    res = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res.returncode == 0, res.stderr
    assert "LOADED:" in res.stdout
    assert "app.db" not in res.stdout


def test_desktop_entry_cloud_mode_starts_without_data_dir_or_app_db(tmp_path: Path):
    """python -m app.desktop in cloud mode serves /api/health without IMAGEN_DATA_DIR or app.db."""
    port = _free_port()
    env = {
        **os.environ,
        "IMAGEN_LIBRARY_MODE": "cloud",
        "IMAGEN_PORT": str(port),
        "IMAGEN_CLOUD_PATH": str(tmp_path / "cloud.json"),
        "IMAGEN_SECRETS_PATH": str(tmp_path / "secrets.json"),
        "IMAGEN_CACHE_DIR": str(tmp_path / "cache"),
        "IMAGEN_INSTANCE_TOKEN": "gw-subproc-token",
        "IMAGEN_FRONTEND_DIST": str(_make_synthetic_dist(tmp_path)),
    }
    env.pop("IMAGEN_DATA_DIR", None)
    env.pop("IMAGEN_MODE", None)

    # Probe sys.modules after uvicorn initializes app.gateway.main via a small wrapper.
    wrapper = (
        "import sys, threading, time, urllib.request, json; "
        "from app import desktop; "
        "t = threading.Thread(target=desktop.main, daemon=True); "
        "t.start(); "
        "deadline = time.time() + 10; "
        "body = None\n"
        "while time.time() < deadline:\n"
        "    try:\n"
        f"        with urllib.request.urlopen('http://127.0.0.1:{port}/api/health', timeout=1) as r:\n"
        "            body = json.loads(r.read().decode()); break\n"
        "    except Exception:\n"
        "        time.sleep(0.1)\n"
        "assert body == {'ok': True, 'app': 'imagen', 'token': 'gw-subproc-token'}, body; "
        "assert 'app.db' not in sys.modules, 'app.db was imported in desktop cloud mode!'; "
        "assert not any(tmp for tmp in [__import__('pathlib').Path(sys.argv[1])] if (tmp / 'app.db').exists()); "
        "print('DESKTOP_CLOUD_OK')"
    )
    res = subprocess.run(
        [sys.executable, "-c", wrapper, str(tmp_path)],
        cwd=str(BACKEND_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert res.returncode == 0, res.stderr
    assert "DESKTOP_CLOUD_OK" in res.stdout


# --- 2. Cloud manifest, connection check, secrets preservation --------------


def test_url_validation_requires_https_outside_dev_loopback(monkeypatch):
    from app import cloud_libraries

    monkeypatch.delenv("IMAGEN_GATEWAY_ALLOW_HTTP", raising=False)
    assert cloud_libraries.normalize_cloud_url("https://Imagen.Example.com/") == "https://imagen.example.com"
    with pytest.raises(cloud_libraries.InvalidCloudUrl):
        cloud_libraries.normalize_cloud_url("http://127.0.0.1:8000")
    with pytest.raises(cloud_libraries.InvalidCloudUrl):
        cloud_libraries.normalize_cloud_url("http://imagen.example.com")
    with pytest.raises(cloud_libraries.InvalidCloudUrl):
        cloud_libraries.normalize_cloud_url("https://imagen.example.com/subpath")
    with pytest.raises(cloud_libraries.InvalidCloudUrl):
        cloud_libraries.normalize_cloud_url("https://user:pass@imagen.example.com")

    # Even with IMAGEN_GATEWAY_ALLOW_HTTP=1, non-loopback http:// is rejected.
    monkeypatch.setenv("IMAGEN_GATEWAY_ALLOW_HTTP", "1")
    assert cloud_libraries.normalize_cloud_url("http://127.0.0.1:47905/") == "http://127.0.0.1:47905"
    with pytest.raises(cloud_libraries.InvalidCloudUrl):
        cloud_libraries.normalize_cloud_url("http://imagen.example.com")


def test_check_cloud_connection_all_statuses_and_does_not_save(monkeypatch, tmp_path: Path):
    from app import cloud_libraries

    cloud_path = tmp_path / "cloud.json"
    secrets_path = tmp_path / "secrets.json"
    monkeypatch.setenv("IMAGEN_CLOUD_PATH", str(cloud_path))
    monkeypatch.setenv("IMAGEN_SECRETS_PATH", str(secrets_path))
    monkeypatch.setenv("IMAGEN_GATEWAY_ALLOW_HTTP", "1")

    lib_id = str(uuid.uuid4())
    state = _FakeCloudState(library_id=lib_id, library_name="Studio Cloud", expected_token="tok-good-secret")
    srv = _FakeCloudServer(state).start()
    try:
        # 1. ok
        res = cloud_libraries.check_cloud_connection(srv.url, "tok-good-secret")
        assert res == {
            "status": "ok",
            "library_id": lib_id,
            "library_name": "Studio Cloud",
            "api_version": API_VERSION,
            "server_api_version": API_VERSION,
        }
        assert not cloud_path.exists()
        assert not secrets_path.exists()

        # 2. unauthorized
        res = cloud_libraries.check_cloud_connection(srv.url, "tok-wrong")
        assert res["status"] == "unauthorized"

        # 3. app_too_old
        state.api_version = API_VERSION + 1
        res = cloud_libraries.check_cloud_connection(srv.url, "tok-good-secret")
        assert res["status"] == "app_too_old"
        assert res["server_api_version"] == API_VERSION + 1

        # 4. server_too_old
        if API_VERSION > 0:
            state.api_version = API_VERSION - 1
            res = cloud_libraries.check_cloud_connection(srv.url, "tok-good-secret")
            assert res["status"] == "server_too_old"
        state.api_version = API_VERSION

        # 5. not_imagen (HTML / redirect / missing header)
        state.next_response_override = {
            "status": 200,
            "body": b"<html>not imagen</html>",
            "content_type": "text/html",
            "omit_api_header": True,
            "include_lib": False,
        }
        res = cloud_libraries.check_cloud_connection(srv.url, "tok-good-secret")
        assert res["status"] == "not_imagen"

        state.redirect_target = "https://evil.example.com/steal"
        res = cloud_libraries.check_cloud_connection(srv.url, "tok-good-secret")
        assert res["status"] == "not_imagen"
        state.redirect_target = None
    finally:
        srv.stop()

    # 6. unreachable (server stopped)
    res = cloud_libraries.check_cloud_connection(srv.url, "tok-good-secret")
    assert res["status"] == "unreachable"
    assert not cloud_path.exists()
    assert not secrets_path.exists()


def test_secrets_preservation_across_cloud_tokens_and_gemini_key(monkeypatch, tmp_path: Path):
    from app import cloud_libraries, provider_config

    secrets_path = tmp_path / "secrets.json"
    cloud_path = tmp_path / "cloud.json"
    monkeypatch.setenv("IMAGEN_SECRETS_PATH", str(secrets_path))
    monkeypatch.setenv("IMAGEN_CLOUD_PATH", str(cloud_path))
    monkeypatch.setenv("IMAGEN_GATEWAY_ALLOW_HTTP", "1")
    monkeypatch.delenv("IMAGEN_MODE", raising=False)
    monkeypatch.delenv("IMAGEN_ACCESS_CODE", raising=False)
    monkeypatch.delenv("IMAGEN_GEMINI_API_KEY", raising=False)

    # Start with an existing Gemini API key in secrets.json.
    provider_config.set_gemini_key("AIza-existing-gemini-key")
    assert stat.S_IMODE(secrets_path.stat().st_mode) == 0o600

    lib_id = str(uuid.uuid4())
    state = _FakeCloudState(library_id=lib_id, library_name="Studio", expected_token="img_secret_1")
    srv = _FakeCloudServer(state).start()
    try:
        entry, _ = cloud_libraries.upsert_library(srv.url, "img_secret_1")
        assert entry["id"] == lib_id
        assert stat.S_IMODE(cloud_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(secrets_path.stat().st_mode) == 0o600

        # Existing Gemini key is untouched!
        assert provider_config.gemini_key() == ("AIza-existing-gemini-key", "saved")
        raw_secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
        assert raw_secrets["gemini_api_key"] == "AIza-existing-gemini-key"
        assert raw_secrets["cloud_tokens"][lib_id] == "img_secret_1"

        # Updating Gemini key preserves cloud tokens!
        provider_config.set_gemini_key("AIza-updated-gemini-key")
        assert cloud_libraries.get_token(lib_id) == "img_secret_1"

        # Replacing cloud token preserves Gemini key!
        state.expected_token = "img_secret_2"
        cloud_libraries.update_token(lib_id, "img_secret_2")
        assert provider_config.gemini_key() == ("AIza-updated-gemini-key", "saved")
        assert cloud_libraries.get_token(lib_id) == "img_secret_2"

        # Removing cloud library deletes token and cache dir, preserves Gemini key!
        cache_dir = tmp_path / "cache"
        (cache_dir / lib_id / "file").mkdir(parents=True)
        (cache_dir / lib_id / "file" / ("a" * 16)).write_bytes(b"cached")
        freed = cloud_libraries.remove_library(lib_id, cache_dir=cache_dir)
        assert freed >= 6
        assert not (cache_dir / lib_id).exists()
        assert cloud_libraries.get_token(lib_id) is None
        assert provider_config.gemini_key() == ("AIza-updated-gemini-key", "saved")
    finally:
        srv.stop()


# --- 3. Gateway whitelist, security headers, errors, retries, streaming -----


def test_gateway_unconnected_mode(monkeypatch, tmp_path: Path):
    port = _free_port()
    dist = _make_synthetic_dist(tmp_path)
    _setup_gateway_env(monkeypatch, tmp_path, port=port, cloud_id=None, dist=dist)
    gw = _reload_gateway()

    with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
        assert client.get("/api/health").json()["ok"] is True
        assert client.get("/api/remote/status").json()["state"] == "paused"
        sess = client.get("/api/session").json()
        assert sess["kind"] == "cloud"
        assert sess["library_id"] is None
        assert client.get("/api/cloud-libraries").json() == []
        assert client.get("/api/images").status_code == 404
        assert client.get("/api/auth/state").status_code == 404
        page = client.get("/connect")
        assert page.status_code == 200
        assert "Local Bundled Frontend" in page.text


def test_gateway_whitelist_security_and_error_mapping(monkeypatch, tmp_path: Path, caplog):
    from app import cloud_libraries

    caplog.set_level(logging.DEBUG)
    port = _free_port()
    dist = _make_synthetic_dist(tmp_path)
    lib_id = str(uuid.uuid4())
    secret_tok = "img_super_secret_token_value_999"
    _setup_gateway_env(monkeypatch, tmp_path, port=port, cloud_id=lib_id, dist=dist)

    state = _FakeCloudState(library_id=lib_id, library_name="Main Cloud", expected_token=secret_tok)
    state.set_cookie_header = "__Host-imagen=upstream-cookie; HttpOnly; Secure"
    srv = _FakeCloudServer(state).start()
    try:
        cloud_libraries.upsert_library(srv.url, secret_tok)
        gw = _reload_gateway()

        with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
            # 1. Bundled HTML served (never upstream HTML!)
            home = client.get("/")
            assert home.status_code == 200
            assert "Local Bundled Frontend" in home.text
            assert "Upstream HTML" not in home.text

            # 2. Strict whitelist: blocked paths return 404 and never reach upstream.
            before_reqs = len(state.requests)
            for blocked in (
                "/api/auth/access",
                "/api/auth/tokens",
                "/api/auth/state",
                "/api/transfer/begin",
                "/api/transfer/rebind",
                "/api/remote/config",
                "/api/settings/library/switch",
                "/api/images/../auth/access",
            ):
                assert client.get(blocked).status_code == 404, blocked
                assert client.post(blocked).status_code == 404, blocked
            for docs_path in ("/docs", "/redoc", "/openapi.json"):
                assert client.get(docs_path).status_code == 404, docs_path
            assert len(state.requests) == before_reqs

            # 3. Whitelisted routes proxy + strip Cookie/Origin/Authorization + strip Set-Cookie.
            for allowed in (
                "/api/images",
                "/api/generate/wait",
                "/api/generations",
                "/api/drafts",
                "/api/tags",
                "/api/series",
                "/api/stats",
                "/api/providers",
                "/api/storage",
                "/api/limits",
                "/api/settings/vertex",
            ):
                r = client.get(
                    allowed,
                    headers={
                        "Cookie": "session=local-leaked-cookie",
                        "Authorization": "Bearer wrong-client-auth",
                    },
                )
                assert r.status_code == 200, (allowed, r.text)
                assert "set-cookie" not in {k.lower() for k in r.headers.keys()}
                last = state.requests[-1]
                assert last["headers"]["authorization"] == f"Bearer {secret_tok}"
                assert "cookie" not in last["headers"]
                assert "origin" not in last["headers"]

            # The upload-source switch needs no new whitelist entry.
            assert client.put(
                "/api/storage/upload-source", json={"single_source": False}
            ).status_code == 200
            assert state.requests[-1]["headers"]["authorization"] == f"Bearer {secret_tok}"

            # 4. RemoteGate blocks foreign Origin and bad Host on gateway.
            assert client.post(
                "/api/drafts",
                headers={"Origin": "https://evil.example.com"},
            ).status_code == 403
            assert client.get(
                "/api/health",
                headers={"Host": "evil.example.com"},
            ).status_code == 403

            # 5. Session & settings/library & remote/status local rewriting.
            sess = client.get("/api/session").json()
            assert sess["kind"] == "cloud"
            assert sess["library_id"] == lib_id
            assert sess["library_key"] == hashlib.sha256(lib_id.encode()).hexdigest()[:16]
            assert "manage_access" not in sess["capabilities"]
            assert "edit_limits" not in sess["capabilities"]
            assert "switch_library" in sess["capabilities"]
            assert "local_cache" in sess["capabilities"]

            rs = client.get("/api/remote/status").json()
            assert rs["available"] is False
            assert rs["state"] == "paused"
            assert rs["cloud_url"] == srv.url

            lib_info = client.get("/api/settings/library").json()
            assert lib_info["path"] == ""
            assert lib_info["images"] == 12
            assert lib_info["history"] == 5

            # Token must NEVER appear in API responses or logs.
            assert secret_tok not in json.dumps(client.get("/api/cloud-libraries").json())
            assert secret_tok not in json.dumps(lib_info)
            assert secret_tok not in json.dumps(sess)

            # 6. Redirects NOT followed (302 -> 502).
            state.redirect_target = "https://other.example.com/nope"
            r_redir = client.get("/api/tags")
            assert r_redir.status_code == 502
            state.redirect_target = None

            # 7. Upstream 401 -> 502 cloud_token_invalid (NEVER 401!).
            state.expected_token = "rotated-elsewhere"
            r_401 = client.get("/api/tags")
            assert r_401.status_code == 502
            assert r_401.json()["detail"] == "cloud_token_invalid"
            state.expected_token = secret_tok

            # 8. X-Imagen-Api mismatch -> 409 cloud_version_mismatch.
            state.api_version = API_VERSION + 2
            r_ver = client.get("/api/tags")
            assert r_ver.status_code == 409
            assert r_ver.json()["detail"] == "cloud_version_mismatch"
            assert r_ver.json()["app_api_version"] == API_VERSION
            assert r_ver.json()["server_api_version"] == API_VERSION + 2
            state.api_version = API_VERSION

            # 9. X-Imagen-Library mismatch -> 502 cloud_library_mismatch.
            state.next_response_override = {
                "status": 200,
                "body": b"{}",
                "headers": {"X-Imagen-Library": str(uuid.uuid4())},
                "include_lib": False,
            }
            r_lib = client.get("/api/tags")
            assert r_lib.status_code == 502
            assert r_lib.json()["detail"] == "cloud_library_mismatch"

            # 10. Active library cannot be deleted (409).
            assert client.delete(f"/api/cloud-libraries/{lib_id}").status_code == 409

            # 11. Token replacement verifies same library_id.
            other_id = str(uuid.uuid4())
            other_state = _FakeCloudState(
                library_id=other_id, library_name="Other", expected_token="other-tok"
            )
            # Point a temporary override returning other_id on /api/session.
            state.next_response_override = {
                "status": 200,
                "body": json.dumps({
                    "kind": "cloud",
                    "api_version": API_VERSION,
                    "library_id": other_id,
                    "library_name": "Other",
                }).encode("utf-8"),
                "headers": {"X-Imagen-Library": other_id},
                "include_lib": False,
            }
            r_mismatch = client.put(
                f"/api/cloud-libraries/{lib_id}/token",
                json={"token": secret_tok},
            )
            assert r_mismatch.status_code == 409
            assert r_mismatch.json()["detail"] == "cloud_library_mismatch"
            assert other_state.library_id == other_id
    finally:
        srv.stop()

    # 12. Unreachable upstream -> 502 cloud_unreachable.
    with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
        r_down = client.get("/api/tags")
        assert r_down.status_code == 502
        assert r_down.json()["detail"] == "cloud_unreachable"

    assert secret_tok not in caplog.text


def test_gateway_retry_policy_get_once_post_never(monkeypatch, tmp_path: Path):
    from app import cloud_libraries
    from app.gateway import proxy as gw_proxy

    port = _free_port()
    lib_id = str(uuid.uuid4())
    _setup_gateway_env(monkeypatch, tmp_path, port=port, cloud_id=lib_id)

    calls: list[tuple[str, str]] = []
    fail_next_get = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal fail_next_get
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/session":
            return httpx.Response(
                200,
                json={"kind": "cloud", "library_id": lib_id, "library_name": "Cloud"},
                headers={"X-Imagen-Api": str(API_VERSION), "X-Imagen-Library": lib_id},
            )
        if request.method == "GET" and fail_next_get:
            fail_next_get = False
            raise httpx.ConnectError("transient drop", request=request)
        if request.method == "POST":
            raise httpx.ConnectError("post drop", request=request)
        return httpx.Response(
            200,
            json={"ok": True},
            headers={"X-Imagen-Api": str(API_VERSION), "X-Imagen-Library": lib_id},
        )

    transport = httpx.MockTransport(handler)
    entry, _ = cloud_libraries.upsert_library(
        "https://cloud.example.com", "tok-1", transport=transport
    )
    assert entry["id"] == lib_id

    gw = _reload_gateway()
    gw_proxy.set_test_transport(httpx.MockTransport(handler))
    try:
        with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
            calls.clear()
            r_get = client.get("/api/tags")
            assert r_get.status_code == 200
            assert calls == [("GET", "/api/tags"), ("GET", "/api/tags")]

            calls.clear()
            r_post = client.post("/api/generate", json={"prompt": "test"})
            assert r_post.status_code == 502
            assert r_post.json()["detail"] == "cloud_unreachable"
            # POST MUST NEVER be retried!
            assert calls == [("POST", "/api/generate")]
    finally:
        gw_proxy.set_test_transport(None)


# --- 4. Media cache: isolation, integrity, eviction, clear ------------------


def test_cache_isolation_validation_and_integrity(monkeypatch, tmp_path: Path):
    from app import cloud_libraries

    port = _free_port()
    lib_a = str(uuid.uuid4())
    lib_b = str(uuid.uuid4())
    env_paths = _setup_gateway_env(monkeypatch, tmp_path, port=port, cloud_id=lib_a)
    cache_dir = env_paths["cache_dir"]

    img_a = b"\x89PNG\r\n\x1a\n" + b"image-A-bytes"
    sha_a = hashlib.sha256(img_a).hexdigest()
    img_b = b"\x89PNG\r\n\x1a\n" + b"image-B-different-bytes"
    sha_b = hashlib.sha256(img_b).hexdigest()
    thumb_a = b"RIFF1234WEBPthumb-A"
    sha_thumb = hashlib.sha256(thumb_a).hexdigest()

    state_a = _FakeCloudState(library_id=lib_a, library_name="A", expected_token="tok-a")
    state_a.images[(1, "file")] = {
        "bytes": img_a,
        "sha": sha_a,
        "mime": "image/png",
        "disposition": "inline; filename*=UTF-8''a.png",
    }
    state_a.images[(1, "thumb")] = {"bytes": thumb_a, "sha": sha_thumb, "mime": "image/webp"}
    state_a.images[(2, "file")] = {"bytes": b"corrupt-wrong-sha", "sha": sha_b, "mime": "image/png"}

    state_b = _FakeCloudState(library_id=lib_b, library_name="B", expected_token="tok-b")
    state_b.images[(1, "file")] = {"bytes": img_b, "sha": sha_b, "mime": "image/png"}

    srv_a = _FakeCloudServer(state_a).start()
    srv_b = _FakeCloudServer(state_b).start()
    try:
        cloud_libraries.upsert_library(srv_a.url, "tok-a")
        cloud_libraries.upsert_library(srv_b.url, "tok-b")

        gw = _reload_gateway()
        with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
            # 1. Missing or short ?v= is NOT cached.
            assert client.get("/api/images/1/file").content == img_a
            assert client.get(f"/api/images/1/file?v={sha_a[:8]}").content == img_a
            assert not (cache_dir / lib_a / "file").exists()

            # 2. Valid ?v=<16+ hex> populates cache; second GET does not hit upstream.
            r1 = client.get(f"/api/images/1/file?v={sha_a[:16]}")
            assert r1.status_code == 200
            assert r1.content == img_a
            assert r1.headers.get("content-disposition") == "inline; filename*=UTF-8''a.png"
            hits_after_miss = len(state_a.requests)

            r2 = client.get(f"/api/images/1/file?v={sha_a[:16]}")
            assert r2.status_code == 200
            assert r2.content == img_a
            assert r2.headers.get("content-disposition") == "inline; filename*=UTF-8''a.png"
            assert len(state_a.requests) == hits_after_miss  # Served from disk cache!

            # 3. Thumb cached too.
            rt1 = client.get(f"/api/images/1/thumb?v={sha_a[:16]}")
            assert rt1.content == thumb_a
            hits_after_thumb = len(state_a.requests)
            rt2 = client.get(f"/api/images/1/thumb?v={sha_a[:16]}")
            assert rt2.content == thumb_a
            assert len(state_a.requests) == hits_after_thumb

            # 4. sha256 mismatch on original is rejected from cache.
            r_bad_sha = client.get(f"/api/images/2/file?v={sha_b[:16]}")
            assert r_bad_sha.status_code == 200
            assert not (cache_dir / lib_a / "file" / sha_b[:16]).exists()

            # 5. Truncated / aborted download leaves no cache file and no .tmp-* file.
            state_a.next_response_override = {"truncate": True}
            with pytest.raises(Exception):
                client.get(f"/api/images/3/file?v={sha_b[:16]}")
            assert not (cache_dir / lib_a / "file" / sha_b[:16]).exists()
            assert not any(
                p.name.startswith(".tmp-") for p in (cache_dir / lib_a / "file").iterdir()
            )

        # 6. Cross-library isolation: switch to library B, image #1 returns img_b, never img_a!
        monkeypatch.setenv("IMAGEN_CLOUD_ID", lib_b)
        gw_b = _reload_gateway()
        with TestClient(gw_b.app, base_url=f"http://127.0.0.1:{port}") as client_b:
            rb = client_b.get(f"/api/images/1/file?v={sha_b[:16]}")
            assert rb.status_code == 200
            assert rb.content == img_b
            assert (cache_dir / lib_b / "file" / sha_b[:16]).is_file()
            assert (cache_dir / lib_a / "file" / sha_a[:16]).is_file()
    finally:
        srv_a.stop()
        srv_b.stop()


def test_cache_eviction_inflight_rebuild_and_api(monkeypatch, tmp_path: Path):
    from app import cloud_libraries
    from app.gateway import cache as cache_mod

    port = _free_port()
    lib_id = str(uuid.uuid4())
    env_paths = _setup_gateway_env(monkeypatch, tmp_path, port=port, cloud_id=None)
    cache_dir = env_paths["cache_dir"]

    # Save a library entry so summary() resolves its display name.
    cloud_libraries._save_manifest({
        "version": 1,
        "libraries": [{"id": lib_id, "name": "Studio Cache", "url": "https://s.example.com", "opened_at": ""}],
        "cache": {"limit_gb": 2, "max_idle_days": None},
    })

    # Scale GB_BYTES down to 1000 bytes so 1 GB == 1000 bytes, 2 GB == 2000 bytes in tests.
    monkeypatch.setattr(cache_mod, "GB_BYTES", 1000)
    monkeypatch.setattr(cache_mod, "MIN_FREE_BYTES", 0)

    c = cache_mod.get_cache()
    assert c is not None

    def _put(kind: str, payload: bytes, sha: str, last_used: float) -> Path:
        w = c.begin_write(lib_id, kind, sha, expected_length=len(payload))
        w.write(payload)
        assert w.commit() is True
        key = c._entry_key(lib_id, kind, sha)
        c._entries[key]["last_used"] = last_used
        return c._entry_path(lib_id, kind, sha)

    p1_data = b"a" * 800
    s1 = hashlib.sha256(p1_data).hexdigest()[:16]
    p2_data = b"b" * 800
    s2 = hashlib.sha256(p2_data).hexdigest()[:16]
    t1_data = b"t" * 300
    st1 = hashlib.sha256(t1_data).hexdigest()[:16]

    now = time.time()
    p1 = _put("file", p1_data, s1, now - 300)
    p2 = _put("file", p2_data, s2, now - 100)
    pt1 = _put("thumb", t1_data, st1, now - 200)

    # Pin oldest entry p1 in-flight; lowering limit to 1 GB (1000 B) must NOT delete p1!
    pinned_reader = c.open_for_read(lib_id, "file", s1)
    assert pinned_reader is not None
    c._entries[c._entry_key(lib_id, "file", s1)]["last_used"] = now - 300
    try:
        gw = _reload_gateway()
        c = cache_mod.get_cache()
        assert c is not None
        # Re-open pinned reader on the reloaded cache instance.
        pinned_reader.close()
        pinned_reader = c.open_for_read(lib_id, "file", s1)
        assert pinned_reader is not None
        c._entries[c._entry_key(lib_id, "file", s1)]["last_used"] = now - 300

        with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
            r_put = client.put("/api/cloud-cache", json={"limit_gb": 1, "max_idle_days": None})
            assert r_put.status_code == 200
            # p1 stayed because it's in-flight; older non-inflight pt1/p2 evicted until <= 1000 B!
            assert p1.exists()
            assert not pt1.exists()
            assert not p2.exists()
    finally:
        pinned_reader.close()

    # Rebuild from corrupt index.json
    c.index_path.write_text("{corrupt-json", encoding="utf-8")
    c2 = cache_mod.CloudCache(cache_dir)
    summary = c2.summary()
    assert summary["total_bytes"] == 800
    assert summary["by_library"][0]["name"] == "Studio Cache"

    # Free-space floor: even with limit_gb=None ("unlimited"), low disk free space triggers eviction.
    cloud_libraries.set_cache_settings(limit_gb=None, max_idle_days=None)
    monkeypatch.setattr(cache_mod, "MIN_FREE_BYTES", 5000)
    monkeypatch.setattr(
        cache_mod.shutil,
        "disk_usage",
        lambda _p: SimpleNamespace(total=100_000, used=96_000, free=4_000),
    )
    assert c2.evict_if_needed() == 800
    assert not p1.exists()

    # Idle eviction + DELETE /api/cloud-cache
    monkeypatch.setattr(cache_mod, "MIN_FREE_BYTES", 0)
    p3_data = b"c" * 400
    s3 = hashlib.sha256(p3_data).hexdigest()[:16]
    p3 = _put("file", p3_data, s3, now - 10 * 86400)
    t2_data = b"d" * 200
    st2 = hashlib.sha256(t2_data).hexdigest()[:16]
    pt2 = _put("thumb", t2_data, st2, now)
    c2 = cache_mod.get_cache()
    assert c2 is not None
    c2._entries[c2._entry_key(lib_id, "file", s3)]["last_used"] = now - 10 * 86400

    with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
        # Setting max_idle_days=7 immediately evicts the 10-day-old file p3.
        r_idle = client.put("/api/cloud-cache", json={"limit_gb": None, "max_idle_days": 7})
        assert r_idle.status_code == 200
        assert not p3.exists()
        assert pt2.exists()

        # DELETE /api/cloud-cache?kinds=thumbs clears remaining thumb.
        r_del = client.delete(f"/api/cloud-cache?kinds=thumbs&library={lib_id}")
        assert r_del.status_code == 200
        assert r_del.json()["freed_bytes"] == 200
        assert not pt2.exists()


def test_local_desktop_backend_mounts_cloud_libraries_loopback_only(monkeypatch, tmp_path: Path):
    """Local desktop backend exposes /api/cloud-libraries on loopback and 404s on LAN."""
    port = _free_port()
    data_dir = tmp_path / "local_lib"
    data_dir.mkdir()
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("IMAGEN_LIBRARY_MODE", "create")
    monkeypatch.setenv("IMAGEN_PORT", str(port))
    monkeypatch.setenv("IMAGEN_CLOUD_PATH", str(tmp_path / "cloud.json"))
    monkeypatch.setenv("IMAGEN_SECRETS_PATH", str(tmp_path / "secrets.json"))
    monkeypatch.setenv("IMAGEN_REMOTE_PATH", str(tmp_path / "remote.json"))
    monkeypatch.setenv("IMAGEN_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("IMAGEN_MODE", raising=False)

    from app import db as db_mod
    from app import main as app_main

    importlib.reload(db_mod)
    importlib.reload(app_main)

    with TestClient(app_main.app, base_url=f"http://127.0.0.1:{port}") as client:
        r = client.get("/api/cloud-libraries")
        assert r.status_code == 200
        assert r.json() == []
        rc = client.get("/api/cloud-cache")
        assert rc.status_code == 200

    # LAN listener port (different port -> RemoteGate marks scope remote=True and requires login or 404).
    from app import remote as remote_mod

    remote_mod._cfg = {
        "version": 1,
        "enabled": True,
        "port": port + 1,
        "require_code": False,
        "code": "12345",
        "keep_awake": False,
        "sessions": [],
    }
    with TestClient(app_main.app, base_url=f"http://127.0.0.1:{port + 1}") as lan_client:
        r_lan = lan_client.get("/api/cloud-libraries")
        assert r_lan.status_code == 404


def test_gateway_desktop_bridge_delete_inactive_and_streaming_disconnect(monkeypatch, tmp_path: Path):
    """Verify /api/desktop/*, DELETE inactive cloud library, and upstream stream cleanup."""
    from app import cloud_libraries
    from app.gateway import proxy as gw_proxy

    port = _free_port()
    active_id = str(uuid.uuid4())
    inactive_id = str(uuid.uuid4())
    env_paths = _setup_gateway_env(monkeypatch, tmp_path, port=port, cloud_id=active_id)

    closed_streams = 0
    uploaded_payloads: list[bytes] = []

    class _TrackedAsyncStream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for chunk in self._chunks:
                yield chunk

        async def aclose(self) -> None:
            nonlocal closed_streams
            closed_streams += 1

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/session":
            lib = active_id if "tok-active" in (request.headers.get("authorization") or "") else inactive_id
            return httpx.Response(
                200,
                json={"kind": "cloud", "library_id": lib, "library_name": lib},
                headers={"X-Imagen-Api": str(API_VERSION), "X-Imagen-Library": lib},
            )
        if request.url.path == "/api/images" and request.method == "POST":
            uploaded_payloads.append(request.read())
            return httpx.Response(
                200,
                json={"images": [{"id": 1}]},
                headers={"X-Imagen-Api": str(API_VERSION), "X-Imagen-Library": active_id},
            )
        if request.url.path == "/api/generate/wait":
            return httpx.Response(
                200,
                stream=_TrackedAsyncStream([b'{"done":', b"true}"]),
                headers={
                    "Content-Type": "application/json",
                    "X-Imagen-Api": str(API_VERSION),
                    "X-Imagen-Library": active_id,
                },
            )
        return httpx.Response(
            404,
            json={"detail": "Not found"},
            headers={"X-Imagen-Api": str(API_VERSION), "X-Imagen-Library": active_id},
        )

    transport = httpx.MockTransport(handler)
    cloud_libraries.upsert_library("https://active.example.com", "tok-active", transport=transport)
    cloud_libraries.upsert_library("https://inactive.example.com", "tok-inactive", transport=transport)
    (env_paths["cache_dir"] / inactive_id / "file").mkdir(parents=True)
    (env_paths["cache_dir"] / inactive_id / "file" / ("f" * 16)).write_bytes(b"old-cache")

    gw = _reload_gateway()
    gw_proxy.set_test_transport(httpx.MockTransport(handler))
    try:
        with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
            # Desktop bridge
            assert client.put(
                "/api/desktop/client",
                json={"queued": 2, "running": 1, "lang": "en"},
            ).status_code == 200
            act = client.get("/api/desktop/activity").json()
            assert act["queued_local"] == 2
            assert act["lang"] == "en"
            snap = client.get("/api/desktop/wait?since=0&timeout=0").json()
            assert snap["status"]["state"] == "paused"
            assert snap["activity"]["queued_local"] == 2
            assert snap["library_request"] is None

            # Delete inactive library clears manifest + token + cache dir
            del_resp = client.delete(f"/api/cloud-libraries/{inactive_id}")
            assert del_resp.status_code == 200
            assert del_resp.json()["freed_bytes"] >= 9
            assert not (env_paths["cache_dir"] / inactive_id).exists()
            assert cloud_libraries.get_token(inactive_id) is None
            assert [l["id"] for l in client.get("/api/cloud-libraries").json()] == [active_id]

            # Streaming request body + response stream closes upstream response
            r_up = client.post("/api/images", content=b"multipart-stream-body")
            assert r_up.status_code == 200
            assert uploaded_payloads == [b"multipart-stream-body"]

            with client.stream("GET", "/api/generate/wait?ids=1&since=0") as r_wait:
                assert r_wait.status_code == 200
                it = r_wait.iter_bytes()
                first_chunk = next(it)
                assert first_chunk
            assert closed_streams >= 1
    finally:
        gw_proxy.set_test_transport(None)


def test_security_review_regressions(monkeypatch, tmp_path: Path):
    """Regression coverage for path smuggling, URL/token validation, 5xx mapping, and cache hardening."""
    from app import cloud_libraries
    from app.gateway import cache as cache_mod
    from app.gateway import proxy as gw_proxy

    port = _free_port()
    lib_id = str(uuid.uuid4())
    env_paths = _setup_gateway_env(monkeypatch, tmp_path, port=port, cloud_id=lib_id)
    cache_dir = env_paths["cache_dir"]

    # 1. URL port & netloc control-char validation (raises InvalidCloudUrl, never 500)
    for bad_url in (
        "https://imagen.example.com:99999",
        "https://imagen.example.com:notaport",
        "https://imagen.example.com:0",
        "https://imagen.example.com\r\n",
        "https://bad host.example.com",
    ):
        with pytest.raises(cloud_libraries.InvalidCloudUrl):
            cloud_libraries.normalize_cloud_url(bad_url)

    # 2. Control chars / non-ASCII / whitespace in token
    for bad_tok in ("tok\r\ninjected", "tok\x00null", "tok with space", "tok_非ASCII"):
        res = cloud_libraries.check_cloud_connection("https://imagen.example.com", bad_tok)
        assert res["status"] == "unauthorized"
        with pytest.raises(ValueError):
            cloud_libraries.set_token(lib_id, bad_tok)

    # 3. Path smuggling checks in is_proxied_path
    assert gw_proxy.is_proxied_path("/api/images/1/file", b"/api/images/1/file") is True
    for bad_path, bad_raw in (
        ("/api/images/%2e%2e/auth/access", b"/api/images/%252e%252e/auth/access"),
        ("/api/images/1", b"/api/images/%2e%2e/auth/access"),
        ("/api/images/1", b"/api/images/1%2f..%2fauth"),
        ("/api/images/1", b"/api/images/1%5c..%5cauth"),
        ("/api/images/1\\x", b"/api/images/1\\x"),
        ("/api/images/1\x00", b"/api/images/1\x00"),
        ("/api/images/./1", b"/api/images/./1"),
    ):
        assert gw_proxy.is_proxied_path(bad_path, bad_raw) is False

    img_bytes = b"\x89PNG\r\n\x1a\n" + b"payload-for-disposition-test"
    sha = hashlib.sha256(img_bytes).hexdigest()
    thumb_bytes = b"RIFF1234WEBPthumb-ok"

    upstream_calls: list[str] = []
    mode = {"case": "normal"}

    def handler(request: httpx.Request) -> httpx.Response:
        upstream_calls.append(request.url.raw_path.decode("latin-1"))
        if request.url.path == "/api/session":
            if "tok-bad" in (request.headers.get("authorization") or ""):
                return httpx.Response(
                    401,
                    json={"detail": "auth_required"},
                    headers={"X-Imagen-Api": str(API_VERSION)},
                )
            return httpx.Response(
                200,
                json={"kind": "cloud", "library_id": lib_id, "library_name": "Cloud"},
                headers={"X-Imagen-Api": str(API_VERSION), "X-Imagen-Library": lib_id},
            )
        if mode["case"] == "proxy_502_no_api":
            return httpx.Response(502, text="Bad Gateway")
        if mode["case"] == "proxy_503_no_api":
            return httpx.Response(503, text="Service Unavailable")
        if mode["case"] == "thumb_no_len":
            return httpx.Response(
                200,
                stream=httpx.ByteStream(thumb_bytes),
                headers={
                    "Content-Type": "image/webp",
                    "X-Imagen-Api": str(API_VERSION),
                    "X-Imagen-Library": lib_id,
                },
            )
        if mode["case"] == "thumb_zero_len":
            return httpx.Response(
                200,
                content=b"",
                headers={
                    "Content-Type": "image/webp",
                    "Content-Length": "0",
                    "X-Imagen-Api": str(API_VERSION),
                    "X-Imagen-Library": lib_id,
                },
            )
        if request.url.path == "/api/images/1/file":
            return httpx.Response(
                200,
                content=img_bytes,
                headers={
                    "Content-Type": "image/png",
                    "Content-Length": str(len(img_bytes)),
                    "Content-Disposition": "inline; filename*=UTF-8''photo.png",
                    "X-Imagen-Api": str(API_VERSION),
                    "X-Imagen-Library": lib_id,
                },
            )
        return httpx.Response(
            200,
            json={"ok": True},
            headers={"X-Imagen-Api": str(API_VERSION), "X-Imagen-Library": lib_id},
        )

    transport = httpx.MockTransport(handler)
    cloud_libraries.upsert_library("https://cloud.example.com", "tok-good", transport=transport)

    gw = _reload_gateway()
    gw_proxy.set_test_transport(httpx.MockTransport(handler))
    try:
        with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
            # 4. Double-encoded path smuggling via HTTP never hits upstream -> 404
            before = len(upstream_calls)
            assert client.get("/api/images/%252e%252e/auth/access").status_code == 404
            assert client.get("/api/images/%2e%2e/auth/access").status_code == 404
            assert client.get("/api/images/%252f..%252fauth").status_code == 404
            assert len(upstream_calls) == before

            # 5. POST /api/cloud-libraries returns 502 (not 401) on invalid token / control chars
            bad_port_resp = client.post(
                "/api/cloud-libraries/check",
                json={"url": "https://cloud.example.com:99999", "token": "tok"},
            )
            assert bad_port_resp.status_code == 400
            bad_tok_resp = client.post(
                "/api/cloud-libraries",
                json={"url": "https://cloud.example.com", "token": "tok\r\nbad"},
            )
            assert bad_tok_resp.status_code == 502
            assert bad_tok_resp.json()["detail"] == "unauthorized"

            # 6. Upstream 502/503 without X-Imagen-Api -> 502 cloud_unreachable (not 409)
            mode["case"] = "proxy_502_no_api"
            r502 = client.get("/api/tags")
            assert r502.status_code == 502
            assert r502.json()["detail"] == "cloud_unreachable"

            mode["case"] = "proxy_503_no_api"
            r503 = client.get("/api/tags")
            assert r503.status_code == 502
            assert r503.json()["detail"] == "cloud_unreachable"

            # 7. Missing Content-Length and 0-byte Content-Length thumbs are NOT cached
            mode["case"] = "thumb_no_len"
            rt_nol = client.get(f"/api/images/1/thumb?v={sha[:16]}")
            assert rt_nol.status_code == 200
            assert rt_nol.content == thumb_bytes
            assert not (cache_dir / lib_id / "thumb" / sha[:16]).exists()

            mode["case"] = "thumb_zero_len"
            rt_zero = client.get(f"/api/images/1/thumb?v={sha[:16]}")
            assert rt_zero.status_code == 200
            assert not (cache_dir / lib_id / "thumb" / sha[:16]).exists()

            # 8. Cache hit adjusts Content-Disposition between inline and attachment
            mode["case"] = "normal"
            r_inline = client.get(f"/api/images/1/file?v={sha[:16]}")
            assert r_inline.status_code == 200
            assert r_inline.headers.get("content-disposition") == "inline; filename*=UTF-8''photo.png"

            calls_before_hit = len(upstream_calls)
            r_dl = client.get(f"/api/images/1/file?v={sha[:16]}&download=1")
            assert r_dl.status_code == 200
            assert r_dl.content == img_bytes
            assert r_dl.headers.get("content-disposition") == "attachment; filename*=UTF-8''photo.png"
            assert len(upstream_calls) == calls_before_hit

            r_inline_again = client.get(f"/api/images/1/file?v={sha[:16]}")
            assert r_inline_again.headers.get("content-disposition") == "inline; filename*=UTF-8''photo.png"
            assert len(upstream_calls) == calls_before_hit

            # 9. OSError during cache write aborts cache cleanly without breaking stream
            c = cache_mod.get_cache()
            assert c is not None
            orig_begin_write = c.begin_write

            def _failing_write(*args, **kwargs):
                w = orig_begin_write(*args, **kwargs)
                def _boom(_chunk):
                    raise OSError("simulated disk full")
                w.write = _boom
                return w

            monkeypatch.setattr(c, "begin_write", _failing_write)
            sha2 = hashlib.sha256(img_bytes).hexdigest()[:16]
            # Use a distinct valid hex sha prefix to force cache miss
            miss_sha = ("0" * 16)
            r_disk_err = client.get(f"/api/images/1/file?v={miss_sha}")
            assert r_disk_err.status_code == 200
            assert r_disk_err.content == img_bytes
            assert not (cache_dir / lib_id / "file" / miss_sha).exists()
            assert sha2  # keep linter happy

            # 10. evict_idle() sweeps stale non-inflight .tmp-* files older than 1 hour
            tmp_dir = cache_dir / lib_id / "file"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            stale_tmp = tmp_dir / ".tmp-stale-123"
            stale_tmp.write_bytes(b"stale-temp-bytes")
            old_ts = time.time() - 7200
            os.utime(stale_tmp, (old_ts, old_ts))

            fresh_tmp = tmp_dir / ".tmp-fresh-456"
            fresh_tmp.write_bytes(b"fresh")

            inflight_tmp = tmp_dir / ".tmp-inflight-789"
            inflight_tmp.write_bytes(b"inflight")
            os.utime(inflight_tmp, (old_ts, old_ts))
            c._mark_inflight(inflight_tmp)
            try:
                freed = c.evict_idle()
                assert freed >= len(b"stale-temp-bytes")
                assert not stale_tmp.exists()
                assert fresh_tmp.exists()
                assert inflight_tmp.exists()
            finally:
                c._unmark_inflight(inflight_tmp)
    finally:
        gw_proxy.set_test_transport(None)


def test_check_route_adds_library_summary_only_when_ok(monkeypatch, tmp_path: Path):
    lib_id = str(uuid.uuid4())
    state = _FakeCloudState(library_id=lib_id, library_name="Studio Cloud", expected_token="tok-good-secret")
    state.library_stats = {"images": 12, "bytes": 3456, "history": 7}
    srv = _FakeCloudServer(state).start()
    try:
        port = _free_port()
        paths = _setup_gateway_env(monkeypatch, tmp_path, port=port)
        gw = _reload_gateway()
        with TestClient(gw.app, base_url=f"http://127.0.0.1:{port}") as client:
            ok = client.post("/api/cloud-libraries/check", json={"url": srv.url, "token": "tok-good-secret"})
            assert ok.status_code == 200
            assert ok.json()["status"] == "ok"
            assert ok.json()["images"] == 12
            assert ok.json()["history"] == 7
            assert "tok-good-secret" not in ok.text

            before = len(state.requests)
            bad = client.post("/api/cloud-libraries/check", json={"url": srv.url, "token": "tok-wrong"})
            assert bad.json()["status"] == "unauthorized"
            assert "images" not in bad.json()
            assert [r["path"] for r in state.requests[before:]] == ["/api/session"]
        assert not paths["cloud_path"].exists()
        assert not paths["secrets_path"].exists()
    finally:
        srv.stop()


def test_gateway_activity_reports_page_counts_for_the_shell(monkeypatch, tmp_path: Path):
    """The shell shows ``generating`` in the menu bar and holds ⌘Q only for ``queued_local``."""
    port = _free_port()
    _setup_gateway_env(monkeypatch, tmp_path, port=port, cloud_id=str(uuid.uuid4()))
    gw_main = _reload_gateway()
    from app.gateway import desktop as gw_desktop

    with TestClient(gw_main.app, base_url=f"http://127.0.0.1:{port}") as client:
        assert client.put("/api/desktop/client", json={"queued": 2, "running": 3}).status_code == 200
        activity = client.get("/api/desktop/activity").json()
        assert (activity["generating"], activity["queued_local"]) == (3, 2)

        # A silent page ages out.
        gw_desktop._client["at"] -= gw_desktop.CLIENT_TTL_S + 1
        activity = client.get("/api/desktop/activity").json()
        assert (activity["generating"], activity["queued_local"]) == (0, 0)
