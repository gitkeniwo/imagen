"""Mandatory P2 permission matrix test for every registered cloud-mode route."""
from __future__ import annotations

import base64
import hashlib
import importlib
import json
import secrets
import struct
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Mount

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

PUBLIC_URL = "http://localhost:47955"
PUBLIC_HOST = "localhost:47955"
PUBLIC_ORIGIN = "http://localhost:47955"

PRINCIPALS = (
    "unauthenticated",
    "passkey",
    "token",
    "revoked_token",
    "expired_token",
    "recovery",
)


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


class _SoftwarePasskey:
    """Real ECDSA P-256 WebAuthn software authenticator for setup/login."""

    def __init__(self) -> None:
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(32)
        self.user_handle: bytes | None = None

    def _cose_public_key(self) -> bytes:
        nums = self.private_key.public_key().public_numbers()
        return cbor2.dumps({
            1: 2,
            3: -7,
            -1: 1,
            -2: nums.x.to_bytes(32, "big"),
            -3: nums.y.to_bytes(32, "big"),
        })

    def create_credential(self, options: dict, *, origin: str) -> dict:
        self.user_handle = _b64u_decode(options["user"]["id"])
        rp_id_hash = hashlib.sha256(options["rp"]["id"].encode("utf-8")).digest()
        flags = 0x01 | 0x04 | 0x08 | 0x10 | 0x40
        attested_data = (
            b"\x00" * 16
            + struct.pack(">H", len(self.credential_id))
            + self.credential_id
            + self._cose_public_key()
        )
        auth_data = rp_id_hash + bytes([flags]) + struct.pack(">I", 0) + attested_data
        attestation_obj = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        client_data_json = json.dumps({
            "type": "webauthn.create",
            "challenge": options["challenge"],
            "origin": origin,
            "crossOrigin": False,
        }).encode("utf-8")
        return {
            "id": _b64u_encode(self.credential_id),
            "rawId": _b64u_encode(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64u_encode(client_data_json),
                "attestationObject": _b64u_encode(attestation_obj),
                "transports": ["internal"],
            },
        }

    def get_assertion(self, options: dict, *, origin: str) -> dict:
        rp_id_hash = hashlib.sha256(options["rpId"].encode("utf-8")).digest()
        flags = 0x01 | 0x04 | 0x08 | 0x10
        auth_data = rp_id_hash + bytes([flags]) + struct.pack(">I", 1)
        client_data_json = json.dumps({
            "type": "webauthn.get",
            "challenge": options["challenge"],
            "origin": origin,
            "crossOrigin": False,
        }).encode("utf-8")
        signature = self.private_key.sign(
            auth_data + hashlib.sha256(client_data_json).digest(),
            ec.ECDSA(hashes.SHA256()),
        )
        return {
            "id": _b64u_encode(self.credential_id),
            "rawId": _b64u_encode(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": _b64u_encode(client_data_json),
                "authenticatorData": _b64u_encode(auth_data),
                "signature": _b64u_encode(signature),
                "userHandle": _b64u_encode(self.user_handle or b"owner"),
            },
        }


def _row(
    unauthenticated: str,
    passkey: str,
    token: str,
    revoked_token: str,
    expired_token: str,
    recovery: str,
) -> dict[str, str]:
    return {
        "unauthenticated": unauthenticated,
        "passkey": passkey,
        "token": token,
        "revoked_token": revoked_token,
        "expired_token": expired_token,
        "recovery": recovery,
    }


_HEALTH = _row("allow", "allow", "allow", "allow", "allow", "allow")
_PUBLIC_API = _row(
    "allow", "allow", "allow", "401_auth", "401_auth", "allow"
)
_PROTECTED_WEB = _row(
    "redirect_login", "allow", "allow", "401_auth", "401_auth", "allow"
)
_SETUP_ONLY = _row(
    "401_auth", "403_setup", "403_setup", "401_auth", "401_auth", "403_setup"
)
_PASSKEY_ONLY = _row(
    "401_auth", "allow", "403_passkey", "401_auth", "401_auth", "403_passkey"
)
_PASSKEY_OR_RECOVERY = _row(
    "401_auth", "allow", "403_passkey", "401_auth", "401_auth", "allow"
)
_ANY_AUTH = _row(
    "401_auth", "allow", "allow", "401_auth", "401_auth", "allow"
)
_TOKEN_OR_PASSKEY = _row(
    "401_auth", "allow", "allow", "401_auth", "401_auth", "403_passkey"
)

