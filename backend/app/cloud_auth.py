"""Cloud authentication primitives: WebAuthn passkeys, sessions, recovery codes, tokens, and rate limiting."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import Response

from .cloud_config import CloudConfig
from .cloud_gate import _parse_ts, cookie_name
from .db import get_conn, get_library_id, get_library_name

CHALLENGE_TTL_S = 300.0
CHALLENGE_MAX_ENTRIES = 1024
SETUP_SESSION_TTL = timedelta(minutes=15)
SESSION_SHORT_TTL = timedelta(hours=24)
SESSION_REMEMBER_TTL = timedelta(days=30)
SESSION_REMEMBER_MAX_AGE = 30 * 86400

IP_LOCK_AFTER_FAILURES = 5
IP_LOCK_BASE_S = 60
IP_LOCK_MAX_S = 900
IP_FAILURE_TTL_S = 3600.0
IP_FAILURES_MAX_ENTRIES = 4096
IP_PRUNE_INTERVAL_S = 60.0
GLOBAL_FAILURE_LIMIT = 50
GLOBAL_WINDOW_S = 3600.0

# 32 unambiguous characters -> 5 bits/char; 24 chars = 120 bits of entropy.
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_RECOVERY_LEN = 24
_RECOVERY_GROUP = 4

_VALID_TOKEN_DAYS = (None, 90, 365)


class CloudAuthError(Exception):
    """Base domain error for cloud auth operations."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class RateLimitError(CloudAuthError):
    """Raised when per-IP or global auth rate limit is active."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(429, "rate_limited")
        self.retry_after = max(1, int(retry_after))


class ChallengeError(CloudAuthError):
    """Raised when a WebAuthn challenge is missing, expired, or wrong purpose."""

    def __init__(self, detail: str = "invalid_challenge") -> None:
        super().__init__(400, detail)


class AuthVerificationError(CloudAuthError):
    """Raised when WebAuthn verification fails."""

    def __init__(self, detail: str = "invalid_credential", status_code: int = 400) -> None:
        super().__init__(status_code, detail)


def now_utc() -> datetime:
    """Current UTC timestamp."""
    return datetime.now(timezone.utc)


def iso_utc(dt: datetime) -> str:
    """Format a UTC datetime consistently with CloudGate timestamp parsing."""
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def hash_secret(value: str) -> str:
    """Return the SHA-256 hex digest of a secret string."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_recovery_code(raw: str) -> str:
    """Strip whitespace/hyphens and uppercase before hashing or comparison."""
    return re.sub(r"[\s-]+", "", raw).upper()


def generate_recovery_code() -> str:
    """Generate a single-use recovery code with 120 bits of entropy."""
    chars = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(_RECOVERY_LEN))
    return "-".join(
        chars[i : i + _RECOVERY_GROUP] for i in range(0, _RECOVERY_LEN, _RECOVERY_GROUP)
    )


class ChallengeStore:
    """In-memory, thread-safe, single-use WebAuthn challenge store."""

    def __init__(
        self,
        ttl_s: float = CHALLENGE_TTL_S,
        max_entries: int = CHALLENGE_MAX_ENTRIES,
    ) -> None:
        self._ttl_s = ttl_s
        self._max_entries = max(1, max_entries)
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[bytes, str, float]] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [cid for cid, (_, _, exp) in self._entries.items() if now > exp]
        for cid in expired:
            self._entries.pop(cid, None)

    def create(self, purpose: Literal["register", "login"]) -> tuple[str, bytes]:
        """Issue a fresh 32-byte challenge bound to an explicit purpose."""
        challenge_id = secrets.token_urlsafe(24)
        challenge = secrets.token_bytes(32)
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            while len(self._entries) >= self._max_entries:
                oldest_key = next(iter(self._entries))
                self._entries.pop(oldest_key, None)
            self._entries[challenge_id] = (challenge, purpose, now + self._ttl_s)
        return challenge_id, challenge

    def consume(self, challenge_id: str, expected_purpose: Literal["register", "login"]) -> bytes:
        """Delete and validate a challenge; always single-use even on failure."""
        now = time.monotonic()
        with self._lock:
            entry = self._entries.pop(challenge_id, None)
            self._prune_locked(now)
        if entry is None:
            raise ChallengeError("invalid_challenge")
        challenge, purpose, expires_at = entry
        if now > expires_at or purpose != expected_purpose:
            raise ChallengeError("invalid_challenge")
        return challenge

    def clear(self) -> None:
        """Clear all pending challenges (for tests)."""
        with self._lock:
            self._entries.clear()


