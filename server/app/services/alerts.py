"""Логика алертов: приём событий, дедупликация, переходы состояний (2.3–2.6, 2.14)."""

import hashlib
import json
import re
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, case, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.entities import (
    Admin,
    Alert,
    AlertStep,
    AlertTransfer,
    Check,
    EscalationStepDefinition,
    Host,
    OnCallShift,
    Project,
)
from app.models.enums import AlertState, Severity, can_transition
from app.schemas.events import EventStatus, IncomingEvent


class AlertError(RuntimeError):
    pass


class AlertInputError(AlertError):
    """Invalid incoming identifier or key; no database write was attempted."""


class AlertIngestBusy(AlertError):
    """A SQLite writer is holding the database; retry the whole request."""


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def now() -> datetime:
    return datetime.now(UTC)


def coerce_aware(value: datetime) -> datetime:
    """Привести метку к UTC-aware.

    SQLite не хранит часовой пояс: прочитанное из dev-базы наивное время
    сравнивать с `now()` напрямую нельзя — упадёт с TypeError. Считаем
    наивное время UTC: мы сами туда только UTC и пишем.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


# ───────────────────────────── Справочники ─────────────────────────────


async def upsert_host(session: AsyncSession, project: Project, name: str) -> Host:
    """Найти или создать хоста.

    Источник алертов не обязан где-то регистрировать свои хосты, поэтому
    хост создаётся на лету. SELECT + INSERT вместо upsert-конструкции:
    так одинаково работает и на Postgres, и на SQLite, а конфликт под
    уникальностью `id` здесь невозможен — id всегда новый.
    """
    result = await session.execute(
        select(Host).where(Host.name == name, Host.project_id == project.id)
    )
    host = result.scalar_one_or_none()
    if host is not None:
        return host

    host = Host(id=new_id("hst"), name=name, project_id=project.id)
    session.add(host)
    await session.flush()
    return host


async def upsert_check(
    session: AsyncSession,
    project: Project,
    host: Host,
    key: str,
    default_severity: Severity,
) -> Check:
    """Найти или создать проверку. Уникальность — пара (project, key)."""
    result = await session.execute(
        select(Check).where(Check.project_id == project.id, Check.key == key)
    )
    check = result.scalar_one_or_none()
    if check is None:
        check = Check(
            id=new_id("chk"),
            project_id=project.id,
            host_id=host.id,
            key=key,
            description=None,
            default_severity=default_severity,
        )
        session.add(check)
        await session.flush()
    return check


# ───────────────────────────── Приём событий ─────────────────────────────


def _validated_dedup_key(event: IncomingEvent) -> str:
    """Preserve legacy key strings; reject values that cannot safely fit the DB."""
    key = event.resolved_dedup_key
    if not key.strip() or len(key) > 255 or "\x00" in key:
        raise AlertInputError("Недопустимый ключ дедупликации")
    if event.status is EventStatus.FIRING:
        # These values are persisted as hosts.name / checks.key when creating the alert.
        for value, limit in ((event.host, 200), (event.check, 120)):
            if not value.strip() or len(value) > limit or "\x00" in value:
                raise AlertInputError("Недопустимый идентификатор хоста или проверки")
    return key


async def _lock_ingest_project(session: AsyncSession, project_id: str) -> Project:
    """Serialize all ingest/resolve requests for one authenticated project.

    Postgres takes a row lock. SQLite has no row locks; the no-op SQL update
    takes its DB writer lock without changing project values or timestamps.
    A busy SQLite database requests a fresh transaction, not an unsafe retry
    in a stale snapshot. The lock is held until the caller commits/rolls back.
    """
    statement = (
        select(Project)
        .where(Project.id == project_id)
        .execution_options(populate_existing=True)
    )
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        statement = statement.with_for_update()
    elif dialect == "sqlite":
        try:
            await session.execute(
                text("UPDATE projects SET id = id WHERE id = :project_id"),
                {"project_id": project_id},
            )
        except OperationalError as exc:
            code = getattr(exc.orig, "sqlite_errorcode", None)
            if isinstance(code, int) and (code & 0xFF) in (
                sqlite3.SQLITE_BUSY,
                sqlite3.SQLITE_LOCKED,
            ):
                raise AlertIngestBusy("Приём событий временно занят") from None
            raise
    else:
        raise RuntimeError("Unsupported database dialect for event ingestion")
    locked = (await session.execute(statement)).scalar_one_or_none()
    if locked is None:
        raise AlertError("Проект недоступен")
    return locked


@dataclass(frozen=True)
class EventIngestResult:
    """Internal side-effect receipt; not part of the external event schema."""

    alert: Alert
    created: bool
    new_resolution: bool = False


async def ingest_event(
    session: AsyncSession,
    project: Project,
    event: IncomingEvent,
) -> tuple[Alert, bool]:
    """Legacy callers keep the (alert, created) contract."""
    result = await ingest_event_result(session, project, event)
    return result.alert, result.created


async def ingest_event_result(
    session: AsyncSession,
    project: Project,
    event: IncomingEvent,
) -> EventIngestResult:
    """Process one authenticated event under the existing project/row locks.

    created distinguishes a new incident from an existing/history result.
    new_resolution distinguishes the *actual* state transition from history
    replay; the HTTP caller may notify exactly that transition after commit.
    Neither flag proves delivery; a crash after commit is still best-effort.
    event.project is not authority; it only participates in a legacy key.
    """
    dedup_key = _validated_dedup_key(event)
    project_id = project.id  # authority: authenticated Project, never payload text
    project = await _lock_ingest_project(session, project_id)

    result = await session.execute(
        select(Alert)
        .where(
            Alert.project_id == project_id,
            Alert.dedup_key == dedup_key,
            Alert.state.notin_([AlertState.RESOLVED, AlertState.EXPIRED]),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    alert = result.scalar_one_or_none()

    # Источник сообщает, что проблема устранена (задача 2.6).
    if event.status is EventStatus.RESOLVED:
        return await _ingest_resolved(session, project_id, dedup_key, alert)

    if alert is not None:
        # Повтор по dedup_key. Ключевое: current_step и next_action_at не
        # трогаем, иначе шторм собырий бесконечно откладывал бы эскалацию.
        alert.occurrences += 1
        alert.last_seen_at = now()
        await session.flush()
        return EventIngestResult(alert, created=False)

    host = await upsert_host(session, project, event.host)
    check = await upsert_check(session, project, host, event.check, event.severity)

    severity = event.severity
    profile_id = await resolve_profile_id(session, project, severity)

    alert = Alert(
        id=new_id("alt"),
        project_id=project.id,
        host_id=host.id,
        check_id=check.id,
        dedup_key=dedup_key,
        profile_id=profile_id,
        severity=severity,
        state=AlertState.TRIGGERED,
        summary=event.summary,
        detail=None,
        runbook_url=event.runbook_url or check.runbook_url,
        occurrences=1,
        first_seen_at=now(),
        last_seen_at=now(),
        current_step=0,
        next_action_at=None,
    )
    session.add(alert)
    await session.flush()
    await _arm_first_timer(session, alert)
    return EventIngestResult(alert, created=True)


async def _arm_first_timer(session: AsyncSession, alert: Alert) -> None:
    """Взвести таймер первого шага сразу при создании алерта.

    Без этого воркер новый алерт никогда не увидит: он выбирает только
    записи с установленным `next_action_at`. Профиль без шагов — вырожденный
    случай: ставим «сейчас», и первый же проход воркера признает такой алерт
    истёкшим вместо того, чтобы оставить его висеть вечно.
    """
    result = await session.execute(
        select(EscalationStepDefinition)
        .where(EscalationStepDefinition.profile_id == alert.profile_id)
        .order_by(EscalationStepDefinition.step)
        .limit(1)
    )
    first = result.scalar_one_or_none()
    if first is None:
        alert.next_action_at = now()
    else:
        alert.next_action_at = alert.first_seen_at + timedelta(seconds=first.delay_seconds)
    await session.flush()


async def _ingest_resolved(
    session: AsyncSession, project_id: str, dedup_key: str, alert: Alert | None
) -> EventIngestResult:
    """Закрыть алерт по событию resolved: остановить таймеры (задача 2.6).

    `created` всегда False: resolved никогда не создаёт алерт, он только
    закрывает. Если активного алерта нет, возвращаем последний из истории
    для информации — источнику есть на что сослаться, и счётчик при этом
    не растёт. Если и истории нет — источнику честный 404 через AlertError,
    а не выдуманный алерт.
    """
    if alert is not None and alert.project_id != project_id:
        raise RuntimeError("Alert project boundary violation")
    if alert is None:
        history = await session.execute(
            select(Alert)
            .where(Alert.project_id == project_id, Alert.dedup_key == dedup_key)
            .order_by(Alert.last_seen_at.desc(), Alert.id.desc())
            .limit(1)
        )
        previous = history.scalar_one_or_none()
        if previous is None:
            raise AlertError("нет алерта в этом проекте: закрывать нечего")
        # A terminal history lookup is an acknowledgement to the source only.
        # It must never emit a new resolved notification (including EXPIRED).
        return EventIngestResult(previous, created=False)

    await transition(session, alert, AlertState.RESOLVED)
    return EventIngestResult(alert, created=False, new_resolution=True)


async def resolve_profile_id(session: AsyncSession, project: Project, severity: Severity) -> str:
    """Выбрать профиль эскалации (задачи 1.2 и 2.12).

    VIP-проект стартует с агрессивного профиля независимо от severity:
    цена ошибки там выше, поэтому и реакция должна быть быстрее.
    """
    if project.is_vip:
        return "critical-vip"
    if project.default_profile:
        return project.default_profile
    return "critical" if severity is Severity.CRITICAL else "warning"


# ───────────────────────────── Переходы состояний ─────────────────────────────


async def transition(
    session: AsyncSession,
    alert: Alert,
    target: AlertState,
    *,
    next_action_at: datetime | None = None,
) -> Alert:
    """Перевести алерт в новое состояние с проверкой допустимости перехода."""
    current = AlertState(alert.state)

    if current == target:
        return alert

    if not can_transition(current, target):
        raise AlertError(f"недопустимый переход {current} → {target} для алерта {alert.id}")

    alert.state = target
    alert.next_action_at = next_action_at

    if target is AlertState.ACKED:
        alert.acked_at = now()

    if target in (AlertState.RESOLVED, AlertState.ACKED, AlertState.EXPIRED):
        # Таймеры гасим сразу: иначе воркер через 5 секунд выполнит ещё шаг
        # по алерту, который уже закрыт.
        alert.next_action_at = None

    await session.flush()
    return alert


class ReassignDenied(AlertError):
    """Authenticated actor/target is not permitted to transfer this alert."""


class ReassignTargetMissing(AlertError):
    """Target identity does not exist."""


async def lock_alert_for_mutation(session: AsyncSession, alert: Alert) -> Alert:
    """Project→alert order shared with ingest/resolve; re-read after the lock."""
    project_id, alert_id = alert.project_id, alert.id
    await _lock_ingest_project(session, project_id)
    locked = (
        await session.execute(
            select(Alert)
            .where(Alert.id == alert_id, Alert.project_id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked is None:
        raise AlertError("Алерт не найден")
    return locked


async def _require_assignment_actor(session: AsyncSession, alert: Alert, actor_id: str | None) -> None:
    if alert.assigned_admin_id is None:
        return
    if alert.assigned_admin_id != actor_id:
        raise ReassignDenied("Действие доступно только назначенному администратору")
    owner = (await session.execute(
        select(Admin).where(Admin.id == actor_id).with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if owner is None or not owner.is_active or owner.role != "admin":
        raise ReassignDenied("Назначенный администратор недоступен")


async def ack_alert(
    session: AsyncSession,
    alert: Alert,
    admin_id: str,
    admin_name: str,
    comment: str | None = None,
) -> list[str]:
    """Подтвердить алерт и остановить всю эскалацию (задачи 2.14 и 2.15).

    Возвращает список того, что остановлено, — клиенту есть что показать.
    """
    alert = await lock_alert_for_mutation(session, alert)
    await _require_assignment_actor(session, alert, admin_id)
    if AlertState(alert.state) in (AlertState.RESOLVED, AlertState.EXPIRED):
        raise AlertError("алерт уже закрыт")
    if alert.assigned_admin_id is not None and AlertState(alert.state) is AlertState.ACKED:
        if alert.acked_by_id == admin_id:
            return []
        raise ReassignDenied("Алерт уже подтверждён")

    stopped: list[str] = []

    if alert.next_action_at is not None:
        stopped.append(f"таймер следующего шага ({alert.next_action_at:%H:%M:%S})")
    if AlertState(alert.state) in (AlertState.NOTIFYING, AlertState.ESCALATED):
        stopped.append("повторные push-уведомления")
        stopped.append("звонок")
        stopped.append("напоминания в Telegram")
    if alert.snoozed_until is not None:
        stopped.append("отложение")
        alert.snoozed_until = None

    alert.acked_at = now()
    alert.acked_by_id = admin_id

    await transition(session, alert, AlertState.ACKED)

    # Комментарий админа — часть аудита (задача 2.22). Без него в истории
    # остаётся голое «подтверждено», и через месяц непонятно, что происходило.
    # Один шаг, а не два: ack с комментарием — это одно событие.
    note = "Подтверждено из приложения"
    if comment:
        note = f"{note}. {comment}"

    session.add(
        AlertStep(
            id=new_id("stp"),
            alert_id=alert.id,
            step=alert.current_step + 1,
            channel="push",
            target_admin_id=admin_id,
            target_label=admin_name,
            outcome="acked",
            assignment_version=alert.assignment_version or None,
            note=note,
        )
    )
    await session.flush()
    return stopped


async def snooze_alert(session: AsyncSession, alert: Alert, minutes: int, *, admin_id: str | None = None) -> datetime:
    """Отложить эскалацию.

    Ограничения намеренно жёсткие (задача 2.14): иначе дежурный откладывает
    всё подряд и система перестаёт пейджить. Лимита два: не дольше 30 минут
    за раз и не чаще 2 раз в час на алерт — второе считается по записям
    аудита, отдельный счётчик не нужен.
    """
    alert = await lock_alert_for_mutation(session, alert)
    await _require_assignment_actor(session, alert, admin_id)
    if alert.assigned_admin_id is not None and AlertState(alert.state) in (
        AlertState.RESOLVED, AlertState.EXPIRED, AlertState.ACKED,
    ):
        raise AlertError("Алерт не активен")
    if AlertState(alert.state) is AlertState.RESOLVED:
        raise AlertError("алерт уже устранён")

    if minutes > 30:
        raise AlertError("отложить дольше 30 минут нельзя")

    hour_ago = now() - timedelta(hours=1)
    recent_snoozes = (
        await session.execute(
            select(func.count())
            .select_from(AlertStep)
            .where(
                AlertStep.alert_id == alert.id,
                AlertStep.channel == "snooze",
                AlertStep.created_at >= hour_ago,
            )
        )
    ).scalar_one()
    if recent_snoozes >= 2:
        raise AlertError("исчерпан лимит откладываний: не больше 2 раз в час на алерт")

    until = now() + timedelta(minutes=minutes)
    alert.snoozed_until = until
    alert.next_action_at = until

    session.add(
        AlertStep(
            id=new_id("stp"),
            alert_id=alert.id,
            step=alert.current_step,
            channel="snooze",
            assignment_version=alert.assignment_version or None,
            target_label="дежурный",
            outcome="delivered",
            note=f"Отложено на {minutes} мин",
        )
    )
    await session.flush()
    return until


async def resolve_alert(session: AsyncSession, alert: Alert) -> Alert:
    """Preserve the service's original return value for existing callers."""
    resolved, _changed = await resolve_alert_result(session, alert)
    return resolved


