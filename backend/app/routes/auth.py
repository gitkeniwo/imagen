"""Cloud authentication routes under /api/auth (mounted only in cloud mode)."""
from __future__ import annotations

import hmac
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .. import cloud_auth
from ..cloud_auth import CloudAuthError, RateLimitError
from ..cloud_config import get_cloud_config
from ..cloud_gate import (
    client_ip,
    require_cloud_auth,
    require_passkey,
    require_passkey_or_recovery,
)
from ..db import get_library_name

router = APIRouter(prefix="/api/auth", tags=["auth"])


class SetupBeginBody(BaseModel):
    code: str = Field(default="", max_length=256)


class SetupFinishBody(BaseModel):
    remember: bool = False


class RegisterVerifyBody(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=128)
    credential: dict[str, Any] | str
    name: str | None = Field(default=None, max_length=80)


class LoginVerifyBody(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=128)
    credential: dict[str, Any] | str
    remember: bool = False


class RecoveryBody(BaseModel):
    code: str = Field(default="", max_length=128)
    remember: bool = False


class RenamePasskeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class CreateTokenBody(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    expires_days: Literal[90, 365] | None = None


def _rate_limit_response(retry_after: int) -> JSONResponse:
    return JSONResponse(
        {"detail": "rate_limited", "retry_after": retry_after},
        status_code=429,
        headers={"Retry-After": str(retry_after)},
    )


def _require_setup_session(request: Request) -> dict:
    auth = require_cloud_auth(request)
    if auth.get("type") != "setup":
        raise HTTPException(status_code=403, detail="setup_session_required")
    return auth


def _require_setup_passkey_or_recovery(request: Request) -> dict:
    auth = require_cloud_auth(request)
    if auth.get("type") not in ("setup", "passkey", "recovery"):
        raise HTTPException(status_code=403, detail="passkey_required")
    return auth


def _session_label(request: Request, fallback: str) -> str:
    ua = request.headers.get("user-agent", "")
    if not ua:
        return fallback
    browser = ""
    if "Edg/" in ua:
        browser = "Edge"
    elif "Chrome/" in ua and "Chromium" not in ua:
        browser = "Chrome"
    elif "Firefox/" in ua:
        browser = "Firefox"
    elif "Safari/" in ua:
        browser = "Safari"

    os_name = ""
    if "iPhone" in ua or "iPad" in ua:
        os_name = "iOS"
    elif "Android" in ua:
        os_name = "Android"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        os_name = "macOS"
    elif "Windows" in ua:
        os_name = "Windows"
    elif "Linux" in ua:
        os_name = "Linux"

    if browser and os_name:
        return f"{browser} on {os_name}"
    if browser or os_name:
        return browser or os_name
    return fallback


@router.get("/state")
def auth_state():
    """Public auth state: setup flag and library display name only."""
    return {
        "setup_required": cloud_auth.is_setup_required(),
        "library_name": get_library_name(),
    }


@router.post("/setup/begin")
def setup_begin(body: SetupBeginBody, request: Request, response: Response):
    """Exchange the initial IMAGEN_SETUP_CODE for a 15-minute setup session."""
    if not cloud_auth.is_setup_required():
        raise HTTPException(status_code=409, detail="setup_complete")

    cfg = get_cloud_config()
    ip = client_ip(request)
    limiter = cloud_auth.get_rate_limiter()
    try:
        limiter.check_allowed(ip, include_global=True)
    except RateLimitError as exc:
        return _rate_limit_response(exc.retry_after)

    submitted = body.code.strip()
    expected = cfg.setup_code or ""
    valid = bool(expected) and hmac.compare_digest(
        submitted.encode("utf-8"), expected.encode("utf-8")
    )
    if not valid:
        retry_after = limiter.record_failure(ip, include_global=True)
        if retry_after is not None:
            return _rate_limit_response(retry_after)
        raise HTTPException(status_code=401, detail="invalid_setup_code")

    limiter.reset_ip(ip)
    _, raw_token, max_age = cloud_auth.create_session("setup", name="Setup")
    cloud_auth.set_session_cookie(response, cfg, raw_token, max_age)
    return {"ok": True}


@router.post("/setup/finish")
def setup_finish(
    request: Request,
    response: Response,
    body: SetupFinishBody | None = Body(default=None),
    auth: dict = Depends(_require_setup_session),
):
    """Finalize initial setup once a passkey and recovery code exist."""
    remember = body.remember if body is not None else False
    cfg = get_cloud_config()
    try:
        _, raw_token, max_age = cloud_auth.complete_setup(
            auth["id"],
            session_name=_session_label(request, fallback="Passkey"),
            remember=remember,
        )
    except CloudAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    cloud_auth.set_session_cookie(response, cfg, raw_token, max_age)
    return {"ok": True}


@router.post("/register/options")
def register_options(_auth: dict = Depends(_require_setup_passkey_or_recovery)):
    """Return WebAuthn registration options and a single-use challenge_id."""
    cfg = get_cloud_config()
    challenge_id, options = cloud_auth.begin_registration(cfg)
    return {"challenge_id": challenge_id, "options": options}


@router.post("/register/verify")
def register_verify(
    body: RegisterVerifyBody,
    _auth: dict = Depends(_require_setup_passkey_or_recovery),
):
    """Verify WebAuthn registration attestation and store the new passkey."""
    cfg = get_cloud_config()
    try:
        return cloud_auth.finish_registration(
            cfg,
            challenge_id=body.challenge_id,
            credential=body.credential,
            name=body.name,
        )
    except CloudAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post("/login/options")
def login_options(request: Request):
    """Return discoverable WebAuthn authentication options (per-IP rate-limited only)."""
    if cloud_auth.is_setup_required():
        raise HTTPException(status_code=409, detail="setup_required")
    ip = client_ip(request)
    limiter = cloud_auth.get_rate_limiter()
    try:
        limiter.check_allowed(ip, include_global=False)
    except RateLimitError as exc:
        return _rate_limit_response(exc.retry_after)

    cfg = get_cloud_config()
    challenge_id, options = cloud_auth.begin_authentication(cfg)
    return {"challenge_id": challenge_id, "options": options}


@router.post("/login/verify")
def login_verify(body: LoginVerifyBody, request: Request, response: Response):
    """Verify WebAuthn assertion and issue a passkey session cookie (per-IP rate-limited only)."""
    if cloud_auth.is_setup_required():
        raise HTTPException(status_code=409, detail="setup_required")
    ip = client_ip(request)
    limiter = cloud_auth.get_rate_limiter()
    try:
        limiter.check_allowed(ip, include_global=False)
    except RateLimitError as exc:
        return _rate_limit_response(exc.retry_after)

    cfg = get_cloud_config()
    try:
        passkey = cloud_auth.finish_authentication(
            cfg,
            challenge_id=body.challenge_id,
            credential=body.credential,
        )
    except CloudAuthError as exc:
        retry_after = limiter.record_failure(ip, include_global=False)
        if retry_after is not None:
            return _rate_limit_response(retry_after)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    limiter.reset_ip(ip)
    _, raw_token, max_age = cloud_auth.create_session(
        "passkey",
        passkey_id=passkey["id"],
        name=_session_label(request, fallback=passkey["name"]),
        remember=body.remember,
    )
    cloud_auth.set_session_cookie(response, cfg, raw_token, max_age)
    return {"ok": True}


@router.post("/recovery")
def recovery_login(body: RecoveryBody, request: Request, response: Response):
    """Consume the single-use recovery code and issue a recovery session."""
    ip = client_ip(request)
    limiter = cloud_auth.get_rate_limiter()
    try:
        limiter.check_allowed(ip, include_global=True)
    except RateLimitError as exc:
        return _rate_limit_response(exc.retry_after)

    if not cloud_auth.consume_recovery_code(body.code):
        retry_after = limiter.record_failure(ip, include_global=True)
        if retry_after is not None:
            return _rate_limit_response(retry_after)
        raise HTTPException(status_code=401, detail="invalid_recovery_code")

    limiter.reset_ip(ip)
    cfg = get_cloud_config()
    _, raw_token, max_age = cloud_auth.create_session(
        "recovery",
        name=_session_label(request, fallback="Recovery"),
        remember=body.remember,
    )
    cloud_auth.set_session_cookie(response, cfg, raw_token, max_age)
    return {"ok": True, "recovery": True}


@router.post("/recovery/regenerate")
def recovery_regenerate(_auth: dict = Depends(_require_setup_passkey_or_recovery)):
    """Generate a new single-use recovery code, returning plaintext once."""
    return {"code": cloud_auth.regenerate_recovery_code()}


@router.post("/logout")
def logout(response: Response, auth: dict = Depends(_require_setup_passkey_or_recovery)):
    """Revoke the current browser session and clear its cookie."""
    cloud_auth.delete_session(auth["id"])
    cloud_auth.clear_session_cookie(response, get_cloud_config())
    return {"ok": True}


@router.get("/access")
def get_access(auth: dict = Depends(require_passkey_or_recovery)):
    """List registered passkeys, active browser sessions, and access tokens."""
    return cloud_auth.list_access(auth["id"])


@router.patch("/passkeys/{passkey_id}")
def patch_passkey(
    passkey_id: str,
    body: RenamePasskeyBody,
    _auth: dict = Depends(require_passkey_or_recovery),
):
    """Rename a registered passkey."""
    try:
        return cloud_auth.rename_passkey(passkey_id, body.name)
    except CloudAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.delete("/passkeys/{passkey_id}")
def remove_passkey(
    passkey_id: str,
    _auth: dict = Depends(require_passkey_or_recovery),
):
    """Delete a passkey unless it is the last remaining one."""
    try:
        cloud_auth.delete_passkey(passkey_id)
    except CloudAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return {"ok": True}


@router.delete("/sessions/{session_id}")
def revoke_session(
    session_id: str,
    response: Response,
    auth: dict = Depends(require_passkey_or_recovery),
):
    """Revoke a specific browser session."""
    if not cloud_auth.delete_session(session_id):
        raise HTTPException(status_code=404, detail="session_not_found")
    if session_id == auth["id"]:
        cloud_auth.clear_session_cookie(response, get_cloud_config())
    return {"ok": True}


@router.delete("/sessions")
def revoke_other_sessions(
    others: bool = Query(default=True),
    auth: dict = Depends(require_passkey_or_recovery),
):
    """Revoke all browser sessions except the caller's current session."""
    if not others:
        raise HTTPException(status_code=400, detail="Specify others=1 to revoke other sessions")
    revoked = cloud_auth.delete_other_sessions(auth["id"])
    return {"ok": True, "revoked": revoked}


@router.post("/tokens")
def create_token(
    body: CreateTokenBody,
    _auth: dict = Depends(require_passkey),
):
    """Issue a new bearer access token (passkey session required)."""
    try:
        return cloud_auth.create_access_token(body.name, body.expires_days)
    except CloudAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.delete("/tokens/{token_id}")
def revoke_token(
    token_id: str,
    _auth: dict = Depends(require_passkey),
):
    """Immediately revoke an access token (passkey session required)."""
    if not cloud_auth.revoke_access_token(token_id):
        raise HTTPException(status_code=404, detail="token_not_found")
    return {"ok": True}
