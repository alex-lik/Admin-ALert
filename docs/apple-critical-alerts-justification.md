# Apple Critical Alerts — request justification (task 1.10)

**Prepared 2026-12-31. DRAFT FOR OWNER REVIEW — DO NOT SUBMIT YET.**  
Scope: prepare the English justification and evidence for a possible entitlement
request. This is **not** Apple approval, a submitted request, an entitlement
configuration, or a statement that the iOS implementation is ready.

App name in the repository: **Admin-ALert**. The configured iOS bundle identifier
is `ua.top.utax.adminalert` ([client/app.json at reviewed dev commit][client]).
The operator's Apple Developer account, team ID, actual distribution type,
identity and App Store record remain to be confirmed by the owner. No fabricated
customer, incident, service-level commitment, medical or public-safety use case.

## 1. English justification — proposed form text

> Admin-ALert is being developed as an infrastructure incident-paging tool for
> authenticated, designated on-call system administrators. Its purpose is to
> alert the person responsible for responding to an actual service outage or
> similarly urgent infrastructure incident and to obtain explicit acknowledgement
> so that the escalation can stop or continue to the next designated responder.
>
> We request consideration for the Critical Alerts entitlement only for a very
> narrow, verified class of incidents where delaying human response can cause
> substantial operational disruption or risk to service availability or data
> integrity. Routine monitoring warnings, status updates, resolved incidents,
> test messages, reminders and marketing content will not use Critical Alerts.
> Acknowledgement is an incident-management action, never a requirement to grant
> notification permission or use the app. Users who decline the permission will
> retain access to normal app functionality.
>
> The intended iOS implementation will require explicit per-device authorization,
> allow revocation in system settings, limit critical delivery to authorized
> on-call recipients and narrowly allowlisted incident types, enforce duplicate
> suppression and bounded escalation, and stop further paging when the incident
> is acknowledged or resolved. Notification content will be minimal and avoid
> credentials or sensitive operational details on the Lock Screen. These safeguards
> will be tested before any production use.
>
> This is an IT operations use case; we do not claim that the application provides
> medical monitoring, emergency response, or governmental/public-safety alerts.
> We understand Apple reserves Critical Alerts for exceptional circumstances
> and that this use case may not qualify. If the entitlement is not appropriate,
> we will use ordinary or properly configured Time Sensitive notifications and
> agreed alternative on-call channels without bypassing users' settings.

### Short version, if the request field is limited

> Admin-ALert is an infrastructure incident-paging app for authenticated on-call
> administrators. We seek consideration only for rare verified outages requiring
> immediate human acknowledgement; never routine warnings, resolved events, tests
> or marketing. Planned safeguards include explicit device authorization,
> revocation, allowlisted incident types/recipients, deduplication, bounded
> escalation and stopping after acknowledgement/resolution. This is an IT
> operations use case, not medical or public-safety monitoring. If it does not
> qualify, we will use standard or Time Sensitive notifications and alternate
> agreed channels. Critical delivery remains disabled until approved and tested.

**Owner instructions:** Adapt the text to the actual form only after confirming
the concrete use case, entitlement eligibility and the implementation checklist
below. Do not turn planned safeguards into present-tense claims unless they have
actually been delivered and tested. If the application's incidents do not meet
Apple's criteria, prefer the fallback; do not invent a life-safety rationale.

## 2. Что подтверждено по коду, а что ещё нет

Source review pinned to owner development commit
[`56c6dffab666b2a63cee3b972c95dba906206616`][base]. This is repository evidence,
not a deployed iOS test.

