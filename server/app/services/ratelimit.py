"""Per-project ingress quota with bounded, observable process-local fallback.

Postgres-authenticated project IDs (not credentials) scope v2 counters. Redis
uses a fixed window; local fallback and the recovery guard use rolling timestamps.
Fallback cannot claim a fleet-wide quota. No live provider is required for QA.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import math
import secrets
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from redis.asyncio import Redis

logger = logging.getLogger("admin-alert.ratelimit")

RateLimitMode = Literal["local_only", "unverified", "redis", "degraded", "recovering", "closed"]
MODES = ("local_only", "unverified", "redis", "degraded", "recovering", "closed")

_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
if current == 1 or redis.call('TTL', KEYS[1]) < 0 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return {current, redis.call('TTL', KEYS[1])}
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int
    degraded: bool = False
    mode: RateLimitMode = "local_only"


@dataclass
class _Bucket:
    timestamps: deque[float] = field(default_factory=deque)
    in_flight: int = 0


def _jitter() -> float:
    return 0.8 + secrets.randbelow(401) / 1000.0


class RateLimiter:
    """One limiter per asyncio process; never evict a nonexpired quota bucket."""

    def __init__(
        self,
        redis_url: str | None,
        *,
        limit_per_minute: int = 600,
        window_seconds: int = 60,
        max_keys: int = 2048,
        cleanup_batch: int = 32,
        operation_timeout: float = 0.75,
        retry_base: float = 1.0,
        retry_max: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[], float] = _jitter,
    ) -> None:
        if (
            not 1 <= limit_per_minute <= 10000
            or not 1 <= window_seconds <= 3600
            or not 1 <= max_keys <= 10000
            or not 1 <= cleanup_batch <= 10000
            or not 0 < operation_timeout <= 10
            or not 0 < retry_base <= retry_max <= 300
        ):
            raise ValueError("invalid rate limit configuration")
        self._redis_url = redis_url
        self._limit = limit_per_minute
        self._window = window_seconds
        self._max_keys = max_keys
        self._cleanup_batch = min(cleanup_batch, max_keys)
        self._timeout = operation_timeout
        self._retry_base = retry_base
        self._retry_max = retry_max
        self._clock = clock
        self._jitter = jitter
        self._redis: Redis | None = None
        self._lock = asyncio.Lock()
        self._closed = False
        self._verified = False
        self._failures = 0
        self._retry_at = 0.0
        self._recovery_needed = False
        self._recovery_until = 0.0
        self._memory: OrderedDict[str, _Bucket] = OrderedDict()

    def mode(self) -> RateLimitMode:
        if self._closed:
            return "closed"
        if not self._redis_url:
            return "local_only"
        if self._redis is None:
            return "degraded" if self._failures else "unverified"
        if self._clock() < self._recovery_until:
            return "recovering"
        return "redis" if self._verified else "unverified"

    def status(self) -> dict[str, str | bool]:
        mode = self.mode()
        return {
            "mode": mode,
            "configured": bool(self._redis_url),
            "degraded": bool(self._redis_url) and mode != "redis",
        }

    def _result(
        self, allowed: bool, remaining: int, retry_after: int = 0
    ) -> RateLimitResult:
        mode = self.mode()
        return RateLimitResult(
            allowed=allowed,
            limit=self._limit,
            remaining=max(0, min(remaining, self._limit)),
            retry_after=0 if allowed else max(1, min(retry_after, self._window)),
            degraded=bool(self._redis_url) and mode != "redis",
            mode=mode,
        )

    def _backoff(self) -> None:
        self._verified = False
        self._failures = min(self._failures + 1, 16)
        span = self._retry_base * (2 ** min(self._failures - 1, 8))
        factor = max(0.8, min(1.2, self._jitter()))
        delay = min(self._retry_max, span * factor)
        self._retry_at = self._clock() + delay
        self._recovery_needed = True
        self._recovery_until = 0.0

    async def _close_client(self, client: Redis) -> None:
        try:
            await asyncio.wait_for(client.aclose(), timeout=self._timeout)
        except Exception:  # noqa: BLE001 — raw URL/driver exceptions are never logged
            logger.warning("rate-limit: Redis close failed")

    async def _client(self) -> Redis | None:
        if self._closed or not self._redis_url:
            return None
        if self._redis is not None:
            return self._redis
        if self._clock() < self._retry_at:
            return None
        async with self._lock:
            if self._closed:
                return None
            if self._redis is not None:
                return self._redis
            if self._clock() < self._retry_at:
                return None
            client: Redis | None = None
            try:
                client = Redis.from_url(
                    self._redis_url,
                    decode_responses=True,
                    socket_connect_timeout=self._timeout,
                    socket_timeout=self._timeout,
                )
                if not await asyncio.wait_for(client.ping(), timeout=self._timeout):
                    raise RuntimeError("Redis ping rejected")
            except asyncio.CancelledError:
                self._backoff()
                if client is not None:
                    await self._close_client(client)
                raise
            except Exception:  # noqa: BLE001 — never log exception text or connection URL
                self._backoff()
                logger.warning("rate-limit: Redis connection unavailable; local fallback")
                if client is not None:
                    await self._close_client(client)
                return None
            self._redis = client
            # A successful PING is not proof that quota commands work.
            self._verified = False
            if self._recovery_needed:
                self._recovery_until = self._clock() + self._window
                self._recovery_needed = False
            return client

    async def _invalidate(self, client: Redis) -> None:
        async with self._lock:
            if self._redis is not client:
                return
            self._redis = None
            self._backoff()
            logger.warning("rate-limit: Redis command unavailable; local fallback")
            await self._close_client(client)

    @staticmethod
    def _digest(project_id: str) -> str:
        if not isinstance(project_id, str) or not 1 <= len(project_id) <= 128:
            raise ValueError("invalid project scope")
        return hashlib.sha256(project_id.encode("utf-8")).hexdigest()

    @staticmethod
    def _redis_key(project_id: str) -> str:
        return "adminalert:ratelimit:v2:" + RateLimiter._digest(project_id)

    def _prune(self, bucket: _Bucket, now: float) -> None:
        cutoff = now - self._window
        while bucket.timestamps and bucket.timestamps[0] <= cutoff:
            bucket.timestamps.popleft()

    def _sweep(self, now: float) -> None:
        # Round-robin limited work, no whole-dictionary scan on ingress.
        for _ in range(min(self._cleanup_batch, len(self._memory))):
            key, bucket = next(iter(self._memory.items()))
            self._prune(bucket, now)
            if not bucket.timestamps and not bucket.in_flight:
                self._memory.pop(key)
            else:
                self._memory.move_to_end(key)

    def _reserve(self, key: str) -> _Bucket | None:
        now = self._clock()
        self._sweep(now)
        bucket = self._memory.get(key)
        if bucket is None:
            if len(self._memory) >= self._max_keys:
                return None
            bucket = _Bucket()
            self._memory[key] = bucket
        bucket.in_flight += 1
        self._prune(bucket, now)
        return bucket

    def _local_blocked(self, bucket: _Bucket, now: float) -> RateLimitResult | None:
        self._prune(bucket, now)
        if len(bucket.timestamps) >= self._limit:
            retry = math.ceil(bucket.timestamps[0] + self._window - now)
            return self._result(False, 0, retry)
        return None

    def _record(self, bucket: _Bucket, now: float) -> None:
        self._prune(bucket, now)
        bucket.timestamps.append(now)
        # Healthy Redis uses a different fixed window: keep a bounded shadow of
        # the most recent accepted requests to constrain a subsequent outage.
        while len(bucket.timestamps) > self._limit:
            bucket.timestamps.popleft()

    def _local(self, bucket: _Bucket) -> RateLimitResult:
        if self._closed:
            return self._result(False, 0, 1)
        now = self._clock()
        blocked = self._local_blocked(bucket, now)
        if blocked is not None:
            return blocked
        self._record(bucket, now)
        return self._result(True, self._limit - len(bucket.timestamps))

    def _check_memory(self, project_id: str, *, degraded: bool = False) -> RateLimitResult:
        """Legacy test/helper entry point; actual mode reflects configured Redis."""
        try:
            key = self._digest(project_id)
        except (ValueError, UnicodeError):
            return self._result(False, 0, 1)
        bucket = self._reserve(key)
        if bucket is None:
            return self._result(False, 0, 1)
        try:
            return self._local(bucket)
        finally:
            bucket.in_flight -= 1

    async def check(self, project_id: str) -> RateLimitResult:
        if self._closed:
            return self._result(False, 0, 1)
        try:
            key = self._digest(project_id)
        except (ValueError, UnicodeError):
            return self._result(False, 0, 1)
        bucket = self._reserve(key)
        if bucket is None:
            # No eviction of active or in-flight identities; reject a new
            # identity and let the next bounded sweep reclaim expired buckets.
            return self._result(False, 0, 1)
        try:
            client = await self._client()
            if client is None:
                return self._local(bucket)
            if self.mode() == "recovering":
                blocked = self._local_blocked(bucket, self._clock())
                if blocked is not None:
                    return blocked
            try:
                raw = await asyncio.wait_for(
                    client.eval(_SCRIPT, 1, "adminalert:ratelimit:v2:" + key, self._window),
                    timeout=self._timeout,
                )
                if (
                    not isinstance(raw, (tuple, list))
                    or len(raw) != 2
                    or type(raw[0]) is not int
                    or type(raw[1]) is not int
                    or raw[0] < 1
                    or not 0 <= raw[1] <= 3600
                ):
                    raise ValueError("unexpected Redis result")
                current, ttl = raw
            except asyncio.CancelledError:
                # No replay of an uncertain command; cancellation propagates.
                raise
            except Exception:  # noqa: BLE001
                await self._invalidate(client)
                return self._local(bucket)
            if self._closed:
                return self._result(False, 0, 1)
            if self._redis is client:
                self._verified = True
                self._failures = 0
                self._retry_at = 0.0
            if current > self._limit:
                return self._result(False, 0, ttl)
            # Recheck after await: concurrent calls may have filled the shadow
            # during recovery or invalidated the Redis client.
            if self.mode() != "redis":
                local = self._local(bucket)
                if not local.allowed:
                    return local
                return self._result(True, min(local.remaining, self._limit - current))
            self._record(bucket, self._clock())
            return self._result(True, self._limit - current)
        finally:
            bucket.in_flight -= 1

    async def aclose(self) -> None:
        async with self._lock:
            self._closed = True
            client = self._redis
            self._redis = None
            if client is not None:
                await self._close_client(client)

    async def forget(self, project_id: str) -> None:
        """Retire expired local state only; credential rotation is not a quota reset.

        Never delete a possibly active distributed counter. Redis TTL expires
        the v2 key naturally, including old keys left at migration. No scan.
        """
        try:
            key = self._digest(project_id)
        except (ValueError, UnicodeError):
            return
        bucket = self._memory.get(key)
        if bucket is not None:
            self._prune(bucket, self._clock())
            if not bucket.timestamps and not bucket.in_flight:
                self._memory.pop(key)


_limiter: RateLimiter | None = None


def get_limiter() -> RateLimiter:
    global _limiter
    if _limiter is None:
        from app.config import get_settings

        settings = get_settings()
        _limiter = RateLimiter(
            settings.redis_url,
            limit_per_minute=settings.events_rate_limit_per_minute,
        )
    return _limiter


async def close_limiter() -> None:
    global _limiter
    if _limiter is not None:
        await _limiter.aclose()
        _limiter = None
