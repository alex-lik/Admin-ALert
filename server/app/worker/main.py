"""Воркер эскалации (задачи 2.7, 2.8, 2.16).

Принцип: таймеры не живут в памяти. У каждого активного алерта есть next_action_at
в БД; воркер раз в N секунд выбирает просроченные записи, выполняет шаг и
планирует следующий. Поэтому перезапуск воркера не теряет эскалацию.

Вся логика — в `app.services.escalation` (там же тесты), отправка — в
`app.services.dispatch`. Здесь только цикл.
"""

import asyncio
import logging

from app.config import get_settings

logger = logging.getLogger("admin-alert.worker")


async def poll_once() -> int:
    """Один проход: вернуть количество обработанных алертов."""
    from app.db import SessionLocal
    from app.services import escalation, oncall, quiet
    from app.services.dispatch import make_dispatcher
    from app.services.call_admission import DurableCallAdmission

    settings = get_settings()
    dispatcher = make_dispatcher(settings)
    admission = (
        DurableCallAdmission(SessionLocal, settings.worker_call_min_interval_seconds)
        if settings.worker_call_min_interval_seconds else None
    )
    try:
        async with SessionLocal() as session:
            # Расписание поддерживается наперёд: ротация материализуется на
            # месяц, и кто-то должен её продолжать. При нормальном расписании
            # здесь не создаётся ничего — только когда горизонт подходит к
            # концу.
            await oncall.ensure_horizon(session)
            return await escalation.poll_once(
                session,
                dispatcher,
                use_lock=settings.database_url.startswith("postgresql"),
                batch_size=settings.worker_batch_size,
                heartbeat_stale_seconds=settings.heartbeat_stale_seconds,
                window=quiet.window_from_settings(settings),
                call_admission=admission,
            )
    finally:
        await dispatcher.aclose()


async def run() -> None:
    settings = get_settings()
    interval = settings.worker_poll_interval_seconds
    while True:
        try:
            await poll_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — воркер не должен умирать из-за одного алерта
            logger.exception("Ошибка в проходе воркера")
        await asyncio.sleep(interval)


def main() -> None:
    asyncio.run(run())


if __name__ == "__main__":
    main()