# Exhaustive authorization matrix for every APIRoute registered in cloud mode.
# Any new route added to the app MUST be classified here or the test fails.
EXPECTED_MATRIX: dict[tuple[str, str], dict[str, str]] = {
    # Transfer (upload from a Mac / export)
    ("POST", "/api/transfer/preview"): _TOKEN_OR_PASSKEY,
    ("POST", "/api/transfer/begin"): _TOKEN_OR_PASSKEY,
    ("POST", "/api/transfer/{transfer_id}/manifest"): _TOKEN_OR_PASSKEY,
    ("PUT", "/api/transfer/{transfer_id}/blob/{sha256}"): _TOKEN_OR_PASSKEY,
    ("PUT", "/api/transfer/{transfer_id}/thumb/{sha256}"): _TOKEN_OR_PASSKEY,
    ("POST", "/api/transfer/{transfer_id}/stage"): _TOKEN_OR_PASSKEY,
    ("POST", "/api/transfer/{transfer_id}/commit"): _TOKEN_OR_PASSKEY,
    ("POST", "/api/transfer/{transfer_id}/cancel"): _TOKEN_OR_PASSKEY,
    ("GET", "/api/transfer/export"): _TOKEN_OR_PASSKEY,
    ("POST", "/api/transfer/rebind"): _TOKEN_OR_PASSKEY,
    ("PUT", "/api/storage/upload-source"): _TOKEN_OR_PASSKEY,

    # Health + Web SPA
    ("GET", "/api/health"): _HEALTH,
    ("GET", "/"): _PROTECTED_WEB,
    ("GET", "/{full_path:path}"): _PROTECTED_WEB,

    # Session & Auth
    ("GET", "/api/session"): _ANY_AUTH,
    ("GET", "/api/auth/state"): _PUBLIC_API,
    ("POST", "/api/auth/setup/begin"): _PUBLIC_API,
    ("POST", "/api/auth/setup/finish"): _SETUP_ONLY,
    ("POST", "/api/auth/register/options"): _PASSKEY_OR_RECOVERY,
    ("POST", "/api/auth/register/verify"): _PASSKEY_OR_RECOVERY,
    ("POST", "/api/auth/login/options"): _PUBLIC_API,
    ("POST", "/api/auth/login/verify"): _PUBLIC_API,
    ("POST", "/api/auth/recovery"): _PUBLIC_API,
    ("POST", "/api/auth/recovery/regenerate"): _PASSKEY_OR_RECOVERY,
    ("POST", "/api/auth/logout"): _PASSKEY_OR_RECOVERY,
    ("GET", "/api/auth/access"): _PASSKEY_OR_RECOVERY,
    ("PATCH", "/api/auth/passkeys/{passkey_id}"): _PASSKEY_OR_RECOVERY,
    ("DELETE", "/api/auth/passkeys/{passkey_id}"): _PASSKEY_OR_RECOVERY,
    ("DELETE", "/api/auth/sessions/{session_id}"): _PASSKEY_OR_RECOVERY,
    ("DELETE", "/api/auth/sessions"): _PASSKEY_OR_RECOVERY,
    ("POST", "/api/auth/tokens"): _PASSKEY_ONLY,
    ("DELETE", "/api/auth/tokens/{token_id}"): _PASSKEY_ONLY,

    # Storage & Limits
    ("GET", "/api/storage"): _ANY_AUTH,
    ("POST", "/api/storage/test"): _PASSKEY_ONLY,
    ("PATCH", "/api/storage/name"): _ANY_AUTH,
    ("GET", "/api/limits"): _ANY_AUTH,
    ("PUT", "/api/limits"): _PASSKEY_ONLY,

    # Settings & Providers
    ("GET", "/api/settings/library"): _ANY_AUTH,
    ("GET", "/api/settings/vertex"): _ANY_AUTH,
    ("PUT", "/api/settings/vertex"): _ANY_AUTH,
    ("POST", "/api/settings/library/switch"): _ANY_AUTH,
    ("GET", "/api/providers"): _ANY_AUTH,
    ("PUT", "/api/providers/gemini/key"): _ANY_AUTH,
    ("DELETE", "/api/providers/gemini/key"): _ANY_AUTH,
    ("PUT", "/api/providers/{provider_id}"): _ANY_AUTH,
    ("POST", "/api/providers/{provider_id}/check"): _ANY_AUTH,

    # Images
    ("POST", "/api/images"): _ANY_AUTH,
    ("POST", "/api/images/import"): _ANY_AUTH,
    ("GET", "/api/images/records"): _ANY_AUTH,
    ("POST", "/api/images/convert"): _ANY_AUTH,
    ("POST", "/api/images/convert/undo"): _ANY_AUTH,
    ("GET", "/api/images"): _ANY_AUTH,
    ("GET", "/api/images/timeline"): _ANY_AUTH,
    ("GET", "/api/images/ids"): _ANY_AUTH,
    ("GET", "/api/images/lookup"): _ANY_AUTH,
    ("GET", "/api/images/batch-download"): _ANY_AUTH,
    ("GET", "/api/images/bin"): _ANY_AUTH,
    ("POST", "/api/images/bin/empty"): _ANY_AUTH,
    ("GET", "/api/images/{image_id}/derived"): _ANY_AUTH,
    ("GET", "/api/images/{image_id}/file"): _ANY_AUTH,
    ("GET", "/api/images/{image_id}/thumb"): _ANY_AUTH,
    ("PATCH", "/api/images/{image_id}"): _ANY_AUTH,
    ("DELETE", "/api/images/{image_id}"): _ANY_AUTH,
    ("POST", "/api/images/{image_id}/restore"): _ANY_AUTH,
    ("DELETE", "/api/images/{image_id}/purge"): _ANY_AUTH,

    # Generate & Generations
    ("GET", "/api/generate/progress/{cid}"): _ANY_AUTH,
    ("GET", "/api/generate/wait"): _ANY_AUTH,
    ("POST", "/api/generate/cancel/{cid}"): _ANY_AUTH,
    ("POST", "/api/generate"): _ANY_AUTH,
    ("POST", "/api/generations/manual"): _ANY_AUTH,
    ("POST", "/api/generations/batch-summary"): _ANY_AUTH,
    ("POST", "/api/generations/batch-edit"): _ANY_AUTH,
    ("PATCH", "/api/generations/{gen_id}"): _ANY_AUTH,
    ("GET", "/api/generations"): _ANY_AUTH,
    ("GET", "/api/generations/timeline"): _ANY_AUTH,
    ("GET", "/api/generations/ids"): _ANY_AUTH,
    ("GET", "/api/generations/series-position"): _ANY_AUTH,
    ("GET", "/api/generations/image-series"): _ANY_AUTH,
    ("GET", "/api/generations/by-image/{image_id}"): _ANY_AUTH,
    ("GET", "/api/generations/by-output/{image_id}"): _ANY_AUTH,
    ("PATCH", "/api/generations/by-client/{client_task_id}/marker"): _ANY_AUTH,
    ("GET", "/api/generations/{gen_id}"): _ANY_AUTH,

    # Stats, Tags, Drafts, Series
    ("GET", "/api/stats"): _ANY_AUTH,
    ("GET", "/api/tags"): _ANY_AUTH,
    ("POST", "/api/tags"): _ANY_AUTH,
    ("PATCH", "/api/tags/{tag_id}"): _ANY_AUTH,
    ("DELETE", "/api/tags/{tag_id}"): _ANY_AUTH,
    ("POST", "/api/tags/batch"): _ANY_AUTH,
    ("GET", "/api/drafts"): _ANY_AUTH,
    ("GET", "/api/drafts/timeline"): _ANY_AUTH,
    ("GET", "/api/drafts/{draft_id}"): _ANY_AUTH,
    ("POST", "/api/drafts"): _ANY_AUTH,
    ("PATCH", "/api/drafts/{draft_id}"): _ANY_AUTH,
    ("DELETE", "/api/drafts/{draft_id}"): _ANY_AUTH,
    ("GET", "/api/series"): _ANY_AUTH,
    ("GET", "/api/series/membership"): _ANY_AUTH,
    ("GET", "/api/series/import/preview"): _ANY_AUTH,
    ("POST", "/api/series/import"): _ANY_AUTH,
    ("POST", "/api/series"): _ANY_AUTH,
    ("GET", "/api/series/{series_id}"): _ANY_AUTH,
    ("PATCH", "/api/series/{series_id}"): _ANY_AUTH,
    ("PUT", "/api/series/{series_id}/marks/{image_id}"): _ANY_AUTH,
    ("POST", "/api/series/{series_id}/marks/clear"): _ANY_AUTH,
    ("DELETE", "/api/series/{series_id}"): _ANY_AUTH,
    ("POST", "/api/series/unassign"): _ANY_AUTH,
    ("POST", "/api/series/{series_id}/assign"): _ANY_AUTH,
    ("GET", "/api/series/{series_id}/generations"): _ANY_AUTH,
    ("POST", "/api/series/{series_id}/reorder"): _ANY_AUTH,
    ("POST", "/api/series/{series_id}/reorder/reset"): _ANY_AUTH,
    ("POST", "/api/series/{series_id}/reorder/restore"): _ANY_AUTH,
    ("GET", "/api/series/{series_id}/order"): _ANY_AUTH,
    ("GET", "/api/series/{series_id}/versions"): _ANY_AUTH,
}


