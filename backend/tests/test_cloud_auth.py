"""Tests for P2-B cloud authentication: passkeys, sessions, recovery codes, tokens, and rate limits."""
from __future__ import annotations

import base64
import hashlib
import importlib
import json
import logging
import os
import secrets
import struct
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import cbor2
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + pad)


class SoftwarePasskey:
    """Real ECDSA P-256 WebAuthn software authenticator for testing py_webauthn."""

    def __init__(self, *, user_handle: bytes | None = None) -> None:
        self.private_key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(32)
        self.user_handle = user_handle

    def _cose_public_key(self) -> bytes:
        nums = self.private_key.public_key().public_numbers()
        x_bytes = nums.x.to_bytes(32, "big")
        y_bytes = nums.y.to_bytes(32, "big")
        return cbor2.dumps({
            1: 2,   # EC2
            3: -7,  # ES256
            -1: 1,  # P-256
            -2: x_bytes,
            -3: y_bytes,
        })

    def create_credential(
        self,
        options: dict,
        *,
        origin: str,
        rp_id: str | None = None,
        uv: bool = True,
        up: bool = True,
        sign_count: int = 0,
        backed_up: bool = True,
    ) -> dict:
        effective_rp_id = rp_id if rp_id is not None else options["rp"]["id"]
        self.user_handle = _b64u_decode(options["user"]["id"])
        rp_id_hash = hashlib.sha256(effective_rp_id.encode("utf-8")).digest()
        flags = (
            (0x01 if up else 0x00)
            | (0x04 if uv else 0x00)
            | (0x08 if backed_up else 0x00)
            | (0x10 if backed_up else 0x00)
            | 0x40  # AT (attested credential data included)
        )
        cose_key = self._cose_public_key()
        attested_data = (
            b"\x00" * 16
            + struct.pack(">H", len(self.credential_id))
            + self.credential_id
            + cose_key
        )
        auth_data = rp_id_hash + bytes([flags]) + struct.pack(">I", sign_count) + attested_data
        attestation_obj = cbor2.dumps({
            "fmt": "none",
            "attStmt": {},
            "authData": auth_data,
        })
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

    def get_assertion(
        self,
        options: dict,
        *,
        origin: str,
        rp_id: str | None = None,
        uv: bool = True,
        up: bool = True,
        sign_count: int = 0,
        backed_up: bool = True,
    ) -> dict:
        effective_rp_id = rp_id if rp_id is not None else options["rpId"]
        rp_id_hash = hashlib.sha256(effective_rp_id.encode("utf-8")).digest()
        flags = (
            (0x01 if up else 0x00)
            | (0x04 if uv else 0x00)
            | (0x08 if backed_up else 0x00)
            | (0x10 if backed_up else 0x00)
        )
        auth_data = rp_id_hash + bytes([flags]) + struct.pack(">I", sign_count)
        client_data_json = json.dumps({
            "type": "webauthn.get",
            "challenge": options["challenge"],
            "origin": origin,
            "crossOrigin": False,
        }).encode("utf-8")
        client_data_hash = hashlib.sha256(client_data_json).digest()
        signature = self.private_key.sign(
            auth_data + client_data_hash,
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


@pytest.fixture(scope="module", autouse=True)
def _isolate_sys_modules():
    """Keep app/boto3/webauthn imports isolated from sibling test modules."""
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
    return dist


def _configure_cloud_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    moto_endpoint: str,
    *,
    public_url: str = "https://imagen.example.com",
    dev_mode: bool = False,
    bucket: str | None = None,
    setup_code: str | None = "setup-code-at-least-16-chars",
    client_ip_header: str | None = None,
) -> tuple[Path, str]:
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
    monkeypatch.setenv("IMAGEN_SERVE_WEB", "1")
    if dev_mode:
        monkeypatch.setenv("IMAGEN_CLOUD_DEV", "1")
    else:
        monkeypatch.delenv("IMAGEN_CLOUD_DEV", raising=False)
    if setup_code is not None:
        monkeypatch.setenv("IMAGEN_SETUP_CODE", setup_code)
    else:
        monkeypatch.delenv("IMAGEN_SETUP_CODE", raising=False)
    if client_ip_header is not None:
        monkeypatch.setenv("IMAGEN_CLIENT_IP_HEADER", client_ip_header)
    else:
        monkeypatch.delenv("IMAGEN_CLIENT_IP_HEADER", raising=False)
    return data_dir, bucket_name


def _reload_app(data_dir: Path):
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


