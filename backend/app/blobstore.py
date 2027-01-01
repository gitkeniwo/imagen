"""Blob storage abstraction (local disk and S3-compatible object storage).

Original images live under ``images/<sha256>.<ext>``; health-check probes use
``_check/<hex>``. Thumbnails stay on local disk and never go through BlobStore.

``boto3`` and ``botocore`` are imported lazily inside ``S3BlobStore`` so local
mode and PyInstaller desktop builds never load or bundle AWS SDK modules.
"""
from __future__ import annotations

import os
import re
import tempfile
import threading
from pathlib import Path
from typing import BinaryIO, Iterator, Protocol, Self, runtime_checkable

_BLOB_KEY_RE = re.compile(
    r"(?:images/[0-9a-f]{64}\.(?:png|jpg|webp|gif)|_check/[0-9a-f]{1,64})"
)
_COPY_CHUNK_SIZE = 65536


class BlobError(Exception):
    """Base error for blob storage operations."""


class BlobNotFound(BlobError):
    """Requested blob does not exist."""


class BlobUnavailable(BlobError):
    """Blob backend is temporarily unreachable or returned an error."""


class InvalidBlobKey(ValueError):
    """Blob key violates the strict allowlist."""


def validate_blob_key(key: str) -> str:
    """Validate a blob key against the strict allowlist.

    Only ``images/<64 lowercase hex>.<png|jpg|webp|gif>`` and
    ``_check/<1..64 lowercase hex>`` are allowed.
    """
    if not isinstance(key, str) or _BLOB_KEY_RE.fullmatch(key) is None:
        raise InvalidBlobKey(f"Invalid blob key: {key!r}")
    return key


@runtime_checkable
class BlobReader(Protocol):
    """Streaming reader returned by ``BlobStore.open``."""

    @property
    def size(self) -> int: ...

    def iter_chunks(self, chunk_size: int = 65536) -> Iterator[bytes]: ...

    def read(self) -> bytes: ...

    def close(self) -> None: ...

    def __enter__(self) -> Self: ...

    def __exit__(self, exc_type, exc_val, exc_tb) -> None: ...


@runtime_checkable
class BlobStore(Protocol):
    """Abstract interface for original-image and probe object storage."""

    def put(self, key: str, data: bytes | BinaryIO, size: int, mime: str) -> None: ...

    def open(self, key: str) -> BlobReader: ...

    def exists(self, key: str) -> bool: ...

    def delete(self, key: str) -> None: ...


class _LocalBlobReader:
    """Streaming file reader for ``LocalBlobStore``."""

    def __init__(self, path: Path, key: str) -> None:
        try:
            self._fh = path.open("rb")
        except FileNotFoundError as exc:
            raise BlobNotFound(f"Blob not found: {key}") from exc
        except OSError as exc:
            raise BlobUnavailable(f"Local open failed ({type(exc).__name__})") from exc
        try:
            self._size = os.fstat(self._fh.fileno()).st_size
        except OSError as exc:
            self._fh.close()
            raise BlobUnavailable(f"Local stat failed ({type(exc).__name__})") from exc
        self._closed = False

    @property
    def size(self) -> int:
        return self._size

    def iter_chunks(self, chunk_size: int = _COPY_CHUNK_SIZE) -> Iterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        try:
            while True:
                chunk = self._fh.read(chunk_size)
                if not chunk:
                    break
                yield chunk
        except OSError as exc:
            raise BlobUnavailable(f"Local stream failed ({type(exc).__name__})") from exc

    def read(self) -> bytes:
        try:
            return self._fh.read()
        except OSError as exc:
            raise BlobUnavailable(f"Local read failed ({type(exc).__name__})") from exc

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._fh.close()

    def __enter__(self) -> _LocalBlobReader:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


