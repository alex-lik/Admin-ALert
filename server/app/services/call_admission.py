"""Atomic, database-clock minimum spacing for call-attempt admission.

The reservation commits in a separate short transaction before a provider is
invoked. An error or crash never refunds an ambiguous reservation. This is a
global attempt-rate gate, not a delivered-call receipt or an outbox.
"""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.call_admission import CallAdmissionState

SCOPE = "global-call"


@dataclass(frozen=True)
class Admission:
    allowed: bool
    retry_at: datetime | None = None


class CallAdmissionPort(Protocol):
    async def reserve(self) -> Admission: ...


def reserve_statement(dialect: str, now_epoch: int, interval_seconds: int):
    """One atomic UPSERT on the singleton. No read-then-write race."""
    if type(now_epoch) is not int or now_epoch < 0:
        raise ValueError("Invalid database clock")
    if type(interval_seconds) is not int or not 1 <= interval_seconds <= 3600:
        raise ValueError("Call minimum interval must be 1..3600 seconds")
    if dialect not in ("sqlite", "postgresql"):
        raise ValueError("Unsupported call admission database")
    table = CallAdmissionState.__table__
    insert = pg_insert if dialect == "postgresql" else sqlite_insert
    stmt = insert(table).values(
        # One extra DB second is conservative for SQLite's second precision.
        scope=SCOPE, next_allowed_epoch=now_epoch + interval_seconds + 1
    )
    return stmt.on_conflict_do_update(
        index_elements=[table.c.scope],
        set_={"next_allowed_epoch": stmt.excluded.next_allowed_epoch},
        where=table.c.next_allowed_epoch <= now_epoch,
    ).returning(table.c.next_allowed_epoch)


def database_epoch(value: datetime) -> int:
    if not isinstance(value, datetime):
        raise ValueError("Invalid database clock")
    if value.tzinfo is None:
        # SQLite CURRENT_TIMESTAMP is UTC without a tzinfo object.
        value = value.replace(tzinfo=timezone.utc)
    epoch = int(value.timestamp())
    if epoch < 0:
        raise ValueError("Invalid database clock")
    return epoch


class DurableCallAdmission:
    def __init__(
        self, session_factory: Callable[[], AsyncSession], interval_seconds: int
    ) -> None:
        if type(interval_seconds) is not int or not 1 <= interval_seconds <= 3600:
            raise ValueError("Call minimum interval must be 1..3600 seconds")
        self._factory = session_factory
        self._interval = interval_seconds

    async def reserve(self) -> Admission:
        # Separate session: no global budget row lock while the dispatcher
        # talks to a provider; the outer alert transaction remains independent.
        async with self._factory() as session:
            now_epoch = database_epoch(await session.scalar(select(func.current_timestamp())))
            dialect = session.get_bind().dialect.name
            result = await session.execute(reserve_statement(dialect, now_epoch, self._interval))
            admitted = result.scalar_one_or_none()
            if admitted is not None:
                await session.commit()  # Never dispatch on an uncommitted slot.
                return Admission(True)
            next_epoch = await session.scalar(
                select(CallAdmissionState.next_allowed_epoch).where(CallAdmissionState.scope == SCOPE)
            )
            if type(next_epoch) is not int or next_epoch <= now_epoch:
                raise RuntimeError("Call admission state unavailable")
            await session.commit()
            return Admission(False, datetime.fromtimestamp(next_epoch, tz=timezone.utc))
