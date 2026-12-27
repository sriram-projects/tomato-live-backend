"""Redis cache & distributed lock wrapper with a thread-safe in-memory fallback."""

from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Iterator

from app.config import settings

logger = logging.getLogger(__name__)


class InMemoryCache:
    """Thread-safe in-memory dict + per-key lock fallback when REDIS_URL is not set."""

    def __init__(self) -> None:
        self._store: dict[str, tuple[str, float | None]] = {}
        self._store_lock = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}
        self._key_locks_guard = threading.Lock()

    def get(self, key: str) -> str | None:
        with self._store_lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            value, expires_at = entry
            if expires_at is not None and time.monotonic() >= expires_at:
                del self._store[key]
                return None
            return value

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        expires_at = (time.monotonic() + ex) if ex is not None else None
        with self._store_lock:
            self._store[key] = (value, expires_at)

    def delete(self, key: str) -> None:
        with self._store_lock:
            self._store.pop(key, None)

    @contextmanager
    def lock(self, name: str, timeout: float = 10.0) -> Iterator[None]:
        with self._key_locks_guard:
            key_lock = self._key_locks.setdefault(name, threading.Lock())
        acquired = key_lock.acquire(timeout=timeout)
        if not acquired:
            raise TimeoutError(f"Could not acquire in-memory lock '{name}'")
        try:
            yield
        finally:
            key_lock.release()


class CacheClient:
    """Unified cache/lock interface backed by Redis if configured, else InMemoryCache."""

    def __init__(self) -> None:
        self._redis = None
        self._memory = InMemoryCache()
        self._backend = "memory"

        if settings.redis_url:
            try:
                import redis

                client = redis.Redis.from_url(settings.redis_url, decode_responses=True)
                client.ping()
                self._redis = client
                self._backend = "redis"
                logger.info("Connected to Redis backend.")
            except Exception as exc:  # pragma: no cover - environment dependent
                logger.warning(
                    "Redis unavailable (%s); falling back to in-memory cache/locks.", exc
                )

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def redis_client(self):
        """Return underlying Redis client if connected, else None."""
        return self._redis

    def get(self, key: str) -> str | None:
        if self._redis is not None:
            return self._redis.get(key)
        return self._memory.get(key)

    def set(self, key: str, value: str, ex: int | None = None) -> None:
        if self._redis is not None:
            self._redis.set(key, value, ex=ex)
            return
        self._memory.set(key, value, ex=ex)

    def delete(self, key: str) -> None:
        if self._redis is not None:
            self._redis.delete(key)
            return
        self._memory.delete(key)

    @contextmanager
    def lock(self, name: str, timeout: float = 10.0) -> Iterator[None]:
        if self._redis is not None:
            lock = self._redis.lock(f"lock:{name}", timeout=timeout)
            with lock:
                yield
            return
        with self._memory.lock(name, timeout=timeout):
            yield


cache = CacheClient()