class LocalBlobStore:
    """Filesystem-backed ``BlobStore`` rooted at ``DATA_DIR``."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _path_for(self, key: str) -> Path:
        validate_blob_key(key)
        return self.root / key

    def put(self, key: str, data: bytes | BinaryIO, size: int, mime: str) -> None:
        dest = self._path_for(key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=dest.parent, prefix=".blob-", suffix=".tmp")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as fh:
                if isinstance(data, (bytes, bytearray, memoryview)):
                    fh.write(data)
                else:
                    while True:
                        chunk = data.read(_COPY_CHUNK_SIZE)
                        if not chunk:
                            break
                        fh.write(chunk)
                fh.flush()
            os.replace(tmp_path, dest)
        except BaseException as exc:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(exc, OSError) and not isinstance(exc, BlobError):
                raise BlobUnavailable(f"Local write failed ({type(exc).__name__})") from exc
            raise

    def open(self, key: str) -> BlobReader:
        return _LocalBlobReader(self._path_for(key), key)

    def exists(self, key: str) -> bool:
        return self._path_for(key).is_file()

    def delete(self, key: str) -> None:
        path = self._path_for(key)
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise BlobUnavailable(f"Local delete failed ({type(exc).__name__})") from exc


class _S3BlobReader:
    """Streaming reader backed by botocore's ``StreamingBody``."""

    def __init__(
        self,
        body,
        size: int,
        client_error: type[Exception],
        botocore_error: type[Exception],
        secrets: tuple[str, ...],
    ) -> None:
        self._body = body
        self._size = int(size)
        self._client_error = client_error
        self._botocore_error = botocore_error
        self._secrets = secrets
        self._closed = False

    @property
    def size(self) -> int:
        return self._size

    def iter_chunks(self, chunk_size: int = _COPY_CHUNK_SIZE) -> Iterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        try:
            yield from self._body.iter_chunks(chunk_size=chunk_size)
        except (self._client_error, self._botocore_error, OSError) as exc:
            msg = _scrub_secrets(f"S3 stream failed ({type(exc).__name__})", self._secrets)
            raise BlobUnavailable(msg) from exc

    def read(self) -> bytes:
        try:
            return self._body.read()
        except (self._client_error, self._botocore_error, OSError) as exc:
            msg = _scrub_secrets(f"S3 read failed ({type(exc).__name__})", self._secrets)
            raise BlobUnavailable(msg) from exc

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._body.close()

    def __enter__(self) -> _S3BlobReader:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()


def _scrub_secrets(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, "***")
    return text


class S3BlobStore:
    """S3-compatible object storage backend using lazy-imported ``boto3``."""

    def __init__(
        self,
        endpoint: str,
        region: str,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        path_style: bool = True,
        connect_timeout: float = 10.0,
        read_timeout: float = 60.0,
    ) -> None:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import BotoCoreError, ClientError

        self._bucket = bucket
        self._secrets = tuple(s for s in (access_key_id, secret_access_key) if s)
        self._client_error = ClientError
        self._botocore_error = BotoCoreError

        config = Config(
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            retries={"max_attempts": 3, "mode": "standard"},
            max_pool_connections=10,
            s3={"addressing_style": "path" if path_style else "auto"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name=region,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=config,
        )

    @staticmethod
    def _is_not_found(exc) -> bool:
        response = getattr(exc, "response", None) or {}
        code = str((response.get("Error") or {}).get("Code") or "")
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        return code in ("NoSuchKey", "NotFound", "404") or status == 404

    def _unavailable(self, op: str, exc: Exception) -> BlobUnavailable:
        if isinstance(exc, self._client_error):
            response = getattr(exc, "response", None) or {}
            code = str((response.get("Error") or {}).get("Code") or "unknown")
            status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
            raw = f"S3 {op} failed (status={status}, code={code})"
        else:
            raw = f"S3 {op} unavailable ({type(exc).__name__})"
        return BlobUnavailable(_scrub_secrets(raw, self._secrets))

    def put(self, key: str, data: bytes | BinaryIO, size: int, mime: str) -> None:
        validate_blob_key(key)
        try:
            self._client.put_object(
                Bucket=self._bucket,
                Key=key,
                Body=data,
                ContentLength=size,
                ContentType=mime,
            )
        except (self._client_error, self._botocore_error) as exc:
            raise self._unavailable("put", exc) from exc

    def open(self, key: str) -> BlobReader:
        validate_blob_key(key)
        try:
            resp = self._client.get_object(Bucket=self._bucket, Key=key)
        except self._client_error as exc:
            if self._is_not_found(exc):
                raise BlobNotFound(f"Blob not found: {key}") from exc
            raise self._unavailable("open", exc) from exc
        except self._botocore_error as exc:
            raise self._unavailable("open", exc) from exc

        return _S3BlobReader(
            resp["Body"],
            int(resp.get("ContentLength", 0)),
            self._client_error,
            self._botocore_error,
            self._secrets,
        )

    def exists(self, key: str) -> bool:
        validate_blob_key(key)
        try:
            self._client.head_object(Bucket=self._bucket, Key=key)
            return True
        except self._client_error as exc:
            if self._is_not_found(exc):
                return False
            raise self._unavailable("exists", exc) from exc
        except self._botocore_error as exc:
            raise self._unavailable("exists", exc) from exc

    def delete(self, key: str) -> None:
        validate_blob_key(key)
        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except self._client_error as exc:
            if self._is_not_found(exc):
                return
            raise self._unavailable("delete", exc) from exc
        except self._botocore_error as exc:
            raise self._unavailable("delete", exc) from exc


_blob_store_lock = threading.Lock()
_blob_store: BlobStore | None = None


def get_blob_store() -> BlobStore:
    """Return the active ``BlobStore``, defaulting to ``LocalBlobStore(DATA_DIR)``."""
    global _blob_store
    with _blob_store_lock:
        if _blob_store is None:
            from .db import DATA_DIR

            _blob_store = LocalBlobStore(DATA_DIR)
        return _blob_store


def set_blob_store(store: BlobStore | None) -> None:
    """Override or reset the active ``BlobStore``."""
    global _blob_store
    with _blob_store_lock:
        _blob_store = store
