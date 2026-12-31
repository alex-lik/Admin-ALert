"""5.1: executable state and persisted-step contracts with no real providers.

The synchronous SQLite bridge executes the actual async service coroutines
against a real ORM/transaction. The separate native async SQLite lane runs
the same scenarios, without pretending the bridge proves async driver
locking or PostgreSQL concurrency.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from itertools import product
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.models import (
    Admin,
    Alert,
    AlertState,
    AlertStep,
    Base,
    EscalationProfile,
    EscalationStepDefinition,
    Project,
    can_transition,
)
from app.schemas.events import EventStatus, IncomingEvent, Severity
from app.services import escalation
from app.services.alerts import AlertError, ack_alert, ingest_event, now, transition

# Independent expected graph: do not derive the answer from ALLOWED_TRANSITIONS.
EXPECTED = {
    AlertState.TRIGGERED: {
        AlertState.NOTIFYING,
        AlertState.ACKED,
        AlertState.RESOLVED,
        AlertState.EXPIRED,
    },
    AlertState.NOTIFYING: {
        AlertState.NOTIFYING,
        AlertState.ESCALATED,
        AlertState.ACKED,
        AlertState.RESOLVED,
        AlertState.EXPIRED,
    },
    AlertState.ESCALATED: {
        AlertState.NOTIFYING,
        AlertState.ACKED,
        AlertState.RESOLVED,
        AlertState.EXPIRED,
    },
    AlertState.ACKED: {AlertState.NOTIFYING, AlertState.RESOLVED},
    AlertState.RESOLVED: set(),
    AlertState.EXPIRED: set(),
}
SCENARIOS = ("ack-0", "ack-1", "ack-2", "ack-3", "escalated", "expired", "restart")
PROJECT_ID = "prj_fixture"
ADMIN_1 = "adm_fixture_1"
ADMIN_2 = "adm_fixture_2"


@pytest.mark.parametrize(("current", "target"), list(product(AlertState, AlertState)))
def test_exhaustive_state_graph(current: AlertState, target: AlertState) -> None:
    assert can_transition(current, target) == (target in EXPECTED[current])


class _SyncSQLitePort:
    """Only the AsyncSession methods used by the service, backed by real SQLite."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def add(self, value: Any) -> None:
        self.session.add(value)

    async def execute(self, *args: Any, **kwargs: Any) -> Any:
        return self.session.execute(*args, **kwargs)

    async def get(self, *args: Any, **kwargs: Any) -> Any:
        return self.session.get(*args, **kwargs)

    async def flush(self) -> None:
        self.session.flush()

    async def commit(self) -> None:
        self.session.commit()

    async def rollback(self) -> None:
        self.session.rollback()


class _FixtureDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int]] = []

    async def send(
        self, channel: str, alert: Alert, target: escalation.Target, *, step: int
    ) -> tuple[str, str]:
        self.calls.append((alert.id, channel, step))
        return "skipped", "synthetic fixture: no real delivery"


def _event(key: str, status: EventStatus = EventStatus.FIRING) -> IncomingEvent:
    return IncomingEvent(
        project="state-fixture",
        host="host-fixture",
        check="check-fixture",
        severity=Severity.CRITICAL,
        summary="Synthetic state fixture",
        dedup_key=f"fixture-{key}",
        status=status,
    )


async def _seed(factory: Callable[..., Any]) -> None:
    async with factory() as session:
        session.add(
            EscalationProfile(
                id="fixture", description="fixture", respects_quiet_hours=False, max_steps=8
            )
        )
        await session.flush()
        session.add(
            Project(
                id=PROJECT_ID,
                name="state-fixture",
                api_key="fixture-local-only",
                default_profile="fixture",
                is_vip=False,
            )
        )
        for actor in (ADMIN_1, ADMIN_2):
            session.add(
                Admin(
                    id=actor,
                    email=f"{actor}@example.invalid",
                    name=actor,
                    password_hash="synthetic-not-a-usable-password",
                    is_active=True,
                    timezone="UTC",
                )
            )
        for step, channel in enumerate(("telegram", "call", "telegram"), start=1):
            session.add(
                EscalationStepDefinition(
                    id=f"esd_fixture_{step}",
                    profile_id="fixture",
                    step=step,
                    channel=channel,
                    delay_seconds=0,
                    target="current",
                )
            )
        await session.commit()


