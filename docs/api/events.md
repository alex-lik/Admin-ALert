# Входящие события: контракт v1

Этот документ закрывает **только формат** задачи Project Visor 1.6
(`task_npp_fyYLqv`). Нормализация исходных webhook Alertmanager, Uptime Kuma,
Zabbix и других источников в отдельные адаптеры (4.10) остаётся отдельной
задачей. Не отправляйте эти примеры в рабочий endpoint: это синтетические
данные для локальной проверки, не инструкции к запуску уведомлений.

## Источник истины и формат

Метод: `POST /api/v1/events`, Content-Type `application/json`. API-ключ
проекта передаётся в заголовке `X-API-Key`; в примерах ключей нет.
Источником истины служит модель
[`IncomingEvent`](../../server/app/schemas/events.py) (Pydantic v2),
а [JSON Schema 2020-12 v1](incoming-event.v1.schema.json) с ID
`urn:adminalert:incoming-event:v1` генерируется из неё автоматически.
JSON Schema описывает структуру входных данных, а не бизнес-возможности
или право отправлять алерт.

| Поле | Тип и обязательность | Поведение / рекомендация источнику |
|---|---|---|
| `project` | string, обязательно | Стабильное имя проекта для derived dedup key; само поле **не авторизует** проект. Проект выбирается сервером по API-ключу. |
| `host` | string, обязательно | Стабильное имя хоста/источника, не отображаемый изменчивый текст. |
| `check` | string, обязательно | Стабильный идентификатор проверки. |
| `severity` | `warning\|critical`, обязательно | Обычный warning учитывает тихие часы, critical игнорирует; реальный профиль определяется сервером и VIP/override. |
| `summary` | string, обязательно, ≤500 символов | Pydantic обрезает пробелы и отклоняет строку без содержимого; JSON Schema описывает максимальную длину, runtime проверяет непустой текст. |
| `status` | `firing\|resolved`, необязательно | По умолчанию firing. resolved использует тот же ключ инцидента; новое срабатывание после закрытия является отдельным инцидентом. |
| `runbook_url` | string или null, необязательно | Ссылка на инструкцию. Используйте проверенный HTTPS URL без токенов/персональных данных; текущая модель только проверяет строковый тип, не открывает ссылку. |
| `dedup_key` | string или null, необязательно | Источник может указать стабильный ключ. Если значение отсутствует/null/пустое, модель возвращает `project:check:host`. Не используйте изменяемый текст summary в ключе. |
| `occurred_at` | RFC3339 date-time или null, необязательно | Передавайте UTC с Z (или явное смещение). Текущий ingest ведёт время приёма на сервере; переданное время не обещает отдельной сохранённой истории. |
| `labels` | object со string values, необязательно | По умолчанию пустой dict. Не передавайте секреты или PII; текущий ingest не обещает сохранение/маршрутизацию по всем labels. |

Используйте непустые стабильные идентификаторы без управляющих символов;
для автоматически собранного ключа не помещайте двоеточия в три компонента.
Это рекомендация клиенту, не дополнительная runtime-валидация: данный PR
не меняет принимаемые значения. Полный ключ для текущего DB поля должен
умещаться в 255 символов. Pydantic может нормализовать некоторые входы
и игнорировать дополнительные поля, отсутствующие в модели. Не
рассчитывайте на их сохранение.

**Граница безопасности:** на исходном dev `56c6dff` поиск активного/исторического
алерта и уникальный частичный индекс ещё используют глобальный dedup_key.
До отдельного исправления проектной изоляции ключи у разных проектов должны
быть уникальны; это временная рекомендация, а не гарантия защиты. Не
экспонируйте мультипроектный ingest до приемки этой отдельной задачи.
Настоящий контракт авторизации и dedup регулируется
[`ingest_event`](../../server/app/services/alerts.py) и
[`Alert`](../../server/app/models/entities.py); этот PR не меняет их.

Успешный HTTP 202 означает принятие события, не отправку push, звонок
или ack дежурного. `EventAccepted` возвращает `alert_id`, `dedup_key`,
`status`, `occurrences`, `duplicate`. `resolved` без истории может
получить 404, недействительный ключ 401, невалидное тело 422, лимит 429.

## Нормализованные примеры

Каждый блок — уже нормализованное тело Admin-ALert, не исходный payload
поставщика. Полный машинный набор
[`events.examples.v1.json`](events.examples.v1.json) содержит 10
парных firing/resolved примеров, ожидаемые статусы и ключи.

### Alertmanager

```json
{
  "project": "fixture-observability",
  "host": "node-demo-01",
  "check": "high_cpu",
  "severity": "warning",
  "summary": "CPU above synthetic threshold",
  "status": "firing",
  "dedup_key": "fixture-observability:alertmanager:high_cpu:node-demo-01",
  "runbook_url": "https://runbooks.example.invalid/high-cpu",
  "occurred_at": "2026-12-01T10:00:00Z",
  "labels": {
    "source": "alertmanager",
    "alertname": "FixtureHighCPU"
  }
}
```

