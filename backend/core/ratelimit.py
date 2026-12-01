"""
In-process token-bucket rate limiting.

Each caller gets a bucket that refills at RATE_LIMIT_PER_MINUTE tokens per minute and holds at most that many
(the burst). Signed-in callers are keyed by account, everyone else by client address. Sign-in, sign-up and the
password-reset endpoints have a stricter bucket per address (RATE_LIMIT_AUTH_PER_MINUTE) against password guessing.

The buckets live in this process: with several Uvicorn workers each worker counts separately, so the effective
limit is the per-worker limit times the number of workers.
"""
from __future__ import annotations

import os
import threading
import time
from typing import Optional


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def enabled() -> bool:
    return os.getenv("RATE_LIMIT_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")


AUTH_PATHS = ("/api/v1/auth/login", "/api/v1/auth/signup", "/api/v1/auth/forgot-password",
              "/api/v1/auth/verify-reset-code", "/api/v1/auth/reset-password")
EXEMPT_PREFIXES = ("/api/v1/health",)


class TokenBucketLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._buckets: dict = {}  # key -> [tokens, last_refill]
        self._last_prune = time.monotonic()
        self.rejected = 0

    def hit(self, key: str, per_minute: int, cost: float = 1.0) -> tuple:
        """(allowed, remaining tokens, seconds until a token is available) for one request of key."""
        now = time.monotonic()
        rate = per_minute / 60.0
        with self._lock:
            tokens, last = self._buckets.get(key, (float(per_minute), now))
            tokens = min(float(per_minute), tokens + (now - last) * rate)
            if tokens >= cost:
                tokens -= cost
                allowed, retry = True, 0.0
            else:
                allowed, retry = False, (cost - tokens) / rate if rate > 0 else 60.0
                self.rejected += 1
            self._buckets[key] = (tokens, now)
            if now - self._last_prune > 300:
                self._prune(now)
        return allowed, int(tokens), retry

    def _prune(self, now: float) -> None:
        # a bucket idle for 10 minutes is full again; forgetting it changes nothing
        self._buckets = {k: v for k, v in self._buckets.items() if now - v[1] < 600}
        self._last_prune = now

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
            self.rejected = 0


limiter = TokenBucketLimiter()


def check(path: str, identity: Optional[str], client_ip: str) -> Optional[tuple]:
    """
    None when the request is not limited, else (allowed, limit, remaining, retry_after) for the bucket it used.
    """
    if not enabled() or not path.startswith("/api/v1/") or path.startswith(EXEMPT_PREFIXES):
        return None
    if path in AUTH_PATHS:
        limit = _int_env("RATE_LIMIT_AUTH_PER_MINUTE", 20)
        key = f"auth:{client_ip}"
    else:
        limit = _int_env("RATE_LIMIT_PER_MINUTE", 600)
        key = f"user:{identity}" if identity else f"ip:{client_ip}"
    if limit <= 0:
        return None
    allowed, remaining, retry = limiter.hit(key, limit)
    return allowed, limit, remaining, retry
