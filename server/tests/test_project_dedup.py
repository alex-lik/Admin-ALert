"""Project-bound event ingest. Only isolated SQLite or explicitly disposable local PG."""

import asyncio
import importlib.util
import os
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, inspect, select
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.schema import CreateSchema, DropSchema

from app.models import Alert, AlertState, Base, Check, EscalationProfile, Host, Project
from app.schemas.events import EventStatus, IncomingEvent
from app.services.alerts import (
    AlertError,
    AlertIngestBusy,
    AlertInputError,
    ingest_event,
    transition,
)

PG_URL = os.environ.get("ADMIN_ALERT_TEST_PG_URL", "")
ACTIVE_INDEX = "uq_alerts_active_project_dedup"
OLD_INDEX = "uq_alerts_active_dedup"
HISTORY_INDEX = "ix_alerts_project_dedup_history"
REVISION_DIR = Path(__file__).resolve().parents[1] / "migrations" / "versions"
A = "fixture-project-a"
B = "fixture-project-b"
KEY = "fixture-common-key"


@pytest_asyncio.fixture(params=["sqlite", "postgresql"])
async def engine(request: Any, tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    if request.param == "sqlite":
        db = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'dedup-fixture.sqlite'}",
            connect_args={"timeout": 10},
        )
        try:
            yield db
        finally:
            await db.dispose()
        return

    if not PG_URL:
        pytest.skip("explicit disposable local PostgreSQL fixture not configured")
    url = make_url(PG_URL)
    # Never run the tests against production or an existing non-test DB.
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in {"127.0.0.1", "::1", "localhost"}
        or not url.database
        or not (
            url.database == "adminalert_test"
            or url.database.startswith("adminalert_test_")
        )
        or url.query
    ):
        pytest.fail("ADMIN_ALERT_TEST_PG_URL must be an explicit local disposable test database")
    schema = "dedup_fixture_" + uuid4().hex
    bootstrap = create_async_engine(url)
    db = None
    schema_created = False
    try:
        async with bootstrap.begin() as conn:
            await conn.execute(CreateSchema(schema))
        schema_created = True
        db = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        yield db
    finally:
        if db is not None:
            await db.dispose()
        if schema_created:
            async with bootstrap.begin() as conn:
                await conn.execute(DropSchema(schema, cascade=True, if_exists=True))
        await bootstrap.dispose()


