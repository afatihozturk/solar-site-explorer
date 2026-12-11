"""Simple JSON file cache on disk with a time-to-live per entry.

Values can be any JSON-serialisable object, including None (so empty results are cached too).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from backend import config

log = logging.getLogger("gridlens.cache")

_MISS = object()
_clock: Callable[[], float] = time.time
_root: Path = config.CACHE_DIR


def configure(root: Path | None = None, clock: Callable[[], float] | None = None) -> None:
    """Point the cache somewhere else (tests) or swap the clock."""
    global _root, _clock
    _root = root or config.CACHE_DIR
    _clock = clock or time.time


def _path(namespace: str, key: str) -> Path:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return _root / namespace / f"{digest}.json"


def get(namespace: str, key: str, ttl_seconds: float | None) -> Any:
    """Return the cached value, or cache.MISS when absent or older than ttl_seconds (None = forever)."""
    path = _path(namespace, key)
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return _MISS
    expires_at = entry.get("expires_at")
    if expires_at is not None and _clock() >= expires_at:
        return _MISS
    if ttl_seconds is not None and _clock() - entry.get("stored_at", 0) >= ttl_seconds:
        return _MISS
    return entry.get("value")


def set(namespace: str, key: str, value: Any, expires_in: float | None = None) -> None:  # noqa: A001
    """Store a value. expires_in shortens its life below the TTL the reader asks for.

    Best effort: a write failure is logged and never raised, because a cache must not break a request.
    """
    path = _path(namespace, key)
    now = _clock()
    entry = {"key": key, "stored_at": now, "expires_at": now + expires_in if expires_in else None, "value": value}
    # A temp name unique per write keeps concurrent writers (threads or processes) apart.
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)  # atomic on the same file system
    except (OSError, TypeError, ValueError) as exc:
        log.warning("cache write failed for %s: %s", namespace, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def normalize_text_key(text: str) -> str:
    """Normalise free text for cache keys with Turkish case rules (İ->i, I->ı), trimmed, single spaces."""
    lowered = text.replace("İ", "i").replace("I", "ı").lower()
    return " ".join(lowered.split())


MISS = _MISS