def _complete_initial_setup(
    client: TestClient,
    *,
    origin: str = "https://imagen.example.com",
    setup_code: str = "setup-code-at-least-16-chars",
    passkey_name: str = "MacBook Touch ID",
) -> tuple[SoftwarePasskey, str]:
    headers = {"Origin": origin}
    res = client.post("/api/auth/setup/begin", json={"code": setup_code}, headers=headers)
    assert res.status_code == 200, res.text

    opts_res = client.post("/api/auth/register/options", headers=headers)
    assert opts_res.status_code == 200, opts_res.text
    opts_data = opts_res.json()

    pk = SoftwarePasskey()
    cred = pk.create_credential(opts_data["options"], origin=origin)
    reg_res = client.post(
        "/api/auth/register/verify",
        json={"challenge_id": opts_data["challenge_id"], "credential": cred, "name": passkey_name},
        headers=headers,
    )
    assert reg_res.status_code == 200, reg_res.text

    rec_res = client.post("/api/auth/recovery/regenerate", headers=headers)
    assert rec_res.status_code == 200, rec_res.text
    recovery_code = rec_res.json()["code"]

    fin_res = client.post("/api/auth/setup/finish", json={}, headers=headers)
    assert fin_res.status_code == 200, fin_res.text
    return pk, recovery_code


def test_local_mode_never_imports_webauthn_or_mounts_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    for name in list(sys.modules.keys()):
        if name == "webauthn" or name.startswith("webauthn."):
            sys.modules.pop(name, None)

    data_dir = tmp_path / "local_data"
    monkeypatch.delenv("IMAGEN_MODE", raising=False)
    monkeypatch.setenv("IMAGEN_DATA_DIR", str(data_dir))
    monkeypatch.setenv("IMAGEN_FRONTEND_DIST", str(_make_synthetic_dist(tmp_path)))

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

    with TestClient(main_mod.app, base_url="http://127.0.0.1") as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/auth/state").status_code == 404

    # Even importing cloud_auth directly must keep webauthn lazy-loaded.
    import app.cloud_auth  # noqa: F401
    assert not any(
        m == "webauthn" or m.startswith("webauthn.") for m in sys.modules
    )


def test_full_setup_flow_and_secret_hygiene(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str, caplog: pytest.LogCaptureFixture
):
    setup_code = "very-secret-setup-code-1234"
    data_dir, _ = _configure_cloud_env(
        monkeypatch, tmp_path, moto_endpoint, setup_code=setup_code
    )
    app, db, _cloud_config, _cloud_auth = _reload_app(data_dir)
    origin = "https://imagen.example.com"
    headers = {"Origin": origin}

    with caplog.at_level(logging.DEBUG):
        with TestClient(app, base_url=origin) as client:
            state = client.get("/api/auth/state")
            assert state.status_code == 200
            assert set(state.json().keys()) == {"setup_required", "library_name"}
            assert state.json()["setup_required"] is True

            # Wrong setup code fails.
            bad = client.post(
                "/api/auth/setup/begin", json={"code": "wrong-setup-code-1234"}, headers=headers
            )
            assert bad.status_code == 401

            # Right setup code issues 15-min session cookie (no Max-Age).
            ok = client.post(
                "/api/auth/setup/begin", json={"code": setup_code}, headers=headers
            )
            assert ok.status_code == 200
            assert ok.json() == {"ok": True}
            set_cookie = ok.headers["set-cookie"]
            assert "__Host-imagen=" in set_cookie
            assert "HttpOnly" in set_cookie
            assert "Secure" in set_cookie
            assert "SameSite=strict" in set_cookie.lower().replace("samesite=strict", "SameSite=strict")
            assert "Max-Age" not in set_cookie
            setup_cookie_token = client.cookies.get("__Host-imagen")
            assert setup_cookie_token

            # Setup session cannot access non-setup routes or finish prematurely.
            assert client.get("/api/auth/access").status_code == 403
            assert client.get("/api/images").status_code == 403
            assert client.post("/api/auth/setup/finish", headers=headers).status_code == 400

            # Register passkey.
            opts = client.post("/api/auth/register/options", headers=headers).json()
            assert opts["options"]["rp"]["id"] == "imagen.example.com"
            assert opts["options"]["authenticatorSelection"]["userVerification"] == "required"
            assert opts["options"]["authenticatorSelection"]["residentKey"] == "required"
            pk = SoftwarePasskey()
            cred = pk.create_credential(opts["options"], origin=origin)
            reg = client.post(
                "/api/auth/register/verify",
                json={"challenge_id": opts["challenge_id"], "credential": cred, "name": "Key 1"},
                headers=headers,
            )
            assert reg.status_code == 200
            reg_body = reg.json()
            assert reg_body["name"] == "Key 1"
            assert "public_key" not in reg_body
            assert "credential_id" not in reg_body

            # Still cannot finish without recovery code.
            assert client.post("/api/auth/setup/finish", headers=headers).status_code == 400

            # Generate recovery code (>= 120 bits entropy).
            rec = client.post("/api/auth/recovery/regenerate", headers=headers)
            assert rec.status_code == 200
            recovery_code = rec.json()["code"]
            assert len(recovery_code.replace("-", "")) >= 24

            # Finish setup: upgrades session to passkey and locks setup permanently.
            fin = client.post("/api/auth/setup/finish", headers=headers)
            assert fin.status_code == 200
            assert fin.json() == {"ok": True}
            final_cookie_token = client.cookies.get("__Host-imagen")
            assert final_cookie_token and final_cookie_token != setup_cookie_token

            # Now access works, state.setup_required is False, setup/begin permanently rejected.
            assert client.get("/api/auth/access").status_code == 200
            assert client.get("/api/auth/state").json()["setup_required"] is False
            assert (
                client.post("/api/auth/setup/begin", json={"code": setup_code}, headers=headers).status_code
                == 409
            )

            # Create an access token too, then check DB + logs for any plaintext leak.
            tok_res = client.post(
                "/api/auth/tokens", json={"name": "Mac App", "expires_days": 90}, headers=headers
            )
            assert tok_res.status_code == 200
            plaintext_tok = tok_res.json()["token"]

    # Verify DB stores only hashes, never plaintext secrets.
    with db.get_conn() as conn:
        dump = []
        for table in ("auth_passkeys", "auth_sessions", "auth_tokens", "auth_state"):
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                dump.append(str(dict(row)))
    db_text = "\n".join(dump)
    log_text = caplog.text
    for secret in (
        setup_code,
        recovery_code,
        recovery_code.replace("-", ""),
        setup_cookie_token,
        final_cookie_token,
        plaintext_tok,
    ):
        assert secret not in db_text
        assert secret not in log_text


