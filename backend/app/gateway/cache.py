"""Disk cache for cloud media originals and thumbnails (no app.db import)."""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path

from .. import cloud_libraries

logger = logging.getLogger("imagen.gateway.cache")

CACHE_INDEX_VERSION = 1
INDEX_FLUSH_INTERVAL_S = 3600.0
STALE_TMP_AGE_S = 3600.0
GB_BYTES = 1024**3
MIN_FREE_BYTES = 5 * 1024**3
CHUNK_SIZE = 65536

_SHA_PREFIX_RE = re.compile(r"^[0-9a-f]{16,64}$")
_VALID_KINDS = frozenset({"file", "thumb"})
_KIND_TO_GROUP = {"file": "originals", "thumb": "thumbs"}
_GROUP_TO_KIND = {
    "originals": "file",
    "original": "file",
    "file": "file",
    "thumbs": "thumb",
    "thumb": "thumb",
}


def validate_sha_prefix(raw: str | None) -> str | None:
    """Return validated lowercase hex sha prefix (16..64 chars), or None."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if _SHA_PREFIX_RE.fullmatch(cleaned):
        return cleaned
    return None


def validate_kind(kind: str) -> str:
    """Validate cache kind ('file' or 'thumb')."""
    if kind not in _VALID_KINDS:
        raise ValueError(f"Invalid cache kind: {kind!r}")
    return kind


def normalize_clear_kinds(kinds: list[str] | set[str] | tuple[str, ...] | None) -> set[str]:
    """Normalize API kind filters ('originals'/'thumbs') into disk dir kinds ('file'/'thumb')."""
    if not kinds:
        return {"file", "thumb"}
    out: set[str] = set()
    for item in kinds:
        key = (item or "").strip().lower()
        mapped = _GROUP_TO_KIND.get(key)
        if mapped is None:
            raise ValueError(f"Invalid cache kind: {item!r}")
        out.add(mapped)
    return out


def _sniff_mime(path: Path, kind: str) -> str:
    if kind == "thumb":
        return "image/webp"
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return "application/octet-stream"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return "application/octet-stream"


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".index-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class CacheReader:
    """Streaming reader for a cached file that keeps the path pinned in-flight."""

    def __init__(
        self,
        *,
        path: Path,
        size: int,
        mime: str,
        etag: str,
        disposition: str | None,
        release_fn,
    ) -> None:
        self.path = path
        self.size = size
        self.mime = mime
        self.etag = etag
        self.disposition = disposition
        self._release_fn = release_fn
        self._closed = False
        self._fh = path.open("rb")

    def iter_chunks(self):
        try:
            while True:
                chunk = self._fh.read(CHUNK_SIZE)
                if not chunk:
                    break
                yield chunk
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._fh.close()
        finally:
            self._release_fn()


class CacheWriter:
    """Atomic streaming writer (.tmp-* -> verify length/sha256 -> os.replace)."""

    def __init__(
        self,
        *,
        cache: "CloudCache",
        key: str,
        library_id: str,
        kind: str,
        sha_prefix: str,
        final_path: Path,
        tmp_path: Path,
        fd: int,
        expected_length: int | None,
        mime: str,
        etag: str,
        disposition: str | None,
    ) -> None:
        self._cache = cache
        self._key = key
        self._library_id = library_id
        self._kind = kind
        self._sha_prefix = sha_prefix
        self._final_path = final_path
        self._tmp_path = tmp_path
        self._fh = os.fdopen(fd, "wb")
        self._expected_length = expected_length
        self._mime = mime
        self._etag = etag
        self._disposition = disposition
        self._written = 0
        self._hasher = hashlib.sha256() if kind == "file" else None
        self._finished = False

    def write(self, chunk: bytes) -> None:
        if self._finished or not chunk:
            return
        self._fh.write(chunk)
        self._written += len(chunk)
        if self._hasher is not None:
            self._hasher.update(chunk)

    def commit(self) -> bool:
        """Verify integrity and atomically promote temp file. Returns True if cached."""
        if self._finished:
            return False
        self._finished = True
        try:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()

            if self._written <= 0:
                logger.warning("cache empty response rejected for %s", self._key)
                with contextlib.suppress(OSError):
                    self._tmp_path.unlink(missing_ok=True)
                return False

            if self._expected_length is not None and self._written != self._expected_length:
                logger.warning(
                    "cache length mismatch for %s: expected=%d got=%d",
                    self._key,
                    self._expected_length,
                    self._written,
                )
                with contextlib.suppress(OSError):
                    self._tmp_path.unlink(missing_ok=True)
                return False

            if self._hasher is not None:
                digest = self._hasher.hexdigest()
                if not digest.startswith(self._sha_prefix):
                    logger.warning(
                        "cache sha256 mismatch for %s: expected prefix=%s got=%s",
                        self._key,
                        self._sha_prefix,
                        digest[:16],
                    )
                    with contextlib.suppress(OSError):
                        self._tmp_path.unlink(missing_ok=True)
                    return False

            os.replace(self._tmp_path, self._final_path)
            self._cache._record_commit(
                key=self._key,
                library_id=self._library_id,
                kind=self._kind,
                sha_prefix=self._sha_prefix,
                size=self._written,
                mime=self._mime,
                etag=self._etag,
                disposition=self._disposition,
            )
            return True
        except BaseException:
            with contextlib.suppress(OSError):
                self._fh.close()
            with contextlib.suppress(OSError):
                self._tmp_path.unlink(missing_ok=True)
            raise
        finally:
            self._cache._unmark_inflight(self._final_path)
            self._cache._unmark_inflight(self._tmp_path)

    def abort(self) -> None:
        """Discard partial download and clean up temp file."""
        if self._finished:
            return
        self._finished = True
        try:
            with contextlib.suppress(OSError):
                self._fh.close()
            with contextlib.suppress(OSError):
                self._tmp_path.unlink(missing_ok=True)
        finally:
            self._cache._unmark_inflight(self._final_path)
            self._cache._unmark_inflight(self._tmp_path)


class CloudCache:
    """Disk LRU cache keyed by (library_id, kind, sha_prefix)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._lock = threading.RLock()
        self._loaded = False
        self._entries: dict[str, dict] = {}
        self._last_flush = 0.0
        self._inflight: dict[Path, int] = {}

    @property
    def index_path(self) -> Path:
        return self.root / "index.json"

    @staticmethod
    def _entry_key(library_id: str, kind: str, sha_prefix: str) -> str:
        return f"{library_id}/{kind}/{sha_prefix}"

    def _entry_path(self, library_id: str, kind: str, sha_prefix: str) -> Path:
        return self.root / library_id / kind / sha_prefix

    def _mark_inflight(self, path: Path) -> None:
        resolved = path.resolve()
        with self._lock:
            self._inflight[resolved] = self._inflight.get(resolved, 0) + 1

    def _unmark_inflight(self, path: Path) -> None:
        resolved = path.resolve()
        with self._lock:
            count = self._inflight.get(resolved, 0)
            if count <= 1:
                self._inflight.pop(resolved, None)
            else:
                self._inflight[resolved] = count - 1

    def _is_inflight(self, path: Path) -> bool:
        with self._lock:
            return self._inflight.get(path.resolve(), 0) > 0

    def _flush_index_locked(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and self._last_flush > 0 and (now - self._last_flush) < INDEX_FLUSH_INTERVAL_S:
            return
        payload = {
            "version": CACHE_INDEX_VERSION,
            "entries": self._entries,
        }
        _atomic_write_json(self.index_path, payload)
        self._last_flush = now

    def flush(self) -> None:
        """Persist index.json immediately (used on shutdown)."""
        with self._lock:
            if not self._loaded:
                return
            self._flush_index_locked(force=True)

    def _scan_disk_locked(self, existing: dict[str, dict] | None = None) -> dict[str, dict]:
        scanned: dict[str, dict] = {}
        if not self.root.is_dir():
            return scanned
        prev = existing or {}
        try:
            lib_dirs = list(self.root.iterdir())
        except OSError:
            return scanned
        for lib_dir in lib_dirs:
            if not lib_dir.is_dir():
                continue
            try:
                lib_id = cloud_libraries.validate_library_id(lib_dir.name)
            except ValueError:
                continue
            for kind in _VALID_KINDS:
                kind_dir = lib_dir / kind
                if not kind_dir.is_dir():
                    continue
                try:
                    entries = list(kind_dir.iterdir())
                except OSError:
                    continue
                for fpath in entries:
                    if fpath.name.startswith(".tmp-"):
                        continue
                    sha_prefix = validate_sha_prefix(fpath.name)
                    if not sha_prefix or not fpath.is_file():
                        continue
                    try:
                        st = fpath.stat()
                    except OSError:
                        continue
                    key = self._entry_key(lib_id, kind, sha_prefix)
                    old = prev.get(key) if isinstance(prev.get(key), dict) else {}
                    last_used = old.get("last_used")
                    if not isinstance(last_used, (int, float)):
                        last_used = float(st.st_mtime)
                    mime = old.get("mime")
                    if not isinstance(mime, str) or not mime:
                        mime = _sniff_mime(fpath, kind)
                    etag = old.get("etag")
                    if not isinstance(etag, str) or not etag:
                        etag = f'"{sha_prefix}"'
                    disposition = old.get("disposition")
                    if disposition is not None and not isinstance(disposition, str):
                        disposition = None
                    scanned[key] = {
                        "library_id": lib_id,
                        "kind": kind,
                        "sha_prefix": sha_prefix,
                        "size": int(st.st_size),
                        "last_used": float(last_used),
                        "mime": mime,
                        "etag": etag,
                        "disposition": disposition,
                    }
        return scanned

    def rebuild_index(self) -> None:
        """Scan disk and atomically rewrite index.json."""
        with self._lock:
            self._entries = self._scan_disk_locked(self._entries)
            self._loaded = True
            self._flush_index_locked(force=True)

    def _ensure_loaded_locked(self) -> None:
        if self._loaded:
            return
        rebuilt_needed = False
        raw_entries: dict[str, dict] = {}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            if (
                not isinstance(raw, dict)
                or raw.get("version") != CACHE_INDEX_VERSION
                or not isinstance(raw.get("entries"), dict)
            ):
                rebuilt_needed = True
            else:
                raw_entries = raw["entries"]
        except FileNotFoundError:
            rebuilt_needed = True
        except (OSError, ValueError) as exc:
            logger.warning("corrupt cache index %s (%s); rebuilding", self.index_path, type(exc).__name__)
            rebuilt_needed = True

        self._entries = self._scan_disk_locked(raw_entries)
        self._loaded = True
        if rebuilt_needed and (self._entries or self.index_path.exists()):
            self._flush_index_locked(force=True)

    def open_for_read(self, library_id: str, kind: str, sha_prefix: str) -> CacheReader | None:
        """Return a pinned CacheReader on hit, or None on miss."""
        clean_lib = cloud_libraries.validate_library_id(library_id)
        clean_kind = validate_kind(kind)
        clean_sha = validate_sha_prefix(sha_prefix)
        if clean_sha is None:
            return None
        key = self._entry_key(clean_lib, clean_kind, clean_sha)
        fpath = self._entry_path(clean_lib, clean_kind, clean_sha)

        with self._lock:
            self._ensure_loaded_locked()
            if not fpath.is_file():
                self._entries.pop(key, None)
                return None
            try:
                size = fpath.stat().st_size
            except OSError:
                return None
            entry = self._entries.get(key)
            now = time.time()
            if entry is None:
                entry = {
                    "library_id": clean_lib,
                    "kind": clean_kind,
                    "sha_prefix": clean_sha,
                    "size": int(size),
                    "last_used": now,
                    "mime": _sniff_mime(fpath, clean_kind),
                    "etag": f'"{clean_sha}"',
                    "disposition": None,
                }
                self._entries[key] = entry
            else:
                entry["size"] = int(size)
                entry["last_used"] = now
            self._flush_index_locked(force=False)
            self._mark_inflight(fpath)
            mime = entry.get("mime") or _sniff_mime(fpath, clean_kind)
            etag = entry.get("etag") or f'"{clean_sha}"'
            disposition = entry.get("disposition")

        try:
            return CacheReader(
                path=fpath,
                size=int(size),
                mime=mime,
                etag=etag,
                disposition=disposition,
                release_fn=lambda: self._unmark_inflight(fpath),
            )
        except OSError:
            self._unmark_inflight(fpath)
            return None

    def begin_write(
        self,
        library_id: str,
        kind: str,
        sha_prefix: str,
        *,
        expected_length: int | None = None,
        mime: str | None = None,
        etag: str | None = None,
        disposition: str | None = None,
    ) -> CacheWriter:
        """Open a temp file inside target dir and mark both paths in-flight."""
        clean_lib = cloud_libraries.validate_library_id(library_id)
        clean_kind = validate_kind(kind)
        clean_sha = validate_sha_prefix(sha_prefix)
        if clean_sha is None:
            raise ValueError("Invalid sha_prefix")

        target_dir = self.root / clean_lib / clean_kind
        target_dir.mkdir(parents=True, exist_ok=True)
        final_path = target_dir / clean_sha
        fd, tmp_str = tempfile.mkstemp(dir=target_dir, prefix=".tmp-")
        tmp_path = Path(tmp_str)
        os.fchmod(fd, 0o600)
        key = self._entry_key(clean_lib, clean_kind, clean_sha)

        with self._lock:
            self._ensure_loaded_locked()
            self._mark_inflight(final_path)
            self._mark_inflight(tmp_path)

        return CacheWriter(
            cache=self,
            key=key,
            library_id=clean_lib,
            kind=clean_kind,
            sha_prefix=clean_sha,
            final_path=final_path,
            tmp_path=tmp_path,
            fd=fd,
            expected_length=expected_length,
            mime=mime or ("image/webp" if clean_kind == "thumb" else "application/octet-stream"),
            etag=etag or f'"{clean_sha}"',
            disposition=disposition,
        )

    def _record_commit(
        self,
        *,
        key: str,
        library_id: str,
        kind: str,
        sha_prefix: str,
        size: int,
        mime: str,
        etag: str,
        disposition: str | None,
    ) -> None:
        with self._lock:
            self._ensure_loaded_locked()
            self._entries[key] = {
                "library_id": library_id,
                "kind": kind,
                "sha_prefix": sha_prefix,
                "size": int(size),
                "last_used": time.time(),
                "mime": mime,
                "etag": etag,
                "disposition": disposition,
            }
            self._flush_index_locked(force=False)
        self.evict_if_needed()

    def _delete_entry_locked(self, key: str, entry: dict) -> int:
        fpath = self._entry_path(entry["library_id"], entry["kind"], entry["sha_prefix"])
        if self._is_inflight(fpath):
            return 0
        size = int(entry.get("size") or 0)
        try:
            if fpath.is_file():
                size = fpath.stat().st_size
                fpath.unlink(missing_ok=True)
        except OSError:
            return 0
        self._entries.pop(key, None)
        return size

    def _prune_empty_dirs_locked(self, library_id: str | None = None) -> None:
        lib_ids = [library_id] if library_id else [p.name for p in self.root.iterdir() if p.is_dir()] if self.root.is_dir() else []
        for lib_id in lib_ids:
            lib_dir = self.root / lib_id
            if not lib_dir.is_dir():
                continue
            for kind in _VALID_KINDS:
                kind_dir = lib_dir / kind
                if kind_dir.is_dir():
                    with contextlib.suppress(OSError):
                        kind_dir.rmdir()
            with contextlib.suppress(OSError):
                lib_dir.rmdir()

    def evict_if_needed(self) -> int:
        """Enforce cache size limit and 5 GB minimum free disk space via LRU."""
        settings = cloud_libraries.get_cache_settings()
        limit_gb = settings.get("limit_gb")
        limit_bytes = limit_gb * GB_BYTES if limit_gb is not None else None

        self.root.mkdir(parents=True, exist_ok=True)
        disk_free = shutil.disk_usage(self.root).free

        with self._lock:
            self._ensure_loaded_locked()
            total_bytes = sum(int(e.get("size") or 0) for e in self._entries.values())
            excess_limit = max(0, total_bytes - limit_bytes) if limit_bytes is not None else 0
            deficit_disk = max(0, MIN_FREE_BYTES - disk_free)
            need_free = max(excess_limit, deficit_disk)
            if need_free <= 0:
                return 0

            ordered = sorted(
                list(self._entries.items()),
                key=lambda item: float(item[1].get("last_used") or 0.0),
            )
            freed = 0
            for key, entry in ordered:
                if freed >= need_free:
                    break
                freed += self._delete_entry_locked(key, entry)

            if freed > 0:
                self._prune_empty_dirs_locked()
                self._flush_index_locked(force=True)
            return freed

    def _sweep_stale_temps_locked(self, now: float) -> int:
        """Delete non-inflight .tmp-* files older than STALE_TMP_AGE_S."""
        if not self.root.is_dir():
            return 0
        freed = 0
        cutoff = now - STALE_TMP_AGE_S
        for root_str, _dirs, files in os.walk(self.root):
            root_path = Path(root_str)
            for fname in files:
                if not fname.startswith(".tmp-"):
                    continue
                fpath = root_path / fname
                if self._is_inflight(fpath):
                    continue
                try:
                    st = fpath.stat()
                    if st.st_mtime < cutoff:
                        fpath.unlink(missing_ok=True)
                        freed += int(st.st_size)
                except OSError:
                    continue
        return freed

    def evict_idle(self) -> int:
        """Remove idle entries beyond max_idle_days and stale .tmp-* files."""
        settings = cloud_libraries.get_cache_settings()
        max_idle_days = settings.get("max_idle_days")
        now = time.time()
        with self._lock:
            self._ensure_loaded_locked()
            freed = self._sweep_stale_temps_locked(now)
            if max_idle_days is not None:
                cutoff = now - (float(max_idle_days) * 86400.0)
                candidates = [
                    (key, entry)
                    for key, entry in list(self._entries.items())
                    if float(entry.get("last_used") or 0.0) < cutoff
                ]
                for key, entry in candidates:
                    freed += self._delete_entry_locked(key, entry)
            if freed > 0:
                self._prune_empty_dirs_locked()
                self._flush_index_locked(force=True)
            return freed

    def clear(
        self,
        *,
        kinds: list[str] | set[str] | tuple[str, ...] | None = None,
        library_id: str | None = None,
    ) -> int:
        """Delete cached files matching ``kinds`` ('originals'/'thumbs') and/or ``library_id``."""
        target_kinds = normalize_clear_kinds(kinds)
        target_lib = cloud_libraries.validate_library_id(library_id) if library_id else None

        with self._lock:
            self._ensure_loaded_locked()
            freed = 0
            for key, entry in list(self._entries.items()):
                if entry.get("kind") not in target_kinds:
                    continue
                if target_lib is not None and entry.get("library_id") != target_lib:
                    continue
                freed += self._delete_entry_locked(key, entry)
            self._prune_empty_dirs_locked(target_lib)
            self._flush_index_locked(force=True)
            return freed

    def library_bytes(self, library_id: str) -> int:
        """Return total cached bytes for a single library."""
        clean_lib = cloud_libraries.validate_library_id(library_id)
        with self._lock:
            self._ensure_loaded_locked()
            return sum(
                int(e.get("size") or 0)
                for e in self._entries.values()
                if e.get("library_id") == clean_lib
            )

    def summary(self) -> dict:
        """Return total, per-kind, per-library, disk usage, and current cache settings."""
        settings = cloud_libraries.get_cache_settings()
        known_names = {lib["id"]: lib["name"] for lib in cloud_libraries.list_libraries()}

        with self._lock:
            self._ensure_loaded_locked()
            orig_bytes = 0
            orig_count = 0
            thumb_bytes = 0
            thumb_count = 0
            per_lib: dict[str, dict] = {}
            for entry in self._entries.values():
                size = int(entry.get("size") or 0)
                kind = entry.get("kind")
                lib_id = entry.get("library_id")
                bucket = per_lib.setdefault(
                    lib_id,
                    {
                        "library_id": lib_id,
                        "name": known_names.get(lib_id, lib_id),
                        "total_bytes": 0,
                        "originals_bytes": 0,
                        "thumbs_bytes": 0,
                        "count": 0,
                    },
                )
                bucket["total_bytes"] += size
                bucket["count"] += 1
                if kind == "file":
                    orig_bytes += size
                    orig_count += 1
                    bucket["originals_bytes"] += size
                elif kind == "thumb":
                    thumb_bytes += size
                    thumb_count += 1
                    bucket["thumbs_bytes"] += size

        self.root.mkdir(parents=True, exist_ok=True)
        usage = shutil.disk_usage(self.root)
        total_bytes = orig_bytes + thumb_bytes
        by_library = sorted(
            per_lib.values(),
            key=lambda item: (-item["total_bytes"], item["library_id"]),
        )
        return {
            "total_bytes": total_bytes,
            "originals_bytes": orig_bytes,
            "thumbs_bytes": thumb_bytes,
            "by_kind": {
                "originals": {"count": orig_count, "bytes": orig_bytes},
                "thumbs": {"count": thumb_count, "bytes": thumb_bytes},
            },
            "by_library": by_library,
            "disk": {
                "free_bytes": usage.free,
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "cache_ratio": (total_bytes / usage.total) if usage.total > 0 else 0.0,
            },
            "settings": settings,
        }


_cache_lock = threading.Lock()
_cache_instance: CloudCache | None = None


def cache_dir_from_env() -> Path | None:
    """Return configured IMAGEN_CACHE_DIR path, or None when unset."""
    raw = (os.environ.get("IMAGEN_CACHE_DIR") or "").strip()
    return Path(raw) if raw else None


def get_cache(cache_dir: Path | str | None = None) -> CloudCache | None:
    """Return the shared CloudCache for IMAGEN_CACHE_DIR (or explicit dir), or None."""
    global _cache_instance
    root = Path(cache_dir) if cache_dir is not None else cache_dir_from_env()
    if root is None:
        return None
    resolved = root.resolve()
    with _cache_lock:
        if _cache_instance is None or _cache_instance.root.resolve() != resolved:
            _cache_instance = CloudCache(root)
        return _cache_instance
