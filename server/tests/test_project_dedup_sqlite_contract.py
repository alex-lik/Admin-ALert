"""Driver-free SQL contract checks with real SQLite, SQLAlchemy and Alembic.

This sync Session bridge exercises the actual SQL/transaction code and migration
in memory. It is deliberately NOT the native AsyncSession/aiosqlite/PostgreSQL
integration suite (see test_project_dedup.py). No external notification or DB.
"""

import asyncio
import importlib.util
import io
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from app.models import Alert, AlertState, Base, Check, EscalationProfile, Host, Project
from app.schemas.events import IncomingEvent
from app.services.alerts import (
    AlertError,
    AlertIngestBusy,
    AlertInputError,
    ingest_event,
    ingest_event_result,
    resolve_alert_result,
    transition,
)

A = "fixture-a"
B = "fixture-b"
KEY = "fixture-common-key"
INITIAL = "32be529fa9bd_initial_schema.py"
TELEGRAM = "a7c3e91b2d40_telegram_chat_id.py"
SCOPED = "b9f7e2c41a6d_project_scoped_dedup.py"
OLD = "uq_alerts_active_dedup"
NEW = "uq_alerts_active_project_dedup"
HISTORY = "ix_alerts_project_dedup_history"
REVISIONS = Path(__file__).resolve().parents[1] / "migrations" / "versions"


class SyncBridge:
    """Adapt only the service's awaited SQL methods; SQLite is still real."""

    def __init__(self, session):
        self.session = session

    async def execute(self, *args, **kwargs):
        return self.session.execute(*args, **kwargs)

    async def flush(self):
        self.session.flush()

    def add(self, value):
        self.session.add(value)

    def get_bind(self):
        return self.session.get_bind()


def incoming(**overrides):
    data = {
        "project": "untrusted-fixture-name",
        "host": "fixture-host",
        "check": "fixture-check",
        "severity": "warning",
        "summary": "Synthetic only",
        "dedup_key": KEY,
    }
    data.update(overrides)
    return IncomingEvent.model_validate(data)


def seed(engine):
    with Session(engine) as session:
        session.add_all(
            [
                EscalationProfile(id=p, description=p, respects_quiet_hours=True)
                for p in ("warning", "critical", "critical-vip")
            ]
        )
        session.add_all(
            [Project(id=p, name=p, api_key="synthetic-" + p, is_vip=False) for p in (A, B)]
        )
        session.commit()


def ingest(session, project_id, **overrides):
    project = session.get(Project, project_id)
    assert project is not None
    return asyncio.run(ingest_event(SyncBridge(session), project, incoming(**overrides)))


def change_state(session, alert, state):
    return asyncio.run(transition(SyncBridge(session), alert, state))


def read_rows(engine):
    with Session(engine) as session:
        result = session.execute(
            select(
                Alert.id,
                Alert.project_id,
                Alert.dedup_key,
                Alert.state,
                Alert.occurrences,
                Alert.next_action_at,
                Alert.summary,
            ).order_by(Alert.id)
        )
        return [tuple(row) for row in result.all()]


