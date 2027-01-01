"""Tests for P2-A cloud configuration, schema isolation, CloudGate, and upload limits."""
from __future__ import annotations

import hashlib
import importlib
import io
import logging
import os
import stat
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import Depends, Request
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


def _make_synthetic_dist(root: Path) -> Path:
    dist = root / "dist"
    (dist / "assets").mkdir(parents=True, exist_ok=True)
    (dist / "index.html").write_text("<html><body>Imagen</body></html>", encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (dist / "favicon.ico").write_bytes(b"ico")
    (dist / "apple-touch-icon.png").write_bytes(b"png")
    (dist / "site.webmanifest").write_text("{}", encoding="utf-8")
    (dist / "icon-192x192.png").write_bytes(b"icon")
    return dist


def _base_cloud_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    moto_endpoint: str,
    *,
    public_url: str = "https://imagen.example.com",
    dev_mode: bool = False,
    serve_web: str = "1",
    bucket: str | None = None,
    setup_code: str | None = "setup-code-at-least-16-chars",
) -> tuple[Path, str, Path]:
    data_dir = tmp_path / "cloud_data"
    dist_dir = _make_synthetic_dist(tmp_path)
    bucket_name = bucket or f"imagen-media-{uuid.uuid4().hex[:10]}"
    _create_bucket(moto_endpoint, bucket_name)

    monkeypatch.setenv("IMAGEN_MODE", "cloud")
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("IMAGEN_FRONTEND_DIST", str(dist_dir))
    monkeypatch.setenv("IMAGEN_PUBLIC_URL", public_url)
    monkeypatch.setenv("IMAGEN_S3_ENDPOINT", moto_endpoint)
    monkeypatch.setenv("IMAGEN_S3_REGION", "auto")
    monkeypatch.setenv("IMAGEN_S3_BUCKET", bucket_name)
    monkeypatch.setenv("IMAGEN_S3_PATH_STYLE", "1")
    monkeypatch.setenv("IMAGEN_S3_ACCESS_KEY_ID", "test-ak")
    monkeypatch.setenv("IMAGEN_S3_SECRET_ACCESS_KEY", "test-sk")
    monkeypatch.setenv("IMAGEN_SERVE_WEB", serve_web)
    if dev_mode:
        monkeypatch.setenv("IMAGEN_CLOUD_DEV", "1")
    else:
        monkeypatch.delenv("IMAGEN_CLOUD_DEV", raising=False)
    if setup_code is not None:
        monkeypatch.setenv("IMAGEN_SETUP_CODE", setup_code)
    else:
        monkeypatch.delenv("IMAGEN_SETUP_CODE", raising=False)
    for var in (
        "IMAGEN_BACKUP_S3_ENDPOINT",
        "IMAGEN_BACKUP_S3_REGION",
        "IMAGEN_BACKUP_S3_BUCKET",
        "IMAGEN_BACKUP_S3_PATH_STYLE",
        "IMAGEN_BACKUP_S3_ACCESS_KEY_ID",
        "IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY",
        "IMAGEN_CLIENT_IP_HEADER",
        "IMAGEN_BIND_HOST",
        "IMAGEN_GEMINI_API_KEY",
        "IMAGEN_SECRETS_PATH",
        "IMAGEN_GOOGLE_CREDENTIALS_JSON",
        "IMAGEN_ACCESS_CODE",
        "IMAGEN_LIBRARY_MODE",
    ):
        monkeypatch.delenv(var, raising=False)
    return data_dir, bucket_name, dist_dir


def _reload_cloud_app(data_dir: Path):
    """Reload db + routes + main so module-level cloud wiring picks up env vars."""
    import app.blobstore as blobstore
    import app.cloud_config as cloud_config
    import app.db as db

    blobstore.set_blob_store(None)
    cloud_config.set_cloud_config(None)

    db.DATA_DIR = data_dir
    db.IMAGES_DIR = data_dir / "images"
    db.THUMBS_DIR = data_dir / "thumbs"
    db.DB_PATH = data_dir / "app.db"

    import app.main as main_mod

    importlib.reload(main_mod)
    return main_mod.app, db, cloud_config


