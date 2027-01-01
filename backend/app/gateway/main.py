"""FastAPI ASGI application for desktop cloud gateway mode (no app.db import)."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .. import cloud_libraries
from ..api_version import API_VERSION
from ..remote_gate import RemoteGate
from ..routes import cloud_libraries as cloud_libraries_routes
from . import desktop as gateway_desktop
from . import proxy
from .cache import get_cache

logger = logging.getLogger("imagen.gateway")

MAX_RECENT_LIBRARIES = 8
DAILY_IDLE_EVICT_S = 86400.0
NO_STORE = {"Cache-Control": "no-store, max-age=0"}
_API_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    cloud_id = proxy.active_cloud_id()
    if cloud_id:
        cloud_libraries.touch_library(cloud_id)
    cache = get_cache()
    idle_task: asyncio.Task | None = None
    if cache is not None:
        await asyncio.to_thread(cache.evict_idle)
        await asyncio.to_thread(cache.evict_if_needed)
        idle_task = asyncio.create_task(_daily_idle_evict_loop())
    try:
        yield
    finally:
        if idle_task is not None:
            idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await idle_task
        if cache is not None:
            await asyncio.to_thread(cache.flush)
        await proxy.close_client()


app = FastAPI(
    title="Imagen Gateway",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_lifespan,
)
app.add_middleware(RemoteGate)


async def _daily_idle_evict_loop() -> None:
    while True:
        await asyncio.sleep(DAILY_IDLE_EVICT_S)
        cache = get_cache()
        if cache is not None:
            try:
                await asyncio.to_thread(cache.evict_idle)
            except Exception:  # noqa: BLE001
                logger.exception("daily idle cache eviction failed")


@app.get("/api/health")
def health():
    return {
        "ok": True,
        "app": "imagen",
        "token": os.environ.get("IMAGEN_INSTANCE_TOKEN"),
    }


@app.get("/api/remote/status")
def remote_status(recheck: bool = False):
    return gateway_desktop.paused_remote_status()


@app.get("/api/session")
async def session():
    cloud_id = proxy.active_cloud_id()
    if not cloud_id:
        return {
            "remote": False,
            "host_name": None,
            "device": None,
            "role": "owner",
            "library_key": None,
            "kind": "cloud",
            "api_version": API_VERSION,
            "library_id": None,
            "library_name": None,
            "public_url": None,
            "capabilities": ["switch_library", "local_cache"],
            "auth": None,
        }

    data, err = await proxy.fetch_upstream_json("GET", "/api/session", cloud_id=cloud_id)
    if err is not None:
        return err
    assert data is not None

    caps = [
        cap
        for cap in (data.get("capabilities") if isinstance(data.get("capabilities"), list) else [])
        if isinstance(cap, str) and cap not in ("manage_access", "edit_limits")
    ]
    for extra in ("switch_library", "local_cache"):
        if extra not in caps:
            caps.append(extra)

    lib_key = hashlib.sha256(cloud_id.encode("utf-8")).hexdigest()[:16]
    return {
        **data,
        "remote": False,
        "host_name": None,
        "device": None,
        "role": "owner",
        "library_key": lib_key,
        "kind": "cloud",
        "api_version": API_VERSION,
        "library_id": cloud_id,
        "capabilities": caps,
    }


def _local_recent_libraries() -> list[dict]:
    """Read local recent libraries from ui.json (read-only, zero app.db)."""
    raw = os.environ.get("IMAGEN_UI_PATH")
    if not raw:
        return []
    try:
        data = json.loads(Path(raw).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("recent_libraries") if isinstance(data, dict) else None
    out: list[dict] = []
    shell_index = 0
    for item in (items if isinstance(items, list) else []):
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or not os.path.isabs(path):
            continue
        if shell_index >= MAX_RECENT_LIBRARIES:
            break
        index = shell_index
        shell_index += 1
        p = Path(path)
        resolved = p.resolve()
        at = item.get("opened_at")
        out.append({
            "index": index,
            "path": path,
            "id": hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16],
            "name": p.name or path,
            "opened_at": at if isinstance(at, int) else None,
            "exists": (p / "app.db").is_file(),
        })
    return out


@app.get("/api/settings/library")
async def get_library():
    cloud_id = proxy.active_cloud_id()
    recent = _local_recent_libraries()
    cloud_list = cloud_libraries.list_libraries()
    if not cloud_id:
        return {
            "path": "",
            "name": "",
            "desktop": True,
            "images": 0,
            "bytes": 0,
            "history": 0,
            "key": None,
            "recent": recent,
            "cloud_libraries": cloud_list,
        }

    lib = cloud_libraries.get_library(cloud_id)
    lib_key = hashlib.sha256(cloud_id.encode("utf-8")).hexdigest()[:16]
    name = lib["name"] if lib else cloud_id
    images = 0
    total_bytes = 0
    history = 0

    data, err = await proxy.fetch_upstream_json("GET", "/api/settings/library", cloud_id=cloud_id)
    if err is None and data is not None:
        if isinstance(data.get("name"), str) and data["name"].strip():
            name = data["name"].strip()
        images = int(data.get("images") or 0)
        total_bytes = int(data.get("bytes") or 0)
        history = int(data.get("history") or 0)

    return {
        "path": "",
        "name": name,
        "desktop": True,
        "images": images,
        "bytes": total_bytes,
        "history": history,
        "key": lib_key,
        "library_id": cloud_id,
        "url": lib["url"] if lib else None,
        "recent": recent,
        "cloud_libraries": cloud_list,
    }


app.include_router(gateway_desktop.router)
app.include_router(cloud_libraries_routes.router)


@app.api_route("/api", methods=_API_METHODS)
async def api_root():
    return JSONResponse({"detail": "Not found"}, status_code=404)


@app.api_route("/api/{api_path:path}", methods=_API_METHODS)
async def api_proxy_or_404(api_path: str, request: Request):
    if proxy.active_cloud_id() and proxy.is_proxied_path(
        request.url.path, request.scope.get("raw_path")
    ):
        return await proxy.proxy_request(request)
    return JSONResponse({"detail": "Not found"}, status_code=404)


def _resolve_dist() -> Path:
    override = os.environ.get("IMAGEN_FRONTEND_DIST")
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "frontend_dist"
    return Path(__file__).resolve().parent.parent.parent.parent / "frontend" / "dist"


DIST = _resolve_dist()

if DIST.exists():
    assets_dir = DIST / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/")
    def index():
        return FileResponse(DIST / "index.html", headers=NO_STORE)

    @app.get("/{full_path:path}")
    def spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        if full_path in ("docs", "redoc", "openapi.json") or full_path.startswith(("docs/", "redoc/")):
            raise HTTPException(status_code=404, detail="Not found")
        candidate = (DIST / full_path).resolve()
        if candidate.is_relative_to(DIST) and candidate.is_file():
            return FileResponse(candidate, headers=NO_STORE)
        return FileResponse(DIST / "index.html", headers=NO_STORE)
