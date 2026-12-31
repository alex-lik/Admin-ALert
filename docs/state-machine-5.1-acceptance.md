# 5.1 — state machine, ACK and committed-step restart acceptance

Visor `task_SUgA2WurFI`. Base dev
`56c6dffab666b2a63cee3b972c95dba906206616`, per CONTRIBUTING.
PR2 (`0f96cdce05dedde959b0459e20a9632ae1130542`) alters project-scoped
ingestion/indexing; its exact `ack_alert` region is byte-identical to dev.
This patch changes that distinct ACK region and the state enum only;
the two draft changes still need integrated acceptance before any merge.

## Correctness findings

* `ack_alert` explicitly considered ESCALATED an active notification phase,
  but the graph did not permit ESCALATED -> ACKED, so a valid confirmation
  could fail. Permit the transition consistently.
* A serial retry of ACK by the same admin updated the original timestamp
  and wrote another audit step. An ACK by another admin silently replaced
  the first actor. Now a same-actor replay is idempotent (200, no new
  stopped operations or audit); another actor or incomplete legacy ACK
  metadata conflicts (409). The existing explicit reassign operation is
  the way to change responsibility.
* Expired and resolved alerts must be rejected before touching ACK fields
  or snooze state. The graph still has no outgoing terminal transitions.
  The original successful ACK atomically clears its next timer within
  the caller transaction; no new provider calls or schema changes.

This addresses **sequential/restarted committed state** only. It does not
claim simultaneous multi-worker ACK/dispatch or exactly-once external
delivery after a crash between provider send and DB commit.

## Test contract

```sh
cd server
pytest tests/test_state_machine.py tests/test_state_machine_restart_contract.py
# Existing full release gate:
# make check   (from repository root)
```

* All 36 pairs of the independent six-state transition matrix (allowed and
  forbidden, including both terminal states).
* Seven synthetic service scenarios against actual SQLAlchemy SQLite
  ORM and transactions: ACK before and after each of three committed
  steps; repeated same-project firing preserves cursor and timer; serial
  same-actor ACK replay, conflicting actor and original audit integrity;
  repeat resolve and a later new incident; explicit ESCALATED ACK;
  terminal no-mutation; restart in fresh sessions between committed steps
  and eventual expiry without repeating a dispatch/audit.
* The same seven scenarios are authored for native async SQLite (aiosqlite).
  A fixture dispatcher records only in-memory synthetic calls and returns
  skipped; it must never send an actual alert, SIP call, Telegram or push.

The sync bridge exercises real database/ORM through the exact production
coroutines, **not** async driver and PostgreSQL row locking. Keep full
5.1 Review until the native async lane, merged-branch compatibility,
`make check`, concurrent PostgreSQL worker/ACK and crash-between-send/commit
outbox/idempotency boundaries are tested in a disposable approved contour.
Do not infer successful delivery from a fixture skipped outcome.
There is no production deployment, provider invocation, live DB, migration
or release bump in this draft. Rollback is the isolated patch/revert.