| Проверка | Факт на reviewed commit |
|---|---|
| Назначение приложения | [README][readme] описывает алертинг и эскалацию для администраторов инфраструктуры. |
| Авторизация и дежурство | В плане и [on-call service][oncall] есть адресация по смене; не означает, что тестовый реестр дежурных или реальные договоры подтверждены. |
| Явный ACK | [alerts.py][ack] устанавливает ACK, записывает время/администратора, очищает `next_action_at` для ACKED/RESOLVED/EXPIRED. [API][ack-api] возвращает результат ACK. Это серверный механизм, не доказательство уже готовых iOS action buttons. |
| Ограниченная эскалация | [escalation.py][steps] использует `max_steps` и переход к EXPIRED; [архитектура][architecture] разделяет warning/critical/VIP. Нужны отдельные тесты конкурентного ACK и финального прекращения доставки. |
| Critical APNs | [config.py][config] задаёт `apns_critical_alerts=False`. [push.py][payload] при явном флаге формирует critical sound dictionary; [test_push.py][tests] содержит проверку флага. Реальная подпись APNs и выдача entitlement не подтверждены. |
| iOS-клиент | [app.json][client] содержит bundle ID, но не объявляет entitlement Critical Alerts. В [плане 3.x][ios-plan] его запрос, пользовательская авторизация, Time Sensitive fallback и iOS действия ещё открыты. |
| Бизнес-модель уведомлений | План 1.10 указывает операционную, не рекламную цель; конкретная будущая политика allowlist и запрет неоперационных Critical Alerts ещё должны быть оформлены и протестированы. |

### Два блокера, найденных при подготовке текста (не включать critical flag)

1. [dispatch.py:133–135, 180–221][dispatch]: active alert и resolved вызывают
   общий `_fan_out`. Для любого устройства iOS сейчас создаётся один и тот же
   заголовок «Проблема устранена» даже если входящий алерт активен.
   Это недопустимо для пейджинга: активный инцидент может выглядеть устранённым.
2. Там же `apns_critical=self._apns_critical` передаётся без проверки
   severity, типа active/resolved, eligibility или per-device authorization.
   Глобальный флаг не должен быть единственным критерием. Если его включить,
   обычные/служебные события также могут получить Critical sound.

До исправления и проверки оставить `apns_critical_alerts=False`. Не считать
названия профилей `critical` / `critical-vip` автоматически допустимыми для
Apple Critical Alerts. Эти технические исправления относятся к отправке APNs
(2.18) и клиентской авторизации (3.x); здесь они только зафиксированы как HOLD,
поскольку задача 1.10 касается текста.

## 3. Приёмка перед отправкой запроса (1.9) и включением Critical Alerts

- [ ] Владелец подтвердил Apple Developer Team, bundle ID, тип распространения
  и фактический профиль пользователей/инцидентов; не вносить в заявку выдуманные
  медицинские/общественно-опасные сценарии, объём клиентов или SLA.
- [ ] Оценить соответствие исключительной категории Apple. Обычный downtime
  серверов сам по себе не гарантирует одобрение. Если основания недостаточны,
  остановиться на fallback, без попыток обойти требования.
- [ ] Подготовить явную серверную allowlist критических событий с default-deny.
  Активный, подтверждённый, требующий немедленного ответа инцидент; конкретный
  тип/тяжесть, авторизованный адресат, актуальное on-call дежурство, разрешение
  конкретного iOS-устройства. VIP, коммерческий риск или флаг severity сами по
  себе не делают уведомление допустимым для Critical Alerts.
- [ ] Исправить APNs заголовки active/resolved. Warning, resolved, expired, test,
  marketing и неразрешённый тип всегда идут обычным способом или не отправляются,
  без critical sound. Проверить и выключенный, и включённый глобальный флаг.
- [ ] Пользователь видит объяснение до запроса Critical Alerts, вправе отказать,
  отключить и отозвать доступ; обычная функциональность не блокируется. Читается
  реальное состояние `criticalAlertSetting`, а не факт открытия настроек.
- [ ] Утверждённый entitlement в конкретном signed build, APNs credentials
  через защищённый контур; не класть сертификаты/ключи/токены в документы или git.
- [ ] Инцидентный ACK/resolve останавливает server-side повторы, исключены
  дубли, есть пределы эскалаций, quiet hours у warning, запрет массовых Critical
  при шторме и отзыв доступа при смене ответственного. Доказать на изолированном
  контуре, включая гонку ACK vs delivery (не утверждать гарантию для уже
  отправленного push, который ОС могла показать позднее).