def _insert_session(
    db_mod,
    token: str,
    *,
    kind: str = "passkey",
    name: str = "MacBook Safari",
    expires_delta: timedelta = timedelta(days=1),
    last_seen_at: str | None = None,
) -> str:
    sid = uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    expires_at = (now + expires_delta).isoformat(timespec="microseconds")
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with db_mod.get_conn() as conn:
        conn.execute(
            """INSERT INTO auth_sessions
               (id, token_hash, kind, passkey_id, name, created_at, expires_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                sid,
                digest,
                kind,
                "pk-1" if kind == "passkey" else None,
                name,
                now.isoformat(timespec="microseconds"),
                expires_at,
                last_seen_at,
            ),
        )
    return sid


def _insert_token(
    db_mod,
    token: str,
    *,
    name: str = "Mac Gateway",
    expires_delta: timedelta | None = None,
    last_used_at: str | None = None,
) -> str:
    tid = uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    expires_at = (
        (now + expires_delta).isoformat(timespec="microseconds")
        if expires_delta is not None
        else None
    )
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with db_mod.get_conn() as conn:
        conn.execute(
            """INSERT INTO auth_tokens
               (id, token_hash, last4, name, created_at, expires_at, last_used_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                tid,
                digest,
                token[-4:],
                name,
                now.isoformat(timespec="microseconds"),
                expires_at,
                last_used_at,
            ),
        )
    return tid