@pytest.fixture(scope="module", autouse=True)
def _isolate_sys_modules():
    """Keep cloud app/moto/webauthn imports isolated from sibling test modules."""
    pre_existing = set(sys.modules.keys())
    yield
    if "app.blobstore" in sys.modules:
        sys.modules["app.blobstore"].set_blob_store(None)
    if "app.cloud_config" in sys.modules:
        sys.modules["app.cloud_config"].set_cloud_config(None)
    prefixes = ("app", "boto3", "botocore", "s3transfer", "webauthn")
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
    try:
        yield f"http://127.0.0.1:{server._server.port}"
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
    return dist


def _boot_cloud_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str
):
    data_dir = tmp_path / "cloud_data"
    dist_dir = _make_synthetic_dist(tmp_path)
    bucket_name = f"imagen-media-{uuid.uuid4().hex[:10]}"
    _create_bucket(moto_endpoint, bucket_name)

    monkeypatch.setenv("IMAGEN_MODE", "cloud")
    monkeypatch.setenv("IMAGEN_CLOUD_DEV", "1")
    monkeypatch.setenv("IMAGEN_PUBLIC_URL", PUBLIC_URL)
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("IMAGEN_FRONTEND_DIST", str(dist_dir))
    monkeypatch.setenv("IMAGEN_S3_ENDPOINT", moto_endpoint)
    monkeypatch.setenv("IMAGEN_S3_REGION", "auto")
    monkeypatch.setenv("IMAGEN_S3_BUCKET", bucket_name)
    monkeypatch.setenv("IMAGEN_S3_PATH_STYLE", "1")
    monkeypatch.setenv("IMAGEN_S3_ACCESS_KEY_ID", "test-ak")
    monkeypatch.setenv("IMAGEN_S3_SECRET_ACCESS_KEY", "test-sk")
    monkeypatch.setenv("IMAGEN_SERVE_WEB", "1")
    monkeypatch.setenv("IMAGEN_SETUP_CODE", "setup-code-at-least-16-chars")
    monkeypatch.setenv("IMAGEN_CLIENT_IP_HEADER", "X-Forwarded-For")
    for var in (
        "IMAGEN_BACKUP_S3_ENDPOINT",
        "IMAGEN_BACKUP_S3_REGION",
        "IMAGEN_BACKUP_S3_BUCKET",
        "IMAGEN_BACKUP_S3_PATH_STYLE",
        "IMAGEN_BACKUP_S3_ACCESS_KEY_ID",
        "IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY",
        "IMAGEN_BIND_HOST",
        "IMAGEN_GEMINI_API_KEY",
        "IMAGEN_SECRETS_PATH",
        "IMAGEN_GOOGLE_CREDENTIALS_JSON",
        "IMAGEN_ACCESS_CODE",
        "IMAGEN_LIBRARY_MODE",
    ):
        monkeypatch.delenv(var, raising=False)

    import app.blobstore as blobstore
    import app.cloud_config as cloud_config
    import app.db as db

    blobstore.set_blob_store(None)
    cloud_config.set_cloud_config(None)
    db.DATA_DIR = data_dir
    db.IMAGES_DIR = data_dir / "images"
    db.THUMBS_DIR = data_dir / "thumbs"
    db.DB_PATH = data_dir / "app.db"

    import app.cloud_auth as cloud_auth

    cloud_auth.get_challenge_store().clear()
    cloud_auth.get_rate_limiter().reset_all()

    import app.main as main_mod

    importlib.reload(main_mod)
    return main_mod.app, db, cloud_config, cloud_auth


