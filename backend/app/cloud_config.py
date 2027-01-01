"""Cloud mode configuration parsing, validation, and startup checks."""
from __future__ import annotations

import atexit
import contextlib
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .db import get_conn

_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_BACKUP_S3_VARS = (
    "IMAGEN_BACKUP_S3_ENDPOINT",
    "IMAGEN_BACKUP_S3_REGION",
    "IMAGEN_BACKUP_S3_BUCKET",
    "IMAGEN_BACKUP_S3_PATH_STYLE",
    "IMAGEN_BACKUP_S3_ACCESS_KEY_ID",
    "IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY",
)

MIN_SETUP_CODE_LEN = 16


class CloudConfigError(ValueError):
    """Raised when cloud configuration is missing, invalid, or inconsistent."""


@dataclass(frozen=True)
class S3Config:
    """S3-compatible object store configuration."""

    endpoint: str
    region: str
    bucket: str
    path_style: bool
    access_key_id: str
    secret_access_key: str


@dataclass(frozen=True)
class CloudConfig:
    """Validated cloud deployment configuration derived from environment variables."""

    public_url: str
    host: str
    rp_id: str
    origin: str
    is_https: bool
    dev_mode: bool
    setup_code: str | None
    s3: S3Config
    backup_s3: S3Config | None
    serve_web: bool
    client_ip_header: str | None


_config_lock = threading.Lock()
_cached_config: CloudConfig | None = None
_cred_files: list[Path] = []


def is_cloud_mode() -> bool:
    """True when IMAGEN_MODE=cloud is active."""
    return os.environ.get("IMAGEN_MODE") == "cloud"


def is_cloud_dev() -> bool:
    """True when IMAGEN_CLOUD_DEV=1 test/dev mode is active."""
    return os.environ.get("IMAGEN_CLOUD_DEV") == "1"