def _make_png(size: tuple[int, int] = (16, 12), color: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


# --- 1. Config validation & startup checks ----------------------------------


def test_cloud_config_validation_and_secret_scrubbing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    from app.cloud_config import (
        CloudConfigError,
        check_dev_bind_host,
        load_cloud_config,
        materialize_google_credentials,
    )

    # Valid production HTTPS config
    cfg = load_cloud_config()
    assert cfg.public_url == "https://imagen.example.com"
    assert cfg.host == "imagen.example.com"
    assert cfg.rp_id == "imagen.example.com"
    assert cfg.origin == "https://imagen.example.com"
    assert cfg.is_https is True
    assert cfg.serve_web is True
    assert cfg.backup_s3 is None

    # Trailing slash normalized; port preserved in host/origin, stripped in rp_id
    monkeypatch.setenv("IMAGEN_PUBLIC_URL", "https://Imagen.Example.Com:8443/")
    cfg_port = load_cloud_config()
    assert cfg_port.public_url == "https://imagen.example.com:8443"
    assert cfg_port.host == "imagen.example.com:8443"
    assert cfg_port.rp_id == "imagen.example.com"
    assert cfg_port.origin == "https://imagen.example.com:8443"

    # Default ports (:443 for https, :80 for http) are stripped from host/origin
    monkeypatch.setenv("IMAGEN_PUBLIC_URL", "https://imagen.example.com:443")
    cfg_https_default = load_cloud_config()
    assert cfg_https_default.public_url == "https://imagen.example.com"
    assert cfg_https_default.host == "imagen.example.com"
    assert cfg_https_default.origin == "https://imagen.example.com"

    _base_cloud_env(
        monkeypatch, tmp_path, moto_endpoint, public_url="http://localhost:80", dev_mode=True
    )
    cfg_http_default = load_cloud_config()
    assert cfg_http_default.public_url == "http://localhost"
    assert cfg_http_default.host == "localhost"
    assert cfg_http_default.origin == "http://localhost"
    _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)

    # Missing required variables name the offending variable
    for missing_var in (
        "IMAGEN_PUBLIC_URL",
        "IMAGEN_S3_ENDPOINT",
        "IMAGEN_S3_BUCKET",
        "IMAGEN_S3_ACCESS_KEY_ID",
        "IMAGEN_S3_SECRET_ACCESS_KEY",
    ):
        _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
        monkeypatch.delenv(missing_var)
        with pytest.raises(CloudConfigError) as exc_info:
            load_cloud_config()
        assert missing_var in str(exc_info.value)

    # Non-dev rejects http://
    _base_cloud_env(monkeypatch, tmp_path, moto_endpoint, public_url="http://localhost:47901")
    with pytest.raises(CloudConfigError) as exc_info:
        load_cloud_config()
    assert "IMAGEN_PUBLIC_URL" in str(exc_info.value)

    # Path/query/fragment rejected
    for bad_url in (
        "https://imagen.example.com/sub",
        "https://imagen.example.com?x=1",
        "https://imagen.example.com#frag",
        "https://user:pass@imagen.example.com",
    ):
        _base_cloud_env(monkeypatch, tmp_path, moto_endpoint, public_url=bad_url)
        with pytest.raises(CloudConfigError):
            load_cloud_config()

    # Dev mode allows http://localhost:<port> and http://127.0.0.1:<port>, refuses non-loopback bind
    _base_cloud_env(
        monkeypatch,
        tmp_path,
        moto_endpoint,
        public_url="http://127.0.0.1:47910",
        dev_mode=True,
    )
    dev_cfg = load_cloud_config()
    assert dev_cfg.is_https is False
    assert dev_cfg.host == "127.0.0.1:47910"
    assert dev_cfg.rp_id == "127.0.0.1"
    monkeypatch.setenv("IMAGEN_BIND_HOST", "0.0.0.0")
    with pytest.raises(CloudConfigError) as exc_info:
        check_dev_bind_host(dev_cfg)
    assert "IMAGEN_BIND_HOST" in str(exc_info.value)
    monkeypatch.delenv("IMAGEN_BIND_HOST")

    # Setup code length check never prints the secret value
    secret_setup = "short-secret"
    _base_cloud_env(monkeypatch, tmp_path, moto_endpoint, setup_code=secret_setup)
    with pytest.raises(CloudConfigError) as exc_info:
        load_cloud_config()
    assert "IMAGEN_SETUP_CODE" in str(exc_info.value)
    assert secret_setup not in str(exc_info.value)

    # Partial IMAGEN_BACKUP_S3_* rejected without leaking secret values
    _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    monkeypatch.setenv("IMAGEN_BACKUP_S3_ENDPOINT", moto_endpoint)
    monkeypatch.setenv("IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY", "super-secret-backup-key")
    with pytest.raises(CloudConfigError) as exc_info:
        load_cloud_config()
    msg = str(exc_info.value)
    assert "IMAGEN_BACKUP_S3_BUCKET" in msg
    assert "super-secret-backup-key" not in msg

    # All 6 IMAGEN_BACKUP_S3_* accepted
    monkeypatch.setenv("IMAGEN_BACKUP_S3_REGION", "auto")
    monkeypatch.setenv("IMAGEN_BACKUP_S3_BUCKET", "imagen-backup")
    monkeypatch.setenv("IMAGEN_BACKUP_S3_PATH_STYLE", "1")
    monkeypatch.setenv("IMAGEN_BACKUP_S3_ACCESS_KEY_ID", "backup-ak")
    full_cfg = load_cloud_config()
    assert full_cfg.backup_s3 is not None
    assert full_cfg.backup_s3.bucket == "imagen-backup"

    # Google credentials JSON materialization (0600, scrubbed env)
    monkeypatch.setenv("IMAGEN_GOOGLE_CREDENTIALS_JSON", "not-json-secret")
    with pytest.raises(CloudConfigError) as exc_info:
        materialize_google_credentials()
    assert "IMAGEN_GOOGLE_CREDENTIALS_JSON" in str(exc_info.value)
    assert "not-json-secret" not in str(exc_info.value)

    monkeypatch.setenv(
        "IMAGEN_GOOGLE_CREDENTIALS_JSON",
        '{"type":"service_account","project_id":"test-proj"}',
    )
    cred_path = materialize_google_credentials()
    assert cred_path is not None and cred_path.is_file()
    assert stat.S_IMODE(cred_path.stat().st_mode) == 0o600
    assert os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") == str(cred_path)
    assert "IMAGEN_GOOGLE_CREDENTIALS_JSON" not in os.environ
    cred_path.unlink(missing_ok=True)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)


def test_media_bucket_lock_and_setup_code_requirement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, bucket, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, db, cloud_config = _reload_cloud_app(data_dir)
    with TestClient(app, base_url="https://imagen.example.com") as client:
        assert client.get("/api/health").status_code == 200

    # Changing S3 bucket on existing cloud DB refuses startup
    monkeypatch.setenv("IMAGEN_S3_BUCKET", "different-bucket")
    with pytest.raises(cloud_config.CloudConfigError) as exc_info:
        cloud_config.verify_media_bucket(cloud_config.load_cloud_config())
    assert "media_bucket" in str(exc_info.value)

    # Restore original bucket; missing setup_code fails when 0 passkeys exist
    monkeypatch.setenv("IMAGEN_S3_BUCKET", bucket)
    monkeypatch.delenv("IMAGEN_SETUP_CODE", raising=False)
    with pytest.raises(cloud_config.CloudConfigError):
        cloud_config.verify_setup_code_required(cloud_config.load_cloud_config())

    # Once a passkey exists, IMAGEN_SETUP_CODE is optional
    with db.get_conn() as conn:
        conn.execute(
            """INSERT INTO auth_passkeys
               (id, credential_id, public_key, sign_count, name, created_at)
               VALUES (?, ?, ?, 0, ?, ?)""",
            ("pk-1", b"cred-id", b"pub-key", "YubiKey", db.now_timestamp()),
        )
    cloud_config.verify_setup_code_required(cloud_config.load_cloud_config())