def _build_request_kwargs(
    method: str,
    path: str,
    *,
    cloud_auth_mod,
    principal: str,
    expected: str,
) -> tuple[str, dict[str, Any]]:
    """Return concrete (request_path, kwargs) for a registered route."""
    concrete_path = (
        path.replace("{full_path:path}", "library")
        .replace("{provider_id}", "nonexistent")
        .replace("{image_id}", "999999")
        .replace("{cid}", "nonexistent-cid")
        .replace("{gen_id}", "999999")
        .replace("{client_task_id}", "nonexistent-task")
        .replace("{tag_id}", "999999")
        .replace("{draft_id}", "999999")
        .replace("{series_id}", "999999")
        .replace("{passkey_id}", "nonexistent-passkey")
        .replace("{session_id}", "nonexistent-session")
        .replace("{token_id}", "nonexistent-token")
        .replace("{transfer_id}", "0" * 32)
        .replace("{sha256}", "a" * 64)
    )

    kwargs: dict[str, Any] = {}
    if (method, path) == ("GET", "/api/images/lookup"):
        kwargs["params"] = {"ids": "999999"}
    elif (method, path) == ("GET", "/api/images/batch-download"):
        kwargs["params"] = {"ids": "999999"}
    elif (method, path) == ("GET", "/api/generate/wait"):
        kwargs["params"] = {"timeout": "0"}
    elif (method, path) == ("GET", "/api/series/import/preview"):
        kwargs["params"] = {"tag": "999999"}
    elif (method, path) == ("DELETE", "/api/auth/sessions"):
        # Require others=0 so allowed callers reach the handler without revoking active test sessions.
        kwargs["params"] = {"others": "0"}

    if (method, path) == ("POST", "/api/auth/setup/begin"):
        kwargs["json"] = {"code": "setup-code-at-least-16-chars"}
    elif (method, path) == ("POST", "/api/auth/setup/finish"):
        kwargs["json"] = {}
    elif (method, path) == ("POST", "/api/auth/register/verify"):
        kwargs["json"] = {"challenge_id": "nonexistent", "credential": {}}
    elif (method, path) == ("POST", "/api/auth/login/verify"):
        kwargs["json"] = {"challenge_id": "nonexistent", "credential": {}}
    elif (method, path) == ("POST", "/api/auth/recovery"):
        code = (
            cloud_auth_mod.regenerate_recovery_code()
            if expected == "allow"
            else "AAAA-BBBB-CCCC-DDDD-EEEE-FFFF"
        )
        kwargs["json"] = {"code": code}
    elif (method, path) == ("PATCH", "/api/auth/passkeys/{passkey_id}"):
        kwargs["json"] = {"name": "Renamed"}
    elif (method, path) == ("POST", "/api/auth/tokens"):
        kwargs["json"] = {"name": "Matrix Temp Token", "expires_days": 90}
    elif (method, path) == ("PATCH", "/api/storage/name"):
        kwargs["json"] = {"name": "Cloud Studio"}
    elif (method, path) == ("PUT", "/api/limits"):
        kwargs["json"] = {"daily_limit": 100}
    elif (method, path) == ("PUT", "/api/settings/vertex"):
        kwargs["json"] = {"project": "", "location": "global"}
    elif (method, path) == ("POST", "/api/settings/library/switch"):
        kwargs["json"] = {"index": 0, "id": "0" * 16, "force": False}
    elif (method, path) == ("PUT", "/api/providers/gemini/key"):
        kwargs["json"] = {"key": "dummy-key"}
    elif (method, path) == ("PUT", "/api/providers/{provider_id}"):
        kwargs["json"] = {"enabled": True}
    elif (method, path) == ("POST", "/api/images/convert"):
        kwargs["json"] = {"imageIds": [], "to": "imported"}
    elif (method, path) == ("POST", "/api/images/convert/undo"):
        kwargs["json"] = {"snapshots": []}
    elif (method, path) == ("PATCH", "/api/images/{image_id}"):
        kwargs["json"] = {"starred": True}
    elif (method, path) == ("POST", "/api/generate"):
        kwargs["json"] = {
            "provider": "vertex",
            "model": "gemini-3-pro-image",
            "prompt": "matrix check",
        }
    elif (method, path) == ("POST", "/api/generations/manual"):
        kwargs["json"] = {"prompt": "matrix manual", "model": "gemini-3-pro-image"}
    elif (method, path) == ("POST", "/api/generations/batch-summary"):
        kwargs["json"] = {"imageIds": []}
    elif (method, path) == ("POST", "/api/generations/batch-edit"):
        kwargs["json"] = {"imageIds": []}
    elif (method, path) == ("PATCH", "/api/generations/{gen_id}"):
        kwargs["json"] = {"prompt": "x", "model": "gemini-3-pro-image"}
    elif (method, path) == ("PATCH", "/api/generations/by-client/{client_task_id}/marker"):
        kwargs["json"] = {"markerColor": None}
    elif (method, path) == ("POST", "/api/tags"):
        kwargs["json"] = {"name": ""}
    elif (method, path) == ("PATCH", "/api/tags/{tag_id}"):
        kwargs["json"] = {"name": "x"}
    elif (method, path) == ("POST", "/api/tags/batch"):
        kwargs["json"] = {"imageIds": [], "tagIds": [], "op": "add"}
    elif (method, path) == ("POST", "/api/drafts"):
        kwargs["json"] = {"prompt": "matrix draft"}
    elif (method, path) == ("PATCH", "/api/drafts/{draft_id}"):
        kwargs["json"] = {"prompt": "x"}
    elif (method, path) == ("POST", "/api/series/import"):
        kwargs["json"] = {"tagId": 999999, "name": "s"}
    elif (method, path) == ("POST", "/api/series"):
        kwargs["json"] = {"kind": "series", "name": ""}
    elif (method, path) == ("PATCH", "/api/series/{series_id}"):
        kwargs["json"] = {"name": "x"}
    elif (method, path) == ("PUT", "/api/series/{series_id}/marks/{image_id}"):
        kwargs["json"] = {"kind": "pick"}
    elif (method, path) == ("POST", "/api/series/{series_id}/marks/clear"):
        kwargs["json"] = {"kind": "pick"}
    elif (method, path) == ("POST", "/api/series/unassign"):
        kwargs["json"] = {"generationIds": [], "draftIds": [], "imageIds": []}
    elif (method, path) == ("POST", "/api/series/{series_id}/assign"):
        kwargs["json"] = {"generationIds": [], "draftIds": [], "imageIds": []}
    elif (method, path) == ("POST", "/api/series/{series_id}/reorder"):
        kwargs["json"] = {"generationIds": []}
    elif (method, path) == ("POST", "/api/series/{series_id}/reorder/restore"):
        kwargs["json"] = {"generationIds": []}

    return concrete_path, kwargs


