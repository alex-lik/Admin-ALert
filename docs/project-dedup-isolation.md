# Project-scoped event deduplication: security acceptance

Task Project Visor `task_7pupsDXhkO`, source dev
`56c6dffab666b2a63cee3b972c95dba906206616`; separate from the 1.6
schema/doc PR1. Draft for review, not a live migration or release.

## Corrected boundary

- `resolve_project` authenticates the request from `X-API-Key`.
  The immutable `Project.id` selected by that resolver is the only ownership
  boundary for ingress. The text `event.project` is still used in the
  legacy derived key if the source does not provide one; it never selects
  a project or grants access. Existing valid key strings are preserved.
- Active lookup, repeat, resolve and closed-history lookup use
  `(project_id, dedup_key)`. Two different projects may use the same
  explicit/derived key without sharing an alert or notification. An unknown
  resolved key returns a generic 404 within that project, never another
  project's alert ID. ACKED remains active for dedup (repeat updates
  occurrences and does not restart its timer). RESOLVED/EXPIRED history
  remains addressable only within the owning project.
- Project-row transaction lock on PostgreSQL before lookup/upserts; active
  alert row is locked as well. This serializes ingest in the same
  authenticated project and avoids competing host/check/alert insertion
  and lost repeat counts. SQLite uses a no-op write to acquire the DB writer
  lock; project timestamps and values are unchanged. On SQLite busy/locked
  acquisition, return 503 + Retry-After, requiring a fresh transaction, not
  retries inside a stale snapshot. This is not a claim that event delivery
  itself is exactly once: every received valid repeat still increments
  occurrences under the existing semantics.
- Active unique partial index is now
  `uq_alerts_active_project_dedup(project_id, dedup_key)`.
  History lookup also has `ix_alerts_project_dedup_history`.
  Invalid key longer than the DB column's 255 chars, whitespace-only or
  NUL is rejected with a generic 422. Firing input host/check are similarly
  bounded (200/120) and nonblank/no NUL before persistence. Valid existing
  key text is not stripped, rehashed or reinterpreted. The structural
  JSON Schema from PR1 remains distinct from these runtime DB bounds.

The change does **not** change administrator-wide dashboard access,
dispatch/provider configuration, delivery policy, worker state machine,
authentication secrets or historical alert records. It does not repair old
already-conflated records: historic data alone cannot establish the absent
project attribution. No reconstruction/deletion/automatic reassignment.

## Migration and rollback

Alembic revision `b9f7e2c41a6d` (down_revision `a7c3e91b2d40`).

- Upgrade: create new composite partial unique and history indexes **before**
  dropping old global unique index. No row changes; any conflict fails
  closed before removal of the protective index.
- Downgrade: preflight active global-key collisions. Create old unique
  index first and only then drop new indexes. If there are multiple active
  project scopes sharing a key, refuse downgrade rather than close,
  delete or merge alerts. The DB unique constraint is the final guard
  even in offline SQL mode or if a concurrent conflict appears.
- No live migration is authorized. Quiesce ingress and worker, use a
  separately approved staging snapshot, preserve backup and restore,
  rehearse migration and code/schema compatibility in both directions.
  Do not run old unscoped code with the new index. If rollback cannot
  safely restore the old global invariant, keep corrected code/schema and
  fix forward; never fabricate resolution or destroy incident history.
- Old conflated records require a separate authorized offline review, not
  a migration heuristic. Before multi-project production traffic, run
  native PostgreSQL concurrency/transaction/DDL acceptance and normal
  application regression, review actual schema and approved deployment
  plan. No provider calls or notifications in acceptance.

## Tests

From `server/` with project requirements and development dependencies:

```sh
python -m unittest discover -s tests -p test_project_dedup_sqlite_contract.py -v
pytest tests/test_project_dedup.py -q
```

The first suite deliberately uses actual in-memory SQLite, SQLAlchemy sync
Session bridged to the service's awaited SQL methods, real Alembic and
PostgreSQL dialect SQL generation. It requires no async driver or DB server.
The second exercises actual AsyncSession, independent file-SQLite
connections and a synthetic FastAPI/HTTP route; PostgreSQL cases skip by
default. For real PG acceptance, only set `ADMIN_ALERT_TEST_PG_URL` to an
explicit **disposable local** asyncpg database named `adminalert_test` or
`adminalert_test_…`. Fixture creates a random isolated schema and drops
only that schema on exit. Never point at a production or shared source DB.

## Isolated acceptance 31.12.2026

Exact source and test blobs executed using installed Python 3.12,
SQLAlchemy 2.0.43 and Alembic 1.20.1:

- Reproducible driver-free suite **4/4**: actual SQLite full existing
  initial/telegram/new migration chain; four synthetic rows preserved
  through upgrade and safe down/up; cross-project active collision refuses
  downgrade with all rows/indexes intact.
- Actual SQLAlchemy ORM scope, legacy keys, bounds, ACK/repeat/resolve,
  no foreign active/history match, unchanged project timestamp. Independent
  SQLite connections (threaded): six same-project requests produce one
  alert, occurrences=6, one host and check; two projects sharing a key
  produce two separate alert IDs and counts.
- Actual PostgreSQL dialect SQL/DDL compilation of the source-generated
  statements: authenticated-project and scoped alert `FOR UPDATE`,
  composite index predicate/order — **not execution against PostgreSQL**.
- Additional isolated ASGI probe exercised the exact authenticated project
  resolver and events route with real SQLite/ORM bridge and synthetic
  rate-limiter/notifier: separate 202 IDs, foreign resolve 404/no notifier,
  own resolve only its ID, 422 bounds and 503 Retry-After.

Read-only cloud: the exact revision bytes were loaded in memory rather than
writing a checkout. Native async drivers `aiosqlite`/`asyncpg` and a
disposable PG server were unavailable; actual async file-SQLite/PG and full
`make check` remain pending. Keep the task in Review. No live alerts,
credentials, push, telephony, migrations, deployment or merge.