def test_login_remember_synced_sign_count_and_negative_webauthn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str
):
    data_dir, _ = _configure_cloud_env(
        monkeypatch,
        tmp_path,
        moto_endpoint,
        public_url="http://localhost:8000",
        dev_mode=True,
    )
    app, db, _cloud_config, cloud_auth = _reload_app(data_dir)
    origin = "http://localhost:8000"
    headers = {"Origin": origin}

    with TestClient(app, base_url=origin) as setup_client:
        pk, _ = _complete_initial_setup(setup_client, origin=origin)

    # Login with remember=False -> session cookie (no Max-Age), ~24h DB expiry, sign_count 0->0.
    with TestClient(app, base_url=origin) as client1:
        opts = client1.post("/api/auth/login/options", headers=headers).json()
        assert opts["options"]["rpId"] == "localhost"
        assert opts["options"]["allowCredentials"] == []
        assert opts["options"]["userVerification"] == "required"

        assertion = pk.get_assertion(opts["options"], origin=origin, sign_count=0)
        res = client1.post(
            "/api/auth/login/verify",
            json={"challenge_id": opts["challenge_id"], "credential": assertion, "remember": False},
            headers=headers,
        )
        assert res.status_code == 200
        set_cookie = res.headers["set-cookie"]
        assert "imagen_cloud=" in set_cookie
        assert "Secure" not in set_cookie
        assert "Max-Age" not in set_cookie

        # Replay same challenge -> rejected (400).
        replay = client1.post(
            "/api/auth/login/verify",
            json={"challenge_id": opts["challenge_id"], "credential": assertion},
            headers=headers,
        )
        assert replay.status_code == 400

        # Second login with sign_count=0 (synced passkey) -> still allowed!
        opts2 = client1.post("/api/auth/login/options", headers=headers).json()
        assertion2 = pk.get_assertion(opts2["options"], origin=origin, sign_count=0)
        res2 = client1.post(
            "/api/auth/login/verify",
            json={"challenge_id": opts2["challenge_id"], "credential": assertion2, "remember": True},
            headers=headers,
        )
        assert res2.status_code == 200
        assert "Max-Age=2592000" in res2.headers["set-cookie"]

        # Logout revokes session and clears cookie.
        assert client1.post("/api/auth/logout", headers=headers).status_code == 200
        assert client1.get("/api/auth/access").status_code == 401

    # Negative WebAuthn checks: wrong origin, wrong rp_id, missing UV, failed challenge single-use.
    with TestClient(app, base_url=origin) as neg_client:
        for bad_kwargs in (
            {"origin": "https://evil.example.com"},
            {"origin": origin, "rp_id": "evil.example.com"},
            {"origin": origin, "uv": False},
        ):
            cloud_auth.get_rate_limiter().reset_all()
            opts = neg_client.post("/api/auth/login/options", headers=headers).json()
            bad_assertion = pk.get_assertion(opts["options"], **bad_kwargs)
            bad_res = neg_client.post(
                "/api/auth/login/verify",
                json={"challenge_id": opts["challenge_id"], "credential": bad_assertion},
                headers=headers,
            )
            assert bad_res.status_code == 401
            # Even after failed verification, the challenge was deleted (single-use).
            good_retry = pk.get_assertion(opts["options"], origin=origin)
            assert (
                neg_client.post(
                    "/api/auth/login/verify",
                    json={"challenge_id": opts["challenge_id"], "credential": good_retry},
                    headers=headers,
                ).status_code
                == 400
            )

        cloud_auth.get_rate_limiter().reset_all()

        # Verify DB expiry windows (24h vs 30d) and cross-purpose challenge rejection.
        opts_login = neg_client.post("/api/auth/login/options", headers=headers).json()
        # Verify sign_count > 0 increments, and non-increasing sign_count is rejected.
        assert (
            neg_client.post(
                "/api/auth/login/verify",
                json={
                    "challenge_id": opts_login["challenge_id"],
                    "credential": pk.get_assertion(opts_login["options"], origin=origin, sign_count=5),
                    "remember": False,
                },
                headers=headers,
            ).status_code
            == 200
        )
        with db.get_conn() as conn:
            latest = conn.execute(
                "SELECT created_at, expires_at FROM auth_sessions ORDER BY created_at DESC LIMIT 1"
            ).fetchone()
            delta = datetime.fromisoformat(latest["expires_at"]) - datetime.fromisoformat(latest["created_at"])
            assert timedelta(hours=23, minutes=59) <= delta <= timedelta(hours=24, minutes=1)

        # Cross-purpose: register challenge cannot be consumed at /login/verify.
        reg_opts_cross = neg_client.post("/api/auth/register/options", headers=headers).json()
        assert (
            neg_client.post(
                "/api/auth/login/verify",
                json={
                    "challenge_id": reg_opts_cross["challenge_id"],
                    "credential": pk.get_assertion(opts_login["options"], origin=origin, sign_count=6),
                },
                headers=headers,
            ).status_code
            == 400
        )
        # Re-trying register with that consumed challenge also fails.
        pk_cross = SoftwarePasskey()
        assert (
            neg_client.post(
                "/api/auth/register/verify",
                json={
                    "challenge_id": reg_opts_cross["challenge_id"],
                    "credential": pk_cross.create_credential(reg_opts_cross["options"], origin=origin),
                },
                headers=headers,
            ).status_code
            == 400
        )
        opts_clone = neg_client.post("/api/auth/login/options", headers=headers).json()
        assert (
            neg_client.post(
                "/api/auth/login/verify",
                json={
                    "challenge_id": opts_clone["challenge_id"],
                    "credential": pk.get_assertion(opts_clone["options"], origin=origin, sign_count=5),
                },
                headers=headers,
            ).status_code
            == 401
        )

        # Registration with uv=False rejected.
        reg_opts = neg_client.post("/api/auth/register/options", headers=headers).json()
        pk2 = SoftwarePasskey()
        bad_reg = pk2.create_credential(reg_opts["options"], origin=origin, uv=False)
        assert (
            neg_client.post(
                "/api/auth/register/verify",
                json={"challenge_id": reg_opts["challenge_id"], "credential": bad_reg},
                headers=headers,
            ).status_code
            == 400
        )