def _assert_outcome(res, *, method: str, path: str, principal: str, expected: str) -> None:
    ctx = f"{method} {path} [{principal}] (got {res.status_code}: {res.text[:200]})"
    if expected == "allow":
        assert res.status_code not in (401, 403), f"Expected handler access, got auth rejection on {ctx}"
        assert res.status_code < 500, f"Unexpected 5xx on {ctx}"
    elif expected == "redirect_login":
        assert res.status_code == 302, f"Expected 302 redirect to /login on {ctx}"
        assert res.headers.get("location") == "/login", f"Unexpected redirect target on {ctx}"
    elif expected == "401_auth":
        assert res.status_code == 401, f"Expected 401 auth_required on {ctx}"
        assert res.json().get("detail") == "auth_required", f"Unexpected 401 detail on {ctx}"
    elif expected == "403_passkey":
        assert res.status_code == 403, f"Expected 403 passkey_required on {ctx}"
        assert res.json().get("detail") == "passkey_required", f"Unexpected 403 detail on {ctx}"
    elif expected == "403_setup":
        assert res.status_code == 403, f"Expected 403 setup_session_required on {ctx}"
        assert res.json().get("detail") == "setup_session_required", f"Unexpected 403 detail on {ctx}"
    else:
        raise AssertionError(f"Unknown expected outcome {expected!r} for {ctx}")


