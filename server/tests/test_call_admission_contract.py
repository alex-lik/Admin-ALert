"""Driver-free actual SQLite contract plus native worker source through a sync bridge.

The bridge changes only the database driver's await boundary; the ORM,
queries, admission service and worker functions are the real implementation.
No provider, live database or calls.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from importlib import import_module
import uuid

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from app.models import (
    Admin, Alert, AlertStep, Base, CallAdmissionState, Check, EscalationProfile,
    EscalationStepDefinition, Host, Project,
)
from app.models.enums import AlertState, Severity
from app.services import call_admission, escalation
from app.services.alerts import coerce_aware


def test_sqlite_120_reservations_and_restart_are_bounded():
    engine = create_engine("sqlite:///:memory:")
    CallAdmissionState.__table__.create(engine)
    try:
        accepted = []
        for _ in range(120):
            with engine.begin() as db:
                accepted.append(db.execute(call_admission.reserve_statement("sqlite", 1000, 10)).scalar_one_or_none())
        assert accepted.count(1011) == 1
        assert accepted.count(None) == 119
        # A fresh connection/context and a new statement do not reset capacity.
        with engine.begin() as db:
            assert db.execute(call_admission.reserve_statement("sqlite", 1010, 10)).scalar_one_or_none() is None
            assert db.execute(call_admission.reserve_statement("sqlite", 1011, 10)).scalar_one() == 1022
            assert db.scalar(select(CallAdmissionState.next_allowed_epoch)) == 1022
            assert db.scalar(select(func.count()).select_from(CallAdmissionState)) == 1
    finally:
        engine.dispose()


def test_concurrent_sqlite_transactions_have_one_admission():
    # Shared-memory SQLite, independent connections/transactions, no filesystem.
    # Busy/locked storage is not permission to issue a call.
    name = "call-admission-" + uuid.uuid4().hex
    engine = create_engine(
        f"sqlite:///file:{name}?mode=memory&cache=shared&uri=true",
        poolclass=QueuePool, pool_size=9, max_overflow=0,
        connect_args={"check_same_thread": False, "timeout": 5},
    )
    keeper = engine.connect()
    try:
        CallAdmissionState.__table__.create(keeper)
        keeper.commit()
        def attempt(_):
            try:
                with engine.begin() as db:
                    return db.execute(call_admission.reserve_statement("sqlite", 1000, 10)).scalar_one_or_none()
            except OperationalError as exc:
                assert "locked" in str(exc).lower() or "busy" in str(exc).lower()
                return None  # caller must fail closed on storage contention
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(120)))
        assert results.count(1011) == 1
        assert results.count(None) == 119
        assert keeper.scalar(select(CallAdmissionState.next_allowed_epoch)) == 1011
    finally:
        keeper.close()
        engine.dispose()


def test_postgresql_statement_and_input_validation():
    actual = str(call_admission.reserve_statement("postgresql", 1000, 10).compile(
        dialect=postgresql.dialect(),
    ))
    assert "ON CONFLICT (scope) DO UPDATE" in actual
    assert "WHERE call_admission_state.next_allowed_epoch <=" in actual
    assert "RETURNING call_admission_state.next_allowed_epoch" in actual
    for dialect, now, interval in [
        ("mysql", 1000, 1), ("sqlite", -1, 1), ("sqlite", True, 1),
        ("sqlite", 1000, 0), ("sqlite", 1000, 3601), ("sqlite", 1000, True),
    ]:
        with pytest.raises(ValueError):
            call_admission.reserve_statement(dialect, now, interval)
    assert call_admission.database_epoch(datetime(1970, 1, 1, 0, 1)) == 60
    with pytest.raises(ValueError):
        call_admission.database_epoch("invalid")


def test_additive_migration_constraints_and_rollback_keep_other_rows():
    revision = import_module("migrations.versions.d4e1f8a2c7b9_call_admission_state")
    assert revision.down_revision == "b9f7e2c41a6d"
    engine = create_engine("sqlite:///:memory:")
    try:
        with engine.begin() as db:
            db.execute(text("CREATE TABLE synthetic_history (id INTEGER PRIMARY KEY)"))
            db.execute(text("INSERT INTO synthetic_history VALUES (17)"))
            with Operations.context(MigrationContext.configure(db)):
                revision.upgrade()
            assert inspect(db).has_table("call_admission_state")
            assert db.execute(call_admission.reserve_statement("sqlite", 1000, 10)).scalar_one() == 1011
            for sql in [
                "INSERT INTO call_admission_state VALUES ('other', 1)",
                "UPDATE call_admission_state SET next_allowed_epoch = -1",
            ]:
                with pytest.raises(IntegrityError), db.begin_nested():
                    db.execute(text(sql))
            with Operations.context(MigrationContext.configure(db)):
                revision.downgrade()
            assert not inspect(db).has_table("call_admission_state")
            assert db.scalar(text("SELECT id FROM synthetic_history")) == 17
    finally:
        engine.dispose()


class SyncBridge:
    """Actual SQLAlchemy Session behind only the async driver boundary."""
    def __init__(self, factory):
        self._db = factory()
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        self._db.close()
    async def execute(self, *args, **kwargs):
        return self._db.execute(*args, **kwargs)
    async def scalar(self, *args, **kwargs):
        return self._db.scalar(*args, **kwargs)
    async def get(self, *args, **kwargs):
        return self._db.get(*args, **kwargs)
    def get_bind(self):
        return self._db.get_bind()
    def add(self, instance):
        self._db.add(instance)
    async def flush(self):
        self._db.flush()
    async def commit(self):
        self._db.commit()
    async def rollback(self):
        self._db.rollback()


class Recorder:
    def __init__(self):
        self.attempts = []
    async def send(self, channel, alert, target, *, step):
        self.attempts.append((channel, alert.id, step))
        return "skipped", "synthetic recorder, no provider"


def worker_fixture(moment, count, channel="call"):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as db:
        db.add(EscalationProfile(id="fixture", respects_quiet_hours=False, max_steps=1))
        db.add(Project(id="prj_fixture", name="fixture", api_key="fixture-only"))
        db.add(Admin(id="adm_fixture", email="fixture@example.invalid", name="fixture", password_hash="unused-fixture", timezone="UTC"))
        db.commit()
        db.add(Host(id="hst_fixture", project_id="prj_fixture", name="fixture"))
        db.add(EscalationStepDefinition(id="def_fixture", profile_id="fixture", step=1, channel=channel, delay_seconds=0, target="current"))
        db.commit()
        db.add(Check(id="chk_fixture", project_id="prj_fixture", host_id="hst_fixture", key="fixture"))
        db.commit()
        for i in range(count):
            db.add(Alert(
                id=f"alt_fixture_{i}", project_id="prj_fixture", host_id="hst_fixture", check_id="chk_fixture",
                profile_id="fixture", dedup_key=f"fixture-{i}", severity=Severity.CRITICAL,
                state=AlertState.TRIGGERED, summary="fixture", current_step=0,
                first_seen_at=moment, last_seen_at=moment, next_action_at=moment,
            ))
        db.commit()
    return engine, factory


def test_actual_worker_storm_defers_without_losing_alerts_and_survives_gate_restart(monkeypatch):
    moment = datetime.now(timezone.utc).replace(microsecond=0)
    clock = [moment]
    monkeypatch.setattr(escalation, "now", lambda: clock[0])
    # Make the database-clock conversion deterministic; actual SELECT and
    # committed UPSERT still execute on a separate dedicated SQLite DB.
    monkeypatch.setattr(call_admission, "database_epoch", lambda value: int(clock[0].timestamp()))
    worker_engine, worker_factory = worker_fixture(moment, 120)
    gate_engine = create_engine("sqlite:///:memory:")
    CallAdmissionState.__table__.create(gate_engine)
    gate_factory = sessionmaker(gate_engine, expire_on_commit=False)
    recorder = Recorder()
    def gate():
        return call_admission.DurableCallAdmission(lambda: SyncBridge(gate_factory), 10)
    async def poll(admission):
        async with SyncBridge(worker_factory) as session:
            return await escalation.poll_once(session, recorder, use_lock=False, batch_size=200, call_admission=admission)
    try:
        assert asyncio.run(poll(gate())) == 1
        with worker_factory() as db:
            alerts = list(db.scalars(select(Alert)))
            pending = [a for a in alerts if a.current_step == 0]
            assert len(alerts) == 120 and len(pending) == 119
            assert all(a.state == AlertState.TRIGGERED and coerce_aware(a.next_action_at) == moment + timedelta(seconds=11) for a in pending)
            assert db.scalar(select(func.count()).select_from(AlertStep)) == 1
        assert len(recorder.attempts) == 1
        # New gate object, same persisted state. No attempt before the window.
        assert asyncio.run(poll(gate())) == 0
        clock[0] = moment + timedelta(seconds=11)
        assert asyncio.run(poll(gate())) == 1
        with worker_factory() as db:
            assert db.scalar(select(func.count()).select_from(Alert)) == 120
            assert db.scalar(select(func.count()).select_from(Alert).where(Alert.current_step == 0)) == 118
            assert db.scalar(select(func.count()).select_from(AlertStep)) == 2
        assert len(recorder.attempts) == 2
    finally:
        worker_engine.dispose()
        gate_engine.dispose()


def test_worker_storage_failure_keeps_original_call_step_and_noncall_bypasses_gate(monkeypatch):
    moment = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(escalation, "now", lambda: moment)
    class Broken:
        async def reserve(self):
            raise RuntimeError("synthetic storage unavailable")
    recorder = Recorder()
    for channel in ("call", "telegram"):
        engine, factory = worker_fixture(moment, 1, channel)
        async def run():
            async with SyncBridge(factory) as db:
                return await escalation.process_due_alert(db, "alt_fixture_0", recorder, call_admission=Broken())
        try:
            outcome = asyncio.run(run())
            with factory() as db:
                alert = db.get(Alert, "alt_fixture_0")
                if channel == "call":
                    assert outcome == "deferred_call"
                    assert alert.current_step == 0 and alert.state == AlertState.TRIGGERED
                    assert coerce_aware(alert.next_action_at) == moment + timedelta(seconds=30)
                    assert db.scalar(select(func.count()).select_from(AlertStep)) == 0
                    assert recorder.attempts == []
                else:
                    assert outcome == "step:1" and alert.current_step == 1
                    assert recorder.attempts == [("telegram", "alt_fixture_0", 1)]
        finally:
            engine.dispose()


def test_actual_sqlite_db_clock_gate_and_fresh_instance():
    engine = create_engine("sqlite:///:memory:")
    CallAdmissionState.__table__.create(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    try:
        gate = call_admission.DurableCallAdmission(lambda: SyncBridge(factory), 3600)
        assert asyncio.run(gate.reserve()).allowed
        fresh = call_admission.DurableCallAdmission(lambda: SyncBridge(factory), 3600)
        decision = asyncio.run(fresh.reserve())
        assert decision.allowed is False and decision.retry_at is not None
        with factory() as db:
            stored = db.scalar(select(CallAdmissionState.next_allowed_epoch))
            assert int(decision.retry_at.timestamp()) == stored
    finally:
        engine.dispose()


def test_default_unconfigured_gate_keeps_existing_unconnected_call_path(monkeypatch):
    moment = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(escalation, "now", lambda: moment)
    engine, factory = worker_fixture(moment, 2)
    recorder = Recorder()
    async def poll():
        async with SyncBridge(factory) as db:
            return await escalation.poll_once(db, recorder, use_lock=False)
    try:
        assert asyncio.run(poll()) == 2
        assert len(recorder.attempts) == 2  # recorder only, no call provider
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(CallAdmissionState)) == 0
            assert db.scalar(select(func.count()).select_from(AlertStep)) == 2
    finally:
        engine.dispose()