def test_passkey_management_last_passkey_and_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str
):
    data_dir, _ = _configure_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, _db, _cfg, _auth = _reload_app(data_dir)
    origin = "https://imagen.example.com"
    headers = {"Origin": origin}

    with TestClient(app, base_url=origin) as client1:
        pk1, _ = _complete_initial_setup(client1, origin=origin, passkey_name="Primary")
        access = client1.get("/api/auth/access").json()
        assert len(access["passkeys"]) == 1
        pk1_id = access["passkeys"][0]["id"]
        assert access["recovery_configured"] is True

        # Cannot delete last passkey.
        del_last = client1.delete(f"/api/auth/passkeys/{pk1_id}", headers=headers)
        assert del_last.status_code == 409
        assert del_last.json()["detail"] == "last_passkey"

        # Rename passkey.
        renamed = client1.patch(
            f"/api/auth/passkeys/{pk1_id}", json={"name": "MacBook Pro"}, headers=headers
        )
        assert renamed.status_code == 200
        assert renamed.json()["name"] == "MacBook Pro"

        # Register 2nd passkey (excludeCredentials includes 1st).
        opts2 = client1.post("/api/auth/register/options", headers=headers).json()
        assert len(opts2["options"]["excludeCredentials"]) == 1
        pk2 = SoftwarePasskey()
        cred2 = pk2.create_credential(opts2["options"], origin=origin)
        reg2 = client1.post(
            "/api/auth/register/verify",
            json={"challenge_id": opts2["challenge_id"], "credential": cred2, "name": "Backup Key"},
            headers=headers,
        )
        assert reg2.status_code == 200
        pk2_id = reg2.json()["id"]

        # Open a second browser session with pk1.
        with TestClient(app, base_url=origin) as client2:
            l_opts = client2.post("/api/auth/login/options", headers=headers).json()
            assert (
                client2.post(
                    "/api/auth/login/verify",
                    json={
                        "challenge_id": l_opts["challenge_id"],
                        "credential": pk1.get_assertion(l_opts["options"], origin=origin),
                    },
                    headers=headers,
                ).status_code
                == 200
            )
            assert len(client1.get("/api/auth/access").json()["sessions"]) == 2

            # Revoke all other sessions from client1.
            rev = client1.delete("/api/auth/sessions?others=1", headers=headers)
            assert rev.status_code == 200
            assert rev.json()["revoked"] == 1
            assert client2.get("/api/auth/access").status_code == 401
            assert client1.get("/api/auth/access").status_code == 200

        # Now deleting pk1 succeeds, and deleting the remaining pk2 returns 409 last_passkey.
        assert client1.delete(f"/api/auth/passkeys/{pk1_id}", headers=headers).status_code == 200
        assert client1.delete(f"/api/auth/passkeys/{pk2_id}", headers=headers).status_code == 409