def test_cloud_schema_not_created_in_local_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local_dir = tmp_path / "local_data"
    monkeypatch.delenv("IMAGEN_MODE", raising=False)
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(local_dir))

    import app.db as db

    db.DATA_DIR = local_dir
    db.IMAGES_DIR = local_dir / "images"
    db.THUMBS_DIR = local_dir / "thumbs"
    db.DB_PATH = local_dir / "app.db"
    db.init_storage()

    with db.get_conn() as conn:
        tables = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
    for cloud_table in (
        "auth_passkeys",
        "auth_sessions",
        "auth_tokens",
        "auth_state",
        "pending_object_deletes",
        "daily_usage",
        "upload_refs",
    ):
        assert cloud_table not in tables


# --- 2. Host, Default Deny, Auth, CSRF, Security Headers --------------------


def test_host_check_default_deny_and_disabled_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, db, _ = _reload_cloud_app(data_dir)

    with TestClient(app, base_url="https://imagen.example.com") as client:
        # /api/health exempt from Host check and returns {"ok": True} only
        health = client.get("/api/health", headers={"Host": "10.0.0.5:8080"})
        assert health.status_code == 200
        assert health.json() == {"ok": True}
        assert health.headers["x-imagen-api"] == "1"
        assert "x-imagen-library" not in health.headers

        # Wrong Host rejected everywhere else
        bad_host = client.get("/api/images", headers={"Host": "evil.example.com"})
        assert bad_host.status_code == 403
        assert bad_host.json() == {"detail": "bad_host"}

        # Default deny
        unauth_api = client.get("/api/images")
        assert unauth_api.status_code == 401
        assert unauth_api.json() == {"detail": "auth_required"}
        assert "x-imagen-library" not in unauth_api.headers

        unauth_page = client.get("/", follow_redirects=False)
        assert unauth_page.status_code == 302
        assert unauth_page.headers["location"] == "/login"

        # Public web pages / assets are reachable without auth
        assert client.get("/login").status_code == 200
        assert client.get("/setup").status_code == 200
        assert client.get("/assets/app.js").status_code == 200
        assert client.get("/favicon.ico").status_code == 200
        assert client.get("/apple-touch-icon.png").status_code == 200
        assert client.get("/site.webmanifest").status_code == 200
        assert client.get("/icon-192x192.png").status_code == 200

        # Disabled docs, remote, desktop routes return 404 when authenticated
        tok = "img_test_token_1234567890"
        _insert_token(db, tok)
        auth_headers = {"Authorization": f"Bearer {tok}"}
        for path in (
            "/docs",
            "/redoc",
            "/openapi.json",
            "/api/remote/status",
            "/api/desktop/activity",
        ):
            r = client.get(path, headers=auth_headers)
            assert r.status_code == 404, f"{path} returned {r.status_code}"

        # Unmatched non-GET routes return JSON 404/405, never HTML
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            r = client.request(method, "/nonexistent-route", headers=auth_headers)
            assert r.status_code in (404, 405)
            assert r.headers["content-type"].startswith("application/json")


def test_serve_web_zero_disables_spa_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint, serve_web="0")
    app, db, _ = _reload_cloud_app(data_dir)
    with TestClient(app, base_url="https://imagen.example.com") as client:
        # Unauthenticated / returns 401 JSON instead of 302 /login
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 401
        assert client.get("/login").status_code == 401

        tok = "img_api_only_token"
        _insert_token(db, tok)
        r_auth = client.get("/login", headers={"Authorization": f"Bearer {tok}"})
        assert r_auth.status_code == 404