async def _create(factory: Callable[..., Any], key: str) -> str:
    async with factory() as session:
        project = await session.get(Project, PROJECT_ID)
        alert, created = await ingest_event(session, project, _event(key))
        assert created and alert.next_action_at is not None
        await session.commit()
        return alert.id


async def _progress(
    factory: Callable[..., Any], dispatcher: _FixtureDispatcher, steps: int
) -> None:
    # Fresh DB session for every committed step, like a worker restart.
    for _ in range(steps):
        async with factory() as session:
            assert await escalation.poll_once(session, dispatcher, use_lock=False) == 1


async def _audit(session: Any, alert_id: str) -> list[AlertStep]:
    rows = (
        await session.execute(select(AlertStep).where(AlertStep.alert_id == alert_id))
    ).scalars().all()
    return list(rows)


async def _ack_at_step(factory: Callable[..., Any], key: str, count: int) -> None:
    alert_id = await _create(factory, key)
    dispatch = _FixtureDispatcher()
    await _progress(factory, dispatch, count)
    async with factory() as session:
        alert = await session.get(Alert, alert_id)
        project = await session.get(Project, PROJECT_ID)
        assert alert.current_step == count
        timer = alert.next_action_at
        duplicated, created = await ingest_event(session, project, _event(key))
        assert not created and duplicated.id == alert_id and alert.occurrences == 2
        assert alert.current_step == count and alert.next_action_at == timer
        await ack_alert(session, alert, ADMIN_1, ADMIN_1, comment="fixture first ack")
        await session.commit()
        assert alert.state == AlertState.ACKED
        assert alert.next_action_at is None and alert.acked_by_id == ADMIN_1
        assert alert.acked_at is not None
    async with factory() as session:
        assert await escalation.poll_once(session, dispatch, use_lock=False) == 0
        alert = await session.get(Alert, alert_id)
        project = await session.get(Project, PROJECT_ID)
        original = alert.acked_at
        assert await ack_alert(session, alert, ADMIN_1, ADMIN_1, comment="retry") == []
        with pytest.raises(AlertError):
            await ack_alert(session, alert, ADMIN_2, ADMIN_2, comment="other actor")
        duplicated, created = await ingest_event(session, project, _event(key))
        assert not created and duplicated.id == alert_id and alert.occurrences == 3
        assert alert.state == AlertState.ACKED and alert.acked_by_id == ADMIN_1
        assert alert.acked_at == original and alert.next_action_at is None
        records = await _audit(session, alert_id)
        acks = [row for row in records if row.outcome == "acked"]
        assert len(records) == count + 1 and len(acks) == 1
        assert acks[0].target_admin_id == ADMIN_1 and "fixture first ack" in (acks[0].note or "")
        await session.commit()
    async with factory() as session:
        project = await session.get(Project, PROJECT_ID)
        resolved, created = await ingest_event(session, project, _event(key, EventStatus.RESOLVED))
        assert not created and resolved.id == alert_id and resolved.state == AlertState.RESOLVED
        assert resolved.next_action_at is None
        # Repeated resolve returns history, does not create a new incident/audit.
        replay, created = await ingest_event(session, project, _event(key, EventStatus.RESOLVED))
        assert not created and replay.id == alert_id
        assert len(await _audit(session, alert_id)) == count + 1
        await session.commit()
    async with factory() as session:
        assert await escalation.poll_once(session, dispatch, use_lock=False) == 0
        project = await session.get(Project, PROJECT_ID)
        later, created = await ingest_event(session, project, _event(key))
        assert created and later.id != alert_id and later.current_step == 0
        await session.commit()
    assert [step for _, _, step in dispatch.calls] == list(range(1, count + 1))