def test_expected_matrix_schema_is_complete() -> None:
    """Every entry in EXPECTED_MATRIX must specify all 6 principals and valid outcomes."""
    valid_outcomes = {"allow", "redirect_login", "401_auth", "403_passkey", "403_setup"}
    for route_key, row in EXPECTED_MATRIX.items():
        assert set(row.keys()) == set(PRINCIPALS), f"Incomplete principals for {route_key}"
        for principal, outcome in row.items():
            assert outcome in valid_outcomes, f"Invalid outcome {outcome!r} for {route_key} [{principal}]"


def test_cloud_permission_matrix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str
) -> None:
    """Enumerate every registered cloud-mode route and verify all 6 principals."""
    app, db, cloud_config, cloud_auth = _boot_cloud_app(monkeypatch, tmp_path, moto_endpoint)

    registered: set[tuple[str, str]] = set()
    for route in app.routes:
        if isinstance(route, APIRoute):
            for method in route.methods or ():
                if method not in ("HEAD", "OPTIONS"):
                    registered.add((method, route.path))
        else:
            assert isinstance(route, Mount) and route.path == "/assets", (
                f"Unexpected non-APIRoute registered in cloud mode: {route!r}"
            )

    expected_keys = set(EXPECTED_MATRIX.keys())
    missing = sorted(registered - expected_keys)
    extra = sorted(expected_keys - registered)
    assert not missing and not extra, (
        "EXPECTED_MATRIX does not match registered cloud routes!\n"
        f"Missing from EXPECTED_MATRIX: {missing}\n"
        f"Extra in EXPECTED_MATRIX: {extra}"
    )

    cookie_key = "imagen_cloud"

    with TestClient(app, base_url=PUBLIC_URL, follow_redirects=False) as client:
        # 1. Complete initial setup via real WebAuthn flow.
        origin_headers = {"Host": PUBLIC_HOST, "Origin": PUBLIC_ORIGIN}
        assert client.post(
            "/api/auth/setup/begin",
            json={"code": "setup-code-at-least-16-chars"},
            headers=origin_headers,
        ).status_code == 200

        reg_opts = client.post("/api/auth/register/options", headers=origin_headers).json()
        pk = _SoftwarePasskey()
        cred = pk.create_credential(reg_opts["options"], origin=PUBLIC_ORIGIN)
        assert client.post(
            "/api/auth/register/verify",
            json={"challenge_id": reg_opts["challenge_id"], "credential": cred, "name": "Matrix Key"},
            headers=origin_headers,
        ).status_code == 200

        rec_res = client.post("/api/auth/recovery/regenerate", headers=origin_headers)
        assert rec_res.status_code == 200
        recovery_code = rec_res.json()["code"]

        assert client.post("/api/auth/setup/finish", json={}, headers=origin_headers).status_code == 200
        client.cookies.clear()

        # 2. Acquire real passkey session cookie via WebAuthn login.
        login_opts = client.post(
            "/api/auth/login/options",
            headers={**origin_headers, "X-Forwarded-For": "198.51.100.1"},
        ).json()
        assertion = pk.get_assertion(login_opts["options"], origin=PUBLIC_ORIGIN)
        login_res = client.post(
            "/api/auth/login/verify",
            json={"challenge_id": login_opts["challenge_id"], "credential": assertion, "remember": True},
            headers={**origin_headers, "X-Forwarded-For": "198.51.100.1"},
        )
        assert login_res.status_code == 200
        passkey_cookie = login_res.cookies.get(cookie_key)
        assert passkey_cookie
        client.cookies.clear()

        # 3. Issue active, revoked (via DELETE /api/auth/tokens/{id}), and expired Bearer tokens.
        passkey_headers = {
            "Host": PUBLIC_HOST,
            "Origin": PUBLIC_ORIGIN,
            "Cookie": f"{cookie_key}={passkey_cookie}",
        }
        tok_res = client.post(
            "/api/auth/tokens",
            json={"name": "Active Token", "expires_days": 90},
            headers=passkey_headers,
        )
        assert tok_res.status_code == 200
        active_token = tok_res.json()["token"]

        rev_res = client.post(
            "/api/auth/tokens",
            json={"name": "Revoked Token", "expires_days": 90},
            headers=passkey_headers,
        )
        assert rev_res.status_code == 200
        revoked_token = rev_res.json()["token"]
        revoked_id = rev_res.json()["id"]
        assert client.delete(
            f"/api/auth/tokens/{revoked_id}", headers=passkey_headers
        ).status_code == 200

        exp_res = client.post(
            "/api/auth/tokens",
            json={"name": "Expired Token", "expires_days": 90},
            headers=passkey_headers,
        )
        assert exp_res.status_code == 200
        expired_token = exp_res.json()["token"]
        expired_id = exp_res.json()["id"]
        past_iso = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="microseconds")
        with db.get_conn() as conn:
            conn.execute(
                "UPDATE auth_tokens SET expires_at = ? WHERE id = ?",
                (past_iso, expired_id),
            )
        client.cookies.clear()

        # 4. Acquire real recovery session cookie via POST /api/auth/recovery.
        rec_login = client.post(
            "/api/auth/recovery",
            json={"code": recovery_code, "remember": False},
            headers={**origin_headers, "X-Forwarded-For": "198.51.100.2"},
        )
        assert rec_login.status_code == 200
        recovery_cookie = rec_login.cookies.get(cookie_key)
        assert recovery_cookie
        client.cookies.clear()

        # 5. Exercise every (method, path) against all 6 principals.
        ip_counter = 10
        for method, path in sorted(registered):
            row = EXPECTED_MATRIX[(method, path)]
            for principal in PRINCIPALS:
                expected = row[principal]
                ip_counter += 1
                client_ip_val = f"203.0.113.{(ip_counter % 200) + 1}"

                headers: dict[str, str] = {
                    "Host": PUBLIC_HOST,
                    "X-Forwarded-For": client_ip_val,
                }
                if principal == "unauthenticated":
                    if method not in ("GET", "HEAD", "OPTIONS"):
                        headers["Origin"] = PUBLIC_ORIGIN
                elif principal == "passkey":
                    cookie_val = passkey_cookie
                    if (method, path) == ("POST", "/api/auth/logout"):
                        _, cookie_val, _ = cloud_auth.create_session("passkey", name="Throwaway Passkey")
                    headers["Origin"] = PUBLIC_ORIGIN
                    headers["Cookie"] = f"{cookie_key}={cookie_val}"
                elif principal == "recovery":
                    cookie_val = recovery_cookie
                    if (method, path) == ("POST", "/api/auth/logout"):
                        _, cookie_val, _ = cloud_auth.create_session("recovery", name="Throwaway Recovery")
                    headers["Origin"] = PUBLIC_ORIGIN
                    headers["Cookie"] = f"{cookie_key}={cookie_val}"
                elif principal == "token":
                    headers["Authorization"] = f"Bearer {active_token}"
                elif principal == "revoked_token":
                    headers["Authorization"] = f"Bearer {revoked_token}"
                elif principal == "expired_token":
                    headers["Authorization"] = f"Bearer {expired_token}"

                concrete_path, req_kwargs = _build_request_kwargs(
                    method,
                    path,
                    cloud_auth_mod=cloud_auth,
                    principal=principal,
                    expected=expected,
                )

                client.cookies.clear()
                res = client.request(method, concrete_path, headers=headers, **req_kwargs)
                client.cookies.clear()
                _assert_outcome(
                    res,
                    method=method,
                    path=path,
                    principal=principal,
                    expected=expected,
                )
