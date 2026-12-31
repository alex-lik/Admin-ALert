# Source adapters v1 — offline candidate (1.5)

Visor `task_hk039Rhbpf` (1.5); related provider integration
`task_v-khJv6-xJ` (4.10) stays separate. The child draft is based on
event-contract PR1 `209d3161611dc35b60ccbbb890be23bb014d1aff`
(owner dev `56c6dffab666b2a63cee3b972c95dba906206616`).
No change to [existing canonical v1 contract](events.md), route,
schema, database or notification transport.

## Boundary

`app.services.event_adapters` is a pure Python source-side normalizer:
trusted operator selects project + independently stable source-instance
ID; the raw source body cannot choose its authorization or override
project. Its JSON stdin input produces a JSON **array** of fully
validated canonical `IncomingEvent` objects (one per alert). The
existing POST /api/v1/events accepts one object, not the array.
A future authenticated transport splits and submits elements with
its own retry/idempotency policy; this utility **never sends HTTP**,
receives no credentials and creates no incoming HTTP endpoint,
no alert, call, push, database row or provider configuration.

Use nonsecret machine identifiers (ASCII letters/numbers, dot, underscore,
colon and hyphen) 96 chars for project/instance, 200 host, 120 check.
Source IDs are validated rather than guessed. Arbitrary provider text,
full labels, annotations, timestamps without zones, messages, URLs,
credentials and runbook links are not propagated. Output summary is
generated from the source/check/status and two fixed labels; operators
must ensure allowed identifier fields themselves are nonsecret.
This is data minimization, not arbitrary PII detection.
No outbound authority follows from an output event.

JSON is UTF-8 (256 KiB limit), duplicate keys, nonfinite numbers,
invalid structure and unknown states fail closed; 1–100 alerts per
complete Alertmanager batch. Exit 2 and coarse error code (no raw input),
empty stdout when any item fails. Exit 0 means normalization only;
not accepted HTTP, acknowledgment or actual delivery.

## Supported inputs

The supported subsets are based on the provider's own documentation/source
checked on 31 December 2026, not a promise to support all versions.

* **Alertmanager** standard webhook v4: per-alert status and fingerprint,
  stable `labels.instance`, `labels.alertname`, explicit warning/critical.
  Group status is not substituted for individual status. Require
  truncatedAlerts=0; reject mixed duplicate fingerprints, unsupported
  states or incomplete groups. Optional selected start/end RFC3339 with
  timezone normalized UTC. Other annotation/URL fields ignored.
  [Primary webhook configuration](https://prometheus.io/docs/alerting/latest/configuration/#webhook_config).
* **Uptime Kuma** default JSON webhook body (not GET, form-data or
  custom Liquid body), explicit heartbeat 0 DOWN / 1 UP and monitor.id.
  Require configured `--kuma-severity warning|critical`; do not guess
  severity from free text. Pending/maintenance/test/certificate-only
  events and missing monitor/heartbeat are rejected. Source time is
  omitted because provider may present timezone-less local strings.
  [Webhook provider](https://github.com/louislam/uptime-kuma/blob/master/server/notification-providers/webhook.js),
  [status constants](https://github.com/louislam/uptime-kuma/blob/master/src/util.ts),
  [monitor ID model](https://github.com/louislam/uptime-kuma/blob/master/server/model/monitor.js).
* **Zabbix** supports configured media-type parameters/scripts rather than
  one uniform inbound payload. Explicit `zabbix-event-v1` local envelope:
  positive numeric host_id, trigger_id and **original** problem_event_id
  (same for problem/recovery), status problem/resolved, warning/critical
  chosen by operator, optional timezone-bearing occurred_at.
  Do not infer from ambiguous event value, localized message, or send a
  new recovery event ID as the problem ID. Verify macros and mapping
  against the installed source version before integration.
  [Official Zabbix custom webhooks](https://www.zabbix.com/documentation/current/en/manual/config/notifications/media/webhook).
* **cron/curl** uses explicit local `cron-event-v1` envelope:
  host, check, status firing/resolved, severity warning/critical,
  optional zone-bearing occurred_at. Existing callers which already use
  canonical event v1 keep their existing contract; no conversion needed.

Identity is a deterministic SHA-256 of a length-unambiguous JSON
array containing operator project, source, source instance, and stable
source identity. Output `adapter-v1:<64 hex>` stays inside DB 255 limit.
Alertmanager fingerprint, Kuma monitor ID, Zabbix original problem ID
with host/trigger and cron host/check are respectively used. Each
new firing after resolution is handled by existing canonical server
rules. Do not switch an active source from its existing keys to these
new adapter keys without source inventory and incident migration/close
plan. Project-scoped server dedup PR2 and resolved replay suppression
PR8 remain release prerequisites, not replaced by this client hashing.
A delayed old recovery may be indistinguishable from a new incident
with the same fingerprint/monitor/check in sources lacking a generation
ID; do not promise exactly-once, transport dedupe or state ordering.

## Local example (no provider calls)

From server/ with installed Python dependencies; all strings below
are synthetic and no output is sent:

```sh
printf '%s\n' '{"format":"cron-event-v1","host":"fixture-host","check":"backup_age","status":"firing","severity":"warning"}' |
  python -m app.services.event_adapters --source cron --project fixture-project --source-instance fixture-cron
```

Equivalent recovery changes only status to resolved. For a Kuma
fixture feed a JSON object with heartbeat.status=0/1 and monitor.id=7
plus explicit severity switch. For Alertmanager pass the bounded v4
alerts array, not the group-level event. For Zabbix custom media script,
produce the explicitly documented envelope; select documented original
problem identity in both lifecycle messages. Synthetic paired fixtures
are in [test_event_adapters.py](../../server/tests/test_event_adapters.py).
Do not pipe this output into a production webhook.

## Evidence / next stage

```sh
cd server
python -m unittest discover -s tests -p test_event_adapters.py -v
python -m unittest discover -s tests -p test_event_contract.py -v
```

Actual offline 21/21 tests passed using Python 3.12.16/Pydantic and
JSON Schema Draft 2020-12: 14 new adapter cases and all 7 exact prior
canonical contract tests. Tests cover four paired sources, mixed group,
stable namespace keys, original problem identity, bounded/error
rejections, raw marker exclusion, timezone handling, exact canonical
model+schema and CLI atomic stdout. AST parses, no external traffic.
The read-only executor used exact hosted modules in memory (no ORM or
provider, no file or credential writes). No full lint/mypy/make check,
actual source version/authenticated staging payload, transport retries,
server PR2/8 release or external notification accepted. Review until
the separately approved 4.10 integration gate. Rollback: discard this
child draft, no runtime changes, deploy or production.