def test_cookie_csrf_origin_and_bearer_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, db, _ = _reload_cloud_app(data_dir)

    session_tok = "session_cookie_secret_value"
    bearer_tok = "img_bearer_secret_value"
    expired_tok = "img_expired_secret_value"

    with TestClient(app, base_url="https://imagen.example.com") as client:
        _insert_session(db, session_tok, kind="passkey")
        _insert_token(db, bearer_tok)
        _insert_token(db, expired_tok, expires_delta=timedelta(minutes=-5))

        lib_id = db.get_library_id()
        client.cookies.set("__Host-imagen", session_tok)

        # Cookie GET works and attaches X-Imagen-Library
        ok_get = client.get("/api/images")
        assert ok_get.status_code == 200
        assert ok_get.headers["x-imagen-library"] == lib_id
        assert ok_get.headers["x-imagen-api"] == "1"

        # Cookie POST without Origin -> 403 bad_origin
        no_origin = client.post("/api/images/bin/empty")
        assert no_origin.status_code == 403
        assert no_origin.json() == {"detail": "bad_origin"}

        # Cookie POST with foreign or null Origin -> 403 bad_origin
        for bad_origin in ("https://evil.example", "null", "http://imagen.example.com"):
            r = client.post("/api/images/bin/empty", headers={"Origin": bad_origin})
            assert r.status_code == 403
            assert r.json() == {"detail": "bad_origin"}

        # Cookie POST with matching Origin -> 200
        good_post = client.post(
            "/api/images/bin/empty",
            headers={"Origin": "https://imagen.example.com"},
        )
        assert good_post.status_code == 200

        # Bearer ignores cookie (even invalid cookie) AND skips Origin check
        client.cookies.set("__Host-imagen", "bogus-invalid-cookie")
        bearer_post = client.post(
            "/api/images/bin/empty",
            headers={
                "Authorization": f"Bearer {bearer_tok}",
                "Origin": "https://evil.example",
            },
        )
        assert bearer_post.status_code == 200
        assert bearer_post.headers["x-imagen-library"] == lib_id

        # Invalid/expired Bearer MUST NOT fall back to a valid cookie!
        client.cookies.set("__Host-imagen", session_tok)
        for bad_bearer in ("invalid-token", expired_tok):
            r = client.get(
                "/api/images",
                headers={"Authorization": f"Bearer {bad_bearer}"},
            )
            assert r.status_code == 401
            assert r.json() == {"detail": "auth_required"}

        # Token in URL query string is never accepted
        client.cookies.clear()
        q_resp = client.get(f"/api/images?token={bearer_tok}")
        assert q_resp.status_code == 401
        assert q_resp.json() == {"detail": "auth_required"}


def test_setup_session_restriction_and_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, db, _ = _reload_cloud_app(data_dir)
    from app.cloud_gate import require_passkey, require_passkey_or_recovery

    @app.get("/api/_test/passkey-only")
    def _pk_only(auth: dict = Depends(require_passkey)):
        return auth

    app.router.routes.insert(0, app.router.routes.pop())

    @app.get("/api/_test/pk-or-recovery")
    def _pk_or_rec(auth: dict = Depends(require_passkey_or_recovery)):
        return auth

    app.router.routes.insert(0, app.router.routes.pop())

    setup_tok = "setup_session_token"
    passkey_tok = "passkey_session_token"
    recovery_tok = "recovery_session_token"
    api_tok = "img_api_token_1234"

    with TestClient(app, base_url="https://imagen.example.com") as client:
        _insert_session(db, setup_tok, kind="setup")
        _insert_session(db, passkey_tok, kind="passkey")
        _insert_session(db, recovery_tok, kind="recovery")
        _insert_token(db, api_tok)

        # Setup session blocked from normal routes, allowed on setup/register/logout/assets
        client.cookies.set("__Host-imagen", setup_tok)
        assert client.get("/api/images").status_code == 403
        assert client.get("/api/images").json() == {"detail": "setup_required"}
        assert client.get("/").status_code == 403
        assert client.get("/setup").status_code == 200
        assert client.get("/assets/app.js").status_code == 200

        # Passkey session capabilities & dependencies
        client.cookies.set("__Host-imagen", passkey_tok)
        sess_pk = client.get("/api/session")
        assert sess_pk.status_code == 200
        body_pk = sess_pk.json()
        assert body_pk["kind"] == "cloud"
        assert body_pk["remote"] is False
        assert body_pk["role"] == "owner"
        assert body_pk["public_url"] == "https://imagen.example.com"
        assert body_pk["capabilities"] == ["manage_access", "edit_limits"]
        assert body_pk["auth"]["type"] == "passkey"
        assert client.get("/api/_test/passkey-only").status_code == 200
        assert client.get("/api/_test/pk-or-recovery").status_code == 200

        # Recovery session capabilities & dependencies
        client.cookies.set("__Host-imagen", recovery_tok)
        sess_rec = client.get("/api/session").json()
        assert sess_rec["capabilities"] == ["manage_access"]
        assert client.get("/api/_test/passkey-only").status_code == 403
        assert client.get("/api/_test/passkey-only").json() == {"detail": "passkey_required"}
        assert client.get("/api/_test/pk-or-recovery").status_code == 200

        # Token capabilities & dependencies
        client.cookies.clear()
        tok_headers = {"Authorization": f"Bearer {api_tok}"}
        sess_tok = client.get("/api/session", headers=tok_headers).json()
        assert sess_tok["capabilities"] == []
        assert client.get("/api/_test/passkey-only", headers=tok_headers).status_code == 403
        assert client.get("/api/_test/pk-or-recovery", headers=tok_headers).status_code == 403


