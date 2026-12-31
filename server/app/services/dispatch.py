"""Отправка шага эскалации по каналам (план, задачи 2.16–2.18).

`escalation.py` знает, *когда* и *кому* пора пейджить. Здесь — *как*: собрать
сообщение, отправить во все активные устройства админа и честно доложить итог.

Что здесь, а что нет:
- здесь: data-only payload с приоритетом high, выбор Android-канала по профилю,
  отправка во все устройства, деактивация мёртвых токенов (план 2.19), агрегация
  итогов, уведомление «проблема устранена» (план 2.6);
- не здесь: Telegram и звонки. Они придут по той же схеме Dispatcher, но
  каналов этих пока нет — и вместо выдуманной доставки пишется `skipped` с
  объяснением.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import Admin, Alert, Device
from app.models.enums import Severity
from app.services.alerts import now
from app.services.escalation import Target
from app.services.metrics import metrics
from app.services.push import FcmClient, PushNotConfigured, PushResult, ServiceAccount
from app.services.telegram import TelegramClient

logger = logging.getLogger("admin-alert.dispatch")

SessionFactory = Callable[[], AsyncSession]


@dataclass(frozen=True)
class DeviceRef:
    """Устройство для отправки: только то, что нужно, чтобы позвать и гасить.

    Не ORM-сущность намеренно: сущность из чужой сессии, сконструированная
    вручную, — источник тихих ошибок (identity map, случайный flush). Здесь
    нужны три поля и ничего больше.
    """

    id: str
    token: str
    platform: str


# Профиль эскалации -> Android-канал уведомления. Идентификаторы должны
# совпадать с `ChannelId` в клиенте: сервер и приложение — две стороны одного
# имени, и опечатка здесь даст уведомление в канале по умолчанию.
PROFILE_CHANNELS = {
    "warning": "warning",
    "critical": "critical",
    "critical-vip": "critical-vip",
}
SEVERITY_CHANNELS = {
    Severity.WARNING: "warning",
    Severity.CRITICAL: "critical",
}


class PushDispatcher:
    """Отправщик по каналам: push в FCM и сообщения в Telegram.

    Название осталось от первой версии, когда был только push. Каналы не
    выбираются в диспетчере — их выбирает профиль эскалации, а диспетчер
    разводит их по транспортам.
    """

    def __init__(
        self,
        session_factory: SessionFactory,
        fcm: FcmClient | None,
        *,
        telegram: TelegramClient | None = None,
        apns_critical: bool = False,
    ) -> None:
        self._session_factory = session_factory
        self._fcm = fcm
        self._telegram = telegram
        self._apns_critical = apns_critical

    @property
    def configured(self) -> bool:
        return self._fcm is not None

    @property
    def session_factory(self) -> SessionFactory:
        return self._session_factory

    @property
    def telegram_client(self) -> TelegramClient | None:
        return self._telegram

    async def aclose(self) -> None:
        """Закрыть HTTP-соединения, если отправщики их открыли."""
        if self._fcm is not None:
            await self._fcm.aclose()
        if self._telegram is not None:
            await self._telegram.aclose()

    async def send(
        self, channel: str, alert: Alert, target: Target, *, step: int = 0
    ) -> tuple[str, str | None]:
        """Отправить шаг эскалации. Возвращает (outcome, note) — того вида, что ждёт аудит.

        `step` — номер выполняемого шага. В `alert.current_step` в этот момент
        ещё предыдущий: он обновится после отправки, на случай если отправка
        сорвётся. Поэтому номер шага передаётся явно — иначе в сообщении
        дежурный увидел бы «шаг 1» вместо «шаг 2».
        """
        if channel == "telegram":
            return await self._send_telegram(alert, target, step)
        if channel != "push":
            return ("skipped", f"канал {channel}: отправка ещё не подключена")

        if self._fcm is None:
            # Не «delivered» и не молчание: в аудите должно быть видно, что
            # уведомление не ушло из-за отсутствия ключей Firebase (задача 1.7).
            return ("skipped", "FCM не настроен: нет ключей сервисного аккаунта")

        if target.admin_id is None:
            return ("skipped", "адресат не определён: пейджить некому")

        devices = await self._devices_of(target.admin_id)
        if not devices:
            return ("failed", "у адресата нет активных устройств")

        # Текст собираем из перечитанного алерта, а не из того, что принёс
        # вызывающий: связи у чужого объекта могут быть не прогружены.
        fresh = await self.load_for_notify(alert.id) or alert
        data = build_alert_payload(fresh, channel)
        results = await self._fan_out(devices, fresh, data)

        return await self._finish(results, target.label)

    async def _send_telegram(
        self, alert: Alert, target: Target, step: int
    ) -> tuple[str, str | None]:
        """Шаг эскалации через Telegram (задача 4.8).

        Канал дублирующий: он ценен там, где push не дошёл. Поэтому его
        отсутствие — это `skipped`, а не провал шага: если у дежурного не
        привязан чат, эскалация должна идти дальше по расписанию, а не
        спотыкаться об отсутствие резервного канала.
        """
        if self._telegram is None or not self._telegram.configured:
            return ("skipped", "Telegram не настроен: нет токена бота")

        if target.admin_id is None:
            return ("skipped", "адресат не определён: писать некому")

        chat_id = await self._chat_of(target.admin_id)
        if chat_id is None:
            return ("skipped", f"{target.label}: Telegram-чат не привязан")

        fresh = await self.load_for_notify(alert.id) or alert
        result = await self._telegram.send_alert(
            chat_id,
            title=fresh.summary,
            body=_subtitle(fresh),
            alert_id=fresh.id,
            step=step or fresh.current_step,
            occurrences=fresh.occurrences,
        )

        if result.outcome == "delivered":
            return ("delivered", f"{target.label}: сообщение в Telegram")
        return (result.outcome, result.note or f"{target.label}: Telegram не принял сообщение")

    async def _chat_of(self, admin_id: str) -> str | None:
        """Telegram-чат админа или None, если не привязан."""
        async with self._session_factory() as session:
            return (
                await session.execute(select(Admin.telegram_chat_id).where(Admin.id == admin_id))
            ).scalar_one_or_none()

    async def send_resolved(self, alert: Alert, target: Target) -> tuple[str, str | None]:
        """Отправить «проблема устранена» одному адресату (план, задача 2.6)."""
        if self._fcm is None or target.admin_id is None:
            return ("skipped", "уведомление о resolved не настроено")

        devices = await self._devices_of(target.admin_id)
        if not devices:
            return ("skipped", f"у {target.label} нет активных устройств")

        data = build_alert_payload(alert, "push", resolved=True)
        results = await self._fan_out(devices, alert, data)

        return await self._finish(results, target.label, prefix="устранено")

    async def _fan_out(
        self, devices: list[DeviceRef], alert: Alert, data: dict[str, str]
    ) -> list[tuple[DeviceRef, PushResult]]:
        """Отправить одно и то же во все устройства адресата.

        Устройств у админа несколько (телефон, планшет, запасной). Отправляем во
        все: дежурный может быть не у того аппарата, который под рукой.
        """
        assert self._fcm is not None  # проверка вызывающего: send() уже отсеял
        results: list[tuple[DeviceRef, PushResult]] = []

        for device in devices:
            # iOS получает системный баннер вместе с данными, Android — только
            # данные и строит уведомление сам, в нужном канале (план 2.17).
            apns_alert = (
                {"title": "Проблема устранена", "body": _subtitle(alert)}
                if device.platform == "ios"
                else None
            )
            try:
                result = await self._fcm.send_data(
                    device.token, data, collapse_key=alert.dedup_key,
                    apns_alert=apns_alert, apns_critical=self._apns_critical,
                )
            except Exception:  # noqa: BLE001 — one broken adapter/device must not stop other devices
                result = PushResult("unknown", "FCM: результат отправки неизвестен")
            results.append((device, result))
        return results

    async def load_for_notify(self, alert_id: str) -> Alert | None:
        """Перечитать алерт со связями для сборки текста уведомления.

        Отдельная сессия и `populate_existing`: вызывающий мог прийти с объектом,
        у которого связи не загружены, а ленивая загрузка на AsyncSession падает
        с MissingGreenlet ровно в момент отправки — то есть в самый неподходящий
        момент, когда алерт уже горит.
        """
        from sqlalchemy.orm import selectinload

        async with self._session_factory() as session:
            return (
                await session.execute(
                    select(Alert)
                    .where(Alert.id == alert_id)
                    .options(
                        selectinload(Alert.project),
                        selectinload(Alert.host),
                        selectinload(Alert.check),
                    )
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()

    async def _devices_of(self, admin_id: str) -> list[DeviceRef]:
        """Активные устройства админа.

        Проекционный запрос, а не сущности: из устройства нужны токен, платформа
        и id для деактивации, а тянуть в память всю строку на каждом шаге
        эскалации незачем.
        """
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(Device.id, Device.token, Device.platform).where(
                        Device.admin_id == admin_id, Device.is_active.is_(True)
                    )
                )
            ).all()
        return [DeviceRef(id=r.id, token=r.token, platform=r.platform) for r in rows]

    async def _finish(
        self,
        results: list[tuple[DeviceRef, PushResult]],
        target_label: str,
        *,
        prefix: str = "принято FCM",
    ) -> tuple[str, str | None]:
        """Отключить мёртвые токены и свести отправки в один вердикт шага."""
        dead = [device for device, res in results if res.token_invalid and res.outcome == "invalid_token"]
        deactivated: int | None = 0
        cleanup_failed = False
        if dead:
            try:
                deactivated = await self._deactivate(dead)
            except Exception:  # noqa: BLE001 — accepted sends must not be replayed because cleanup failed
                logger.warning("FCM invalid-token cleanup not confirmed")
                metrics.increment("adminalert_push_cleanup_failed_total")
                deactivated = None
                cleanup_failed = True
        outcome, note = _aggregate(results, target_label, prefix=prefix, deactivated=deactivated)
        if cleanup_failed:
            note = (note + "; " if note else "") + "отключение токенов не подтверждено"
        return outcome, note

    async def _deactivate(self, devices: list[DeviceRef]) -> int | None:
        """Only the exact rejected token/device pair; never disable a replacement token."""
        async with self._session_factory() as session:
            result = await session.execute(
                update(Device).where(
                    tuple_(Device.id, Device.token).in_([(d.id, d.token) for d in devices]),
                    Device.is_active.is_(True),
                ).values(is_active=False)
            )
            changed = getattr(result, "rowcount", -1)
            await session.commit()
        return changed if isinstance(changed, int) and changed >= 0 else None


async def notify_resolved(dispatcher: PushDispatcher, alert_id: str) -> str:
    """Уведомить дежурных, что проблема устранена (план, задача 2.6).

    Отдельный сигнал: без него дежурный, который проснулся ночью, не узнает, что
    можно спать. Адресат шага тут уже неважен — алерт закрыт, сообщаем всем
    активным.

    Принимает id, а не объект: у вызывающего (HTTP-маршрут) сессия закрывается
    сразу после ответа, а связи у его алерта могли не прогрузиться. Перечитываем
    сами, со связями.

    Никогда не бросает. Ошибка отправки не должна превращать успешный resolve в
    500: проблема решена независимо от того, дошло ли уведомление.
    """
    if not dispatcher.configured:
        return "skipped"

    alert = await dispatcher.load_for_notify(alert_id)
    if alert is None:
        return "skipped"

    async with dispatcher.session_factory() as session:
        admins = list(
            (await session.execute(select(Admin).where(Admin.is_active.is_(True)))).scalars()
        )

    outcome = "skipped"
    notes: list[str] = []
    for admin in admins:
        try:
            result, note = await dispatcher.send_resolved(alert, Target(admin.id, admin.name))
        except Exception:  # noqa: BLE001 — уведомление не важнее самого факта resolve
            logger.warning("resolved notification result unknown")
            outcome = _worse(outcome, "unknown")
            continue
        outcome = _worse(outcome, result)
        if note:
            notes.append(note)

    logger.info("resolved %s: %s", alert_id, "; ".join(notes) or "без уведомлений")
    return outcome


def build_alert_payload(alert: Alert, channel: str, *, resolved: bool = False) -> dict[str, str]:
    """Собрать data-сообщение. FCM требует, чтобы все значения были строками.

    Поля подобраны под то, что умеет клиент: `channel` выбирает Android-канал,
    `alert_id` открывает карточку, `state` нужен локальной эскалации.
    """
    return {
        "type": "resolved" if resolved else "alert",
        "alert_id": alert.id,
        "channel": notification_channel(alert),
        "step_channel": channel,
        "project": alert.project.name if alert.project else "",
        "project_id": alert.project_id,
        "host": alert.host.name if alert.host else "",
        "check": alert.check.key if alert.check else "",
        "severity": str(alert.severity),
        "state": str(alert.state),
        "summary": alert.summary,
        "detail": _subtitle(alert),
        "dedup_key": alert.dedup_key,
        "occurrences": str(alert.occurrences),
        "sent_at": now().isoformat(),
    }


def notification_channel(alert: Alert) -> str:
    """Android-канал уведомления для алерта.

    Порядок: профиль (он кодирует агрессивность эскалации), потом severity.
    Неизвестный профиль не должен молча уводить алерт в канал `warning`, поэтому
    запасной вариант — канал по критичности, а не по умолчанию.
    """
    channel = PROFILE_CHANNELS.get(alert.profile_id)
    if channel:
        return channel
    return SEVERITY_CHANNELS.get(Severity(alert.severity), "critical")


def _subtitle(alert: Alert) -> str:
    project = alert.project.name if alert.project else "?"
    host = alert.host.name if alert.host else "?"
    return f"{project} · {host}"


def _aggregate(
    results: list[tuple[DeviceRef, PushResult]], target_label: str, *, prefix: str,
    deactivated: int | None = None,
) -> tuple[str, str | None]:
    """Provider acceptance, explicit failure and unknown are different outcomes."""
    total = len(results)
    accepted = sum(res.outcome == "delivered" for _, res in results)
    unknown = sum(res.outcome == "unknown" for _, res in results)
    invalid = sum(res.token_invalid and res.outcome == "invalid_token" for _, res in results)
    notes: list[str] = []
    if accepted:
        notes.append(f"{prefix} на {accepted} устройств" if accepted == total
                     else f"{prefix} {accepted} из {total} устройств")
    if unknown:
        notes.append(f"{unknown} результатов неизвестны")
    if invalid:
        notes.append(f"{invalid} устройств с мёртвым токеном")
        if deactivated is not None:
            notes.append(f"отключено {deactivated} совпавших токенов")
    if not notes:
        notes.append("нет подтверждённых отправок" if total else "нет активных устройств")
    # A known accept remains accepted even if another device is ambiguous.
    # No raw provider result/body/exception or token included in the note.
    outcome = "delivered" if accepted else "unknown" if unknown else "failed"
    return outcome, f"{target_label}: {'; '.join(notes)}"


def _worse(left: str, right: str) -> str:
    """Правило приоритета итогов: неудача важнее успеха."""
    order = {"skipped": 0, "delivered": 1, "failed": 2, "unknown": 3}
    return right if order.get(right, 0) > order.get(left, 0) else left


def make_dispatcher(settings: object) -> PushDispatcher:
    """Собрать отправщик из настроек.

    Отсутствие ключей не считается ошибкой: система должна работать и без них,
    просто соответствующие шаги честно пишут `skipped`.
    """
    from app.db import SessionLocal

    fcm: FcmClient | None = None
    path = getattr(settings, "fcm_service_account_file", None)
    if path:
        try:
            account = ServiceAccount.from_file(path, getattr(settings, "fcm_project_id", None))
            fcm = FcmClient(account)
        except (OSError, ValueError, KeyError, PushNotConfigured) as exc:
            # Неправильные ключи — ошибка конфигурации, а не повод молчать:
            # воркер продолжит работать и писать skipped с этим объяснением.
            logger.error("FCM не настроен (%s): %s", path, exc)

    return PushDispatcher(
        SessionLocal,
        fcm,
        telegram=TelegramClient(getattr(settings, "telegram_bot_token", None)),
        apns_critical=bool(getattr(settings, "apns_critical_alerts", False)),
    )
