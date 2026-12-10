"""Serve whole HDF5 datasets as one compressed blob, without re-compressing per request.

The IMAT 3D preview is a single 3D dataset the browser uploads straight to the GPU. Reading it through
h5grove costs the service a decompression followed by a fresh gzip of an even larger body - measured at
1.7 s of CPU for a 26 MB response, on every view. Holding the compressed bytes once and streaming them
verbatim removes that, and is the only way to answer with a real `Content-Length`, which is what lets the
viewer draw an honest progress bar.

The body is cached in Valkey rather than in this process. The service runs three replicas of an asset that
is identical for all of them, so a per-process cache would spend 256 MB per pod on one copy of the bytes and
pay the read again after every rollout. Valkey is shared, outlives rollouts, and its own eviction policy is
the right place to decide how much RAM volumes are allowed.

Valkey is an optimisation and never a dependency: any failure logs and falls back to a fresh read, so an
outage costs time to first byte and not the picture.

Permissions and path safety are deliberately *not* re-implemented here: the request passes the same
experiment middleware as every other route, and the caller resolves and validates the path first.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
import threading
import time
import typing
from http import HTTPStatus

if typing.TYPE_CHECKING:
    from pathlib import Path

import h5py
import numpy as np
from fastapi import HTTPException
from redis import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

# The same Valkey FIA-API caches through (fia_api/core/cache.py), so one deployment holds FIA's cache. Bump
# the prefix to orphan every entry written under the old one; they expire on their own TTL.
VALKEY_URL = os.environ.get("VALKEY_URL", "redis://valkey.valkey.svc.cluster.local:6379/0")
CACHE_PREFIX = os.environ.get("VOLUME_CACHE_PREFIX", "imat-volume")
# The key carries mtime and size, so expiry is RAM hygiene rather than freshness.
CACHE_TTL_SECONDS = int(os.environ.get("VOLUME_CACHE_TTL_SECONDS", "86400"))
# A pathological dataset should cost the request that asked for it, not the shared cache.
MAX_VALUE_BYTES = int(os.environ.get("VOLUME_MAX_VALUE_BYTES", str(128 * 1024 * 1024)))
# Long enough for a ~30 MB value over the cluster network, short enough to fail a request rather than hang it.
SOCKET_TIMEOUT_SECONDS = float(os.environ.get("VOLUME_CACHE_SOCKET_TIMEOUT_SECONDS", "10"))
# How long to leave Valkey alone after it fails, so an outage costs one slow request, not one per view.
RETRY_AFTER_SECONDS = 30.0

GZIP_LEVEL = int(os.environ.get("VOLUME_GZIP_LEVEL", "6"))
# A sane ceiling so the route cannot be talked into decompressing something absurd into memory.
MAX_VOXELS = int(os.environ.get("VOLUME_MAX_VOXELS", "64000000"))
# The route serves tomogram previews and nothing else, so a dataset has to look like one: three axes, small
# fixed-width numbers.
VOLUME_RANK = 3
MAX_ITEMSIZE = 4
ENCODINGS = ("gzip", "identity")

# Stripe the single-flight locks: no bookkeeping, no leak, and unrelated keys only occasionally wait on
# each other, which is the right trade against a stampede of identical requests.
_LOCK_COUNT = 16
_LOCKS = [threading.Lock() for _ in range(_LOCK_COUNT)]
_STATE_LOCK = threading.Lock()
_CLIENT: Redis | None = None
_RETRY_AFTER = 0.0


class VolumeBlob(typing.NamedTuple):
    """A dataset, compressed and ready to stream."""

    body: bytes
    etag: str
    encoding: str
    uncompressed_bytes: int
    shape: tuple[int, ...]
    dtype: str
    cache_hit: bool


class _Entry(typing.NamedTuple):
    body: bytes
    uncompressed_bytes: int
    shape: tuple[int, ...]
    dtype: str


def _connect() -> Redis | None:
    """Open a Valkey connection. Tests replace this, so the parking in _client stays the real one."""
    # No decode_responses: these values are gzip streams, and text decoding would corrupt them.
    return Redis.from_url(VALKEY_URL, socket_connect_timeout=1.0, socket_timeout=SOCKET_TIMEOUT_SECONDS)


def _client() -> Redis | None:
    """The shared Valkey connection, or None while a failure has it parked or when there is none."""
    global _CLIENT  # noqa: PLW0603
    with _STATE_LOCK:
        if time.monotonic() < _RETRY_AFTER:
            return None
        if _CLIENT is None:
            _CLIENT = _connect()
    return _CLIENT


def _park_valkey(action: str, exc: Exception) -> None:
    """Take Valkey out of the path for a while. A cache outage must not reach the viewer."""
    global _RETRY_AFTER  # noqa: PLW0603
    with _STATE_LOCK:
        _RETRY_AFTER = time.monotonic() + RETRY_AFTER_SECONDS
    logger.warning("volume cache %s failed, serving uncached for %.0fs: %s", action, RETRY_AFTER_SECONDS, exc)


def reset_cache_state() -> None:
    """Drop the connection and any failure park. Tests point `_client` at a fake and call this."""
    global _CLIENT, _RETRY_AFTER  # noqa: PLW0603
    with _STATE_LOCK:
        _CLIENT = None
        _RETRY_AFTER = 0.0


def _key_id(key: tuple[typing.Any, ...]) -> str:
    # A fingerprint of a cache key, not a security boundary - a collision just costs a rebuild.
    return hashlib.sha1("|".join(str(part) for part in key).encode()).hexdigest()  # noqa: S324


def _etag_for(key: tuple[typing.Any, ...]) -> str:
    return f'"{_key_id(key)[:24]}"'


def _read_dataset(resolved: Path, dataset: str) -> np.ndarray:
    """
    Read one volume dataset out of an HDF5 file.

    Narrow on purpose: this route hands a tomogram preview to a GPU and h5grove stays the general reader, so
    anything that is not rank 3 of small fixed-width numbers is either a mistake or an attempt to use it as a
    file exfiltrator. Failing loudly is deliberate - a viewer given the wrong bytes draws a plausible-looking
    wrong shape rather than an error.
    """
    try:
        with h5py.File(resolved, "r") as handle:
            if dataset not in handle:
                raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail="Volume dataset not found")
            entity = handle[dataset]
            if not isinstance(entity, h5py.Dataset):
                raise HTTPException(status_code=HTTPStatus.BAD_REQUEST, detail="Requested path is not a dataset")
            shape = tuple(int(value) for value in entity.shape)
            if entity.ndim != VOLUME_RANK:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST,
                    detail=f"expected a 3D volume, got shape {shape}",
                )
            if entity.dtype.kind not in "iuf" or entity.dtype.itemsize > MAX_ITEMSIZE:
                raise HTTPException(
                    status_code=HTTPStatus.BAD_REQUEST, detail=f"unsupported dataset dtype {entity.dtype}"
                )
            if entity.size > MAX_VOXELS:
                raise HTTPException(
                    status_code=HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                    detail=f"dataset of {entity.size} elements exceeds the limit of {MAX_VOXELS}",
                )
            return np.ascontiguousarray(entity[...])
    except OSError as exc:
        # A truncated or unreadable file is not something the viewer should render silently.
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND, detail=f"Volume file could not be read: {exc}") from exc


def _fingerprint(resolved: Path, dataset: str, encoding: str) -> tuple[typing.Any, ...]:
    """
    Identify a payload by everything that would change it.

    mtime and size are in the key, so a re-reduction can never be served from a stale blob.
    """
    stat = resolved.stat()
    return (str(resolved), stat.st_mtime_ns, stat.st_size, dataset, encoding, GZIP_LEVEL)


def _lookup(cache_key: str) -> _Entry | None:
    """The stored payload, or None on a miss, a malformed entry, or any Valkey trouble."""
    client = _client()
    if client is None:
        return None
    try:
        stored = client.hgetall(cache_key)
    except RedisError as exc:
        _park_valkey("read", exc)
        return None
    body = stored.get(b"body")
    meta = stored.get(b"meta")
    if not isinstance(body, bytes) or not isinstance(meta, bytes):
        return None
    try:
        fields = json.loads(meta)
        return _Entry(
            body=body,
            uncompressed_bytes=int(fields["uncompressed_bytes"]),
            shape=tuple(int(value) for value in fields["shape"]),
            dtype=str(fields["dtype"]),
        )
    except (ValueError, KeyError, TypeError) as exc:
        # A truncated write or an entry from an older format is a miss, not a 500.
        logger.warning("ignoring unreadable volume cache entry %s: %s", cache_key, exc)
        return None


def _store(cache_key: str, entry: _Entry) -> None:
    client = _client()
    if client is None:
        return
    if len(entry.body) > MAX_VALUE_BYTES:
        logger.warning(
            "volume payload of %s bytes is over the %s byte cache limit, not caching it",
            len(entry.body),
            MAX_VALUE_BYTES,
        )
        return
    meta = json.dumps(
        {"uncompressed_bytes": entry.uncompressed_bytes, "shape": list(entry.shape), "dtype": entry.dtype}
    )
    try:
        client.hset(cache_key, mapping={"body": entry.body, "meta": meta})
        client.expire(cache_key, CACHE_TTL_SECONDS)
    except RedisError as exc:
        _park_valkey("write", exc)


def get_volume_blob(resolved: Path, dataset: str, encoding: str = "gzip") -> VolumeBlob:
    """
    Return the payload for one dataset, compressed and cached, reading the file at most once.

    :param resolved: absolute, already-validated path to the HDF5 file
    :param dataset: dataset path inside the file, e.g. /entry/data/tomography
    :param encoding: "gzip" or "identity"
    :return: VolumeBlob with the body to stream and the metadata for the response headers
    """
    key = _fingerprint(resolved, dataset, encoding)
    etag = _etag_for(key)
    cache_key = f"{CACHE_PREFIX}:{_key_id(key)}"

    def served(entry: _Entry, hit: bool) -> VolumeBlob:
        return VolumeBlob(entry.body, etag, encoding, entry.uncompressed_bytes, entry.shape, entry.dtype, hit)

    cached = _lookup(cache_key)
    if cached is not None:
        return served(cached, True)

    # One builder per key, so one viewer's burst cannot start several encodes. Two pods can still race on a
    # cold run; they write the same bytes, so that costs a little RAM briefly and nothing after.
    with _LOCKS[hash(key) % _LOCK_COUNT]:
        cached = _lookup(cache_key)
        if cached is not None:
            return served(cached, True)

        started = time.perf_counter()
        array = _read_dataset(resolved, dataset)
        read_ms = (time.perf_counter() - started) * 1000
        body = array.tobytes(order="C")
        if encoding == "gzip":
            body = gzip.compress(body, GZIP_LEVEL)
        encode_ms = (time.perf_counter() - started) * 1000 - read_ms
        entry = _Entry(
            body=body,
            uncompressed_bytes=int(array.nbytes),
            shape=tuple(int(v) for v in array.shape),
            dtype=str(array.dtype),
        )
        _store(cache_key, entry)
        logger.info(
            "volume asset built file=%s dataset=%s encoding=%s voxels=%s body_bytes=%s read_ms=%.0f encode_ms=%.0f",
            resolved.name,
            dataset,
            encoding,
            array.size,
            len(body),
            read_ms,
            encode_ms,
        )
        return served(entry, False)
