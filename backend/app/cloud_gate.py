"""Pure ASGI security gate for cloud mode (default deny, host/origin, auth, headers)."""
from __future__ import annotations

import hashlib
import hmac
import re
import time
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.responses import JSONResponse, RedirectResponse

from .api_version import API_VERSION
from .cloud_config import CloudConfig, get_cloud_config
from .db import get_conn, get_library_id

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_LAST_SEEN_THROTTLE_S = 600.0
_MAX_RAW_UPLOAD_BYTES = 200 * 1024 * 1024 + 1024 * 1024

_CSP_HEADER = (
    "default-src 'self'; "
    "img-src 'self' blob: data:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)

_PUBLIC_API_GET = frozenset({"/api/auth/state"})
_PUBLIC_API_POST = frozenset({
    "/api/auth/setup/begin",
    "/api/auth/login/options",
    "/api/auth/login/verify",
    "/api/auth/recovery",
})
_PUBLIC_WEB_GET = frozenset({"/login", "/setup"})
_PUBLIC_STATIC_FILES = frozenset({
    "/favicon.ico",
    "/favicon-16x16.png",
    "/favicon-32x32.png",
    "/apple-touch-icon.png",
    "/site.webmanifest",
})
_ICON_RE = re.compile(r"^/icon-[A-Za-z0-9_-]+\.png$")

_SETUP_API_GET = frozenset({"/api/auth/state"})
_SETUP_API_POST = frozenset({
    "/api/auth/setup/finish",
    "/api/auth/register/options",
    "/api/auth/register/verify",
    "/api/auth/recovery/regenerate",
    "/api/auth/logout",
})
_SETUP_WEB_GET = frozenset({"/setup"})

_SECURITY_HEADER_NAMES = frozenset({
    b"x-content-type-options",
    b"referrer-policy",
    b"content-security-policy",
    b"strict-transport-security",
    b"x-imagen-api",
    b"x-imagen-library",
})


def cookie_name(config: CloudConfig) -> str:
    """Session cookie name: __Host-imagen on HTTPS, imagen_cloud in local HTTP dev."""
    return "__Host-imagen" if config.is_https else "imagen_cloud"


def client_ip(request: Request) -> str:
    """Resolve client IP from configured IMAGEN_CLIENT_IP_HEADER or socket peer."""
    cfg = get_cloud_config()
    if cfg.client_ip_header:
        val = (request.headers.get(cfg.client_ip_header) or "").strip()
        if val:
            return val.split(",", 1)[0].strip()
    return (request.client.host if request.client else "") or ""


def get_cloud_auth(request: Request) -> dict | None:
    """Return the authenticated cloud principal dict from request scope, or None."""
    return (request.scope.get("state") or {}).get("cloud_auth")


def require_cloud_auth(request: Request) -> dict:
    """FastAPI dependency requiring any authenticated cloud session or token."""
    auth = get_cloud_auth(request)
    if not auth:
        raise HTTPException(status_code=401, detail="auth_required")
    return auth


def require_passkey(request: Request) -> dict:
    """FastAPI dependency requiring a passkey session (rejects tokens/recovery)."""
    auth = require_cloud_auth(request)
    if auth.get("type") != "passkey":
        raise HTTPException(status_code=403, detail="passkey_required")
    return auth


def require_passkey_or_recovery(request: Request) -> dict:
    """FastAPI dependency requiring a passkey or recovery session."""
    auth = require_cloud_auth(request)
    if auth.get("type") not in ("passkey", "recovery"):
        raise HTTPException(status_code=403, detail="passkey_required")
    return auth


def _header(scope, name: bytes) -> str:
    for key, value in scope["headers"]:
        if key == name:
            return value.decode("latin-1")
    return ""


def _cookie_token(scope, name: str) -> str | None:
    raw = _header(scope, b"cookie")
    if not raw:
        return None
    jar = SimpleCookie()
    try:
        jar.load(raw)
    except Exception:  # noqa: BLE001
        return None
    morsel = jar.get(name)
    return morsel.value if morsel and morsel.value else None


def _origin_matches(origin: str, expected_origin: str) -> bool:
    if not origin:
        return False
    parsed = urlsplit(origin.strip())
    if (
        not parsed.scheme
        or not parsed.netloc
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        return False
    actual = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return hmac.compare_digest(actual, expected_origin)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        return datetime.fromtimestamp(float(raw), tz=timezone.utc)
    except ValueError:
        pass
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_static_web_asset(path: str) -> bool:
    if "\\" in path or ".." in path.split("/"):
        return False
    return (
        path.startswith("/assets/")
        or path in _PUBLIC_STATIC_FILES
        or bool(_ICON_RE.fullmatch(path))
    )


def is_api_path(path: str) -> bool:
    """True for API routes (/api or /api/*)."""
    return path == "/api" or path.startswith("/api/")


def build_security_headers(
    cfg: CloudConfig,
    *,
    is_api: bool,
    library_id: str | None = None,
) -> list[tuple[bytes, bytes]]:
    """Build standard cloud security response headers."""
    headers: list[tuple[bytes, bytes]] = [
        (b"x-content-type-options", b"nosniff"),
        (b"referrer-policy", b"no-referrer"),
        (b"content-security-policy", _CSP_HEADER.encode("latin-1")),
    ]
    if cfg.is_https:
        headers.append(
            (b"strict-transport-security", b"max-age=31536000; includeSubDomains")
        )
    if is_api:
        headers.append((b"x-imagen-api", str(API_VERSION).encode("latin-1")))
        if library_id is not None:
            headers.append((b"x-imagen-library", library_id.encode("latin-1")))
    return headers


def _is_public_route(method: str, path: str, serve_web: bool) -> bool:
    if method in ("GET", "HEAD"):
        if path in _PUBLIC_API_GET:
            return True
        if serve_web and (path in _PUBLIC_WEB_GET or _is_static_web_asset(path)):
            return True
    if method == "POST" and path in _PUBLIC_API_POST:
        return True
    return False


def _is_setup_allowed(method: str, path: str, serve_web: bool) -> bool:
    if method in ("GET", "HEAD"):
        if path in _SETUP_API_GET:
            return True
        if serve_web and (path in _SETUP_WEB_GET or _is_static_web_asset(path)):
            return True
    if method == "POST" and path in _SETUP_API_POST:
        return True
    return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class CloudGate:
    """Pure ASGI middleware enforcing cloud authentication, host/origin, and headers."""

    def __init__(self, app, config: CloudConfig | None = None) -> None:
        self.app = app
        self._config = config
        self._library_id_cache: str | None = None

    @property
    def config(self) -> CloudConfig:
        if self._config is not None:
            return self._config
        return get_cloud_config()

    def _library_id(self) -> str:
        if self._library_id_cache is None:
            self._library_id_cache = get_library_id()
        return self._library_id_cache

    def _resolve_bearer(self, auth_header: str) -> dict | None:
        scheme, _, raw_token = auth_header.strip().partition(" ")
        token = raw_token.strip()
        if scheme.lower() != "bearer" or not token:
            return None
        digest = _hash_token(token)
        now = datetime.now(timezone.utc)
        with get_conn() as conn:
            row = conn.execute(
                """SELECT id, token_hash, name, created_at, expires_at, last_used_at
                   FROM auth_tokens WHERE token_hash = ?""",
                (digest,),
            ).fetchone()
            if not row or not hmac.compare_digest(row["token_hash"], digest):
                return None
            if row["expires_at"]:
                exp = _parse_ts(row["expires_at"])
                if exp is None or now >= exp:
                    return None
            last_used = _parse_ts(row["last_used_at"])
            if last_used is None or (now - last_used).total_seconds() >= _LAST_SEEN_THROTTLE_S:
                conn.execute(
                    "UPDATE auth_tokens SET last_used_at = ? WHERE id = ?",
                    (now.isoformat(timespec="microseconds"), row["id"]),
                )
        return {
            "type": "token",
            "id": row["id"],
            "name": row["name"],
            "created_at": row["created_at"],
        }

    def _resolve_session(self, token: str) -> dict | None:
        digest = _hash_token(token)
        now = datetime.now(timezone.utc)
        with get_conn() as conn:
            row = conn.execute(
                """SELECT id, token_hash, kind, name, created_at, expires_at, last_seen_at
                   FROM auth_sessions WHERE token_hash = ?""",
                (digest,),
            ).fetchone()
            if not row or not hmac.compare_digest(row["token_hash"], digest):
                return None
            exp = _parse_ts(row["expires_at"])
            if exp is None or now >= exp:
                return None
            last_seen = _parse_ts(row["last_seen_at"])
            if last_seen is None or (now - last_seen).total_seconds() >= _LAST_SEEN_THROTTLE_S:
                conn.execute(
                    "UPDATE auth_sessions SET last_seen_at = ? WHERE id = ?",
                    (now.isoformat(timespec="microseconds"), row["id"]),
                )
        return {
            "type": row["kind"],
            "id": row["id"],
            "name": row["name"],
            "created_at": row["created_at"],
        }

    def _wrap_send(self, send, *, is_api: bool, authenticated: bool, cfg: CloudConfig):
        async def send_with_headers(message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", [])
                    if not k.lower().startswith(b"access-control-allow-")
                    and k.lower() not in _SECURITY_HEADER_NAMES
                ]
                headers.extend(
                    build_security_headers(
                        cfg,
                        is_api=is_api,
                        library_id=self._library_id() if (is_api and authenticated) else None,
                    )
                )
                message = {**message, "headers": headers}
            await send(message)

        return send_with_headers

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        cfg = self.config
        method = scope["method"]
        path = scope["path"]
        is_api = is_api_path(path)
        scope.setdefault("state", {})

        # /api/health (GET/HEAD) is exempt from Host checks for platform healthchecks.
        if path == "/api/health" and method in ("GET", "HEAD"):
            wrapped_send = self._wrap_send(send, is_api=True, authenticated=False, cfg=cfg)
            await self.app(scope, receive, wrapped_send)
            return

        host = _header(scope, b"host").lower()
        if host != cfg.host:
            wrapped_send = self._wrap_send(send, is_api=is_api, authenticated=False, cfg=cfg)
            await JSONResponse({"detail": "bad_host"}, status_code=403)(
                scope, receive, wrapped_send
            )
            return

        auth_header = _header(scope, b"authorization")
        unsafe = method not in _SAFE_METHODS
        public = _is_public_route(method, path, cfg.serve_web)

        cloud_auth: dict | None = None
        if auth_header:
            cloud_auth = self._resolve_bearer(auth_header)
            if cloud_auth is None:
                wrapped_send = self._wrap_send(
                    send, is_api=is_api, authenticated=False, cfg=cfg
                )
                await JSONResponse({"detail": "auth_required"}, status_code=401)(
                    scope, receive, wrapped_send
                )
                return
        else:
            cookie_val = _cookie_token(scope, cookie_name(cfg))
            if unsafe:
                origin = _header(scope, b"origin")
                if cookie_val is not None:
                    if not _origin_matches(origin, cfg.origin):
                        wrapped_send = self._wrap_send(
                            send, is_api=is_api, authenticated=False, cfg=cfg
                        )
                        await JSONResponse({"detail": "bad_origin"}, status_code=403)(
                            scope, receive, wrapped_send
                        )
                        return
                elif origin and not _origin_matches(origin, cfg.origin):
                    wrapped_send = self._wrap_send(
                        send, is_api=is_api, authenticated=False, cfg=cfg
                    )
                    await JSONResponse({"detail": "bad_origin"}, status_code=403)(
                        scope, receive, wrapped_send
                    )
                    return
                elif public and not origin:
                    wrapped_send = self._wrap_send(
                        send, is_api=is_api, authenticated=False, cfg=cfg
                    )
                    await JSONResponse({"detail": "bad_origin"}, status_code=403)(
                        scope, receive, wrapped_send
                    )
                    return

            if cookie_val is not None:
                cloud_auth = self._resolve_session(cookie_val)

        scope["state"]["cloud_auth"] = cloud_auth

        if cloud_auth is None and not public:
            wrapped_send = self._wrap_send(send, is_api=is_api, authenticated=False, cfg=cfg)
            if is_api or not cfg.serve_web or method not in ("GET", "HEAD"):
                await JSONResponse({"detail": "auth_required"}, status_code=401)(
                    scope, receive, wrapped_send
                )
            else:
                await RedirectResponse("/login", status_code=302)(
                    scope, receive, wrapped_send
                )
            return

        if (
            cloud_auth is not None
            and cloud_auth.get("type") == "setup"
            and not _is_setup_allowed(method, path, cfg.serve_web)
        ):
            wrapped_send = self._wrap_send(
                send, is_api=is_api, authenticated=True, cfg=cfg
            )
            await JSONResponse({"detail": "setup_required"}, status_code=403)(
                scope, receive, wrapped_send
            )
            return

        wrapped_receive = receive
        if method == "POST" and path in ("/api/images", "/api/images/import"):
            body_bytes = 0

            async def limited_receive():
                nonlocal body_bytes
                message = await receive()
                if message["type"] == "http.request":
                    body_bytes += len(message.get("body", b""))
                    if body_bytes > _MAX_RAW_UPLOAD_BYTES:
                        raise HTTPException(
                            status_code=413, detail="Request exceeds 200 MB limit"
                        )
                return message

            wrapped_receive = limited_receive

        wrapped_send = self._wrap_send(
            send,
            is_api=is_api,
            authenticated=cloud_auth is not None,
            cfg=cfg,
        )
        await self.app(scope, wrapped_receive, wrapped_send)