class AuthRateLimiter:
    """Per-IP exponential lockout and global setup/recovery failure limiter."""

    def __init__(self, max_ip_entries: int = IP_FAILURES_MAX_ENTRIES) -> None:
        self._lock = threading.Lock()
        self._max_ip_entries = max(1, max_ip_entries)
        self._ip_failures: dict[str, dict[str, float | int]] = {}
        self._last_ip_prune = 0.0
        self._global_failures: deque[float] = deque()

    def _prune_global_locked(self, now: float) -> None:
        while self._global_failures and (now - self._global_failures[0]) >= GLOBAL_WINDOW_S:
            self._global_failures.popleft()

    def _is_expired_unlocked(self, entry: dict[str, float | int], now: float) -> bool:
        return (
            float(entry["locked_until"]) <= now
            and (now - float(entry.get("updated_at", 0.0))) >= IP_FAILURE_TTL_S
        )

    def _prune_ips_locked(self, now: float) -> None:
        expired = [
            ip for ip, entry in self._ip_failures.items() if self._is_expired_unlocked(entry, now)
        ]
        for ip in expired:
            self._ip_failures.pop(ip, None)
        self._last_ip_prune = now

    def _evict_one_ip_locked(self, now: float) -> None:
        victim = next(
            (ip for ip, entry in self._ip_failures.items() if float(entry["locked_until"]) <= now),
            None,
        )
        if victim is None:
            victim = next(iter(self._ip_failures))
        self._ip_failures.pop(victim, None)

    def check_allowed(self, ip: str, *, include_global: bool) -> None:
        """Raise RateLimitError if the IP or global window is currently locked."""
        now = time.monotonic()
        with self._lock:
            entry = self._ip_failures.get(ip)
            if entry is not None:
                locked_until = float(entry["locked_until"])
                if locked_until > now:
                    raise RateLimitError(math.ceil(locked_until - now))
            if include_global:
                self._prune_global_locked(now)
                if len(self._global_failures) >= GLOBAL_FAILURE_LIMIT:
                    oldest = self._global_failures[0]
                    raise RateLimitError(math.ceil(GLOBAL_WINDOW_S - (now - oldest)))

    def record_failure(self, ip: str, *, include_global: bool) -> int | None:
        """Record an auth failure and return retry_after seconds if a limit triggered."""
        now = time.monotonic()
        with self._lock:
            if (
                (now - self._last_ip_prune) >= IP_PRUNE_INTERVAL_S
                or len(self._ip_failures) >= self._max_ip_entries
            ):
                self._prune_ips_locked(now)

            entry = self._ip_failures.pop(ip, None)
            if entry is not None and self._is_expired_unlocked(entry, now):
                entry = None
            if entry is None:
                while len(self._ip_failures) >= self._max_ip_entries:
                    self._evict_one_ip_locked(now)
                entry = {"n": 0, "locked_until": 0.0, "updated_at": now}

            failures = int(entry["n"]) + 1
            entry["n"] = failures
            entry["updated_at"] = now
            self._ip_failures[ip] = entry

            ip_retry: int | None = None
            if failures >= IP_LOCK_AFTER_FAILURES:
                lock_s = min(
                    IP_LOCK_BASE_S * (2 ** (failures - IP_LOCK_AFTER_FAILURES)),
                    IP_LOCK_MAX_S,
                )
                entry["locked_until"] = now + lock_s
                ip_retry = int(lock_s)

            global_retry: int | None = None
            if include_global:
                self._prune_global_locked(now)
                self._global_failures.append(now)
                if len(self._global_failures) >= GLOBAL_FAILURE_LIMIT:
                    oldest = self._global_failures[0]
                    global_retry = max(1, math.ceil(GLOBAL_WINDOW_S - (now - oldest)))

            if ip_retry is None and global_retry is None:
                return None
            return max(ip_retry or 0, global_retry or 0)

    def reset_ip(self, ip: str) -> None:
        """Clear failure history for an IP after successful authentication."""
        with self._lock:
            self._ip_failures.pop(ip, None)

    def reset_all(self) -> None:
        """Reset all per-IP and global counters (for tests)."""
        with self._lock:
            self._ip_failures.clear()
            self._last_ip_prune = 0.0
            self._global_failures.clear()