async def resolve_alert_result(session: AsyncSession, alert: Alert) -> tuple[Alert, bool]:
    """Resolve by identity with the same lock order as source ingest.

    The HTTP route may initially have loaded a stale ORM instance. Lock its
    project first (SQLite writer lock / PG row lock), then refresh and lock
    the incident before deciding whether a new resolution actually occurred.
    The returned flag is valid only if the caller successfully commits.
    """
    project_id, alert_id = alert.project_id, alert.id
    await _lock_ingest_project(session, project_id)
    locked = (
        await session.execute(
            select(Alert)
            .where(Alert.id == alert_id, Alert.project_id == project_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked is None:
        raise AlertError("Алерт не найден")
    if AlertState(locked.state) is AlertState.RESOLVED:
        return locked, False
    # Preserve the existing state-machine's 409 for EXPIRED/invalid states.
    return await transition(session, locked, AlertState.RESOLVED), True


@dataclass(frozen=True)
class TransferReceipt:
    transfer_id: str
    alert_id: str
    assignment_version: int
    assigned_admin_id: str
    previous_admin_id: str | None
    actor_id: str
    state: str
    current_state: str
    reassigned_to: str
    reassigned_by: str
    reopened: bool
    comment: str | None
    accepted_at: datetime
    replayed: bool
    delivery_status: str = "unconfirmed"


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _transfer_keys(
    actor_id: str, target_id: str, comment: str | None, request_id: str | None,
    expected_version: int | None,
) -> tuple[str, str]:
    if request_id is None and expected_version is None:
        # Old clients had no idempotency key. One semantic request per alert is
        # sticky: a lost response cannot silently move ownership back later.
        return _digest(["legacy", actor_id, target_id, comment]), _digest(
            [actor_id, target_id, comment, None]
        )
    if (
        not isinstance(request_id, str) or re.fullmatch(r"[A-Za-z0-9._:-]{16,128}", request_id) is None
        or type(expected_version) is not int or expected_version < 0
    ):
        raise AlertInputError("request_id и expected_version требуются вместе")
    return _digest(["explicit", request_id]), _digest([actor_id, target_id, comment, expected_version])


def _receipt(row: AlertTransfer, alert: Alert, *, replayed: bool) -> TransferReceipt:
    return TransferReceipt(
        transfer_id=row.id, alert_id=row.alert_id, assignment_version=row.assignment_version,
        assigned_admin_id=row.target_admin_id, previous_admin_id=row.previous_admin_id,
        actor_id=row.actor_id, state=row.state, current_state=str(alert.state),
        reassigned_to=row.target_name, reassigned_by=row.actor_name, reopened=row.reopened,
        comment=row.comment, accepted_at=coerce_aware(row.accepted_at), replayed=replayed,
    )


async def reassign_alert(
    session: AsyncSession, alert: Alert, *, actor_id: str, target_id: str,
    comment: str | None = None, request_id: str | None = None,
    expected_version: int | None = None,
) -> TransferReceipt:
    """Record exactly one transfer and restart the target's own escalation cycle.

    This service uses the existing global active admin model. It grants no
    project membership or role. Once assigned, only that owner may transfer
    onward/ack/snooze; removal/disable requires explicit operator reconciliation.
    Roster is checked and locked at acceptance; later roster changes cannot
    silently replace a durable assignment.
    """
    if not actor_id or not target_id or actor_id == target_id:
        raise ReassignDenied("Нельзя передать алерт самому себе или без идентификатора")
    request_key, request_hash = _transfer_keys(actor_id, target_id, comment, request_id, expected_version)
    alert = await lock_alert_for_mutation(session, alert)
    people = (await session.execute(
        select(Admin).where(Admin.id.in_((actor_id, target_id))).order_by(Admin.id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalars().all()
    by_id = {person.id: person for person in people}
    actor, target = by_id.get(actor_id), by_id.get(target_id)
    if actor is None or not actor.is_active or actor.role != "admin":
        raise ReassignDenied("Нет права передачи")
    if AlertState(alert.state) in (AlertState.RESOLVED, AlertState.EXPIRED):
        raise AlertError("Алерт уже закрыт")

    prior = (await session.execute(
        select(AlertTransfer).where(AlertTransfer.alert_id == alert.id, AlertTransfer.request_key == request_key)
    )).scalar_one_or_none()
    if prior is not None:
        if prior.request_hash != request_hash:
            raise AlertError("Ключ передачи уже использован с другими данными")
        if prior.assignment_version != alert.assignment_version or alert.assigned_admin_id != prior.target_admin_id:
            raise AlertError("Передача уже была принята; текущее назначение изменилось")
        return _receipt(prior, alert, replayed=True)

    if expected_version is not None and expected_version != alert.assignment_version:
        raise AlertError("Версия назначения изменилась")
    if alert.assigned_admin_id is not None and actor_id != alert.assigned_admin_id:
        raise ReassignDenied("Передача доступна только назначенному администратору")
    if (
        alert.assigned_admin_id is None and AlertState(alert.state) is AlertState.ACKED
        and alert.acked_by_id is not None and alert.acked_by_id != actor_id
    ):
        raise ReassignDenied("Алерт подтверждён другим администратором")
    if target is None:
        raise ReassignTargetMissing("Админ не найден")
    if not target.is_active or target.role != "admin":
        raise ReassignDenied("Целевой администратор недоступен")

    moment = now()
    shifts = (await session.execute(
        select(OnCallShift).where(
            OnCallShift.role.in_(("primary", "backup")),
            OnCallShift.starts_at <= moment, OnCallShift.ends_at > moment,
        ).order_by(OnCallShift.id).with_for_update().execution_options(populate_existing=True)
    )).scalars().all()
    # Refuse ambiguous overlapping roles, even if one row happens to match.
    valid = [
        shift for shift in shifts
        if shift.admin_id == target_id and sum(s.role == shift.role for s in shifts) == 1
        and coerce_aware(shift.ends_at) > now()
    ]
    if not valid:
        raise ReassignDenied("Цель не является однозначным действующим дежурным")
    shift = next((item for item in valid if item.role == "primary"), valid[0])
    previous = alert.assigned_admin_id
    reopened = AlertState(alert.state) is AlertState.ACKED

    alert.assigned_admin_id = target_id
    alert.assignment_version += 1
    alert.assigned_at = moment
    alert.assignment_last_delivery_status = "unconfirmed"
    alert.current_step = 0
    alert.acked_at = None
    alert.acked_by_id = None
    alert.snoozed_until = None
    if reopened:
        await transition(session, alert, AlertState.NOTIFYING, next_action_at=moment)
    else:
        alert.next_action_at = moment

    row = AlertTransfer(
        id=new_id("trf"), alert_id=alert.id, assignment_version=alert.assignment_version,
        request_key=request_key, request_hash=request_hash, actor_id=actor_id,
        actor_name=actor.name, previous_admin_id=previous, target_admin_id=target_id,
        target_name=target.name, target_shift_id=shift.id, state=str(alert.state), reopened=reopened,
        comment=comment, accepted_at=moment,
    )
    session.add(row)
    session.add(AlertStep(
        id=new_id("stp"), alert_id=alert.id, step=0, channel="reassign",
        assignment_version=alert.assignment_version, target_admin_id=target_id,
        target_label=target.name, outcome="accepted",
        note="Назначение принято; доставка не подтверждена",
    ))
    await session.flush()
    return _receipt(row, alert, replayed=False)


# ───────────────────────────── Выборка ─────────────────────────────


async def list_alerts(
    session: AsyncSession,
    *,
    state: AlertState | None = None,
    only_active: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> tuple[list[Alert], int, int, int]:
    """Список алертов со счётчиками.

    Сортировка повторяет клиентскую: активные → VIP → критичность → время.
    Разница в том, что дежурный видит на телефоне, должна совпадать с тем,
    что сервер отдаёт, иначе список «прыгает» после синхронизации.
    """
    conditions: list[ColumnElement[bool]] = []
    if only_active:
        conditions.append(
            Alert.state.notin_([AlertState.RESOLVED, AlertState.EXPIRED, AlertState.ACKED])
        )
    elif state is not None:
        conditions.append(Alert.state == state)

    stmt = (
        select(Alert)
        .join(Project, Alert.project_id == Project.id)
        .options(
            selectinload(Alert.project),
            selectinload(Alert.host),
            selectinload(Alert.check),
            selectinload(Alert.acked_by),
        )
    )
    if conditions:
        stmt = stmt.where(*conditions)

    # Порядок — как на экране дежурного в клиенте: активные → VIP →
    # критичность → время. Если сервер отдаёт иначе, список «прыгает»
    # после каждой синхронизации.
    stmt = stmt.order_by(
        case(
            (
                Alert.state.in_([AlertState.TRIGGERED, AlertState.NOTIFYING, AlertState.ESCALATED]),
                0,
            ),
            else_=1,
        ),
        case((Project.is_vip.is_(True), 0), else_=1),
        case((Alert.severity == Severity.CRITICAL, 0), else_=1),
        Alert.last_seen_at.desc(),
    )

    result = await session.execute(
        stmt.limit(limit).offset(offset).execution_options(populate_existing=True)
    )
    alerts = list(result.scalars().unique())

    total_stmt = select(func.count()).select_from(Alert)
    for cond in conditions:
        total_stmt = total_stmt.where(cond)
    total = (await session.execute(total_stmt)).scalar_one()

    active_cond = Alert.state.notin_([AlertState.RESOLVED, AlertState.EXPIRED, AlertState.ACKED])
    active_count = (
        await session.execute(select(func.count()).select_from(Alert).where(active_cond))
    ).scalar_one()
    critical_count = (
        await session.execute(
            select(func.count())
            .select_from(Alert)
            .where(active_cond, Alert.severity == Severity.CRITICAL)
        )
    ).scalar_one()

    return alerts, total, active_count, critical_count
