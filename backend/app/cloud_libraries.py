"""Cloud library manifest (cloud.json), token storage (secrets.json), and connection checks.

This module intentionally avoids importing ``app.db`` so it can be shared
between the local desktop backend and the cloud gateway process.
"""
from __future__ import annotations

import contextlib
import copy
import json
import logging
import os
import re
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import provider_config
from .api_version import API_VERSION

logger = logging.getLogger("imagen.cloud_libraries")

CLOUD_MANIFEST_VERSION = 1
DEFAULT_CACHE_LIMIT_GB = 2
DEFAULT_CACHE_IDLE_DAYS = None
VALID_LIMIT_GB = frozenset({1, 2, 5, 10, None})
VALID_MAX_IDLE_DAYS = frozenset({7, 30, 90, None})

_LIBRARY_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TOKEN_RE = re.compile(r"^[\x21-\x7e]+$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

_lock = threading.RLock()
_memory_manifest: dict | None = None


class InvalidCloudUrl(ValueError):
    """Raised when a cloud server URL fails validation."""


class LibraryNotFound(LookupError):
    """Raised when a requested cloud library ID is not in cloud.json."""


class ActiveLibraryError(RuntimeError):
    """Raised when attempting to remove the currently active cloud library."""


class CloudCheckError(RuntimeError):
    """Raised when a cloud connection check does not return status='ok'."""

    def __init__(self, check_result: dict) -> None:
        self.check_result = check_result
        super().__init__(str(check_result.get("status") or "unreachable"))


class CloudLibraryMismatch(CloudCheckError):
    """Raised when a replacement token belongs to a different library_id."""


def validate_library_id(library_id: str) -> str:
    """Validate a cloud library ID so it is safe for manifest keys and cache paths."""
    cleaned = (library_id or "").strip()
    if not _LIBRARY_ID_RE.fullmatch(cleaned):
        raise ValueError("Invalid library_id")
    return cleaned


def allow_http_dev() -> bool:
    """True when IMAGEN_GATEWAY_ALLOW_HTTP=1 enables local HTTP test upstreams."""
    return os.environ.get("IMAGEN_GATEWAY_ALLOW_HTTP") == "1"


def normalize_cloud_url(raw_url: str, *, allow_http: bool = False) -> str:
    """Validate and normalize a cloud server base URL (HTTPS only outside tests)."""
    raw = raw_url or ""
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise InvalidCloudUrl("Cloud URL contains invalid control characters")
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        raise InvalidCloudUrl("Cloud URL is required")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in parsed.netloc):
        raise InvalidCloudUrl("Cloud URL host contains invalid characters")
    try:
        port = parsed.port
    except ValueError as exc:
        raise InvalidCloudUrl("Cloud URL has an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise InvalidCloudUrl("Cloud URL port out of range")
    allow_local_http = allow_http or allow_http_dev()
    if scheme == "https":
        pass
    elif scheme == "http" and allow_local_http and host in _LOOPBACK_HOSTS:
        pass
    else:
        raise InvalidCloudUrl("Cloud URL must use https://")
    if (
        not parsed.netloc
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise InvalidCloudUrl("Cloud URL must be an origin without path or query")
    return f"{scheme}://{parsed.netloc.lower()}"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cloud_path() -> Path | None:
    raw = (os.environ.get("IMAGEN_CLOUD_PATH") or "").strip()
    return Path(raw) if raw else None


def _default_manifest() -> dict:
    return {
        "version": CLOUD_MANIFEST_VERSION,
        "libraries": [],
        "cache": {
            "limit_gb": DEFAULT_CACHE_LIMIT_GB,
            "max_idle_days": DEFAULT_CACHE_IDLE_DAYS,
        },
    }


def _sanitize_cache_settings(raw: object) -> dict:
    if not isinstance(raw, dict):
        return {"limit_gb": DEFAULT_CACHE_LIMIT_GB, "max_idle_days": DEFAULT_CACHE_IDLE_DAYS}
    limit_gb = raw.get("limit_gb", DEFAULT_CACHE_LIMIT_GB)
    if isinstance(limit_gb, bool) or limit_gb not in VALID_LIMIT_GB:
        limit_gb = DEFAULT_CACHE_LIMIT_GB
    max_idle_days = raw.get("max_idle_days", DEFAULT_CACHE_IDLE_DAYS)
    if isinstance(max_idle_days, bool) or max_idle_days not in VALID_MAX_IDLE_DAYS:
        max_idle_days = DEFAULT_CACHE_IDLE_DAYS
    return {"limit_gb": limit_gb, "max_idle_days": max_idle_days}


def _sanitize_manifest(raw: object) -> dict:
    if not isinstance(raw, dict):
        return _default_manifest()
    libs: list[dict] = []
    seen: set[str] = set()
    for item in raw.get("libraries") if isinstance(raw.get("libraries"), list) else []:
        if not isinstance(item, dict):
            continue
        lib_id = item.get("id")
        url = item.get("url")
        if not isinstance(lib_id, str) or not isinstance(url, str):
            continue
        try:
            clean_id = validate_library_id(lib_id)
        except ValueError:
            continue
        if clean_id in seen:
            continue
        seen.add(clean_id)
        name = item.get("name")
        opened_at = item.get("opened_at")
        libs.append({
            "id": clean_id,
            "name": name.strip() if isinstance(name, str) and name.strip() else clean_id,
            "url": url.strip().rstrip("/"),
            "opened_at": opened_at if isinstance(opened_at, (str, int)) else "",
        })
    return {
        "version": CLOUD_MANIFEST_VERSION,
        "libraries": libs,
        "cache": _sanitize_cache_settings(raw.get("cache")),
    }


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".cloud-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _load_manifest() -> dict:
    path = _cloud_path()
    with _lock:
        if path is None:
            return copy.deepcopy(_memory_manifest) if _memory_manifest is not None else _default_manifest()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return _default_manifest()
        except (OSError, ValueError) as exc:
            logger.warning("ignoring unreadable cloud manifest %s: %s", path, type(exc).__name__)
            return _default_manifest()
        return _sanitize_manifest(raw)


def _save_manifest(data: dict) -> dict:
    global _memory_manifest
    clean = _sanitize_manifest(data)
    path = _cloud_path()
    with _lock:
        if path is None:
            _memory_manifest = copy.deepcopy(clean)
        else:
            _atomic_write_json(path, clean)
    return clean


# --- secrets.json token helpers ---------------------------------------------

def _read_tokens_map() -> dict[str, str]:
    data = provider_config.read_secrets()
    raw = data.get("cloud_tokens")
    if not isinstance(raw, dict):
        return {}
    return {
        k: v
        for k, v in raw.items()
        if isinstance(k, str) and isinstance(v, str) and v
    }


def get_token(library_id: str) -> str | None:
    """Return the bearer token for ``library_id``, or None if absent."""
    return _read_tokens_map().get(library_id)


def has_token(library_id: str) -> bool:
    """True when secrets.json holds a non-empty token for ``library_id``."""
    return bool(get_token(library_id))


def set_token(library_id: str, token: str) -> None:
    """Persist a cloud token in secrets.json while preserving all other keys."""
    clean_id = validate_library_id(library_id)
    clean_token = (token or "").strip()
    if not clean_token or not _TOKEN_RE.fullmatch(clean_token):
        raise ValueError("Invalid token format")

    def _mutate(data: dict) -> None:
        tokens = data.get("cloud_tokens")
        if not isinstance(tokens, dict):
            tokens = {}
        else:
            tokens = dict(tokens)
        tokens[clean_id] = clean_token
        data["cloud_tokens"] = tokens

    provider_config.update_secrets(_mutate)


def delete_token(library_id: str) -> bool:
    """Remove ``library_id``'s token from secrets.json without touching other keys."""
    removed = False

    def _mutate(data: dict) -> bool:
        nonlocal removed
        tokens = data.get("cloud_tokens")
        if not isinstance(tokens, dict) or library_id not in tokens:
            return False
        updated = dict(tokens)
        updated.pop(library_id, None)
        data["cloud_tokens"] = updated
        removed = True
        return True

    provider_config.update_secrets(_mutate)
    return removed


# --- connection check -------------------------------------------------------

def _check_result(
    status: str,
    *,
    library_id: str | None = None,
    library_name: str | None = None,
    server_api_version: int | None = None,
) -> dict:
    return {
        "status": status,
        "library_id": library_id,
        "library_name": library_name,
        "api_version": API_VERSION,
        "server_api_version": server_api_version,
    }


def _parse_api_version(raw: str | None) -> tuple[bool, int | None]:
    if raw is None or not raw.strip():
        return False, None
    try:
        return True, int(raw.strip())
    except ValueError:
        return True, None


def check_cloud_connection(
    url: str,
    token: str,
    *,
    allow_http: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """Verify connectivity, auth, and API compatibility against GET /api/session.

    Never persists any state or logs the token.
    """
    clean_url = normalize_cloud_url(url, allow_http=allow_http)
    clean_token = (token or "").strip()
    if not clean_token or not _TOKEN_RE.fullmatch(clean_token):
        return _check_result("unauthorized")

    client_kwargs: dict = {
        "follow_redirects": False,
        "verify": True,
        "trust_env": False,
        "timeout": 10.0,
    }
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        with httpx.Client(**client_kwargs) as client:
            resp = client.get(
                f"{clean_url}/api/session",
                headers={"Authorization": f"Bearer {clean_token}"},
            )
    except httpx.RequestError as exc:
        logger.warning("cloud connection check unreachable for %s: %s", clean_url, type(exc).__name__)
        return _check_result("unreachable")

    if 300 <= resp.status_code < 400:
        return _check_result("not_imagen")

    has_api_header, server_api = _parse_api_version(resp.headers.get("x-imagen-api"))
    if has_api_header and server_api is None:
        return _check_result("not_imagen")
    if server_api is not None:
        if server_api > API_VERSION:
            return _check_result("app_too_old", server_api_version=server_api)
        if server_api < API_VERSION:
            return _check_result("server_too_old", server_api_version=server_api)

    if resp.status_code in (401, 403):
        if has_api_header:
            return _check_result("unauthorized", server_api_version=server_api)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and body.get("detail") == "auth_required":
            return _check_result("unauthorized")
        return _check_result("not_imagen")

    if resp.status_code != 200:
        if resp.status_code in (502, 503, 504) and not has_api_header:
            return _check_result("unreachable")
        return _check_result("not_imagen", server_api_version=server_api)

    if not has_api_header or server_api is None:
        return _check_result("not_imagen")

    try:
        data = resp.json()
    except ValueError:
        return _check_result("not_imagen", server_api_version=server_api)

    if not isinstance(data, dict) or data.get("kind") != "cloud":
        return _check_result("not_imagen", server_api_version=server_api)

    raw_lib_id = data.get("library_id")
    if not isinstance(raw_lib_id, str):
        return _check_result("not_imagen", server_api_version=server_api)
    try:
        lib_id = validate_library_id(raw_lib_id)
    except ValueError:
        return _check_result("not_imagen", server_api_version=server_api)

    header_lib_id = (resp.headers.get("x-imagen-library") or "").strip()
    if header_lib_id and header_lib_id != lib_id:
        return _check_result("not_imagen", server_api_version=server_api)

    raw_name = data.get("library_name")
    lib_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else lib_id
    return _check_result(
        "ok",
        library_id=lib_id,
        library_name=lib_name,
        server_api_version=server_api,
    )


def fetch_library_summary(
    url: str,
    token: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """Best-effort image/history counts for a server that already passed the check."""
    client_kwargs: dict = {
        "follow_redirects": False,
        "verify": True,
        "trust_env": False,
        "timeout": 10.0,
    }
    if transport is not None:
        client_kwargs["transport"] = transport
    try:
        with httpx.Client(**client_kwargs) as client:
            resp = client.get(
                f"{normalize_cloud_url(url)}/api/settings/library",
                headers={"Authorization": f"Bearer {(token or '').strip()}"},
            )
        data = resp.json() if resp.status_code == 200 else None
    except (httpx.RequestError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: data[key]
        for key in ("images", "history")
        if isinstance(data.get(key), int) and not isinstance(data.get(key), bool)
    }


# --- CRUD -------------------------------------------------------------------

def list_libraries() -> list[dict]:
    """Return all saved cloud libraries (never includes tokens)."""
    with _lock:
        manifest = _load_manifest()
    tokens = _read_tokens_map()
    return [
        {
            "id": lib["id"],
            "name": lib["name"],
            "url": lib["url"],
            "opened_at": lib["opened_at"],
            "has_token": bool(tokens.get(lib["id"])),
        }
        for lib in manifest["libraries"]
    ]


def get_library(library_id: str) -> dict | None:
    """Return one manifest entry by ID (without token), or None."""
    try:
        clean_id = validate_library_id(library_id)
    except ValueError:
        return None
    with _lock:
        manifest = _load_manifest()
    for lib in manifest["libraries"]:
        if lib["id"] == clean_id:
            return dict(lib)
    return None


def upsert_library(
    url: str,
    token: str,
    *,
    allow_http: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict, dict]:
    """Verify connection and save or update the library entry and its token."""
    clean_url = normalize_cloud_url(url, allow_http=allow_http)
    check = check_cloud_connection(
        clean_url,
        token,
        allow_http=allow_http,
        transport=transport,
    )
    if check["status"] != "ok":
        raise CloudCheckError(check)

    lib_id = check["library_id"]
    lib_name = check["library_name"] or lib_id
    now = _now_iso()

    with _lock:
        manifest = _load_manifest()
        existing = next(
            (item for item in manifest["libraries"] if item["id"] == lib_id),
            None,
        )
        opened_at = existing["opened_at"] if existing and existing.get("opened_at") else now
        entry = {
            "id": lib_id,
            "name": lib_name,
            "url": clean_url,
            "opened_at": opened_at,
        }
        others = [item for item in manifest["libraries"] if item["id"] != lib_id]
        manifest["libraries"] = [entry, *others]
        _save_manifest(manifest)

    set_token(lib_id, token)
    return {**entry, "has_token": True}, check


def update_token(
    library_id: str,
    token: str,
    *,
    allow_http: bool = False,
    transport: httpx.BaseTransport | None = None,
) -> tuple[dict, dict]:
    """Replace the token for an existing library after verifying it matches library_id."""
    clean_id = validate_library_id(library_id)
    lib = get_library(clean_id)
    if lib is None:
        raise LibraryNotFound(clean_id)

    check = check_cloud_connection(
        lib["url"],
        token,
        allow_http=allow_http,
        transport=transport,
    )
    if check["status"] != "ok":
        raise CloudCheckError(check)
    if check["library_id"] != clean_id:
        raise CloudLibraryMismatch(check)

    set_token(clean_id, token)
    new_name = check.get("library_name")
    if new_name and new_name != lib["name"]:
        with _lock:
            manifest = _load_manifest()
            for item in manifest["libraries"]:
                if item["id"] == clean_id:
                    item["name"] = new_name
                    lib = dict(item)
            _save_manifest(manifest)
    return {**lib, "has_token": True}, check


def touch_library(library_id: str, *, name: str | None = None) -> None:
    """Update opened_at (and optionally name) for an existing library entry."""
    try:
        clean_id = validate_library_id(library_id)
    except ValueError:
        return
    with _lock:
        manifest = _load_manifest()
        changed = False
        for idx, item in enumerate(manifest["libraries"]):
            if item["id"] == clean_id:
                item["opened_at"] = _now_iso()
                if name and name.strip():
                    item["name"] = name.strip()
                if idx != 0:
                    manifest["libraries"].insert(0, manifest["libraries"].pop(idx))
                changed = True
                break
        if changed:
            _save_manifest(manifest)


def _delete_tree_contents(directory: Path) -> int:
    """Delete files and subdirectories inside ``directory`` without shutil.rmtree."""
    if not directory.exists():
        return 0
    freed = 0
    for root, dirs, files in os.walk(directory, topdown=False):
        root_path = Path(root)
        for fname in files:
            fpath = root_path / fname
            try:
                freed += fpath.stat().st_size
            except OSError:
                pass
            with contextlib.suppress(OSError):
                fpath.unlink(missing_ok=True)
        for dname in dirs:
            with contextlib.suppress(OSError):
                (root_path / dname).rmdir()
    with contextlib.suppress(OSError):
        directory.rmdir()
    return freed


def remove_library(
    library_id: str,
    active_id: str | None = None,
    cache_dir: Path | str | None = None,
) -> int:
    """Remove a cloud library from cloud.json, secrets.json, and local disk cache."""
    clean_id = validate_library_id(library_id)
    if active_id and clean_id == active_id.strip():
        raise ActiveLibraryError("Cannot remove the currently open cloud library")

    with _lock:
        manifest = _load_manifest()
        before = len(manifest["libraries"])
        manifest["libraries"] = [
            item for item in manifest["libraries"] if item["id"] != clean_id
        ]
        if len(manifest["libraries"]) == before:
            raise LibraryNotFound(clean_id)
        _save_manifest(manifest)

    delete_token(clean_id)

    freed = 0
    raw_cache = cache_dir if cache_dir is not None else (os.environ.get("IMAGEN_CACHE_DIR") or "").strip()
    if raw_cache:
        cache_root = Path(raw_cache)
        # Keep the cache index consistent if it exists, then wipe the library directory.
        from .gateway.cache import get_cache

        cache = get_cache(cache_root)
        if cache is not None:
            freed += cache.clear(library_id=clean_id)
        freed += _delete_tree_contents(cache_root / clean_id)
    return freed


# --- cache settings ---------------------------------------------------------

def get_cache_settings() -> dict:
    """Return validated cloud cache settings from cloud.json."""
    with _lock:
        return dict(_load_manifest()["cache"])


def set_cache_settings(
    *,
    limit_gb: int | None | object = ...,
    max_idle_days: int | None | object = ...,
) -> dict:
    """Validate and persist cloud cache settings in cloud.json."""
    with _lock:
        manifest = _load_manifest()
        current = dict(manifest["cache"])
        if limit_gb is not ...:
            if isinstance(limit_gb, bool) or limit_gb not in VALID_LIMIT_GB:
                raise ValueError("limit_gb must be 1, 2, 5, 10, or null")
            current["limit_gb"] = limit_gb
        if max_idle_days is not ...:
            if isinstance(max_idle_days, bool) or max_idle_days not in VALID_MAX_IDLE_DAYS:
                raise ValueError("max_idle_days must be 7, 30, 90, or null")
            current["max_idle_days"] = max_idle_days
        manifest["cache"] = current
        _save_manifest(manifest)
        return dict(current)