_challenges = ChallengeStore()
_rate_limiter = AuthRateLimiter()


def get_challenge_store() -> ChallengeStore:
    """Return the process-wide WebAuthn challenge store."""
    return _challenges


def get_rate_limiter() -> AuthRateLimiter:
    """Return the process-wide cloud auth rate limiter."""
    return _rate_limiter


def is_setup_required(conn: sqlite3.Connection | None = None) -> bool:
    """True when initial cloud setup is incomplete or no passkeys are registered."""

    def _query(c: sqlite3.Connection) -> bool:
        state = c.execute("SELECT setup_done FROM auth_state WHERE id = 1").fetchone()
        if not state or int(state["setup_done"]) == 0:
            return True
        count = c.execute("SELECT COUNT(*) AS c FROM auth_passkeys").fetchone()["c"]
        return count == 0

    if conn is not None:
        return _query(conn)
    with get_conn() as own_conn:
        return _query(own_conn)


def create_session(
    kind: Literal["setup", "passkey", "recovery"],
    *,
    passkey_id: str | None = None,
    name: str | None = None,
    remember: bool = False,
    conn: sqlite3.Connection | None = None,
) -> tuple[str, str, int | None]:
    """Create a session row (SHA-256 hashed) and return (session_id, raw_token, cookie_max_age)."""
    sid = str(uuid.uuid4())
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_secret(raw_token)
    now = now_utc()
    if kind == "setup":
        expires_at = now + SETUP_SESSION_TTL
        max_age: int | None = None
    elif remember:
        expires_at = now + SESSION_REMEMBER_TTL
        max_age = SESSION_REMEMBER_MAX_AGE
    else:
        expires_at = now + SESSION_SHORT_TTL
        max_age = None

    now_iso = iso_utc(now)
    exp_iso = iso_utc(expires_at)

    def _insert(c: sqlite3.Connection) -> None:
        c.execute(
            """INSERT INTO auth_sessions
               (id, token_hash, kind, passkey_id, name, created_at, expires_at, last_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (sid, token_hash, kind, passkey_id, name, now_iso, exp_iso, now_iso),
        )

    if conn is not None:
        _insert(conn)
    else:
        with get_conn() as own_conn:
            _insert(own_conn)
    return sid, raw_token, max_age


def set_session_cookie(
    response: Response, cfg: CloudConfig, raw_token: str, max_age: int | None
) -> None:
    """Attach the cloud session cookie with strict security attributes."""
    response.set_cookie(
        key=cookie_name(cfg),
        value=raw_token,
        max_age=max_age,
        httponly=True,
        secure=cfg.is_https,
        samesite="strict",
        path="/",
    )


def clear_session_cookie(response: Response, cfg: CloudConfig) -> None:
    """Clear the cloud session cookie."""
    response.delete_cookie(
        key=cookie_name(cfg),
        path="/",
        httponly=True,
        secure=cfg.is_https,
        samesite="strict",
    )


def delete_session(session_id: str, conn: sqlite3.Connection | None = None) -> bool:
    """Delete a single session row by id."""

    def _delete(c: sqlite3.Connection) -> bool:
        cur = c.execute("DELETE FROM auth_sessions WHERE id = ?", (session_id,))
        return cur.rowcount > 0

    if conn is not None:
        return _delete(conn)
    with get_conn() as own_conn:
        return _delete(own_conn)


def delete_other_sessions(current_session_id: str) -> int:
    """Revoke every browser session except the caller's current session."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM auth_sessions WHERE id != ?",
            (current_session_id,),
        )
        return cur.rowcount