def test_security_headers_no_cors_and_http_dev_cookie(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, db, _ = _reload_cloud_app(data_dir)

    with TestClient(app, base_url="https://imagen.example.com") as client:
        for resp in (
            client.get("/api/health"),
            client.get("/api/images"),
            client.options(
                "/api/images",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "POST",
                },
            ),
        ):
            assert resp.headers["x-content-type-options"] == "nosniff"
            assert resp.headers["referrer-policy"] == "no-referrer"
            assert resp.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
            csp = resp.headers["content-security-policy"]
            assert "script-src 'self'" in csp
            assert "'unsafe-inline'" not in csp.split("script-src", 1)[1].split(";", 1)[0]
            assert not any(k.lower().startswith("access-control-allow-") for k in resp.headers)

    # HTTP dev mode uses imagen_cloud cookie and omits HSTS
    data_dir_dev, _, _ = _base_cloud_env(
        monkeypatch,
        tmp_path / "dev",
        moto_endpoint,
        public_url="http://127.0.0.1:47912",
        dev_mode=True,
    )
    dev_app, dev_db, _ = _reload_cloud_app(data_dir_dev)
    with TestClient(dev_app, base_url="http://127.0.0.1:47912") as client:
        _insert_session(dev_db, "dev-cookie-tok")
        client.cookies.set("imagen_cloud", "dev-cookie-tok")
        r = client.get("/api/images")
        assert r.status_code == 200
        assert "strict-transport-security" not in r.headers


# --- 3. Settings path hiding, provider_config, 500 handler, access log ------


def test_library_path_hidden_provider_env_only_500_and_access_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    secrets_file = tmp_path / "secrets.json"
    secrets_file.write_text('{"gemini_api_key":"should-be-ignored"}', encoding="utf-8")
    monkeypatch.setenv("IMAGEN_SECRETS_PATH", str(secrets_file))

    app, db, _ = _reload_cloud_app(data_dir)

    @app.get("/api/_test/boom")
    def _boom(request: Request):
        raise RuntimeError(f"Secret path leaked: {data_dir}/app.db")

    app.router.routes.insert(0, app.router.routes.pop())

    tok = "img_settings_tok"
    with TestClient(app, base_url="https://imagen.example.com", raise_server_exceptions=False) as client:
        _insert_token(db, tok)
        headers = {"Authorization": f"Bearer {tok}"}

        # /api/settings/library hides path and desktop
        lib = client.get("/api/settings/library", headers=headers)
        assert lib.status_code == 200
        assert lib.json()["path"] == ""
        assert lib.json()["desktop"] is False
        assert str(data_dir) not in lib.text

        # provider_config ignores secrets.json and blocks key writes in cloud mode
        from app import provider_config

        assert provider_config.gemini_key() == (None, None)
        assert provider_config.key_storage() == "env_only"
        put_key = client.put(
            "/api/providers/gemini/key",
            headers=headers,
            json={"key": "AIzaSyFakeKey12345"},
        )
        assert put_key.status_code == 409
        assert put_key.json()["detail"] == "key_env_only"

        monkeypatch.setenv("IMAGEN_GEMINI_API_KEY", "env-gemini-key-9999")
        assert provider_config.gemini_key() == ("env-gemini-key-9999", "env")
        assert provider_config.key_storage() == "env"
        assert client.delete("/api/providers/gemini/key", headers=headers).status_code == 409

        # Unhandled 500 leaks no paths and still carries cloud security headers
        boom = client.get("/api/_test/boom", headers=headers)
        assert boom.status_code == 500
        assert boom.json() == {"detail": "Internal server error"}
        assert str(data_dir) not in boom.text
        assert "RuntimeError" not in boom.text
        assert boom.headers["x-content-type-options"] == "nosniff"
        assert boom.headers["referrer-policy"] == "no-referrer"
        assert "script-src 'self'" in boom.headers["content-security-policy"]
        assert boom.headers["x-imagen-api"] == "1"
        assert boom.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"

    # Access log filter strips query strings
    from app.main import _CloudAccessFilter

    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:123", "GET", "/api/images?token=supersecret&foo=1", "1.1", 200),
        None,
    )
    assert _CloudAccessFilter().filter(rec) is True
    formatted = rec.getMessage()
    assert "supersecret" not in formatted
    assert "/api/images" in formatted


