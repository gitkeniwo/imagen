"""Local cloud-library manifest & cache endpoints (mounted on local desktop & gateway)."""
from __future__ import annotations

import os
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import cloud_libraries, remote
from ..cloud_libraries import (
    ActiveLibraryError,
    CloudCheckError,
    CloudLibraryMismatch,
    InvalidCloudUrl,
    LibraryNotFound,
)
from ..gateway.cache import get_cache, normalize_clear_kinds
from ..remote_gate import is_lan


def _loopback_only(request: Request) -> None:
    if is_lan(request.scope) or remote.is_server_auth():
        raise HTTPException(status_code=404, detail="Not found")


router = APIRouter(
    prefix="/api",
    tags=["cloud-libraries"],
    dependencies=[Depends(_loopback_only)],
)


class CloudLibraryCheckBody(BaseModel):
    url: str = Field(min_length=1, max_length=512)
    token: str = Field(default="", max_length=512)


class CloudLibraryTokenBody(BaseModel):
    token: str = Field(default="", max_length=512)


class CloudCacheSettingsBody(BaseModel):
    limit_gb: Literal[1, 2, 5, 10] | None = None
    max_idle_days: Literal[7, 30, 90] | None = None


def _check_error_response(exc: CloudCheckError) -> JSONResponse:
    status = exc.check_result.get("status")
    if status in ("app_too_old", "server_too_old"):
        code = 409
    else:
        code = 502
    return JSONResponse({"detail": status, "check": exc.check_result}, status_code=code)


def _with_cache_bytes(item: dict) -> dict:
    cache = get_cache()
    cached = cache.library_bytes(item["id"]) if cache is not None else 0
    return {**item, "cache_bytes": cached}


def _cache_summary() -> dict:
    cache = get_cache()
    if cache is not None:
        return cache.summary()
    return {
        "total_bytes": 0,
        "originals_bytes": 0,
        "thumbs_bytes": 0,
        "by_kind": {
            "originals": {"count": 0, "bytes": 0},
            "thumbs": {"count": 0, "bytes": 0},
        },
        "by_library": [],
        "disk": {
            "free_bytes": 0,
            "total_bytes": 0,
            "used_bytes": 0,
            "cache_ratio": 0.0,
        },
        "settings": cloud_libraries.get_cache_settings(),
    }


@router.get("/cloud-libraries")
def list_cloud_libraries():
    return [_with_cache_bytes(item) for item in cloud_libraries.list_libraries()]


@router.post("/cloud-libraries/check")
def check_cloud_library(body: CloudLibraryCheckBody):
    try:
        result = cloud_libraries.check_cloud_connection(body.url, body.token)
    except InvalidCloudUrl as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result["status"] == "ok":
        result.update(cloud_libraries.fetch_library_summary(body.url, body.token))
    return result


@router.post("/cloud-libraries")
def add_cloud_library(body: CloudLibraryCheckBody):
    try:
        entry, _ = cloud_libraries.upsert_library(body.url, body.token)
    except InvalidCloudUrl as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CloudCheckError as exc:
        return _check_error_response(exc)
    return _with_cache_bytes(entry)


@router.put("/cloud-libraries/{library_id}/token")
def replace_cloud_library_token(library_id: str, body: CloudLibraryTokenBody):
    try:
        entry, _ = cloud_libraries.update_token(library_id, body.token)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except LibraryNotFound as exc:
        raise HTTPException(status_code=404, detail="Not found") from exc
    except CloudLibraryMismatch as exc:
        return JSONResponse(
            {"detail": "cloud_library_mismatch", "check": exc.check_result},
            status_code=409,
        )
    except CloudCheckError as exc:
        return _check_error_response(exc)
    return _with_cache_bytes(entry)


@router.delete("/cloud-libraries/{library_id}")
def delete_cloud_library(library_id: str):
    active_id = (os.environ.get("IMAGEN_CLOUD_ID") or "").strip() or None
    try:
        freed = cloud_libraries.remove_library(library_id, active_id=active_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ActiveLibraryError as exc:
        raise HTTPException(status_code=409, detail="active_library") from exc
    except LibraryNotFound as exc:
        raise HTTPException(status_code=404, detail="Not found") from exc
    return {"ok": True, "freed_bytes": freed}


@router.get("/cloud-cache")
def get_cloud_cache():
    return _cache_summary()


@router.put("/cloud-cache")
def update_cloud_cache(body: CloudCacheSettingsBody):
    kwargs: dict = {}
    if "limit_gb" in body.model_fields_set:
        kwargs["limit_gb"] = body.limit_gb
    if "max_idle_days" in body.model_fields_set:
        kwargs["max_idle_days"] = body.max_idle_days
    try:
        cloud_libraries.set_cache_settings(**kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cache = get_cache()
    if cache is not None:
        cache.evict_idle()
        cache.evict_if_needed()
    return _cache_summary()


@router.delete("/cloud-cache")
def clear_cloud_cache(
    kinds: str | None = Query(default=None),
    library: str | None = Query(default=None),
):
    raw_kinds = [k for k in (kinds or "").split(",") if k.strip()] if kinds else None
    try:
        if raw_kinds is not None:
            normalize_clear_kinds(raw_kinds)
        clean_lib = cloud_libraries.validate_library_id(library) if library else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cache = get_cache()
    freed = (
        cache.clear(kinds=raw_kinds, library_id=clean_lib)
        if cache is not None
        else 0
    )
    return {"freed_bytes": freed}