def regenerate_recovery_code() -> str:
    """Generate a new recovery code, store its SHA-256 hash, and return plaintext once."""
    code = generate_recovery_code()
    digest = hash_secret(normalize_recovery_code(code))
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO auth_state (id, recovery_hash, setup_done) VALUES (1, ?, 0)
               ON CONFLICT(id) DO UPDATE SET recovery_hash = excluded.recovery_hash""",
            (digest,),
        )
    return code


def consume_recovery_code(raw_code: str) -> bool:
    """Verify and atomically consume the single-use recovery code after setup."""
    normalized = normalize_recovery_code(raw_code)
    if not normalized:
        return False
    candidate_hash = hash_secret(normalized)
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT recovery_hash, setup_done FROM auth_state WHERE id = 1"
        ).fetchone()
        if not row or int(row["setup_done"]) != 1 or not row["recovery_hash"]:
            return False
        stored_hash = row["recovery_hash"]
        if not hmac.compare_digest(stored_hash, candidate_hash):
            return False
        cur = conn.execute(
            "UPDATE auth_state SET recovery_hash = NULL WHERE id = 1 AND recovery_hash = ?",
            (stored_hash,),
        )
        return cur.rowcount == 1


def complete_setup(
    setup_session_id: str,
    *,
    session_name: str | None = None,
    remember: bool = False,
) -> tuple[str, str, int | None]:
    """Finalize initial setup and replace all setup sessions with a passkey session."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        state = conn.execute(
            "SELECT recovery_hash, setup_done FROM auth_state WHERE id = 1"
        ).fetchone()
        if state and int(state["setup_done"]) == 1:
            raise CloudAuthError(409, "setup_complete")
        passkey_row = conn.execute(
            "SELECT id, name FROM auth_passkeys ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if not passkey_row:
            raise CloudAuthError(400, "passkey_required_for_setup")
        if not state or not state["recovery_hash"]:
            raise CloudAuthError(400, "recovery_code_required_for_setup")

        conn.execute("UPDATE auth_state SET setup_done = 1 WHERE id = 1")
        conn.execute("DELETE FROM auth_sessions WHERE kind = 'setup'")
        return create_session(
            "passkey",
            passkey_id=passkey_row["id"],
            name=session_name or passkey_row["name"],
            remember=remember,
            conn=conn,
        )


def _format_passkey_row(row: sqlite3.Row) -> dict[str, Any]:
    transports_raw = row["transports"]
    transports: list[str] | None = None
    if transports_raw:
        try:
            parsed = json.loads(transports_raw)
            if isinstance(parsed, list):
                transports = [str(item) for item in parsed]
        except ValueError:
            transports = None
    return {
        "id": row["id"],
        "name": row["name"],
        "transports": transports,
        "backed_up": bool(row["backed_up"]),
        "created_at": row["created_at"],
        "last_used_at": row["last_used_at"],
    }


def begin_registration(cfg: CloudConfig) -> tuple[str, dict[str, Any]]:
    """Generate WebAuthn registration options (lazy-imports webauthn)."""
    import webauthn
    from webauthn.helpers import options_to_json_dict
    from webauthn.helpers.structs import (
        AuthenticatorSelectionCriteria,
        PublicKeyCredentialDescriptor,
        ResidentKeyRequirement,
        UserVerificationRequirement,
    )

    with get_conn() as conn:
        rows = conn.execute("SELECT credential_id FROM auth_passkeys").fetchall()

    exclude = [
        PublicKeyCredentialDescriptor(id=bytes(row["credential_id"]))
        for row in rows
    ]
    lib_name = get_library_name() or "Imagen"
    lib_id = get_library_id()
    challenge_id, challenge = _challenges.create("register")
    options = webauthn.generate_registration_options(
        rp_id=cfg.rp_id,
        rp_name=lib_name,
        user_name="owner",
        user_id=lib_id.encode("utf-8"),
        user_display_name=lib_name,
        challenge=challenge,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=exclude,
    )
    return challenge_id, options_to_json_dict(options)


def finish_registration(
    cfg: CloudConfig,
    *,
    challenge_id: str,
    credential: dict[str, Any] | str,
    name: str | None = None,
) -> dict[str, Any]:
    """Verify WebAuthn registration attestation and persist the new passkey."""
    import webauthn
    from webauthn.helpers import parse_registration_credential_json
    from webauthn.helpers.exceptions import WebAuthnException

    challenge = _challenges.consume(challenge_id, "register")
    try:
        parsed_cred = parse_registration_credential_json(credential)
        verified = webauthn.verify_registration_response(
            credential=parsed_cred,
            expected_challenge=challenge,
            expected_rp_id=cfg.rp_id,
            expected_origin=cfg.origin,
            require_user_presence=True,
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
        raise AuthVerificationError("invalid_credential", status_code=400) from exc

    raw_transports = getattr(parsed_cred.response, "transports", None)
    transports_list: list[str] | None = None
    if raw_transports:
        transports_list = [
            t.value if hasattr(t, "value") else str(t) for t in raw_transports
        ]
    transports_json = json.dumps(transports_list) if transports_list else None

    cleaned_name = (name or "").strip()[:80]
    now_iso = iso_utc(now_utc())
    passkey_id = str(uuid.uuid4())

    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id FROM auth_passkeys WHERE credential_id = ?",
            (verified.credential_id,),
        ).fetchone()
        if existing:
            raise CloudAuthError(409, "passkey_already_exists")
        if not cleaned_name:
            count = conn.execute("SELECT COUNT(*) AS c FROM auth_passkeys").fetchone()["c"]
            cleaned_name = f"Passkey {count + 1}"
        conn.execute(
            """INSERT INTO auth_passkeys
               (id, credential_id, public_key, sign_count, name, transports, backed_up, created_at, last_used_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
            (
                passkey_id,
                verified.credential_id,
                verified.credential_public_key,
                int(verified.sign_count),
                cleaned_name,
                transports_json,
                1 if verified.credential_backed_up else 0,
                now_iso,
            ),
        )
        row = conn.execute(
            """SELECT id, name, transports, backed_up, created_at, last_used_at
               FROM auth_passkeys WHERE id = ?""",
            (passkey_id,),
        ).fetchone()
    return _format_passkey_row(row)


def begin_authentication(cfg: CloudConfig) -> tuple[str, dict[str, Any]]:
    """Generate discoverable WebAuthn authentication options (lazy-imports webauthn)."""
    import webauthn
    from webauthn.helpers import options_to_json_dict
    from webauthn.helpers.structs import UserVerificationRequirement

    challenge_id, challenge = _challenges.create("login")
    options = webauthn.generate_authentication_options(
        rp_id=cfg.rp_id,
        challenge=challenge,
        allow_credentials=[],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return challenge_id, options_to_json_dict(options)


def finish_authentication(
    cfg: CloudConfig,
    *,
    challenge_id: str,
    credential: dict[str, Any] | str,
) -> dict[str, Any]:
    """Verify WebAuthn authentication assertion and update sign_count/last_used_at."""
    import webauthn
    from webauthn.helpers import parse_authentication_credential_json
    from webauthn.helpers.exceptions import WebAuthnException

    challenge = _challenges.consume(challenge_id, "login")
    try:
        parsed_cred = parse_authentication_credential_json(credential)
    except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
        raise AuthVerificationError("invalid_credential", status_code=401) from exc

    with get_conn() as conn:
        row = conn.execute(
            """SELECT id, name, public_key, sign_count
               FROM auth_passkeys WHERE credential_id = ?""",
            (parsed_cred.raw_id,),
        ).fetchone()

    if not row:
        raise AuthVerificationError("invalid_credential", status_code=401)

    try:
        verified = webauthn.verify_authentication_response(
            credential=parsed_cred,
            expected_challenge=challenge,
            expected_rp_id=cfg.rp_id,
            expected_origin=cfg.origin,
            credential_public_key=bytes(row["public_key"]),
            credential_current_sign_count=int(row["sign_count"]),
            require_user_verification=True,
        )
    except (WebAuthnException, ValueError, TypeError, KeyError) as exc:
        raise AuthVerificationError("invalid_credential", status_code=401) from exc

    now_iso = iso_utc(now_utc())
    with get_conn() as conn:
        conn.execute(
            """UPDATE auth_passkeys
               SET sign_count = ?, backed_up = ?, last_used_at = ?
               WHERE id = ?""",
            (
                int(verified.new_sign_count),
                1 if verified.credential_backed_up else 0,
                now_iso,
                row["id"],
            ),
        )
    return {"id": row["id"], "name": row["name"]}


def create_access_token(name: str, expires_days: int | None) -> dict[str, Any]:
    """Create a bearer access token, storing only its SHA-256 hash and last4."""
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 80:
        raise CloudAuthError(400, "invalid_token_name")
    if expires_days not in _VALID_TOKEN_DAYS:
        raise CloudAuthError(400, "invalid_expires_days")

    encoded = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    plaintext = f"img_{encoded}"
    digest = hash_secret(plaintext)
    last4 = plaintext[-4:]
    token_id = str(uuid.uuid4())
    now = now_utc()
    created_at = iso_utc(now)
    expires_at = iso_utc(now + timedelta(days=expires_days)) if expires_days is not None else None

    with get_conn() as conn:
        conn.execute(
            """INSERT INTO auth_tokens
               (id, token_hash, last4, name, created_at, expires_at, last_used_at)
               VALUES (?, ?, ?, ?, ?, ?, NULL)""",
            (token_id, digest, last4, cleaned, created_at, expires_at),
        )
    return {
        "id": token_id,
        "name": cleaned,
        "last4": last4,
        "token": plaintext,
        "created_at": created_at,
        "expires_at": expires_at,
    }


def revoke_access_token(token_id: str) -> bool:
    """Immediately delete an access token row."""
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM auth_tokens WHERE id = ?", (token_id,))
        return cur.rowcount > 0


def rename_passkey(passkey_id: str, name: str) -> dict[str, Any]:
    """Rename a registered passkey."""
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 80:
        raise CloudAuthError(400, "invalid_passkey_name")
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE auth_passkeys SET name = ? WHERE id = ?",
            (cleaned, passkey_id),
        )
        if cur.rowcount == 0:
            raise CloudAuthError(404, "passkey_not_found")
        row = conn.execute(
            """SELECT id, name, transports, backed_up, created_at, last_used_at
               FROM auth_passkeys WHERE id = ?""",
            (passkey_id,),
        ).fetchone()
    return _format_passkey_row(row)


def delete_passkey(passkey_id: str) -> None:
    """Delete a passkey unless it is the last remaining one (409 last_passkey)."""
    with get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        exists = conn.execute(
            "SELECT id FROM auth_passkeys WHERE id = ?",
            (passkey_id,),
        ).fetchone()
        if not exists:
            raise CloudAuthError(404, "passkey_not_found")
        total = conn.execute("SELECT COUNT(*) AS c FROM auth_passkeys").fetchone()["c"]
        if total <= 1:
            raise CloudAuthError(409, "last_passkey")
        conn.execute("DELETE FROM auth_passkeys WHERE id = ?", (passkey_id,))


def list_access(current_session_id: str) -> dict[str, Any]:
    """Return non-secret summaries of passkeys, active sessions, tokens, and recovery status."""
    now = now_utc()
    with get_conn() as conn:
        passkey_rows = conn.execute(
            """SELECT id, name, transports, backed_up, created_at, last_used_at
               FROM auth_passkeys ORDER BY created_at ASC"""
        ).fetchall()
        session_rows = conn.execute(
            """SELECT id, kind, passkey_id, name, created_at, expires_at, last_seen_at
               FROM auth_sessions ORDER BY created_at DESC"""
        ).fetchall()
        token_rows = conn.execute(
            """SELECT id, last4, name, created_at, expires_at, last_used_at
               FROM auth_tokens ORDER BY created_at DESC"""
        ).fetchall()
        state = conn.execute(
            "SELECT recovery_hash FROM auth_state WHERE id = 1"
        ).fetchone()

    passkeys = [_format_passkey_row(row) for row in passkey_rows]
    sessions = []
    for row in session_rows:
        exp = _parse_ts(row["expires_at"])
        if exp is None or now >= exp:
            continue
        sessions.append({
            "id": row["id"],
            "kind": row["kind"],
            "passkey_id": row["passkey_id"],
            "name": row["name"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "last_seen_at": row["last_seen_at"],
            "is_current": row["id"] == current_session_id,
        })
    tokens = [
        {
            "id": row["id"],
            "name": row["name"],
            "last4": row["last4"],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
            "last_used_at": row["last_used_at"],
        }
        for row in token_rows
    ]
    return {
        "passkeys": passkeys,
        "sessions": sessions,
        "tokens": tokens,
        "current_session_id": current_session_id,
        "recovery_configured": bool(state and state["recovery_hash"]),
    }