def test_recovery_code_single_use_and_domain_change_preserves_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str
):
    data_dir, bucket_name = _configure_cloud_env(
        monkeypatch,
        tmp_path,
        moto_endpoint,
        public_url="https://old.imagen.example.com",
    )
    app, _db, _cfg, _auth = _reload_app(data_dir)
    old_origin = "https://old.imagen.example.com"
    old_headers = {"Origin": old_origin}

    with TestClient(app, base_url=old_origin) as client:
        old_pk, recovery_code = _complete_initial_setup(client, origin=old_origin)
        tok_res = client.post(
            "/api/auth/tokens",
            json={"name": "Mac Gateway", "expires_days": 365},
            headers=old_headers,
        )
        assert tok_res.status_code == 200
        tok_data = tok_res.json()
        assert tok_data["token"].startswith("img_")
        assert "=" not in tok_data["token"]
        assert tok_data["last4"] == tok_data["token"][-4:]
        bearer = tok_data["token"]
        token_id = tok_data["id"]

    # Domain change: switch IMAGEN_PUBLIC_URL to new domain with same DB + bucket.
    _configure_cloud_env(
        monkeypatch,
        tmp_path,
        moto_endpoint,
        public_url="https://new.imagen.example.com",
        bucket=bucket_name,
        setup_code=None,
    )
    app2, _db2, _cfg2, _auth2 = _reload_app(data_dir)
    new_origin = "https://new.imagen.example.com"
    new_headers = {"Origin": new_origin}

    with TestClient(app2, base_url=new_origin) as client2:
        # Old passkey assertion fails on new domain.
        l_opts = client2.post("/api/auth/login/options", headers=new_headers).json()
        old_assertion = old_pk.get_assertion(l_opts["options"], origin=old_origin, rp_id="old.imagen.example.com")
        assert (
            client2.post(
                "/api/auth/login/verify",
                json={"challenge_id": l_opts["challenge_id"], "credential": old_assertion},
                headers=new_headers,
            ).status_code
            == 401
        )

        # Existing access token STILL works on the new domain!
        sess = client2.get("/api/session", headers={"Authorization": f"Bearer {bearer}"})
        assert sess.status_code == 200
        assert sess.json()["auth"]["type"] == "token"

        # Recovery code works even with lowercase and spaces instead of hyphens.
        mangled_code = recovery_code.lower().replace("-", " ")
        rec_login = client2.post(
            "/api/auth/recovery", json={"code": mangled_code, "remember": False}, headers=new_headers
        )
        assert rec_login.status_code == 200
        assert rec_login.json() == {"ok": True, "recovery": True}

        # Single-use: second use of same recovery code is rejected.
        with TestClient(app2, base_url=new_origin) as client_replay:
            assert (
                client_replay.post(
                    "/api/auth/recovery", json={"code": recovery_code}, headers=new_headers
                ).status_code
                == 401
            )

        # Recovery session CANNOT create or revoke tokens (403 passkey_required).
        assert (
            client2.post(
                "/api/auth/tokens", json={"name": "Nope", "expires_days": None}, headers=new_headers
            ).status_code
            == 403
        )
        assert client2.delete(f"/api/auth/tokens/{token_id}", headers=new_headers).status_code == 403

        # Recovery session CAN register a new passkey on the new domain & regenerate recovery code.
        r_opts = client2.post("/api/auth/register/options", headers=new_headers).json()
        new_pk = SoftwarePasskey()
        new_cred = new_pk.create_credential(r_opts["options"], origin=new_origin)
        assert (
            client2.post(
                "/api/auth/register/verify",
                json={"challenge_id": r_opts["challenge_id"], "credential": new_cred, "name": "New Domain Key"},
                headers=new_headers,
            ).status_code
            == 200
        )
        new_rec = client2.post("/api/auth/recovery/regenerate", headers=new_headers)
        assert new_rec.status_code == 200
        assert new_rec.json()["code"] != recovery_code

    # New passkey logs in cleanly on new domain.
    with TestClient(app2, base_url=new_origin) as client3:
        opts3 = client3.post("/api/auth/login/options", headers=new_headers).json()
        assert (
            client3.post(
                "/api/auth/login/verify",
                json={
                    "challenge_id": opts3["challenge_id"],
                    "credential": new_pk.get_assertion(opts3["options"], origin=new_origin),
                },
                headers=new_headers,
            ).status_code
            == 200
        )
        assert client3.get("/api/auth/access").status_code == 200


