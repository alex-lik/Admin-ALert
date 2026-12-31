"""2.6/5.2: committed resolution effects; extended exact PR7 fixture.

Every request and worker pass has a new DB session. FCM is the actual client
with a strictly local MockTransport; this is NOT a device delivery test.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.schema import CreateSchema, DropSchema

from app import db
from app.api.routes import events
from app.config import Settings
from app.main import create_app
from app.models import (
    Alert,
    AlertState,
    AlertStep,
    Base,
    Device,
    EscalationProfile,
    EscalationStepDefinition,
    Project,
)
from app.services import auth, dispatch
from app.services.alerts import coerce_aware, now, transition
from app.services.push import FcmClient, ServiceAccount
from app.services.ratelimit import RateLimiter
worker = importlib.import_module("app.worker.main")

EMAIL = "qa-duty@example.com"
PASSWORD = "fixture-only-5.2"
API_KEY = "fixture-project-key"
DEVICE_TOKEN = "fixture-android-token"
PROJECT = "fixture-project"
TOKEN_URL = "https://oauth.example.invalid/token"
FCM_URL = "https://fcm.googleapis.com/v1/projects/fixture-fcm/messages:send"


@dataclass
class Provider:
    messages: list[dict[str, Any]] = field(default_factory=list)
    unexpected_requests: list[str] = field(default_factory=list)
    tokens: int = 0
    fail: bool = False

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url) == TOKEN_URL:
            self.tokens += 1
            # Signing by the real FcmClient happened before the exchange.
            assert b"assertion=" in request.content
            return httpx.Response(
                200, json={"access_token": "synthetic-access", "expires_in": 3600}
            )
        if request.method == "POST" and str(request.url) == FCM_URL:
            assert request.headers["Authorization"] == "Bearer synthetic-access"
            self.messages.append(json.loads(request.content)["message"])
            if self.fail:
                return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
            return httpx.Response(200, json={"name": "projects/fixture-fcm/messages/accepted"})
        self.unexpected_requests.append(str(request.url))
        raise AssertionError("network destination escaped fixture allowlist")


@dataclass
class Rig:
    client: httpx.AsyncClient
    factory: async_sessionmaker[AsyncSession]
    provider: Provider
    auth_headers: dict[str, str]

    async def event(
        self,
        *,
        status: str = "firing",
        check: str = "disk",
        source_key: str = API_KEY,
        dedup_key: str | None = None,
    ) -> httpx.Response:
        return await self.client.post(
            "/api/v1/events",
            headers={"X-API-Key": source_key},
            json={
                "project": PROJECT,
                "host": "test-host",
                "check": check,
                "severity": "critical",
                "summary": "Synthetic fault",
                "status": status,
                "dedup_key": dedup_key,
            },
        )

    async def snapshot(self, alert_id: str) -> tuple[Alert, list[AlertStep]]:
        async with self.factory() as session:
            alert = await session.get(Alert, alert_id)
            assert alert is not None
            query = (
                select(AlertStep)
                .where(AlertStep.alert_id == alert_id)
                .order_by(AlertStep.step, AlertStep.id)
            )
            steps = list((await session.execute(query)).scalars())
            return alert, steps

    async def accept(self, alert_id: str) -> dict[str, Any]:
        response = await self.client.post(
            f"/api/v1/alerts/{alert_id}/ack",
            headers=self.auth_headers,
            json={"comment": "Synthetic operator ack"},
        )
        assert response.status_code == 200, response.text
        return response.json()


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def lifecycle_engine(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[AsyncEngine]:
    if request.param == "sqlite":
        # Fresh file-backed SQLite; independent session connections.
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'lifecycle.sqlite3'}",
            connect_args={"timeout": 10},
        )
        try:
            yield engine
        finally:
            await engine.dispose()
        return

    pg_url = os.environ.get("ADMIN_ALERT_TEST_PG_URL", "")
    if not pg_url:
        pytest.skip("explicit disposable local PostgreSQL fixture not configured")
    url = make_url(pg_url)
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in {"127.0.0.1", "::1", "localhost"}
        or not url.database
        or not (url.database == "adminalert_test" or url.database.startswith("adminalert_test_"))
        or url.query
    ):
        pytest.fail("ADMIN_ALERT_TEST_PG_URL must be an explicit local disposable test database")
    schema = "resolve_fixture_" + uuid4().hex
    bootstrap = create_async_engine(url)
    engine = None
    created_schema = False
    try:
        async with bootstrap.begin() as conn:
            await conn.execute(CreateSchema(schema))
        created_schema = True
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        yield engine
    finally:
        if engine is not None:
            await engine.dispose()
        if created_schema:
            async with bootstrap.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        await bootstrap.dispose()


@pytest_asyncio.fixture
async def rig(
    lifecycle_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Rig]:
    engine = lifecycle_engine
    url = str(engine.url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    settings = Settings(_env_file=None, database_url=url, jwt_secret="fixture-signature")
    provider = Provider()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_key = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    account = ServiceAccount("fixture-fcm", "test@example.invalid", private_key, TOKEN_URL)

    def local_dispatcher(_settings: object) -> dispatch.PushDispatcher:
        transport = httpx.MockTransport(provider.respond)
        fcm = FcmClient(account, http=httpx.AsyncClient(transport=transport, trust_env=False))
        return dispatch.PushDispatcher(factory, fcm)

    real_http_attempts: list[str] = []

    async def forbidden_http(*_args: Any, **_kwargs: Any) -> httpx.Response:
        real_http_attempts.append("unapproved transport")
        raise AssertionError("real HTTP not permitted in lifecycle test")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden_http)
    monkeypatch.setattr(db, "SessionLocal", factory)
    monkeypatch.setattr(auth, "get_settings", lambda: settings)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(dispatch, "make_dispatcher", local_dispatcher)
    limiter = RateLimiter(None)
    monkeypatch.setattr(events, "get_limiter", lambda: limiter)

    try:
        async with factory() as session:
            session.add(
                EscalationProfile(
                    id="critical", description="fixture", respects_quiet_hours=False, max_steps=3
                )
            )
            await session.flush()
            # Step 2 is another actual push and step 3 a call. Both would
            # be due without ACK; an extra pass cannot hide behind a delay.
            for number, channel in enumerate(("push", "push", "call"), 1):
                session.add(
                    EscalationStepDefinition(
                        id=f"fixture-step-{number}",
                        profile_id="critical",
                        step=number,
                        channel=channel,
                        delay_seconds=0,
                        target="current",
                    )
                )
            session.add(
                Project(
                    id="fixture-project-id",
                    name=PROJECT,
                    api_key=API_KEY,
                    is_vip=False,
                    default_profile="critical",
                )
            )
            admin = await auth.register_admin(session, EMAIL, "Synthetic Duty", PASSWORD)
            session.add(
                Device(
                    id="fixture-device",
                    admin_id=admin.id,
                    token=DEVICE_TOKEN,
                    platform="android",
                    last_seen_at=now(),
                    is_active=True,
                )
            )
            await session.commit()

        app = create_app()

        async def isolated_session() -> AsyncIterator[AsyncSession]:
            async with factory() as session:
                yield session

        app.dependency_overrides[db.get_session] = isolated_session
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://fixture.invalid",
            trust_env=False,
        ) as client:
            login = await client.post(
                "/api/v1/auth/login", json={"email": EMAIL, "password": PASSWORD}
            )
            assert login.status_code == 200, login.text
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            yield Rig(client, factory, provider, headers)
        assert not provider.unexpected_requests and not real_http_attempts
    finally:
        await limiter.aclose()


async def test_event_dedup_push_ack_and_restart(rig: Rig) -> None:
    first = await rig.event()
    assert first.status_code == 202
    body = first.json()
    assert body["duplicate"] is False and body["occurrences"] == 1
    alert_id = body["alert_id"]
    original, steps = await rig.snapshot(alert_id)
    assert original.state == AlertState.TRIGGERED and original.current_step == 0
    assert original.next_action_at is not None and not steps
    assert not rig.provider.messages

    duplicate = await rig.event()
    assert duplicate.status_code == 202
    assert duplicate.json()["alert_id"] == alert_id
    assert duplicate.json()["duplicate"] is True and duplicate.json()["occurrences"] == 2
    before_push, _ = await rig.snapshot(alert_id)
    assert before_push.next_action_at == original.next_action_at

    # This is the actual worker entry point, not a hand-set alert state.
    assert await worker.poll_once() == 1
    pushed, steps = await rig.snapshot(alert_id)
    assert pushed.state == AlertState.NOTIFYING and pushed.current_step == 1
    assert len(steps) == 1 and steps[0].channel == "push" and steps[0].outcome == "delivered"
    assert pushed.next_action_at is not None and coerce_aware(pushed.next_action_at) <= now()
    assert len(rig.provider.messages) == 1 and rig.provider.tokens == 1
    message = rig.provider.messages[0]
    assert message["token"] == DEVICE_TOKEN and "notification" not in message
    assert message["android"]["priority"] == "high"
    assert message["android"]["collapse_key"] == body["dedup_key"]
    assert message["data"]["alert_id"] == alert_id
    assert message["data"]["type"] == "alert"
    assert message["data"]["occurrences"] == "2"
    assert message["data"]["project_id"] == "fixture-project-id"

    # A later repeat must not restart step 1 or postpone due work.
    repeat = await rig.event()
    assert repeat.json()["alert_id"] == alert_id and repeat.json()["occurrences"] == 3
    persisted, _ = await rig.snapshot(alert_id)
    assert persisted.current_step == 1 and persisted.next_action_at == pushed.next_action_at

    denied = await rig.client.post(f"/api/v1/alerts/{alert_id}/ack")
    assert denied.status_code == 401
    unchanged, still_one_step = await rig.snapshot(alert_id)
    assert unchanged.state == AlertState.NOTIFYING and len(still_one_step) == 1

    ack = await rig.accept(alert_id)
    assert ack["state"] == "acked" and ack["acked_by"] == "Synthetic Duty"
    assert ack["stopped"] and ack["acked_at"] is not None
    closed, history = await rig.snapshot(alert_id)
    assert closed.state == AlertState.ACKED and closed.next_action_at is None
    assert closed.current_step == 1 and closed.acked_by_id is not None
    assert [x.outcome for x in history] == ["delivered", "acked"]
    assert "Synthetic operator ack" in (history[-1].note or "")

    after_ack = await rig.event()
    assert after_ack.status_code == 202 and after_ack.json()["alert_id"] == alert_id
    assert after_ack.json()["duplicate"] is True and after_ack.json()["occurrences"] == 4
    still_closed, still_two_steps = await rig.snapshot(alert_id)
    assert still_closed.state == AlertState.ACKED and still_closed.next_action_at is None
    assert len(still_two_steps) == 2

    # Fresh worker sessions after ACK must not emit either another push
    # or a later call, even though the next delay was already due.
    assert await worker.poll_once() == 0
    assert await worker.poll_once() == 0
    assert len(rig.provider.messages) == 1
    final, history = await rig.snapshot(alert_id)
    assert final.state == AlertState.ACKED
    assert final.current_step == 1 and len(history) == 2

    detail = await rig.client.get(f"/api/v1/alerts/{alert_id}", headers=rig.auth_headers)
    assert detail.status_code == 200 and detail.json()["state"] == "acked"
    assert detail.json()["acked_at"] is not None
    assert len(detail.json()["escalation_history"]) == 2


async def test_source_resolve_before_due_worker_and_reopen(rig: Rig) -> None:
    first = await rig.event()
    assert first.status_code == 202
    alert_id = first.json()["alert_id"]
    # Resolution emitted AFTER the committed state (provider receives
    # one distinct resolved payload), without sending an active alert.
    response = await rig.event(status="resolved")
    assert response.status_code == 202 and response.json()["alert_id"] == alert_id
    assert response.json()["duplicate"] is True
    resolved, history = await rig.snapshot(alert_id)
    assert resolved.state == AlertState.RESOLVED and resolved.next_action_at is None
    assert resolved.current_step == 0 and not history
    assert len(rig.provider.messages) == 1
    assert rig.provider.messages[0]["data"]["type"] == "resolved"
    assert rig.provider.messages[0]["data"]["state"] == "resolved"
    assert await worker.poll_once() == 0
    assert len(rig.provider.messages) == 1

    # Same dedup key after resolution is a new incident, not a mutation
    # of the closed one. No network call until the worker runs.
    second = await rig.event()
    assert second.status_code == 202 and second.json()["duplicate"] is False
    assert second.json()["alert_id"] != alert_id
    assert second.json()["dedup_key"] == first.json()["dedup_key"]
    previous, _ = await rig.snapshot(alert_id)
    assert previous.state == AlertState.RESOLVED
    assert await worker.poll_once() == 1
    assert [m["data"]["type"] for m in rig.provider.messages] == ["resolved", "alert"]


async def test_provider_failure_and_ack_stop_retry(rig: Rig) -> None:
    accepted = await rig.event()
    assert accepted.status_code == 202
    alert_id = accepted.json()["alert_id"]
    rig.provider.fail = True
    assert await worker.poll_once() == 1
    failed, history = await rig.snapshot(alert_id)
    assert failed.state == AlertState.NOTIFYING and failed.current_step == 1
    assert len(history) == 1 and history[0].outcome == "failed"
    assert failed.next_action_at is not None
    assert coerce_aware(failed.next_action_at) <= now() + timedelta(seconds=31)
    assert len(rig.provider.messages) == 1
    # Avoid sleep and simulate the next due time via a real committed transaction.
    async with rig.factory() as session:
        pending = await session.get(Alert, alert_id)
        assert pending is not None
        pending.next_action_at = now() - timedelta(seconds=1)
        await session.commit()
    assert (await rig.accept(alert_id))["state"] == "acked"
    assert await worker.poll_once() == 0 and len(rig.provider.messages) == 1
    closed, _ = await rig.snapshot(alert_id)
    assert closed.state == AlertState.ACKED and closed.next_action_at is None


async def test_unknown_resolve_no_incident_or_push(rig: Rig) -> None:
    response = await rig.event(status="resolved", check="unknown")
    assert response.status_code == 404
    rejected = await rig.client.post(
        "/api/v1/events",
        json={
            "project": PROJECT,
            "host": "test-host",
            "check": "unauthorized",
            "severity": "critical",
            "summary": "Synthetic forbidden",
        },
    )
    assert rejected.status_code == 401
    assert not rig.provider.messages
    async with rig.factory() as session:
        assert not list((await session.execute(select(Alert))).scalars())
    assert await worker.poll_once() == 0


async def test_resolved_replay_is_silent(rig: Rig) -> None:
    first = await rig.event()
    assert first.status_code == 202
    alert_id = first.json()["alert_id"]
    for index in range(2):
        response = await rig.event(status="resolved")
        assert response.status_code == 202
        assert response.json()["duplicate"] is True
        assert response.json()["alert_id"] == alert_id
        if index == 0:
            assert len(rig.provider.messages) == 1
            assert rig.provider.messages[0]["data"]["type"] == "resolved"
    final, history = await rig.snapshot(alert_id)
    assert final.state == AlertState.RESOLVED and final.next_action_at is None
    assert not history and await worker.poll_once() == 0
    # Exact previously failing PR7 assertion, now unconditional.
    assert not rig.provider.unexpected_requests
    assert len(rig.provider.messages) == 1


async def _manual_resolve(rig: Rig, alert_id: str) -> httpx.Response:
    return await rig.client.post(
        f"/api/v1/alerts/{alert_id}/resolve", headers=rig.auth_headers
    )


async def test_manual_then_source_resolve_replay(rig: Rig) -> None:
    first = await rig.event()
    assert first.status_code == 202
    alert_id = first.json()["alert_id"]
    resolved = await _manual_resolve(rig, alert_id)
    assert resolved.status_code == 200 and resolved.json()["notified"] == "delivered"
    assert resolved.json()["state"] == "resolved"
    repeat = await _manual_resolve(rig, alert_id)
    assert repeat.status_code == 200 and repeat.json()["notified"] == "skipped"
    source = await rig.event(status="resolved")
    assert source.status_code == 202 and source.json()["alert_id"] == alert_id
    assert source.json()["duplicate"] is True
    final, _ = await rig.snapshot(alert_id)
    assert final.state == AlertState.RESOLVED and final.next_action_at is None
    assert len(rig.provider.messages) == 1
    assert await worker.poll_once() == 0


async def test_source_then_manual_resolve_replay(rig: Rig) -> None:
    first = await rig.event()
    assert first.status_code == 202
    alert_id = first.json()["alert_id"]
    source = await rig.event(status="resolved")
    assert source.status_code == 202 and source.json()["alert_id"] == alert_id
    for _ in range(2):
        same = await _manual_resolve(rig, alert_id)
        assert same.status_code == 200
        assert same.json() == {"alert_id": alert_id, "state": "resolved", "notified": "skipped"}
    assert len(rig.provider.messages) == 1


async def test_expired_history_never_emits_synthetic_resolution(rig: Rig) -> None:
    first = await rig.event()
    assert first.status_code == 202
    alert_id = first.json()["alert_id"]
    async with rig.factory() as session:
        row = await session.get(Alert, alert_id)
        assert row is not None
        await transition(session, row, AlertState.EXPIRED)
        await session.commit()
    source = await rig.event(status="resolved")
    assert source.status_code == 202
    assert source.json()["alert_id"] == alert_id and source.json()["duplicate"] is True
    assert (await _manual_resolve(rig, alert_id)).status_code == 409
    old, history = await rig.snapshot(alert_id)
    assert old.state == AlertState.EXPIRED and old.next_action_at is None
    assert not history and not rig.provider.messages
    second = await rig.event()
    assert second.status_code == 202 and second.json()["alert_id"] != alert_id
    assert second.json()["duplicate"] is False


async def test_failed_resolution_delivery_is_best_effort_not_replayed(rig: Rig) -> None:
    first = await rig.event()
    assert first.status_code == 202
    alert_id = first.json()["alert_id"]
    rig.provider.fail = True
    for _ in range(2):
        result = await rig.event(status="resolved")
        assert result.status_code == 202 and result.json()["alert_id"] == alert_id
    final, _ = await rig.snapshot(alert_id)
    assert final.state == AlertState.RESOLVED and final.next_action_at is None
    assert len(rig.provider.messages) == 1
    assert await worker.poll_once() == 0


async def test_same_key_projects_resolve_independently(rig: Rig) -> None:
    other_key = "fixture-other-key"
    async with rig.factory() as session:
        session.add(
            Project(
                id="other-fixture-id",
                name="other-fixture",
                api_key=other_key,
                default_profile="critical",
                is_vip=False,
            )
        )
        await session.commit()
    key = "shared-explicit-key"
    a = await rig.event(dedup_key=key)
    b = await rig.event(dedup_key=key, source_key=other_key)
    assert a.status_code == b.status_code == 202
    a_id, b_id = a.json()["alert_id"], b.json()["alert_id"]
    assert a_id != b_id
    assert a.json()["dedup_key"] == b.json()["dedup_key"] == key
    for _ in range(2):
        result = await rig.event(status="resolved", dedup_key=key, source_key=other_key)
        assert result.status_code == 202 and result.json()["alert_id"] == b_id
    first, _ = await rig.snapshot(a_id)
    second, _ = await rig.snapshot(b_id)
    assert first.state == AlertState.TRIGGERED and first.next_action_at is not None
    assert second.state == AlertState.RESOLVED and second.next_action_at is None
    assert len(rig.provider.messages) == 1
    assert rig.provider.messages[0]["data"]["alert_id"] == b_id
    assert rig.provider.messages[0]["data"]["project_id"] == "other-fixture-id"
    assert (await rig.event(status="resolved", dedup_key=key)).json()["alert_id"] == a_id
    assert [m["data"]["alert_id"] for m in rig.provider.messages] == [b_id, a_id]


async def _race_two_resolves(rig: Rig, *, mixed: bool) -> None:
    first = await rig.event()
    assert first.status_code == 202
    alert_id = first.json()["alert_id"]
    barrier = asyncio.Barrier(2)

    async def attempt(*, manual: bool) -> httpx.Response:
        await barrier.wait()
        for attempt_index in range(4):
            response = (
                await _manual_resolve(rig, alert_id)
                if manual
                else await rig.event(status="resolved")
            )
            if response.status_code != 503:
                return response
            # Only an explicit aborted SQLite writer-busy transaction may
            # retry, through a new HTTP request and therefore a new session.
            assert response.headers.get("Retry-After") == "1"
            await asyncio.sleep(0.05 * (attempt_index + 1))
        pytest.fail("fixture could not recover from SQLite writer contention")

    results = await asyncio.wait_for(
        asyncio.gather(attempt(manual=False), attempt(manual=mixed)),
        timeout=30,
    )
    assert results[0].status_code == 202
    assert results[1].status_code == (200 if mixed else 202)
    assert all(x.json()["alert_id"] == alert_id for x in results)
    closed, history = await rig.snapshot(alert_id)
    assert closed.state == AlertState.RESOLVED and closed.next_action_at is None
    assert not history
    assert len(rig.provider.messages) == 1
    assert rig.provider.messages[0]["data"]["alert_id"] == alert_id
    assert await worker.poll_once() == 0


async def test_parallel_source_resolve_one_effect(rig: Rig) -> None:
    await _race_two_resolves(rig, mixed=False)


async def test_parallel_source_manual_resolve_one_effect(rig: Rig) -> None:
    await _race_two_resolves(rig, mixed=True)