- [ ] Минимальный текст на Lock Screen: нейтральное сообщение и ссылка на
  авторизованный экран инцидента; не передавать секреты, персональные данные,
  IP/внутренние пути и детали конфигурации в notification body. Проверить с
  включённым/выключенным previews.
- [ ] Физические iOS/TestFlight проверки с синтетическими событиями: foreground,
  background, locked, Silent, Focus, устройство offline/online, denied/revoked,
  обычное предупреждение, resolved, test, ACK, повтор/шторм, отсутствие APNs
  ключа или отозванный токен. Без реальных клиентов/инцидентов.
- [ ] Сохранить отдельное подтверждение Apple для App ID, конфигурацию релиза
  и результаты QA. До явного owner go/no-go оставить флаг отключённым.

## 4. Fallback if Apple denies or the entitlement is not justified

The ordinary notification mode remains the safe default. For genuinely
time-sensitive operational incidents, consider the Time Sensitive interruption
level only where the documented user controls and actual entitlement/capability
requirements are met, with explicit preferences. It can break through some
Focus/Summary controls; users can disable that behaviour. It is not a way to
force sound through Silent or ignored notification settings.

The server can continue bounded escalation through already authorized alternate
channels (for example Telegram and, **when implemented and confirmed**, the
on-call call provider). Do not assume the call path is working on the reviewed
commit: the dispatcher explicitly reports non-push/non-Telegram channels as
not connected ([dispatch][channels]). No provider contact or live incident
delivery is authorized by this document.

Apple approval may be denied even with correct implementation. Explain the
limitation honestly, not as a workaround or a guarantee of a wake-up service.

## 5. Official Apple references (checked 2026-12-31)

- [Critical Alerts entitlement][apple-entitlement] — special entitlement and
  official request form.
- [Critical Alerts authorization option][apple-auth] — separate authorization
  capability and behaviour through Silent/Do Not Disturb.
- [criticalAlertSetting][apple-setting] — read actual device authorization.
- [Managing notifications][apple-hig] — exceptional interruption level;
  select proportionately, protect user control, no marketing interruptions.
- [Time Sensitive interruption level][apple-ts] — user-controllable fallback,
  not equivalent to Critical Alerts.
- [App Review Guidelines][apple-guidelines] — see §4.5.4 and §5.1; notification
  permission must not be a condition for access to normal app functionality.

These sources do not guarantee entitlement approval for infrastructure paging.
The request itself is a separate owner-gated task (1.9). No request sent.

[base]: https://github.com/alex-lik/Admin-ALert/tree/56c6dffab666b2a63cee3b972c95dba906206616
[readme]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/README.md#L1-L19
[client]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/client/app.json#L10-L15
[oncall]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/app/services/oncall.py#L310-L320
[ack]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/app/services/alerts.py#L240-L305
[ack-api]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/app/api/routes/alerts.py#L126-L159
[steps]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/app/services/escalation.py#L297-L373
[architecture]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/docs/architecture.md#L68-L97
[config]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/app/config.py#L61-L64
[payload]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/app/services/push.py#L241-L264
[tests]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/tests/test_push.py#L250-L269
[ios-plan]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/docs/plan.md#L91-L97
[dispatch]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/app/services/dispatch.py#L104-L225
[channels]: https://github.com/alex-lik/Admin-ALert/blob/56c6dffab666b2a63cee3b972c95dba906206616/server/app/services/dispatch.py#L114-L122
[apple-entitlement]: https://developer.apple.com/documentation/bundleresources/entitlements/com.apple.developer.usernotifications.critical-alerts
[apple-auth]: https://developer.apple.com/documentation/usernotifications/unauthorizationoptions/criticalalert
[apple-setting]: https://developer.apple.com/documentation/usernotifications/unnotificationsettings/criticalalertsetting
[apple-hig]: https://developer.apple.com/design/human-interface-guidelines/managing-notifications
[apple-ts]: https://developer.apple.com/documentation/usernotifications/unnotificationinterruptionlevel/timesensitive
[apple-guidelines]: https://developer.apple.com/app-store/review/guidelines/