def _parse_bool(raw: str | None, var_name: str, *, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes"):
        return True
    if val in ("0", "false", "no"):
        return False
    raise CloudConfigError(f"{var_name} must be 1/0 or true/false")


def _require_nonempty(var_name: str) -> str:
    val = (os.environ.get(var_name) or "").strip()
    if not val:
        raise CloudConfigError(f"{var_name} is required in cloud mode")
    return val


def _validate_endpoint(raw: str, var_name: str) -> str:
    cleaned = raw.strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise CloudConfigError(f"{var_name} must be a valid http(s) URL without credentials")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise CloudConfigError(f"{var_name} has an invalid port") from exc
    return cleaned


def _parse_public_url(dev_mode: bool) -> tuple[str, str, str, str, bool]:
    raw = _require_nonempty("IMAGEN_PUBLIC_URL")
    parsed = urlsplit(raw)
    if parsed.username is not None or parsed.password is not None:
        raise CloudConfigError("IMAGEN_PUBLIC_URL must not contain credentials")
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise CloudConfigError("IMAGEN_PUBLIC_URL must be a valid https:// URL")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise CloudConfigError("IMAGEN_PUBLIC_URL must not contain a path, query, or fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise CloudConfigError("IMAGEN_PUBLIC_URL has an invalid port") from exc

    hostname = parsed.hostname.lower()
    if scheme == "http":
        if not dev_mode:
            raise CloudConfigError(
                "IMAGEN_PUBLIC_URL must use https:// (IMAGEN_CLOUD_DEV=1 is required for http://)"
            )
        if hostname not in ("localhost", "127.0.0.1"):
            raise CloudConfigError(
                "IMAGEN_PUBLIC_URL with IMAGEN_CLOUD_DEV=1 only allows http://localhost:<port> or http://127.0.0.1:<port>"
            )

    if (scheme == "https" and port == 443) or (scheme == "http" and port == 80):
        port = None

    host = f"{hostname}:{port}" if port is not None else hostname
    origin = f"{scheme}://{host}"
    return origin, host, hostname, origin, (scheme == "https")


def _parse_setup_code() -> str | None:
    raw = os.environ.get("IMAGEN_SETUP_CODE")
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip()
    if len(cleaned) < MIN_SETUP_CODE_LEN:
        raise CloudConfigError(
            f"IMAGEN_SETUP_CODE must be at least {MIN_SETUP_CODE_LEN} characters"
        )
    return cleaned


def _parse_serve_web() -> bool:
    raw = os.environ.get("IMAGEN_SERVE_WEB")
    if raw is None or not raw.strip():
        return True
    val = raw.strip()
    if val == "1":
        return True
    if val == "0":
        return False
    raise CloudConfigError("IMAGEN_SERVE_WEB must be '0' or '1'")


def _parse_client_ip_header() -> str | None:
    raw = os.environ.get("IMAGEN_CLIENT_IP_HEADER")
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip()
    if not _HEADER_NAME_RE.fullmatch(cleaned):
        raise CloudConfigError("IMAGEN_CLIENT_IP_HEADER is not a valid HTTP header name")
    return cleaned.lower()


def _parse_media_s3() -> S3Config:
    endpoint = _validate_endpoint(_require_nonempty("IMAGEN_S3_ENDPOINT"), "IMAGEN_S3_ENDPOINT")
    region = (os.environ.get("IMAGEN_S3_REGION") or "").strip() or "auto"
    bucket = _require_nonempty("IMAGEN_S3_BUCKET")
    path_style = _parse_bool(
        os.environ.get("IMAGEN_S3_PATH_STYLE"), "IMAGEN_S3_PATH_STYLE", default=True
    )
    access_key_id = _require_nonempty("IMAGEN_S3_ACCESS_KEY_ID")
    secret_access_key = _require_nonempty("IMAGEN_S3_SECRET_ACCESS_KEY")
    return S3Config(
        endpoint=endpoint,
        region=region,
        bucket=bucket,
        path_style=path_style,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
    )


def _parse_backup_s3() -> S3Config | None:
    present = {k: (os.environ.get(k) or "").strip() for k in _BACKUP_S3_VARS}
    set_count = sum(1 for v in present.values() if v)
    if set_count == 0:
        return None
    if set_count != len(_BACKUP_S3_VARS):
        missing = [k for k, v in present.items() if not v]
        raise CloudConfigError(
            f"Incomplete IMAGEN_BACKUP_S3_* configuration; missing: {', '.join(missing)}"
        )
    endpoint = _validate_endpoint(
        present["IMAGEN_BACKUP_S3_ENDPOINT"], "IMAGEN_BACKUP_S3_ENDPOINT"
    )
    path_style = _parse_bool(
        present["IMAGEN_BACKUP_S3_PATH_STYLE"],
        "IMAGEN_BACKUP_S3_PATH_STYLE",
        default=True,
    )
    return S3Config(
        endpoint=endpoint,
        region=present["IMAGEN_BACKUP_S3_REGION"],
        bucket=present["IMAGEN_BACKUP_S3_BUCKET"],
        path_style=path_style,
        access_key_id=present["IMAGEN_BACKUP_S3_ACCESS_KEY_ID"],
        secret_access_key=present["IMAGEN_BACKUP_S3_SECRET_ACCESS_KEY"],
    )


def check_dev_bind_host(cfg: CloudConfig, bind_host: str | None = None) -> None:
    """Refuse IMAGEN_CLOUD_DEV=1 if configured to bind a non-loopback host."""
    if not cfg.dev_mode:
        return
    raw = bind_host if bind_host is not None else (
        os.environ.get("IMAGEN_BIND_HOST") or os.environ.get("UVICORN_HOST") or ""
    )
    cleaned = raw.strip().lower().strip("[]")
    if not cleaned:
        return
    if cleaned not in _LOOPBACK_HOSTS:
        raise CloudConfigError(
            "IMAGEN_CLOUD_DEV=1 cannot bind non-loopback host (IMAGEN_BIND_HOST)"
        )


def load_cloud_config() -> CloudConfig:
    """Parse and validate all cloud environment variables without exposing secrets."""
    dev_mode = is_cloud_dev()
    public_url, host, rp_id, origin, is_https = _parse_public_url(dev_mode)
    setup_code = _parse_setup_code()
    s3 = _parse_media_s3()
    backup_s3 = _parse_backup_s3()
    serve_web = _parse_serve_web()
    client_ip_header = _parse_client_ip_header()
    cfg = CloudConfig(
        public_url=public_url,
        host=host,
        rp_id=rp_id,
        origin=origin,
        is_https=is_https,
        dev_mode=dev_mode,
        setup_code=setup_code,
        s3=s3,
        backup_s3=backup_s3,
        serve_web=serve_web,
        client_ip_header=client_ip_header,
    )
    check_dev_bind_host(cfg)
    return cfg


def get_cloud_config() -> CloudConfig:
    """Return the active CloudConfig, loading and caching it on first access."""
    global _cached_config
    with _config_lock:
        if _cached_config is None:
            _cached_config = load_cloud_config()
        return _cached_config


def set_cloud_config(cfg: CloudConfig | None) -> None:
    """Override or clear the cached CloudConfig (for startup and tests)."""
    global _cached_config
    with _config_lock:
        _cached_config = cfg


def _cleanup_cred_files() -> None:
    for path in _cred_files:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


atexit.register(_cleanup_cred_files)


def materialize_google_credentials() -> Path | None:
    """Write IMAGEN_GOOGLE_CREDENTIALS_JSON to a 0600 file and scrub the env var."""
    raw = os.environ.get("IMAGEN_GOOGLE_CREDENTIALS_JSON")
    if raw is None or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise CloudConfigError("IMAGEN_GOOGLE_CREDENTIALS_JSON must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise CloudConfigError("IMAGEN_GOOGLE_CREDENTIALS_JSON must be a JSON object")

    shm = Path("/dev/shm")
    cred_dir = str(shm) if shm.is_dir() and os.access(shm, os.W_OK | os.X_OK) else None
    fd, tmp_name = tempfile.mkstemp(dir=cred_dir, prefix="imagen-gcp-", suffix=".json")
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
        os.chmod(tmp_path, 0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    _cred_files.append(tmp_path)
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = str(tmp_path)
    os.environ.pop("IMAGEN_GOOGLE_CREDENTIALS_JSON", None)
    return tmp_path


def verify_media_bucket(cfg: CloudConfig, conn=None) -> str:
    """Lock the SQLite library to its configured S3 media bucket."""
    expected = f"{cfg.s3.endpoint}|{cfg.s3.bucket}"

    def _check(c) -> str:
        row = c.execute(
            "SELECT value FROM settings WHERE key = 'media_bucket'"
        ).fetchone()
        existing = row["value"] if row and row["value"] else None
        if existing is None:
            c.execute(
                """INSERT INTO settings (key, value) VALUES ('media_bucket', ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (expected,),
            )
            return expected
        if existing != expected:
            raise CloudConfigError(
                "IMAGEN_S3_ENDPOINT / IMAGEN_S3_BUCKET does not match existing library media_bucket"
            )
        return existing

    if conn is not None:
        return _check(conn)
    with get_conn() as own_conn:
        return _check(own_conn)


def verify_setup_code_required(cfg: CloudConfig, conn=None) -> None:
    """Require IMAGEN_SETUP_CODE when no passkeys exist yet."""

    def _check(c) -> None:
        count = c.execute("SELECT COUNT(*) AS c FROM auth_passkeys").fetchone()["c"]
        if count == 0 and not cfg.setup_code:
            raise CloudConfigError(
                f"IMAGEN_SETUP_CODE (length >= {MIN_SETUP_CODE_LEN}) is required when no passkeys exist"
            )

    if conn is not None:
        _check(conn)
        return
    with get_conn() as own_conn:
        _check(own_conn)
