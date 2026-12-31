"""Native async-driver acceptance; PostgreSQL only on an explicit empty fixture DB."""
import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, inspect, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models import Admin, Alert, AlertStep, Base, CallAdmissionState, Check, EscalationProfile, EscalationStepDefinition, Host, Project
from app.models.enums import AlertState, Severity
from app.services import call_admission, escalation


@pytest.mark.asyncio
async def test_native_sqlite_durable_gate():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(CallAdmissionState.__table__.create)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        # Use long enough interval to avoid test-runner timing flakiness.
        gate = call_admission.DurableCallAdmission(factory, 3600)
        assert (await gate.reserve()).allowed
        restarted = call_admission.DurableCallAdmission(factory, 3600)
        for _ in range(119):
            result = await restarted.reserve()
            assert not result.allowed and result.retry_at is not None
    finally:
        await engine.dispose()


class Recorder:
    def __init__(self):
        self.calls = []
    async def send(self, channel, alert, target, *, step):
        self.calls.append((channel, alert.id, step))
        return "skipped", "synthetic only"


def _approved_fixture_url():
    value = os.environ.get("ADMINALERT_CALL_ADMISSION_TEST_PG")
    if not value:
        pytest.skip("No dedicated empty loopback PostgreSQL call-admission fixture")
    url = make_url(value)
    if (url.drivername != "postgresql+asyncpg" or url.host not in ("127.0.0.1", "localhost", "::1")
            or not url.database or not url.database.startswith("adminalert_call_admission_test_")
            or url.query):
        pytest.fail("Refusing a non-fixture PostgreSQL URL")
    return url


@pytest.mark.asyncio
async def test_native_pg_two_workers_and_120_pending_call_attempts(monkeypatch):
    engine = create_async_engine(_approved_fixture_url(), pool_size=8, max_overflow=4)
    created = False
    moment = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(escalation, "now", lambda: moment)
    # Fixed conversion for a deterministic storm; real DB SELECT/UPSERT/commit.
    monkeypatch.setattr(call_admission, "database_epoch", lambda value: int(moment.timestamp()))
    try:
        async with engine.begin() as conn:
            tables = await conn.run_sync(lambda db: inspect(db).get_table_names())
            if tables:
                pytest.fail("Call admission fixture must have no existing tables")
            await conn.run_sync(Base.metadata.create_all)
            created = True
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            db.add_all([
                EscalationProfile(id="fixture", respects_quiet_hours=False, max_steps=1),
                Project(id="prj_fixture", name="fixture", api_key="fixture-only"),
                Admin(id="adm_fixture", email="fixture@example.invalid", name="fixture", password_hash="unused-fixture", timezone="UTC"),
            ])
            await db.commit()
            db.add_all([
                Host(id="hst_fixture", project_id="prj_fixture", name="fixture"),
                EscalationStepDefinition(id="def_fixture", profile_id="fixture", step=1, channel="call", delay_seconds=0, target="current"),
            ])
            await db.commit()
            db.add(Check(id="chk_fixture", project_id="prj_fixture", host_id="hst_fixture", key="fixture"))
            await db.commit()
            db.add_all([
                Alert(id=f"alt_fixture_{i}", project_id="prj_fixture", host_id="hst_fixture",
                    check_id="chk_fixture", profile_id="fixture", dedup_key=f"fixture-{i}",
                    severity=Severity.CRITICAL, state=AlertState.TRIGGERED, summary="fixture", current_step=0,
                    first_seen_at=moment, last_seen_at=moment, next_action_at=moment)
                for i in range(120)
            ])
            await db.commit()
        recorder = Recorder()
        async def poll():
            async with factory() as session:
                return await escalation.poll_once(session, recorder, use_lock=True, batch_size=100,
                    call_admission=call_admission.DurableCallAdmission(factory, 10))
        await asyncio.gather(poll(), poll())
        # If one worker skipped a row temporarily held by the other, finish
        # the same deterministic window with another pass.
        await poll()
        assert len(recorder.calls) == 1
        async with factory() as db:
            assert await db.scalar(select(func.count()).select_from(Alert)) == 120
            assert await db.scalar(select(func.count()).select_from(Alert).where(Alert.current_step == 0)) == 119
            assert await db.scalar(select(func.count()).select_from(AlertStep)) == 1
            assert await db.scalar(select(func.count()).select_from(CallAdmissionState)) == 1
    finally:
        try:
            if created:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.drop_all)
        finally:
            await engine.dispose()