async def _seed(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        session.add_all(
            [
                EscalationProfile(
                    id=profile,
                    description=profile,
                    respects_quiet_hours=True,
                )
                for profile in ("warning", "critical", "critical-vip")
            ]
        )
        session.add_all(
            [
                Project(id=A, name="fixture-a", api_key="fixture-key-a", is_vip=False),
                Project(id=B, name="fixture-b", api_key="fixture-key-b", is_vip=False),
            ]
        )
        await session.commit()


@pytest_asyncio.fixture
async def factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    await _seed(maker)
    return maker


def event(**overrides: object) -> IncomingEvent:
    payload: dict[str, object] = {
        # Deliberately not an authenticated project name.
        "project": "fixture-untrusted-payload",
        "host": "fixture-host",
        "check": "fixture-check",
        "severity": "warning",
        "summary": "Synthetic event, do not notify",
        "dedup_key": KEY,
    }
    payload.update(overrides)
    return IncomingEvent.model_validate(payload)


async def _ingest(
    session: AsyncSession, project_id: str, incoming: IncomingEvent
) -> tuple[Alert, bool]:
    project = await session.get(Project, project_id)
    assert project is not None
    return await ingest_event(session, project, incoming)


async def test_same_explicit_key_and_acked_repeats_are_project_scoped(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    async with factory() as session:
        project_a = await session.get(Project, A)
        assert project_a is not None
        original_updated_at = project_a.updated_at
        a, created_a = await _ingest(session, A, event(project="fixture-b"))
        b, created_b = await _ingest(session, B, event(project="fixture-a"))
        assert created_a and created_b and a.id != b.id
        assert (a.project_id, b.project_id) == (A, B)
        assert a.dedup_key == b.dedup_key == KEY
        await transition(session, a, AlertState.ACKED)
        saved = a.current_step, a.next_action_at, a.state
        repeated, created = await _ingest(session, A, event())
        assert not created and repeated.id == a.id
        assert repeated.occurrences == 2 and b.occurrences == 1
        assert (repeated.current_step, repeated.next_action_at, repeated.state) == saved

        resolved, created = await _ingest(session, B, event(status="resolved"))
        assert not created and resolved.id == b.id and resolved.state == AlertState.RESOLVED
        assert a.state == AlertState.ACKED and a.occurrences == 2
        history, created = await _ingest(session, B, event(status="resolved"))
        assert not created and history.id == b.id
        renewed, created = await _ingest(session, B, event())
        assert created and renewed.project_id == B and renewed.id not in {a.id, b.id}
        assert project_a.updated_at == original_updated_at
        await session.commit()
    async with factory() as session:
        rows = (await session.execute(select(Alert).order_by(Alert.project_id))).scalars().all()
        assert len(rows) == 3
        assert sum(row.project_id == A and row.state == AlertState.ACKED for row in rows) == 1


async def test_resolve_never_returns_foreign_active_or_historical_id(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    async with factory() as session:
        a, _ = await _ingest(session, A, event(dedup_key="fixture-only-a"))
        await session.commit()
        a_id = a.id
    for active in (True, False):
        async with factory() as session:
            with pytest.raises(AlertError, match="в этом проекте"):
                await _ingest(
                    session, B, event(dedup_key="fixture-only-a", status="resolved")
                )
            await session.rollback()
        async with factory() as session:
            foreign = await session.get(Alert, a_id)
            assert foreign is not None
            assert foreign.state == (AlertState.TRIGGERED if active else AlertState.RESOLVED)
            if active:
                resolved, created = await _ingest(
                    session, A, event(dedup_key="fixture-only-a", status="resolved")
                )
                assert not created and resolved.id == a_id
                await session.commit()


async def test_legacy_key_preserved_and_invalid_db_values_rejected(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    async with factory() as session:
        first, created = await _ingest(session, A, event(dedup_key=None, project="legacy"))
        assert created and first.dedup_key == "legacy:fixture-check:fixture-host"
        for bad in (
            event(dedup_key="a" * 256),
            event(dedup_key="\x00"),
            event(dedup_key="   "),
            event(host="a" * 201),
            event(check="a" * 121),
            event(host=" "),
        ):
            with pytest.raises(AlertInputError):
                await _ingest(session, A, bad)
        assert await session.scalar(select(func.count()).select_from(Alert)) == 1
        assert await session.scalar(select(func.count()).select_from(Host)) == 1
        assert await session.scalar(select(func.count()).select_from(Check)) == 1
        await session.commit()


async def _concurrent(
    factory: async_sessionmaker[AsyncSession],
    ids: list[str],
    incoming: IncomingEvent,
) -> list[tuple[str, bool]]:
    barrier = asyncio.Barrier(len(ids))

    async def worker(project_id: str) -> tuple[str, bool]:
        for attempt in range(4):
            async with factory() as session:
                project = await session.get(Project, project_id)
                assert project is not None
                if attempt == 0:
                    await barrier.wait()
                try:
                    alert, created = await ingest_event(session, project, incoming)
                    await session.commit()
                    return alert.id, created
                except AlertIngestBusy:
                    # A stale SQLite read snapshot is never retried in-place.
                    await session.rollback()
            await asyncio.sleep(0.05 * (attempt + 1))
        pytest.fail("fixture ingest did not recover from SQLite writer contention")

    return await asyncio.wait_for(
        asyncio.gather(*(worker(project_id) for project_id in ids)), timeout=30
    )


async def test_parallel_same_project_preserves_one_alert_and_all_occurrences(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    count = 6
    result = await _concurrent(factory, [A] * count, event())
    assert len({alert_id for alert_id, _ in result}) == 1
    assert sum(created for _, created in result) == 1
    async with factory() as session:
        rows = (await session.execute(select(Alert))).scalars().all()
        assert len(rows) == 1 and rows[0].project_id == A and rows[0].occurrences == count
        assert await session.scalar(select(func.count()).select_from(Host)) == 1
        assert await session.scalar(select(func.count()).select_from(Check)) == 1


async def test_parallel_distinct_projects_same_key_remain_independent(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    result = await _concurrent(factory, [A, B], event())
    assert result[0][0] != result[1][0] and all(created for _, created in result)
    async with factory() as session:
        rows = (await session.execute(select(Alert))).scalars().all()
        assert {(row.project_id, row.dedup_key, row.occurrences) for row in rows} == {
            (A, KEY, 1),
            (B, KEY, 1),
        }


async def test_http_authenticated_scope_and_no_foreign_resolve_notification(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.api.routes import events as route
    from app.db import get_session
    from app.main import create_app

    app = create_app()

    async def override() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    app.dependency_overrides[get_session] = override
    limiter = SimpleNamespace(check=AsyncMock(return_value=SimpleNamespace(allowed=True)))
    with (
        patch.object(route, "get_limiter", return_value=limiter),
        patch.object(route, "_notify_resolved", new_callable=AsyncMock) as notify,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://fixture"
        ) as client:
            async def post(key: str, incoming: IncomingEvent):
                return await client.post(
                    "/api/v1/events",
                    headers={"X-API-Key": key},
                    json=incoming.model_dump(mode="json"),
                )
            a = await post("fixture-key-a", event(project="fixture-b"))
            b = await post("fixture-key-b", event(project="fixture-a"))
            assert a.status_code == b.status_code == 202
            assert a.json()["alert_id"] != b.json()["alert_id"]
            only_a = await post("fixture-key-a", event(dedup_key="fixture-only-a"))
            assert only_a.status_code == 202
            missing = await post(
                "fixture-key-b",
                event(project="fixture-a", dedup_key="fixture-only-a", status="resolved"),
            )
            assert missing.status_code == 404
            notify.assert_not_awaited()
            good = await post("fixture-key-b", event(status="resolved"))
            assert good.status_code == 202 and good.json()["alert_id"] == b.json()["alert_id"]
            notify.assert_awaited_once_with(b.json()["alert_id"])
            bad = await post("fixture-key-a", event(dedup_key="z" * 256))
            assert bad.status_code == 422 and "z" * 256 not in bad.text
            with patch.object(
                route, "ingest_event_result", side_effect=AlertIngestBusy("synthetic")
            ):
                busy = await post("fixture-key-a", event())
                assert busy.status_code == 503 and busy.headers["Retry-After"] == "1"
            notify.assert_awaited_once_with(b.json()["alert_id"])


def _revision(filename: str):
    spec = importlib.util.spec_from_file_location(
        "migration_" + filename[:12], REVISION_DIR / filename
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _apply(connection: Connection, filename: str, direction: str) -> None:
    module = _revision(filename)
    module.op = Operations(MigrationContext.configure(connection))
    getattr(module, direction)()


def _index_names(connection: Connection) -> set[str]:
    return {index["name"] for index in inspect(connection).get_indexes("alerts")}


async def _rows(factory: async_sessionmaker[AsyncSession]) -> list[tuple]:
    async with factory() as session:
        result = await session.execute(
            select(Alert.id, Alert.project_id, Alert.dedup_key, Alert.state,
                   Alert.occurrences, Alert.next_action_at, Alert.summary).order_by(Alert.id)
        )
        return [tuple(row) for row in result.all()]


async def test_migration_full_chain_preserves_history_and_refuses_lossy_downgrade(
    engine: AsyncEngine,
) -> None:
    initial = "32be529fa9bd_initial_schema.py"
    telegram = "a7c3e91b2d40_telegram_chat_id.py"
    scoped = "b9f7e2c41a6d_project_scoped_dedup.py"
    async with engine.begin() as conn:
        await conn.run_sync(_apply, initial, "upgrade")
        await conn.run_sync(_apply, telegram, "upgrade")
        assert OLD_INDEX in await conn.run_sync(_index_names)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    await _seed(factory)
    # Old schema allows closed history across projects; one active global key.
    async with factory() as session:
        a, _ = await _ingest(session, A, event())
        await transition(session, a, AlertState.RESOLVED)
        b, _ = await _ingest(session, B, event())
        await transition(session, b, AlertState.RESOLVED)
        active_a, _ = await _ingest(session, A, event())
        await session.commit()
        active_a_id = active_a.id
    before = await _rows(factory)
    async with engine.begin() as conn:
        await conn.run_sync(_apply, scoped, "upgrade")
        indexes = await conn.run_sync(_index_names)
        assert {ACTIVE_INDEX, HISTORY_INDEX} <= indexes and OLD_INDEX not in indexes
    assert await _rows(factory) == before

    # True collision across active scopes is legal in new index only.
    async with factory() as session:
        active_b, created = await _ingest(session, B, event())
        assert created and active_b.id != active_a_id
        await session.commit()
    collided = await _rows(factory)
    with pytest.raises(RuntimeError, match="preserve all rows"):
        async with engine.begin() as conn:
            await conn.run_sync(_apply, scoped, "downgrade")
    assert await _rows(factory) == collided
    async with engine.begin() as conn:
        indexes = await conn.run_sync(_index_names)
        assert {ACTIVE_INDEX, HISTORY_INDEX} <= indexes and OLD_INDEX not in indexes

    # After independently resolved fixture B, rollback is safe without data rewrite.
    async with factory() as session:
        await _ingest(session, B, event(status=EventStatus.RESOLVED))
        await session.commit()
    stable = await _rows(factory)
    async with engine.begin() as conn:
        await conn.run_sync(_apply, scoped, "downgrade")
        indexes = await conn.run_sync(_index_names)
        assert OLD_INDEX in indexes and ACTIVE_INDEX not in indexes and HISTORY_INDEX not in indexes
    assert await _rows(factory) == stable
    async with engine.begin() as conn:
        await conn.run_sync(_apply, scoped, "upgrade")
    assert await _rows(factory) == stable
