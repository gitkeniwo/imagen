"""FastAPI application: wires routes and serves the built frontend."""
import logging
import os
import re
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import remote
from .cloud_config import get_cloud_config, is_cloud_mode, load_cloud_config, set_cloud_config
from .cloud_gate import CloudGate, build_security_headers, is_api_path
from .db import init_storage
from .remote_gate import RemoteGate, is_lan
from .routes import drafts, generate, generations, images, providers, series, settings, stats, tags
from .routes import desktop as desktop_routes
from .routes import limits as limits_routes
from .routes import remote as remote_routes
from .routes import storage as storage_routes

_cloud_mode = is_cloud_mode()
_cloud_cfg = None
if _cloud_mode:
    _cloud_cfg = load_cloud_config()
    set_cloud_config(_cloud_cfg)
else:
    set_cloud_config(None)
    remote.check_server_code()

logger = logging.getLogger("imagen.app")

app = (
    FastAPI(title="Imagen", docs_url=None, redoc_url=None, openapi_url=None)
    if _cloud_mode
    else FastAPI(title="Imagen")
)


# Suppress uvicorn access logs for noisy progress-poll requests.
class _ProgressAccessFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return "/api/generate/progress/" not in record.getMessage()


class _CloudAccessFilter(logging.Filter):
    """Strip query strings from access logs in cloud mode."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            clean = args[2].split("?", 1)[0]
            if clean != args[2]:
                record.args = (*args[:2], clean, *args[3:])
        elif isinstance(record.msg, str) and "?" in record.msg:
            record.msg = re.sub(r"(\s/\S*?)\?\S+", r"\1", record.msg)
        return True


_access_logger = logging.getLogger("uvicorn.access")
_access_logger.addFilter(_ProgressAccessFilter())
if _cloud_mode:
    _access_logger.addFilter(_CloudAccessFilter())

if _cloud_mode:
    # Cloud mode serves same-origin only; never enable CORS.
    app.add_middleware(CloudGate, config=_cloud_cfg)

    @app.exception_handler(Exception)
    async def _cloud_unhandled_exception(request: Request, exc: Exception):
        logger.error("Unhandled %s on %s %s", type(exc).__name__, request.method, request.url.path)
        cfg = _cloud_cfg or get_cloud_config()
        headers = {
            k.decode("latin-1"): v.decode("latin-1")
            for k, v in build_security_headers(
                cfg,
                is_api=is_api_path(request.url.path),
            )
        }
        return JSONResponse({"detail": "Internal server error"}, status_code=500, headers=headers)
else:
    # Allow the Vite dev server (separate origin) during development.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Outermost: Host + cross-site checks everywhere; LAN trust rules on desktop.
    app.add_middleware(RemoteGate)


@app.on_event("startup")
def _startup() -> None:
    init_storage()
    if _cloud_mode:
        assert _cloud_cfg is not None
        from .blobstore import S3BlobStore, set_blob_store
        from .cloud_config import (
            check_dev_bind_host,
            materialize_google_credentials,
            verify_media_bucket,
            verify_setup_code_required,
        )
        from .cloud_schema import init_cloud_schema

        check_dev_bind_host(_cloud_cfg)
        init_cloud_schema()
        from .routes.transfer import purge_staging

        purge_staging()
        verify_media_bucket(_cloud_cfg)
        verify_setup_code_required(_cloud_cfg)
        materialize_google_credentials()
        set_blob_store(
            S3BlobStore(
                endpoint=_cloud_cfg.s3.endpoint,
                region=_cloud_cfg.s3.region,
                bucket=_cloud_cfg.s3.bucket,
                access_key_id=_cloud_cfg.s3.access_key_id,
                secret_access_key=_cloud_cfg.s3.secret_access_key,
                path_style=_cloud_cfg.s3.path_style,
            )
        )


if _cloud_mode:
    @app.on_event("startup")
    async def _cloud_cleanup_startup() -> None:
        from . import cloud_cleanup

        await cloud_cleanup.startup()

    @app.on_event("shutdown")
    async def _cloud_cleanup_shutdown() -> None:
        from . import cloud_cleanup

        await cloud_cleanup.shutdown()
elif remote.is_desktop():
    @app.on_event("startup")
    async def _remote_startup() -> None:
        await remote.startup(app)

    @app.on_event("shutdown")
    async def _remote_shutdown() -> None:
        await remote.shutdown()


@app.get("/api/health")
def health(request: Request):
    if _cloud_mode:
        return {"ok": True}
    # `token` lets the desktop shell verify it is talking to *its* backend on
    # the shared, fixed port. Docker runs without the env var, so it stays None.
    # LAN clients never see it.
    return {
        "ok": True,
        "app": "imagen",
        "token": None if is_lan(request.scope) else os.environ.get("IMAGEN_INSTANCE_TOKEN"),
    }


app.include_router(settings.router)
app.include_router(storage_routes.router)
app.include_router(providers.router)
app.include_router(images.router)
app.include_router(generate.router)
app.include_router(generations.router)
app.include_router(stats.router)
app.include_router(tags.router)
app.include_router(drafts.router)
app.include_router(series.router)
app.include_router(remote_routes.session_router)
if _cloud_mode:
    from .routes import auth as auth_routes
    from .routes import transfer as transfer_routes

    app.include_router(auth_routes.router)
    app.include_router(limits_routes.router)
    app.include_router(transfer_routes.router)
else:
    if remote.is_desktop():
        from .routes import cloud_libraries as cloud_libraries_routes
        from .routes import cloud_upload as cloud_upload_routes
        from .routes import originals as originals_routes

        app.include_router(remote_routes.router)
        app.include_router(desktop_routes.router)
        app.include_router(cloud_libraries_routes.router)
        app.include_router(cloud_upload_routes.router)
        app.include_router(originals_routes.router)
    elif remote.is_server_auth():
        app.include_router(remote_routes.router)


# Serve the production build of the frontend if present.
def _resolve_dist() -> Path:
    """Locate the built frontend.

    Order: explicit override -> PyInstaller bundle -> repo-relative checkout.
    """
    override = os.environ.get("IMAGEN_FRONTEND_DIST")
    if override:
        return Path(override).expanduser().resolve()
    if getattr(sys, "frozen", False):
        # onedir: resources land in `_internal/` (sys._MEIPASS).
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "frontend_dist"
    return Path(__file__).resolve().parent.parent.parent / "frontend" / "dist"


DIST = _resolve_dist()

# The webview (WKWebView inside the desktop shell, or a browser) heuristically
# caches `index.html` because FileResponse sends no Cache-Control header. That
# pins the whole SPA to a previously built bundle: asset filenames are hashed,
# but the HTML that points at them is reused, so a fresh install keeps showing
# the old UI until the cache entry expires. Never let HTML be stored.
NO_STORE = {"Cache-Control": "no-store, max-age=0"}

if DIST.exists() and (not _cloud_mode or (_cloud_cfg is not None and _cloud_cfg.serve_web)):
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

    @app.get("/")
    def index():
        return FileResponse(DIST / "index.html", headers=NO_STORE)

    @app.get("/{full_path:path}")
    def spa(full_path: str):
        # Unmatched API routes must 404 as JSON, not fall back to index.html.
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not found")
        if _cloud_mode and (
            full_path in ("docs", "redoc", "openapi.json")
            or full_path.startswith(("docs/", "redoc/"))
        ):
            raise HTTPException(status_code=404, detail="Not found")
        # Fall back to index.html for client-side routing (non-/api paths).
        # Resolve and require containment in DIST so `..` segments can't
        # escape the build directory.
        candidate = (DIST / full_path).resolve()
        if candidate.is_relative_to(DIST) and candidate.is_file():
            return FileResponse(candidate, headers=NO_STORE)
        return FileResponse(DIST / "index.html", headers=NO_STORE)
