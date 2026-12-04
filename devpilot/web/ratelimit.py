"""Fixed-window rate limits, shared between server processes when Redis is configured."""

import logging
import threading
import time

import redis

logger = logging.getLogger(__name__)

MAX_KEYS = 10_000


class RateLimiter:
    def __init__(self, client: redis.Redis | None = None) -> None:
        self.client = client
        self._lock = threading.Lock()
        self._windows: dict[str, tuple[int, int]] = {}

    def hit(self, key: str, limit: int, seconds: int) -> int | None:
        """Count one use. Returns the seconds to wait if the limit is exceeded, else None."""
        now = time.time()
        window = int(now // seconds)
        count = self._count(f"devpilot:rate:{key}:{seconds}", window, seconds)
        return None if count <= limit else max(1, int((window + 1) * seconds - now))

    def _count(self, key: str, window: int, seconds: int) -> int:
        if self.client is not None:
            try:
                with self.client.pipeline() as pipeline:
                    pipeline.incr(f"{key}:{window}")
                    pipeline.expire(f"{key}:{window}", seconds + 1)
                    return int(pipeline.execute()[0])
            except redis.RedisError as exc:
                # Falling back to this process's own counters keeps a limit in place.
                logger.warning("redis is unreachable for rate limits", extra={"error": str(exc)})
        with self._lock:
            if len(self._windows) > MAX_KEYS:
                self._windows.clear()
            current, count = self._windows.get(key, (window, 0))
            count = count + 1 if current == window else 1
            self._windows[key] = (window, count)
            return count