def test_access_token_permissions_validation_and_revocation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str
):
    data_dir, _ = _configure_cloud_env(monkeypatch, tmp_path, moto_endpoint)
    app, db, _cfg, _auth = _reload_app(data_dir)
    origin = "https://imagen.example.com"
    headers = {"Origin": origin}

    with TestClient(app, base_url=origin) as owner:
        _complete_initial_setup(owner, origin=origin)

        # Invalid expires_days rejected (422).
        assert (
            owner.post(
                "/api/auth/tokens", json={"name": "Bad", "expires_days": 30}, headers=headers
            ).status_code
            == 422
        )

        created = owner.post(
            "/api/auth/tokens", json={"name": "CLI", "expires_days": None}, headers=headers
        ).json()
        token_id = created["id"]
        bearer = created["token"]

        with TestClient(app, base_url=origin) as api_client:
            auth_hdr = {"Authorization": f"Bearer {bearer}"}
            assert api_client.get("/api/session", headers=auth_hdr).status_code == 200
            for method, path, body in (
                ("GET", "/api/auth/access", None),
                ("POST", "/api/auth/tokens", {"name": "Escalated", "expires_days": 90}),
                ("DELETE", f"/api/auth/tokens/{token_id}", None),
                ("POST", "/api/auth/register/options", {}),
                ("POST", "/api/auth/recovery/regenerate", {}),
                ("POST", "/api/auth/logout", {}),
            ):
                resp = api_client.request(method, path, json=body, headers=auth_hdr)
                assert resp.status_code == 403, (method, path, resp.text)
                assert resp.json()["detail"] == "passkey_required"

            # Revoke token immediately from owner session.
            assert owner.delete(f"/api/auth/tokens/{token_id}", headers=headers).status_code == 200
            assert api_client.get("/api/session", headers=auth_hdr).status_code == 401

        # Expired token is rejected.
        exp_tok = owner.post(
            "/api/auth/tokens", json={"name": "Expired", "expires_days": 90}, headers=headers
        ).json()
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(timespec="microseconds")
        with db.get_conn() as conn:
            conn.execute("UPDATE auth_tokens SET expires_at = ? WHERE id = ?", (past, exp_tok["id"]))
        with TestClient(app, base_url=origin) as exp_client:
            assert (
                exp_client.get(
                    "/api/session", headers={"Authorization": f"Bearer {exp_tok['token']}"}
                ).status_code
                == 401
            )


