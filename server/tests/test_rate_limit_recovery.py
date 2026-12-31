"""Synthetic-only regression checks for Redis outage and bounded quota fallback."""
from __future__ import annotations

import asyncio
import logging
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from app.services.metrics import Metrics
from app.services.ratelimit import RateLimiter, Redis
from app.schemas.events import IncomingEvent


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


class FakeRedis:
    def __init__(self, *, ping_error=None) -> None:
        self.ping_error = ping_error
        self.eval_error = None
        self.ping_wait: asyncio.Event | None = None
        self.eval_wait: asyncio.Event | None = None
        self.eval_started = asyncio.Event()
        self.pings = 0
        self.closes = 0
        self.keys: list[str] = []
        self.counts: dict[str, int] = {}

    async def ping(self):
        self.pings += 1
        if self.ping_wait:
            await self.ping_wait.wait()
        if self.ping_error:
            raise self.ping_error
        return True

    async def eval(self, script, nkeys, key, window):
        self.keys.append(key)
        self.eval_started.set()
        if self.eval_wait:
            await self.eval_wait.wait()
        if self.eval_error:
            raise self.eval_error
        self.counts[key] = self.counts.get(key, 0) + 1
        return [self.counts[key], window]

    async def aclose(self):
        self.closes += 1


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def limiter(self, clock, **kwargs):
        return RateLimiter(
            "redis://fixture:PRIVATE_CREDENTIAL@fixture.invalid/0",
            clock=clock, jitter=lambda: 1.0, **kwargs,
        )

    async def test_initial_failure_singleflight_backoff_and_recovery(self):
        clock = Clock()
        bad = FakeRedis(ping_error=RuntimeError("PRIVATE_CREDENTIAL"))
        good = FakeRedis()
        limiter = self.limiter(clock, limit_per_minute=2, window_seconds=5)
        self.assertEqual(limiter.status(), {
            "mode": "unverified", "configured": True, "degraded": True,
        })
        with patch.object(Redis, "from_url", side_effect=[bad, good]) as factory:
            with self.assertLogs("admin-alert.ratelimit", logging.WARNING) as logs:
                results = await asyncio.gather(*(limiter.check("project-A") for _ in range(8)))
            self.assertEqual(sum(x.allowed for x in results), 2)
            self.assertTrue(all(x.degraded and x.mode == "degraded" for x in results))
            self.assertEqual(factory.call_count, 1)
            self.assertEqual((bad.pings, bad.closes), (1, 1))
            self.assertNotIn("PRIVATE_CREDENTIAL", "\n".join(logs.output))
            clock.now += 0.5
            self.assertFalse((await limiter.check("project-A")).allowed)
            self.assertEqual(factory.call_count, 1)
            clock.now += 0.5
            recovering = await limiter.check("project-B")
            self.assertTrue(recovering.allowed and recovering.degraded)
            self.assertEqual(recovering.mode, "recovering")
            self.assertFalse((await limiter.check("project-A")).allowed)
            self.assertEqual(factory.call_count, 2)
            self.assertEqual(good.pings, 1)
            self.assertEqual(len(good.keys), 1)  # active local allowance not reset by reconnect
            clock.now += 5.1
            ready = await limiter.check("project-A")
            self.assertTrue(ready.allowed)
            self.assertFalse(ready.degraded)
            self.assertEqual(ready.mode, "redis")
            await limiter.aclose()
            self.assertEqual(good.closes, 1)

    async def test_runtime_failure_shadow_and_second_backoff(self):
        clock = Clock()
        first, second = FakeRedis(), FakeRedis()
        limiter = self.limiter(clock, limit_per_minute=2, window_seconds=5)
        with patch.object(Redis, "from_url", side_effect=[first, second]) as factory:
            healthy = await limiter.check("project-A")
            self.assertEqual(healthy.mode, "redis")
            first.eval_error = RuntimeError("URL_PRIVATE project-A")
            with self.assertLogs("admin-alert.ratelimit", logging.WARNING) as logs:
                degraded = await limiter.check("project-A")
            self.assertTrue(degraded.allowed and degraded.degraded)
            self.assertNotIn("URL_PRIVATE", "\n".join(logs.output))
            self.assertNotIn("project-A", "\n".join(logs.output))
            self.assertFalse((await limiter.check("project-A")).allowed)
            self.assertEqual(first.closes, 1)
            self.assertEqual(factory.call_count, 1)
            clock.now += 1
            self.assertFalse((await limiter.check("project-A")).allowed)
            self.assertEqual(factory.call_count, 2)
            self.assertEqual(second.keys, [])
            self.assertTrue((await limiter.check("project-B")).allowed)
            self.assertEqual(limiter.mode(), "recovering")
            clock.now += 5.1
            self.assertTrue((await limiter.check("project-A")).allowed)
            self.assertEqual(limiter.mode(), "redis")

    async def test_timeout_and_exponential_backoff(self):
        clock = Clock()
        hung = FakeRedis()
        hung.ping_wait = asyncio.Event()
        broken = FakeRedis(ping_error=RuntimeError("PRIVATE_CREDENTIAL"))
        good = FakeRedis()
        limiter = self.limiter(clock, operation_timeout=0.01, retry_base=1, retry_max=4)
        with patch.object(Redis, "from_url", side_effect=[hung, broken, good]) as factory:
            self.assertTrue((await limiter.check("a")).degraded)
            self.assertEqual(hung.closes, 1)
            self.assertEqual(factory.call_count, 1)
            clock.now += 1
            self.assertTrue((await limiter.check("b")).degraded)
            self.assertEqual(broken.closes, 1)
            clock.now += 1
            await limiter.check("c")
            self.assertEqual(factory.call_count, 2)
            clock.now += 1
            self.assertEqual((await limiter.check("d")).mode, "recovering")
            self.assertEqual(factory.call_count, 3)

    async def test_cap_never_evicts_active_or_inflight_and_expiry_reclaims(self):
        clock = Clock()
        local = RateLimiter(None, limit_per_minute=1, window_seconds=5, max_keys=2,
                            cleanup_batch=1, clock=clock)
        self.assertFalse(local.status()["degraded"])
        self.assertEqual(local.mode(), "local_only")
        for name in ("a", "b"):
            self.assertTrue((await local.check(name)).allowed)
        for i in range(50):
            rejected = await local.check(f"new-{i}")
            self.assertFalse(rejected.allowed)
            self.assertEqual(rejected.retry_after, 1)
        self.assertEqual(len(local._memory), 2)
        await local.forget("a")
        self.assertFalse((await local.check("a")).allowed)
        clock.now += 5.1
        self.assertTrue((await local.check("c")).allowed)
        self.assertLessEqual(len(local._memory), 2)

        fake = FakeRedis()
        fake.ping_wait = asyncio.Event()
        limiter = self.limiter(clock, max_keys=1)
        with patch.object(Redis, "from_url", return_value=fake):
            task = asyncio.create_task(limiter.check("a"))
            while not fake.pings:
                await asyncio.sleep(0)
            clock.now += 100
            self.assertFalse((await limiter.check("b")).allowed)
            fake.ping_wait.set()
            self.assertTrue((await task).allowed)
            self.assertEqual(len(limiter._memory), 1)

    async def test_shutdown_does_not_reconnect_or_admit_pending_request(self):
        clock = Clock()
        fake = FakeRedis()
        fake.eval_wait = asyncio.Event()
        limiter = self.limiter(clock)
        with patch.object(Redis, "from_url", return_value=fake) as factory:
            task = asyncio.create_task(limiter.check("a"))
            await fake.eval_started.wait()
            await limiter.aclose()
            fake.eval_wait.set()
            self.assertFalse((await task).allowed)
            self.assertFalse((await limiter.check("a")).allowed)
            self.assertEqual(limiter.mode(), "closed")
            self.assertEqual((factory.call_count, fake.closes), (1, 1))

    async def test_key_privacy_and_no_rotation_reset(self):
        clock = Clock()
        fake = FakeRedis()
        limiter = self.limiter(clock, limit_per_minute=1)
        with patch.object(Redis, "from_url", return_value=fake):
            self.assertTrue((await limiter.check("project-A")).allowed)
            await limiter.forget("project-A")
            denied = await limiter.check("project-A")
            self.assertFalse(denied.allowed)
            self.assertEqual(denied.retry_after, 60)
            self.assertEqual(fake.keys[0], fake.keys[1])
            self.assertNotIn("project-A", fake.keys[0])
            self.assertTrue(fake.keys[0].startswith("adminalert:ratelimit:v2:"))
            self.assertEqual(len(fake.keys[0].rsplit(":", 1)[1]), 64)
            self.assertTrue((await limiter.check("project-B")).allowed)
            self.assertNotEqual(fake.keys[1], fake.keys[2])
            self.assertFalse((await limiter.check("")).allowed)

    async def test_malformed_redis_response_fails_closed_to_bounded_memory(self):
        clock = Clock()
        fake = FakeRedis()
        limiter = self.limiter(clock, limit_per_minute=1)
        with patch.object(Redis, "from_url", return_value=fake), patch.object(
            fake, "eval", new=AsyncMock(return_value=["bad", 0])
        ):
            self.assertTrue((await limiter.check("a")).degraded)
            self.assertFalse((await limiter.check("a")).allowed)
            self.assertEqual(fake.closes, 1)

    async def test_actual_ingress_accept_and_deny_degraded_visible_and_rotation(self):
        from app.api.routes import events
        from app.db import get_session

        limiter = self.limiter(Clock(), limit_per_minute=1)
        fake = FakeRedis(ping_error=RuntimeError("PRIVATE_CREDENTIAL"))
        m = Metrics()
        project = SimpleNamespace(id="project-A", api_key="old-secret", name="fixture")
        session = SimpleNamespace(commit=AsyncMock())
        event = IncomingEvent(project="fixture", host="fixture", check="fixture",
                              severity="warning", summary="fixture")
        alert = SimpleNamespace(id="alert", dedup_key="fixture", occurrences=1)
        with patch.object(Redis, "from_url", return_value=fake), patch.object(
            events, "get_limiter", return_value=limiter
        ), patch.object(events, "metrics", m), patch.object(
            events, "resolve_project", new=AsyncMock(return_value=project)
        ), patch.object(
            events, "ingest_event", new=AsyncMock(return_value=(alert, True))
        ) as ingest:
            app = FastAPI()
            app.include_router(events.router, prefix="/events")
            app.dependency_overrides[get_session] = lambda: session
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                result = await http.post("/events", json=event.model_dump(mode="json"),
                                         headers={"X-API-Key": "old-secret"})
                self.assertEqual(result.status_code, 202)
                self.assertEqual(result.json()["alert_id"], "alert")
                self.assertIn("adminalert_ratelimit_degraded_total 1", m.render())
                project.api_key = "new-secret"
                blocked = await http.post("/events", json=event.model_dump(mode="json"),
                                          headers={"X-API-Key": "new-secret"})
                self.assertEqual(blocked.status_code, 429)
                self.assertGreaterEqual(int(blocked.headers["Retry-After"]), 1)
                self.assertEqual(blocked.headers["X-RateLimit-Remaining"], "0")
            ingest.assert_awaited_once()
            session.commit.assert_awaited_once()
        out = m.render()
        self.assertIn("adminalert_ratelimit_degraded_total 2", out)
        self.assertIn('adminalert_events_total{status="rate_limited"} 1', out)
        self.assertIn('adminalert_ratelimit_checks_total{mode="degraded",outcome="allowed"} 1', out)
        self.assertIn('adminalert_ratelimit_checks_total{mode="degraded",outcome="denied"} 1', out)
        for private in ("project-A", "old-secret", "new-secret", "PRIVATE_CREDENTIAL"):
            self.assertNotIn(private, out)
        m.ratelimit_status({"mode": "redis", "configured": True, "degraded": False})
        self.assertIn("adminalert_ratelimit_degraded 0", m.render())
        self.assertIn('adminalert_ratelimit_mode{mode="redis"} 1', m.render())
        self.assertIn('adminalert_ratelimit_mode{mode="degraded"} 0', m.render())


    async def test_healthy_singleflight_and_redis_ttl_response(self):
        clock = Clock()
        fake = FakeRedis()
        limiter = self.limiter(clock, limit_per_minute=3)
        with patch.object(Redis, "from_url", return_value=fake) as factory:
            results = await asyncio.gather(*(limiter.check("a") for _ in range(8)))
            self.assertEqual(sum(x.allowed for x in results), 3)
            self.assertEqual(factory.call_count, 1)
            self.assertEqual(fake.pings, 1)
            self.assertTrue(all(x.mode == "redis" and not x.degraded for x in results))
            with patch.object(fake, "eval", new=AsyncMock(return_value=[9, 7])):
                denied = await limiter.check("a")
                self.assertFalse(denied.allowed)
                self.assertEqual(denied.retry_after, 7)

    async def test_ready_and_metrics_show_state_without_network_or_changing_liveness(self):
        from contextlib import asynccontextmanager
        from app.api.routes import health
        from app.services import escalation, metrics as metric_module, ratelimit

        limiter = self.limiter(Clock())
        m = Metrics()

        @asynccontextmanager
        async def conn():
            yield SimpleNamespace(execute=AsyncMock())

        app = FastAPI()
        app.include_router(health.router)
        with patch.object(ratelimit, "get_limiter", return_value=limiter), patch.object(
            metric_module, "metrics", m
        ), patch.object(health, "engine", SimpleNamespace(connect=conn)), patch.object(
            health, "SessionLocal", conn
        ), patch.object(health, "get_settings", return_value=SimpleNamespace(
            app_name="fixture", version="fixture", worker_backlog_alarm_threshold=100
        )), patch.object(escalation, "count_due", new=AsyncMock(return_value=0)) as due, patch.object(
            Redis, "from_url"
        ) as factory:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
                live = await http.get("/health")
                self.assertEqual(live.status_code, 200)
                self.assertNotIn("ratelimit", live.json())
                ready = await http.get("/health/ready")
                self.assertEqual(ready.status_code, 200)
                self.assertEqual(ready.json()["ratelimit"], {
                    "mode": "unverified", "configured": True, "degraded": True,
                })
                metrics = (await http.get("/metrics")).text
                self.assertIn("adminalert_ratelimit_degraded 1", metrics)
                due.return_value = 101
                held = await http.get("/health/ready")
                self.assertEqual(held.status_code, 503)
                self.assertEqual(held.json()["ratelimit"]["mode"], "unverified")
            factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