# --- 4. Cloud upload limits -------------------------------------------------


def test_cloud_upload_limits_streaming_and_pixel_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, db, _ = _reload_cloud_app(data_dir)

    tok = "img_upload_tok"
    with TestClient(app, base_url="https://imagen.example.com") as client:
        _insert_token(db, tok)
        headers = {"Authorization": f"Bearer {tok}"}

        # 1. Valid small PNG works
        good_png = _make_png((24, 24))
        ok = client.post(
            "/api/images",
            headers=headers,
            files=[("files", ("ok.png", good_png, "image/png"))],
        )
        assert ok.status_code == 200
        assert len(ok.json()["images"]) == 1

        # 2. >50 MP image rejected from header before decoding pixels
        huge_dim_png = _make_png((10000, 6000))  # 60,000,000 pixels, tiny compressed file
        assert len(huge_dim_png) < 200_000
        px_resp = client.post(
            "/api/images",
            headers=headers,
            files=[("files", ("huge-dim.png", huge_dim_png, "image/png"))],
        )
        assert px_resp.status_code == 413

        # 3. >50 MB single file rejected with 413 while streaming chunks
        from app.routes import images as images_route

        monkeypatch.setattr(images_route, "CLOUD_MAX_FILE_BYTES", 1024)
        monkeypatch.setattr(images_route, "CLOUD_MAX_REQUEST_BYTES", 4096)

        big_file_resp = client.post(
            "/api/images",
            headers={**headers, "Content-Length": "10"},  # lying header is ignored
            files=[("files", ("big.png", b"x" * 2048, "image/png"))],
        )
        assert big_file_resp.status_code == 413

        # 4. >200 MB total request across multiple files rejected with 413
        valid_1600 = _make_png((200, 200), (1, 2, 3))
        if len(valid_1600) < 1600:
            # Build a multi-color PNG so compressed size exceeds 1600 bytes
            img = Image.frombytes("RGB", (128, 128), os.urandom(128 * 128 * 3))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            valid_1600 = buf.getvalue()
        file_limit = len(valid_1600) + 100
        req_limit = len(valid_1600) + 500
        monkeypatch.setattr(images_route, "CLOUD_MAX_FILE_BYTES", file_limit)
        monkeypatch.setattr(images_route, "CLOUD_MAX_REQUEST_BYTES", req_limit)
        multi_resp = client.post(
            "/api/images",
            headers=headers,
            files=[
                ("files", ("a.png", valid_1600, "image/png")),
                ("files", ("b.png", b"b" * 1000, "image/png")),
            ],
        )
        assert multi_resp.status_code == 413

        # 5. /api/images/import enforces cloud file & pixel limits
        import_big = client.post(
            "/api/images/import",
            headers=headers,
            files=[("files", ("big.png", b"x" * (file_limit + 100), "image/png"))],
        )
        assert import_big.status_code == 413

        import_px = client.post(
            "/api/images/import",
            headers=headers,
            files=[("files", ("huge.png", huge_dim_png, "image/png"))],
        )
        assert import_px.status_code == 413

        # 6. CloudGate ASGI raw-stream cap aborts mid-stream without trusting Content-Length
        import app.cloud_gate as cloud_gate_mod

        monkeypatch.setattr(cloud_gate_mod, "_MAX_RAW_UPLOAD_BYTES", 500)
        raw_cap_resp = client.post(
            "/api/images",
            headers={**headers, "Content-Length": "10"},
            files=[("files", ("stream.png", valid_1600, "image/png"))],
        )
        assert raw_cap_resp.status_code == 413