def test_rate_limiting_per_ip_escalation_and_global_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str
):
    data_dir, _ = _configure_cloud_env(
        monkeypatch,
        tmp_path,
        moto_endpoint,
        client_ip_header="Fly-Client-IP",
    )
    app, _db, _cfg, cloud_auth = _reload_app(data_dir)
    origin = "https://imagen.example.com"

    fake_now = [1000.0]
    monkeypatch.setattr(cloud_auth.time, "monotonic", lambda: fake_now[0])

    with TestClient(app, base_url=origin) as client:
        # Per-IP escalation: 5 failures -> 60s, then 120s, 240s, 480s, 900s, 900s.
        ip_hdr = {"Origin": origin, "Fly-Client-IP": "198.51.100.10"}
        for expected_lock in (60, 120, 240, 480, 900, 900):
            if expected_lock == 60:
                for _ in range(4):
                    r = client.post("/api/auth/setup/begin", json={"code": "wrong"}, headers=ip_hdr)
                    assert r.status_code == 401
            locked = client.post("/api/auth/setup/begin", json={"code": "wrong"}, headers=ip_hdr)
            assert locked.status_code == 429
            assert locked.json()["detail"] == "rate_limited"
            assert locked.json()["retry_after"] == expected_lock
            assert locked.headers["Retry-After"] == str(expected_lock)

            # Even the right code is blocked while locked.
            blocked_ok = client.post(
                "/api/auth/setup/begin",
                json={"code": "setup-code-at-least-16-chars"},
                headers=ip_hdr,
            )
            assert blocked_ok.status_code == 429
            fake_now[0] += expected_lock + 1.0

        # Successful auth resets per-IP failure counter.
        ok = client.post(
            "/api/auth/setup/begin",
            json={"code": "setup-code-at-least-16-chars"},
            headers=ip_hdr,
        )
        assert ok.status_code == 200
        client.cookies.clear()
        with TestClient(app, base_url=origin) as setup_client:
            pk, _recovery = _complete_initial_setup(setup_client, origin=origin)

        # Confirm per-IP counter was reset: same IP gets 401 (not 429) on next failure.
        assert (
            client.post(
                "/api/auth/recovery",
                json={"code": "WRONG-RECOVERY-CODE"},
                headers=ip_hdr,
            ).status_code
            == 401
        )

        # Reset counters, then trigger global 50/hr across different IPs on /recovery.
        cloud_auth.get_rate_limiter().reset_all()
        for idx in range(49):
            r = client.post(
                "/api/auth/recovery",
                json={"code": "WRONG-RECOVERY-CODE"},
                headers={"Origin": origin, "Fly-Client-IP": f"203.0.113.{idx}"},
            )
            assert r.status_code == 401

        r50 = client.post(
            "/api/auth/recovery",
            json={"code": "WRONG-RECOVERY-CODE"},
            headers={"Origin": origin, "Fly-Client-IP": "203.0.113.49"},
        )
        assert r50.status_code == 429
        assert "Retry-After" in r50.headers

        # A brand-new IP is blocked on /recovery (global limiter)...
        assert (
            client.post(
                "/api/auth/recovery",
                json={"code": "WRONG-RECOVERY-CODE"},
                headers={"Origin": origin, "Fly-Client-IP": "203.0.113.200"},
            ).status_code
            == 429
        )
        # ...but /login/options and /login/verify remain UNBLOCKED for passkey login!
        with TestClient(app, base_url=origin) as passkey_client:
            fresh_hdr = {"Origin": origin, "Fly-Client-IP": "203.0.113.200"}
            opts = passkey_client.post("/api/auth/login/options", headers=fresh_hdr)
            assert opts.status_code == 200
            opts_data = opts.json()
            assert (
                passkey_client.post(
                    "/api/auth/login/verify",
                    json={
                        "challenge_id": opts_data["challenge_id"],
                        "credential": pk.get_assertion(opts_data["options"], origin=origin),
                    },
                    headers=fresh_hdr,
                ).status_code
                == 200
            )