def load_revision(filename):
    spec = importlib.util.spec_from_file_location(
        "migration_" + filename[:12], REVISIONS / filename
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def apply_revision(connection, filename, direction):
    module = load_revision(filename)
    module.op = Operations(MigrationContext.configure(connection))
    getattr(module, direction)()


def indexes(connection):
    return {item["name"]: item for item in inspect(connection).get_indexes("alerts")}


class ProjectDedupSqliteContract(unittest.TestCase):
    def test_actual_alembic_chain_and_fail_closed_downgrade(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            apply_revision(conn, INITIAL, "upgrade")
            apply_revision(conn, TELEGRAM, "upgrade")
            self.assertIn(OLD, indexes(conn))
        seed(engine)
        with Session(engine, expire_on_commit=False) as session:
            a, _ = ingest(session, A)
            change_state(session, a, AlertState.RESOLVED)
            b, _ = ingest(session, B)
            change_state(session, b, AlertState.RESOLVED)
            active_a, _ = ingest(session, A)
            session.commit()
        before = read_rows(engine)
        with engine.begin() as conn:
            apply_revision(conn, SCOPED, "upgrade")
            found = indexes(conn)
            self.assertNotIn(OLD, found)
            self.assertEqual(found[NEW]["column_names"], ["project_id", "dedup_key"])
            self.assertTrue(found[NEW]["unique"])
            self.assertIn(HISTORY, found)
        self.assertEqual(read_rows(engine), before)
        with Session(engine, expire_on_commit=False) as session:
            active_b, created = ingest(session, B)
            self.assertTrue(created)
            self.assertNotEqual(active_a.id, active_b.id)
            session.commit()
        collided = read_rows(engine)
        with self.assertRaisesRegex(RuntimeError, "preserve all rows"):
            with engine.begin() as conn:
                apply_revision(conn, SCOPED, "downgrade")
        self.assertEqual(read_rows(engine), collided)
        with engine.begin() as conn:
            self.assertIn(NEW, indexes(conn))
            self.assertNotIn(OLD, indexes(conn))
        with Session(engine) as session:
            ingest(session, B, status="resolved")
            session.commit()
        stable = read_rows(engine)
        with engine.begin() as conn:
            apply_revision(conn, SCOPED, "downgrade")
            self.assertIn(OLD, indexes(conn))
            self.assertNotIn(NEW, indexes(conn))
            self.assertNotIn(HISTORY, indexes(conn))
        self.assertEqual(read_rows(engine), stable)
        with engine.begin() as conn:
            apply_revision(conn, SCOPED, "upgrade")
        self.assertEqual(read_rows(engine), stable)

    def test_real_orm_scoped_repeats_resolve_history_and_input_bounds(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        seed(engine)
        with Session(engine, expire_on_commit=False) as session:
            project = session.get(Project, A)
            self.assertIsNotNone(project)
            updated = project.updated_at
            a, ca = ingest(session, A, project="spoof-b")
            b, cb = ingest(session, B, project="spoof-a")
            self.assertTrue(ca and cb)
            self.assertNotEqual(a.id, b.id)
            self.assertEqual((a.project_id, b.project_id), (A, B))
            change_state(session, a, AlertState.ACKED)
            saved = a.state, a.current_step, a.next_action_at
            repeated, created = ingest(session, A)
            self.assertFalse(created)
            self.assertEqual(repeated.id, a.id)
            self.assertEqual((repeated.occurrences, b.occurrences), (2, 1))
            self.assertEqual(
                (repeated.state, repeated.current_step, repeated.next_action_at), saved
            )
            resolved, created = ingest(session, B, status="resolved")
            self.assertFalse(created)
            self.assertEqual(resolved.id, b.id)
            history, _ = ingest(session, B, status="resolved")
            self.assertEqual(history.id, b.id)
            renewed, created = ingest(session, B)
            self.assertTrue(created)
            self.assertNotIn(renewed.id, (a.id, b.id))
            only, _ = ingest(session, A, dedup_key="fixture-only-a")
            with self.assertRaisesRegex(AlertError, "в этом проекте"):
                ingest(session, B, dedup_key="fixture-only-a", status="resolved")
            change_state(session, only, AlertState.RESOLVED)
            with self.assertRaisesRegex(AlertError, "в этом проекте"):
                ingest(session, B, dedup_key="fixture-only-a", status="resolved")
            self.assertEqual(session.get(Project, A).updated_at, updated)
            legacy, created = ingest(session, A, project="legacy", dedup_key=None)
            self.assertTrue(created)
            self.assertEqual(legacy.dedup_key, "legacy:fixture-check:fixture-host")
            count = session.scalar(select(func.count()).select_from(Alert))
            for bad in (
                {"dedup_key": "x" * 256},
                {"dedup_key": " "},
                {"dedup_key": "\x00"},
                {"host": "x" * 201},
                {"check": "x" * 121},
            ):
                with self.assertRaises(AlertInputError):
                    ingest(session, A, **bad)
            self.assertEqual(session.scalar(select(func.count()).select_from(Alert)), count)
            session.commit()

    def _threaded(self, project_ids):
        # URI mode=memory: no tmp database, no production connection.
        uri = "sqlite:///file:fixture-" + uuid4().hex + "?mode=memory&cache=shared&uri=true"
        engine = create_engine(
            uri,
            connect_args={"check_same_thread": False, "timeout": 5},
            poolclass=QueuePool,
            pool_size=8,
            max_overflow=2,
        )
        self.addCleanup(engine.dispose)
        anchor = engine.connect()
        self.addCleanup(anchor.close)
        Base.metadata.create_all(engine)
        seed(engine)
        barrier = threading.Barrier(len(project_ids))

        def worker(item):
            index, project_id = item
            for attempt in range(10):
                with Session(engine, expire_on_commit=False) as session:
                    project = session.get(Project, project_id)
                    if attempt == 0:
                        barrier.wait(timeout=10)
                    try:
                        alert, created = asyncio.run(
                            ingest_event(SyncBridge(session), project, incoming())
                        )
                        session.commit()
                        return alert.id, created
                    except AlertIngestBusy:
                        session.rollback()
                time.sleep(0.02 * (index + 1) * (attempt + 1))
            self.fail("fixture busy retries exhausted")

        with ThreadPoolExecutor(max_workers=len(project_ids)) as pool:
            result = list(pool.map(worker, enumerate(project_ids)))
        with Session(engine) as session:
            rows = session.scalars(select(Alert)).all()
            counts = [
                (row.project_id, row.dedup_key, row.occurrences) for row in rows
            ]
            hosts = session.scalar(select(func.count()).select_from(Host))
            checks = session.scalar(select(func.count()).select_from(Check))
        return result, counts, hosts, checks

    def test_separate_sqlite_connections_parallel_same_and_distinct_projects(self):
        result, rows, hosts, checks = self._threaded([A] * 6)
        self.assertEqual(len({row[0] for row in result}), 1)
        self.assertEqual(sum(row[1] for row in result), 1)
        self.assertEqual(rows, [(A, KEY, 6)])
        self.assertEqual((hosts, checks), (1, 1))
        result, rows, hosts, checks = self._threaded([A, B])
        self.assertNotEqual(result[0][0], result[1][0])
        self.assertTrue(all(row[1] for row in result))
        self.assertEqual(set(rows), {(A, KEY, 1), (B, KEY, 1)})
        self.assertEqual((hosts, checks), (2, 2))

    def test_actual_postgres_dialect_sql_compilation_not_server_execution(self):
        for direction in ("upgrade", "downgrade"):
            out = io.StringIO()
            context = MigrationContext.configure(
                dialect_name="postgresql", opts={"as_sql": True, "output_buffer": out}
            )
            module = load_revision(SCOPED)
            module.op = Operations(context)
            getattr(module, direction)()
            sql = out.getvalue()
            before, after = (NEW, OLD) if direction == "upgrade" else (OLD, NEW)
            self.assertLess(
                sql.index("CREATE UNIQUE INDEX " + before),
                sql.index("DROP INDEX " + after),
            )
            self.assertIn("WHERE state NOT IN ('resolved', 'expired')", sql)

        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        seed(engine)
        statements = []

        class CompilePgBridge(SyncBridge):
            def get_bind(self):
                return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

            async def execute(self, statement, *args, **kwargs):
                statements.append(str(statement.compile(dialect=postgresql.dialect())))
                return self.session.execute(statement, *args, **kwargs)

        with Session(engine) as session:
            asyncio.run(ingest_event(CompilePgBridge(session), session.get(Project, A), incoming()))
            session.commit()
        self.assertTrue(
            any("FROM projects" in s and "projects.id =" in s and "FOR UPDATE" in s
                for s in statements)
        )
        self.assertTrue(
            any("FROM alerts" in s and "alerts.project_id =" in s
                and "alerts.dedup_key =" in s and "FOR UPDATE" in s
                for s in statements)
        )


    def _threaded_resolution(self, methods):
        # Separate physical SQLite connections and OS threads, all in memory.
        # This proves the exact service receipt under SQLite lock contention,
        # not native aiosqlite, PostgreSQL concurrency or external delivery.
        uri = "sqlite:///file:resolve-" + uuid4().hex + "?mode=memory&cache=shared&uri=true"
        engine = create_engine(
            uri,
            connect_args={"check_same_thread": False, "timeout": 5},
            poolclass=QueuePool,
            pool_size=6,
            max_overflow=2,
        )
        self.addCleanup(engine.dispose)
        anchor = engine.connect()
        self.addCleanup(anchor.close)
        Base.metadata.create_all(engine)
        seed(engine)

        with Session(engine, expire_on_commit=False) as session:
            alert, _ = ingest(session, A)
            alert_id = alert.id
            session.commit()
        barrier = threading.Barrier(len(methods))

        def worker(item):
            index, method = item
            for attempt in range(10):
                with Session(engine, expire_on_commit=False) as session:
                    if method == "source":
                        target = session.get(Project, A)
                    else:
                        target = session.get(Alert, alert_id)
                    assert target is not None
                    if attempt == 0:
                        barrier.wait(timeout=10)
                    try:
                        if method == "source":
                            receipt = asyncio.run(
                                ingest_event_result(
                                    SyncBridge(session), target, incoming(status="resolved")
                                )
                            )
                            outcome = receipt.alert.id, receipt.created, receipt.new_resolution
                        else:
                            resolved, changed = asyncio.run(
                                resolve_alert_result(SyncBridge(session), target)
                            )
                            outcome = resolved.id, False, changed
                        session.commit()
                        return outcome
                    except AlertIngestBusy:
                        session.rollback()
                time.sleep(0.02 * (index + 1) * (attempt + 1))
            self.fail("fixture resolution busy retries exhausted")

        with ThreadPoolExecutor(max_workers=len(methods)) as pool:
            results = list(pool.map(worker, enumerate(methods)))
        self.assertEqual({r[0] for r in results}, {alert_id})
        self.assertFalse(any(r[1] for r in results))
        self.assertEqual(sum(r[2] for r in results), 1)
        with Session(engine) as session:
            rows = session.scalars(select(Alert)).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].state, AlertState.RESOLVED)
            self.assertIsNone(rows[0].next_action_at)

    def test_parallel_source_resolution_single_receipt(self):
        self._threaded_resolution(["source"] * 4)

    def test_parallel_source_and_manual_resolution_single_receipt(self):
        self._threaded_resolution(["source", "manual", "source", "manual"])

    def test_manual_resolution_lock_order_postgres_compile_only(self):
        engine = create_engine("sqlite:///:memory:")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        seed(engine)
        statements = []

        class CompilePgBridge(SyncBridge):
            def get_bind(self):
                return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

            async def execute(self, statement, *args, **kwargs):
                statements.append(str(statement.compile(dialect=postgresql.dialect())))
                return self.session.execute(statement, *args, **kwargs)

        with Session(engine, expire_on_commit=False) as session:
            first, _ = ingest(session, A)
            session.commit()
            resolved, changed = asyncio.run(
                resolve_alert_result(CompilePgBridge(session), first)
            )
            self.assertTrue(changed)
            self.assertEqual(resolved.state, AlertState.RESOLVED)
            session.commit()
        locked = [stmt for stmt in statements if "FOR UPDATE" in stmt]
        self.assertEqual(len(locked), 2)
        self.assertIn("FROM projects", locked[0])
        self.assertIn("projects.id =", locked[0])
        self.assertIn("FROM alerts", locked[1])
        self.assertIn("alerts.id =", locked[1])
        self.assertIn("alerts.project_id =", locked[1])