def test_client_ip_header_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    monkeypatch.setenv("IMAGEN_CLIENT_IP_HEADER", "Fly-Client-IP")
    app, db, _ = _reload_cloud_app(data_dir)
    from app.cloud_gate import client_ip

    @app.get("/api/_test/ip")
    def _ip(request: Request):
        return {"ip": client_ip(request)}

    app.router.routes.insert(0, app.router.routes.pop())

    tok = "img_ip_tok"
    with TestClient(app, base_url="https://imagen.example.com") as client:
        _insert_token(db, tok)
        r1 = client.get(
            "/api/_test/ip",
            headers={"Authorization": f"Bearer {tok}", "Fly-Client-IP": "203.0.113.9, 10.0.0.1"},
        )
        assert r1.status_code == 200
        assert r1.json() == {"ip": "203.0.113.9"}


# --- 5. last_seen_at / last_used_at 10-minute throttle ----------------------


def test_last_seen_and_last_used_throttled_to_10_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moto_endpoint: str
) -> None:
    data_dir, _, _ = _base_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, db, _ = _reload_cloud_app(data_dir)

    sess_tok = "session_throttle_tok"
    api_tok = "img_throttle_tok"

    with TestClient(app, base_url="https://imagen.example.com") as client:
        sid = _insert_session(db, sess_tok)
        tid = _insert_token(db, api_tok)

        # First request writes last_seen_at / last_used_at
        client.cookies.set("__Host-imagen", sess_tok)
        assert client.get("/api/images").status_code == 200
        assert client.get("/api/images", headers={"Authorization": f"Bearer {api_tok}"}).status_code == 200

        with db.get_conn() as conn:
            seen_1 = conn.execute(
                "SELECT last_seen_at FROM auth_sessions WHERE id = ?", (sid,)
            ).fetchone()["last_seen_at"]
            used_1 = conn.execute(
                "SELECT last_used_at FROM auth_tokens WHERE id = ?", (tid,)
            ).fetchone()["last_used_at"]
        assert seen_1 is not None
        assert used_1 is not None

        # Immediate second request does NOT rewrite the timestamps
        assert client.get("/api/images").status_code == 200
        assert client.get("/api/images", headers={"Authorization": f"Bearer {api_tok}"}).status_code == 200

        with db.get_conn() as conn:
            seen_2 = conn.execute(
                "SELECT last_seen_at FROM auth_sessions WHERE id = ?", (sid,)
            ).fetchone()["last_seen_at"]
            used_2 = conn.execute(
                "SELECT last_used_at FROM auth_tokens WHERE id = ?", (tid,)
            ).fetchone()["last_used_at"]
        assert seen_2 == seen_1
        assert used_2 == used_1

        # Backdate timestamps > 10 minutes; next request updates them
        stale = (datetime.now(timezone.utc) - timedelta(minutes=11)).isoformat(
            timespec="microseconds"
        )
        with db.get_conn() as conn:
            conn.execute("UPDATE auth_sessions SET last_seen_at = ? WHERE id = ?", (stale, sid))
            conn.execute("UPDATE auth_tokens SET last_used_at = ? WHERE id = ?", (stale, tid))

        assert client.get("/api/images").status_code == 200
        assert client.get("/api/images", headers={"Authorization": f"Bearer {api_tok}"}).status_code == 200

        with db.get_conn() as conn:
            seen_3 = conn.execute(
                "SELECT last_seen_at FROM auth_sessions WHERE id = ?", (sid,)
            ).fetchone()["last_seen_at"]
            used_3 = conn.execute(
                "SELECT last_used_at FROM auth_tokens WHERE id = ?", (tid,)
            ).fetchone()["last_used_at"]
        assert seen_3 != stale and seen_3 > seen_1
        assert used_3 != stale and used_3 > used_1


def test_static_web_asset_rejects_traversal_segments():
    from app.cloud_gate import _is_static_web_asset

    assert _is_static_web_asset("/assets/app.js") is True
    assert _is_static_web_asset("/assets/app..v2.js") is True
    assert _is_static_web_asset("/assets/../secret") is False
    assert _is_static_web_asset("/assets/sub/../secret.js") is False
    assert _is_static_web_asset("/assets/..") is False
    assert _is_static_web_asset("/assets/foo\\bar.js") is False