Парный `alertmanager-resolved` в fixture сохраняет тот же dedup_key и указывает `status=resolved`.

### Uptime Kuma

```json
{
  "project": "fixture-kuma",
  "host": "web-demo-01",
  "check": "http_probe",
  "severity": "critical",
  "summary": "Synthetic HTTP monitor down",
  "status": "firing",
  "runbook_url": "https://runbooks.example.invalid/http-probe",
  "occurred_at": "2026-12-01T10:00:00Z",
  "labels": {
    "source": "uptime-kuma",
    "monitor": "fixture-http"
  }
}
```

Парный `uptime-kuma-resolved` в fixture сохраняет тот же dedup_key и указывает `status=resolved`.

### Zabbix

```json
{
  "project": "fixture-zabbix",
  "host": "db-demo-01",
  "check": "replication_lag",
  "severity": "critical",
  "summary": "Synthetic database replication lag",
  "status": "firing",
  "dedup_key": "fixture-zabbix:zabbix:replication_lag:db-demo-01",
  "runbook_url": "https://runbooks.example.invalid/replication",
  "occurred_at": "2026-12-01T10:00:00Z",
  "labels": {
    "source": "zabbix",
    "trigger": "fixture-repl"
  }
}
```

Парный `zabbix-resolved` в fixture сохраняет тот же dedup_key и указывает `status=resolved`.

### cron / curl

```json
{
  "project": "fixture-cron",
  "host": "batch-demo-01",
  "check": "backup_age",
  "severity": "warning",
  "summary": "Synthetic backup age threshold exceeded",
  "occurred_at": "2026-12-01T10:00:00Z",
  "labels": {
    "source": "cron",
    "job": "fixture-backup"
  }
}
```

Парный `cron-resolved` в fixture сохраняет тот же dedup_key и указывает `status=resolved`.

### desktop agent

```json
{
  "project": "fixture-desktop",
  "host": "workstation-demo-01",
  "check": "disk_space",
  "severity": "critical",
  "summary": "Synthetic local disk space low",
  "status": "firing",
  "dedup_key": "fixture-desktop:desktop:disk_space:workstation-demo-01",
  "runbook_url": "https://runbooks.example.invalid/disk-space",
  "occurred_at": "2026-12-01T10:00:00Z",
  "labels": {
    "source": "desktop-agent",
    "volume": "fixture-data"
  }
}
```

Парный `desktop-agent-resolved` в fixture сохраняет тот же dedup_key и указывает `status=resolved`.

## Генерация и проверка дрейфа

Из `server/` с установленными server/dev dependencies:

```sh
python -m app.schemas.event_contract > ../docs/api/incoming-event.v1.schema.json
python -m app.schemas.event_contract --check ../docs/api/incoming-event.v1.schema.json
python -m unittest discover -s tests -p test_event_contract.py -v
```

`--check` только читает артефакт и завершает процесс ненулевым кодом при
расхождении. Не исправляйте вручную generated JSON. При намеренном изменении
Pydantic модели или версии генератора сначала рассмотрите изменение
схемы, совместимость источников, затем обновите schema/examples/tests.
Контракт v1 не обещает обратную совместимость любого будущего изменения:
для breaking changes требуется новый согласованный контракт.

Тесты используют `Draft202012Validator`, реальную модель Pydantic и
синтетические данные. Они не вызывают HTTP, БД, провайдеры, пуши или звонки.
Отдельная приёмка runtime/rollout и адаптеров не закрывается этим документом.

## Изолированная приёмка 31.12.2026

Генерация и 7/7 проверок с реальными Pydantic 2.13.4 и jsonschema 4.26.0
на Python 3.12.16 прошли. Все 10 документов валидируются Draft 2020-12 и
точной моделью, пять пар имеют стабильный ключ, пять JSON-блоков Markdown
совпадают с машинными fixture. Проверены отказы общих невалидных типов
и особый runtime-validator пустого summary, default/fallback, точное
совпадение генерируемого UTF-8 текста и отказ при дрейфе. CLI --check
прочитал реальные байты из изолированного memory file descriptor.

Среда read-only: точные исходные модули исполнялись в памяти; загрузка
документов тестами была направлена на соответствующие точные bytes, без
ORM или DB. Полный make check не запускался (нет SQLAlchemy/pytest/
ruff/mypy/client deps); он остаётся отдельной обычной проверкой перед
merge. Никаких настоящих алертов, внешних вызовов, push/телефонии, БД или
деплоя. Исправлены только описания severity; существующее runtime
поведение не менялось.