async def _escalated_ack(factory: Callable[..., Any]) -> None:
    alert_id = await _create(factory, "escalated")
    dispatch = _FixtureDispatcher()
    await _progress(factory, dispatch, 1)
    async with factory() as session:
        alert = await session.get(Alert, alert_id)
        await transition(session, alert, AlertState.ESCALATED, next_action_at=now())
        await session.commit()
    async with factory() as session:
        alert = await session.get(Alert, alert_id)
        assert alert.state == AlertState.ESCALATED
        await ack_alert(session, alert, ADMIN_1, ADMIN_1)
        await session.commit()
    async with factory() as session:
        alert = await session.get(Alert, alert_id)
        assert alert.state == AlertState.ACKED and alert.next_action_at is None
        assert await escalation.poll_once(session, dispatch, use_lock=False) == 0
        assert len([row for row in await _audit(session, alert_id) if row.outcome == "acked"]) == 1
    assert len(dispatch.calls) == 1


async def _terminal_ack(factory: Callable[..., Any]) -> None:
    for terminal in (AlertState.RESOLVED, AlertState.EXPIRED):
        alert_id = await _create(factory, terminal.value)
        async with factory() as session:
            alert = await session.get(Alert, alert_id)
            await transition(session, alert, terminal)
            await session.commit()
        async with factory() as session:
            alert = await session.get(Alert, alert_id)
            before = (
                alert.state,
                alert.acked_at,
                alert.acked_by_id,
                alert.next_action_at,
                alert.snoozed_until,
            )
            with pytest.raises(AlertError):
                await ack_alert(session, alert, ADMIN_1, ADMIN_1)
            assert (
                alert.state,
                alert.acked_at,
                alert.acked_by_id,
                alert.next_action_at,
                alert.snoozed_until,
            ) == before
            assert not await _audit(session, alert_id)
            await session.commit()


async def _restart_and_expire(factory: Callable[..., Any]) -> None:
    alert_id = await _create(factory, "restart")
    dispatch = _FixtureDispatcher()
    # Each poll and inspection is a fresh session; persisted step cursor/timer
    # are the only state retained by the service. No simulated provider crash.
    for expected_step in (1, 2, 3):
        await _progress(factory, dispatch, 1)
        async with factory() as session:
            alert = await session.get(Alert, alert_id)
            assert alert.current_step == expected_step
            steps = await _audit(session, alert_id)
            assert sorted(row.step for row in steps) == list(range(1, expected_step + 1))
    async with factory() as session:
        assert await escalation.poll_once(session, dispatch, use_lock=False) == 0
        alert = await session.get(Alert, alert_id)
        alert.next_action_at = now() - timedelta(seconds=1)
        await session.commit()
    async with factory() as session:
        assert await escalation.poll_once(session, dispatch, use_lock=False) == 1
        alert = await session.get(Alert, alert_id)
        assert alert.state == AlertState.EXPIRED and alert.next_action_at is None
    async with factory() as session:
        assert await escalation.poll_once(session, dispatch, use_lock=False) == 0
        assert len(await _audit(session, alert_id)) == 3
    assert dispatch.calls == [
        (alert_id, "telegram", 1),
        (alert_id, "call", 2),
        (alert_id, "telegram", 3),
    ]


async def _run_scenario(factory: Callable[..., Any], scenario: str) -> None:
    await _seed(factory)
    if scenario.startswith("ack-"):
        await _ack_at_step(factory, scenario, int(scenario.rsplit("-", 1)[1]))
    elif scenario == "escalated":
        await _escalated_ack(factory)
    elif scenario == "expired":
        await _terminal_ack(factory)
    elif scenario == "restart":
        await _restart_and_expire(factory)
    else:
        raise AssertionError("unknown fixture scenario")


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_actual_sqlite_orm_service_contract(scenario: str) -> None:
    engine = create_engine("sqlite+pysqlite:///:memory:")
    try:
        Base.metadata.create_all(engine)

        @asynccontextmanager
        async def factory() -> AsyncIterator[_SyncSQLitePort]:
            with Session(engine, expire_on_commit=False) as session:
                yield _SyncSQLitePort(session)

        asyncio.run(_run_scenario(factory, scenario))
    finally:
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_native_async_sqlite_service_contract(scenario: str) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        await _run_scenario(factory, scenario)
    finally:
        await engine.dispose()
