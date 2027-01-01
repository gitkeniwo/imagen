"""HTTP reverse proxy and media cache bridge for the cloud gateway (no app.db import)."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from typing import Any
from urllib.parse import quote

import httpx
from fastapi import Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from .. import cloud_libraries
from ..api_version import API_VERSION
from .cache import get_cache, validate_sha_prefix

logger = logging.getLogger("imagen.gateway.proxy")

PROXIED_PREFIXES = (
    "/api/images",
    "/api/generate",
    "/api/generations",
    "/api/drafts",
    "/api/tags",
    "/api/series",
    "/api/stats",
    "/api/providers",
    "/api/storage",
    "/api/limits",
    "/api/settings/vertex",
)

_MEDIA_PATH_RE = re.compile(r"^/api/images/\d+/(file|thumb)$")

_STRIP_REQUEST_HEADERS = frozenset({
    "cookie",
    "origin",
    "authorization",
    "host",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "accept-encoding",
})

_STRIP_RESPONSE_HEADERS = frozenset({
    "set-cookie",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "strict-transport-security",
})

PROXY_TIMEOUT = httpx.Timeout(connect=10.0, read=120.0, write=120.0, pool=10.0)
_RETRYABLE_GET_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.RemoteProtocolError,
)

_client_lock = asyncio.Lock()
_shared_client: httpx.AsyncClient | None = None
_custom_transport: httpx.AsyncBaseTransport | None = None


def set_test_transport(transport: httpx.AsyncBaseTransport | None) -> None:
    """Install or clear an async transport hook for tests."""
    global _custom_transport, _shared_client
    _custom_transport = transport
    _shared_client = None


def _build_client() -> httpx.AsyncClient:
    kwargs: dict[str, Any] = {
        "follow_redirects": False,
        "verify": True,
        "trust_env": False,
        "timeout": PROXY_TIMEOUT,
    }
    if _custom_transport is not None:
        kwargs["transport"] = _custom_transport
    return httpx.AsyncClient(**kwargs)


async def get_client() -> httpx.AsyncClient:
    global _shared_client
    async with _client_lock:
        if _shared_client is None or _shared_client.is_closed:
            _shared_client = _build_client()
        return _shared_client


async def close_client() -> None:
    global _shared_client
    async with _client_lock:
        if _shared_client is not None and not _shared_client.is_closed:
            await _shared_client.aclose()
        _shared_client = None


def _has_unsafe_path_chars(text: str) -> bool:
    for ch in text:
        if ord(ch) < 0x20 or ord(ch) == 0x7F or ch in ("\\", "?", "#"):
            return True
    low = text.lower()
    return "%2e" in low or "%2f" in low or "%5c" in low


def is_proxied_path(path: str, raw_path: bytes | str | None = None) -> bool:
    """True only for explicitly whitelisted upstream cloud API prefixes."""
    if not path.startswith("/") or _has_unsafe_path_chars(path):
        return False
    if any(seg in (".", "..") for seg in path.split("/")):
        return False
    if raw_path is not None:
        raw_str = raw_path.decode("latin-1") if isinstance(raw_path, bytes) else raw_path
        if _has_unsafe_path_chars(raw_str):
            return False
        if any(seg in (".", "..") for seg in raw_str.split("/")):
            return False
    return any(path == prefix or path.startswith(prefix + "/") for prefix in PROXIED_PREFIXES)


def active_cloud_id() -> str | None:
    raw = (os.environ.get("IMAGEN_CLOUD_ID") or "").strip()
    return raw or None


def _resolve_target(cloud_id: str | None = None) -> tuple[str, str, str] | JSONResponse:
    lib_id = cloud_id or active_cloud_id()
    if not lib_id:
        return JSONResponse({"detail": "cloud_unconnected"}, status_code=503)
    lib = cloud_libraries.get_library(lib_id)
    if lib is None:
        return JSONResponse({"detail": "cloud_unreachable"}, status_code=502)
    try:
        base_url = cloud_libraries.normalize_cloud_url(lib["url"])
    except cloud_libraries.InvalidCloudUrl:
        return JSONResponse({"detail": "cloud_unreachable"}, status_code=502)
    token = cloud_libraries.get_token(lib_id)
    if not token:
        return JSONResponse({"detail": "cloud_token_invalid"}, status_code=502)
    return lib_id, base_url, token


def _parse_api_header(resp: httpx.Response) -> tuple[bool, int | None]:
    raw = resp.headers.get("x-imagen-api")
    if raw is None or not raw.strip():
        return False, None
    try:
        return True, int(raw.strip())
    except ValueError:
        return True, None


def _validate_upstream_response(
    resp: httpx.Response,
    expected_library_id: str,
) -> JSONResponse | None:
    if 300 <= resp.status_code < 400:
        return JSONResponse({"detail": "cloud_unreachable"}, status_code=502)

    has_api, server_api = _parse_api_header(resp)
    if not has_api and resp.status_code >= 500:
        return JSONResponse({"detail": "cloud_unreachable"}, status_code=502)

    if resp.status_code == 401:
        if has_api and server_api != API_VERSION:
            return JSONResponse(
                {
                    "detail": "cloud_version_mismatch",
                    "app_api_version": API_VERSION,
                    "server_api_version": server_api,
                },
                status_code=409,
            )
        return JSONResponse({"detail": "cloud_token_invalid"}, status_code=502)

    if not has_api or server_api != API_VERSION:
        return JSONResponse(
            {
                "detail": "cloud_version_mismatch",
                "app_api_version": API_VERSION,
                "server_api_version": server_api,
            },
            status_code=409,
        )

    got_lib = (resp.headers.get("x-imagen-library") or "").strip()
    if got_lib != expected_library_id:
        return JSONResponse({"detail": "cloud_library_mismatch"}, status_code=502)

    return None


def _build_upstream_headers(request: Request, token: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        if key.lower() in _STRIP_REQUEST_HEADERS:
            continue
        headers[key] = value
    headers["authorization"] = f"Bearer {token}"
    headers["accept-encoding"] = "identity"
    return headers


def _build_downstream_headers(resp: httpx.Response) -> dict[str, str]:
    headers: dict[str, str] = {}
    encoded = (resp.headers.get("content-encoding") or "").strip().lower()
    decoded_by_httpx = bool(encoded and encoded != "identity")
    for key, value in resp.headers.items():
        low = key.lower()
        if low in _STRIP_RESPONSE_HEADERS:
            continue
        if decoded_by_httpx and low in ("content-encoding", "content-length"):
            continue
        headers[key] = value
    return headers


async def _send_upstream(
    *,
    method: str,
    url: str,
    headers: dict[str, str],
    content=None,
) -> httpx.Response:
    client = await get_client()
    attempts = 2 if method in ("GET", "HEAD") else 1
    last_exc: Exception | None = None
    for attempt in range(attempts):
        req = client.build_request(method, url, headers=headers, content=content)
        try:
            return await client.send(req, stream=True)
        except _RETRYABLE_GET_ERRORS as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                continue
            raise
    assert last_exc is not None
    raise last_exc


async def fetch_upstream_json(
    method: str,
    path: str,
    *,
    cloud_id: str | None = None,
) -> tuple[dict | None, JSONResponse | None]:
    """Fetch and validate a small JSON payload from the active cloud library."""
    resolved = _resolve_target(cloud_id)
    if isinstance(resolved, JSONResponse):
        return None, resolved
    lib_id, base_url, token = resolved

    headers = {
        "authorization": f"Bearer {token}",
        "accept": "application/json",
        "accept-encoding": "identity",
    }
    try:
        resp = await _send_upstream(
            method=method,
            url=f"{base_url}{path}",
            headers=headers,
        )
    except httpx.RequestError as exc:
        logger.warning("upstream %s %s unreachable: %s", method, path, type(exc).__name__)
        return None, JSONResponse({"detail": "cloud_unreachable"}, status_code=502)

    try:
        err = _validate_upstream_response(resp, lib_id)
        if err is not None:
            return None, err
        raw = await resp.aread()
    finally:
        await resp.aclose()

    if resp.status_code >= 400:
        try:
            body = httpx.Response(resp.status_code, content=raw).json()
        except ValueError:
            body = {"detail": "upstream_error"}
        return None, JSONResponse(body, status_code=resp.status_code)

    try:
        data = httpx.Response(resp.status_code, content=raw).json()
    except ValueError:
        return None, JSONResponse({"detail": "cloud_unreachable"}, status_code=502)
    if not isinstance(data, dict):
        return None, JSONResponse({"detail": "cloud_unreachable"}, status_code=502)
    return data, None


def _adjusted_disposition(disposition: str | None, request: Request, kind: str) -> str | None:
    dl_raw = (request.query_params.get("download") or "").strip().lower()
    want_attachment = dl_raw in ("1", "true", "yes")
    if not disposition:
        return "attachment" if (want_attachment and kind == "file") else None
    stripped = disposition.strip()
    low = stripped.lower()
    if want_attachment:
        if low.startswith("inline"):
            return "attachment" + stripped[6:]
        if low.startswith("attachment"):
            return stripped
        return f"attachment; {stripped}"
    if low.startswith("attachment"):
        return "inline" + stripped[10:]
    return stripped


def _serve_cached_media(
    request: Request,
    lib_id: str,
    kind: str,
    sha_prefix: str,
) -> Response | None:
    cache = get_cache()
    if cache is None:
        return None
    reader = cache.open_for_read(lib_id, kind, sha_prefix)
    if reader is None:
        return None

    headers = {
        "Cache-Control": "private, max-age=31536000, immutable",
        "ETag": reader.etag,
        "Content-Length": str(reader.size),
    }
    disposition = _adjusted_disposition(reader.disposition, request, kind)
    if disposition:
        headers["Content-Disposition"] = disposition

    if_none = request.headers.get("if-none-match", "")
    if reader.etag and reader.etag in if_none:
        reader.close()
        return Response(status_code=304, headers=headers)

    async def _iter_cached():
        try:
            for chunk in reader.iter_chunks():
                yield chunk
        finally:
            reader.close()

    return StreamingResponse(_iter_cached(), media_type=reader.mime, headers=headers)


def _parse_expected_length(resp: httpx.Response) -> tuple[bool, int | None]:
    encoded = (resp.headers.get("content-encoding") or "").strip().lower()
    if encoded and encoded != "identity":
        return False, None
    raw_len = resp.headers.get("content-length")
    if raw_len is None:
        return True, None
    try:
        val = int(raw_len.strip())
    except ValueError:
        return False, None
    if val < 0:
        return False, None
    return True, val


async def proxy_request(request: Request) -> Response:
    """Proxy an allowed /api request to the active cloud server."""
    path = request.url.path
    if not is_proxied_path(path, request.scope.get("raw_path")):
        return JSONResponse({"detail": "Not found"}, status_code=404)

    resolved = _resolve_target()
    if isinstance(resolved, JSONResponse):
        return resolved
    lib_id, base_url, token = resolved

    cache_kind: str | None = None
    cache_sha: str | None = None
    if request.method == "GET":
        media_match = _MEDIA_PATH_RE.fullmatch(path)
        if media_match:
            cache_sha = validate_sha_prefix(request.query_params.get("v"))
            if cache_sha is not None:
                cache_kind = media_match.group(1)
                cached_resp = await asyncio.to_thread(
                    _serve_cached_media, request, lib_id, cache_kind, cache_sha
                )
                if cached_resp is not None:
                    return cached_resp

    query = f"?{request.url.query}" if request.url.query else ""
    upstream_url = f"{base_url}{quote(path, safe='/')}{query}"
    fwd_headers = _build_upstream_headers(request, token)
    has_body = request.method not in ("GET", "HEAD") and (
        request.method in ("POST", "PUT", "PATCH")
        or "content-length" in request.headers
        or "transfer-encoding" in request.headers
    )
    req_content = request.stream() if has_body else None

    try:
        upstream_resp = await _send_upstream(
            method=request.method,
            url=upstream_url,
            headers=fwd_headers,
            content=req_content,
        )
    except httpx.RequestError as exc:
        logger.warning(
            "upstream %s %s unreachable: %s",
            request.method,
            path,
            type(exc).__name__,
        )
        return JSONResponse({"detail": "cloud_unreachable"}, status_code=502)

    err = _validate_upstream_response(upstream_resp, lib_id)
    if err is not None:
        await upstream_resp.aclose()
        return err

    resp_headers = _build_downstream_headers(upstream_resp)
    writer = None
    if cache_kind is not None and cache_sha is not None and upstream_resp.status_code == 200:
        cache = get_cache()
        if cache is not None:
            ok_len, expected_len = _parse_expected_length(upstream_resp)
            if ok_len and (cache_kind != "thumb" or (expected_len is not None and expected_len > 0)):
                writer = cache.begin_write(
                    lib_id,
                    cache_kind,
                    cache_sha,
                    expected_length=expected_len,
                    mime=upstream_resp.headers.get("content-type"),
                    etag=upstream_resp.headers.get("etag"),
                    disposition=upstream_resp.headers.get("content-disposition"),
                )

    async def _stream_response():
        nonlocal writer
        committed = False
        try:
            async for chunk in upstream_resp.aiter_bytes():
                if writer is not None:
                    try:
                        writer.write(chunk)
                    except OSError as exc:
                        logger.warning("cache write failed (%s); continuing stream", type(exc).__name__)
                        writer.abort()
                        writer = None
                yield chunk
            if writer is not None:
                try:
                    await asyncio.to_thread(writer.commit)
                    committed = True
                except OSError as exc:
                    logger.warning("cache commit failed (%s)", type(exc).__name__)
                    writer.abort()
                    writer = None
        finally:
            if writer is not None and not committed:
                writer.abort()
            with contextlib.suppress(BaseException):
                await upstream_resp.aclose()

    return StreamingResponse(
        _stream_response(),
        status_code=upstream_resp.status_code,
        headers=resp_headers,
    )