def test_setup_phase_blocks_login_and_invalidates_concurrent_setup_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, moto_endpoint: str
):
    setup_code = "setup-code-at-least-16-chars"
    data_dir, _ = _configure_cloud_env(
        monkeypatch, tmp_path, moto_endpoint, setup_code=setup_code
    )
    app, _db, _cfg, cloud_auth = _reload_app(data_dir)
    origin = "https://imagen.example.com"
    headers = {"Origin": origin}

    with TestClient(app, base_url=origin) as client1, TestClient(
        app, base_url=origin
    ) as client2, TestClient(app, base_url=origin) as anon:
        # Both setup sessions begin concurrently.
        assert client1.post("/api/auth/setup/begin", json={"code": setup_code}, headers=headers).status_code == 200
        assert client2.post("/api/auth/setup/begin", json={"code": setup_code}, headers=headers).status_code == 200

        # client1 registers a passkey and generates a recovery code, WITHOUT calling setup/finish.
        opts_data = client1.post("/api/auth/register/options", headers=headers).json()
        pk = SoftwarePasskey()
        cred = pk.create_credential(opts_data["options"], origin=origin)
        assert (
            client1.post(
                "/api/auth/register/verify",
                json={"challenge_id": opts_data["challenge_id"], "credential": cred, "name": "Key 1"},
                headers=headers,
            ).status_code
            == 200
        )
        assert client1.post("/api/auth/recovery/regenerate", headers=headers).status_code == 200

        # Even with a registered passkey, login routes MUST reject with 409 setup_required.
        login_opts = anon.post("/api/auth/login/options", headers=headers)
        assert login_opts.status_code == 409
        assert login_opts.json()["detail"] == "setup_required"

        login_verify = anon.post(
            "/api/auth/login/verify",
            json={"challenge_id": "nonexistent", "credential": {}},
            headers=headers,
        )
        assert login_verify.status_code == 409
        assert login_verify.json()["detail"] == "setup_required"

        # client2's setup session is still valid before setup/finish.
        assert client2.post("/api/auth/register/options", headers=headers).status_code == 200

        # client1 finishes setup -> ALL setup sessions (including client2) are invalidated.
        assert client1.post("/api/auth/setup/finish", json={}, headers=headers).status_code == 200
        assert client1.get("/api/auth/access").status_code == 200

        r2_opts = client2.post("/api/auth/register/options", headers=headers)
        assert r2_opts.status_code == 401
        r2_fin = client2.post("/api/auth/setup/finish", json={}, headers=headers)
        assert r2_fin.status_code == 401

        # Calling complete_setup again raises 409 setup_complete.
        with pytest.raises(cloud_auth.CloudAuthError) as exc_info:
            cloud_auth.complete_setup("stale-id")
        assert exc_info.value.status_code == 409
        assert exc_info.value.detail == "setup_complete"


def test_challenge_store_prunes_and_caps_at_1024(monkeypatch: pytest.MonkeyPatch):
    import app.cloud_auth as cloud_auth

    fake_now = [100.0]
    monkeypatch.setattr(cloud_auth.time, "monotonic", lambda: fake_now[0])

    store = cloud_auth.ChallengeStore(ttl_s=60.0)
    assert store._max_entries == 1024

    created_ids: list[str] = []
    for _ in range(1100):
        cid, _ = store.create("login")
        created_ids.append(cid)

    assert len(store._entries) == 1024
    # Oldest 76 entries were evicted; newest 1024 remain valid.
    with pytest.raises(cloud_auth.ChallengeError):
        store.consume(created_ids[0], "login")
    assert len(store.consume(created_ids[-1], "login")) == 32

    # Advancing past TTL prunes all expired entries on next create().
    fake_now[0] += 61.0
    fresh_id, _ = store.create("login")
    assert list(store._entries.keys()) == [fresh_id]


def test_rate_limiter_prunes_expired_and_caps_ip_entries(monkeypatch: pytest.MonkeyPatch):
    import app.cloud_auth as cloud_auth

    fake_now = [1000.0]
    monkeypatch.setattr(cloud_auth.time, "monotonic", lambda: fake_now[0])

    limiter = cloud_auth.AuthRateLimiter()
    assert limiter._max_ip_entries == 4096

    # Record failures for 10 IPs, advance past IP_FAILURE_TTL_S, then record 1 more -> old 10 pruned.
    for i in range(10):
        limiter.record_failure(f"198.51.100.{i}", include_global=False)
    assert len(limiter._ip_failures) == 10

    fake_now[0] += cloud_auth.IP_FAILURE_TTL_S + 1.0
    limiter.record_failure("198.51.100.250", include_global=False)
    assert list(limiter._ip_failures.keys()) == ["198.51.100.250"]

    # Flood > 4096 distinct IPs within TTL -> dict stays capped at 4096.
    for i in range(4200):
        a, b = divmod(i, 256)
        limiter.record_failure(f"10.0.{a}.{b}", include_global=False)
    assert len(limiter._ip_failures) == 4096
