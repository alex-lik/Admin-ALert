# 5.6 — durable bounded call-attempt admission (draft)

Visor `task_oyxaXA835z`. Exact owner dev `56c6dff`; stack on
[PR8](https://github.com/alex-lik/Admin-ALert/pull/8)
`af0e6dad175d4116ecec80b90a88ac997dcdd679` so the new additive
migration `d4e1f8a2c7b9` follows the project-scoped dedup migration
`b9f7e2c41a6d`. Existing project-scoped grouping is unchanged.

## Implemented narrow scope

The current dispatcher still reports the call channel as unconnected /
`skipped`; this PR does not dial or add a provider. In the existing
worker, distinct due alerts could each advance into a call step. The new
optional global attempt-admission gate stores a single anonymous
cooldown row and atomically reserves one slot with a DB-clock
SQLite/PostgreSQL UPSERT. Reservation commits in a short separate
transaction before dispatch; never refund an ambiguous reservation.

`WORKER_CALL_MIN_INTERVAL_SECONDS=0` (default) retains the existing
unconnected channel and existing worker behaviour. Positive values
1–3600 are isolated test policy only; the operator must approve the
production policy before any actual call adapter is enabled. The
conservative persisted epoch in whole database seconds includes an
extra second to avoid sub-second under-spacing. This bounds admitted
**attempts**, not the timing or outcome of actual provider calls delayed
by scheduling/network. Clock jumps, long stalls, priority/coalescing,
per-recipient limits and the durable outbox/duplicate-dispatch contract
remain separate acceptance criteria; do not claim exactly-once delivery.

If capacity is exhausted or gate storage fails, the selected alert
keeps its current step/state and is rescheduled for another attempt
(capacity uses committed retry time; storage failure uses the existing
short retry interval). No alert is dropped, merged, marked delivered
or locally ACKed. Non-call channels do not consult the gate. In the
opt-in PostgreSQL path each alert row is rechecked under a lock;
the global admission lock is never held over provider I/O. No in-memory
unlimited fallback. Metrics expose only fixed `capacity`/`storage`
reason labels, never IDs or contact details.

## Verification

From `server`:
```bash
python -m pytest tests/test_call_admission_contract.py -q
python -m pytest tests/test_call_admission_native.py -q
```

The first test suite uses actual SQLAlchemy/SQLite and an explicit
synchronous-to-async driver boundary only, no real endpoints. It
covers 120 same-window reservations and restart, independent threaded
SQLite transactions (contention fails closed), PostgreSQL SQL compile,
additive migration + constraints and rollback, and the exact worker
with 120 distinct persisted alerts through a separate synthetic gate DB:
one recorded mock attempt, 119 pending, one new attempt after cooldown,
no lost alert/step. Storage failure is deferred and non-call dispatch
is unchanged. This is not a native async-driver/shared-database test.

The native SQLite test requires `aiosqlite`. Native PostgreSQL
requires `ADMINALERT_CALL_ADMISSION_TEST_PG` pointing to a **dedicated
empty loopback** test database named `adminalert_call_admission_test_...`
and `asyncpg`, never an existing database. It refuses any existing
tables, uses two actual worker sessions plus separate admission
transactions and drops only the synthetic tables it created. No
production credentials/providers or actual SIP/AMI are used. SQLite
shared-file lock/recovery behaviour and native PostgreSQL concurrency,
actual provider grouping/limits/failure/restart, owner thresholds and
call alarm observability still require acceptance. Do not enable a real
call adapter with the gate disabled or unreviewed.

No code deployment, migration on a live DB, push, real call or
branch merge. Rollback by leaving draft unmerged. If later approved
on an isolated stage, disable all call dispatch and pacing first;
the additive migration's downgrade removes only its singleton table,
not alerts, their history or dedup state. No automatic production
migration/rollback is authorized.
