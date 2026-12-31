# Admin-ALert 5.5 — failure scenarios (draft)

Visor task_UJmy9OLE_7. Exact base PR13 `54ba8aeeb77d787f1aacdc6cc15835ce0e272a0c`, owner dev `56c6dffab666b2a63cee3b972c95dba906206616`. No live provider/API, device, production, merge or deploy.

| Scenario | Expected behavior |
|---|---|
| Phone offline/stale heartbeat | No push attempt to an unreachable device; persist failed step and next channel due after the short interval. |
| FCM token exchange/connect failure | Failed before send; bounded generic note. No token cleanup. |
| FCM send timeout/malformed 2xx | Unknown outcome, no fake acceptance or automatic same-step retry; durable next profile step. |
| FCM explicit typed 404 UNREGISTERED | Disable only exact still-present device/token pair; generic note, no raw payload/IDs. Potentially valid token on other 404/INVALID_ARGUMENT/SENDER_ID_MISMATCH remains active pending reconciliation. |
| One device/cleanup fails | Continue fan-out and retain observed provider acceptance; cleanup failure is visible and does not roll back accepted send. |
| Telegram network/invalid success | Failed before connection or unknown after possible send; no raw provider/body/exception in application notes. |
| SIP not connected / synthetic busy, no answer, line failure | Current call transport still unavailable: skipped, not delivered. Known failure/busy/no_answer or unknown advances to next configured step; no real call. |
| Worker restart | Committed step and next timer survive new session/process; ambiguous observed send recorded and next step resumed. Crash between actual provider acceptance and DB commit still ambiguous; durable provider outbox/idempotency is separate. |

Firebase error contract: https://firebase.google.com/docs/cloud-messaging/error-codes and https://firebase.google.com/docs/cloud-messaging/manage-tokens — distinguish malformed payload from typed token revocation. Historical `delivered` for known provider acceptance remains compatibility only; assigned steps map to accepted as PR13; device receipt is not inferred.

Native async SQLite/PostgreSQL concurrency, actual device offline/Doze, real SIP/AMI and provider receipt, whole application HTTP-client/logger configuration review (including Telegram token in Bot API URLs), and commit-crash/outbox guarantees remain gates. No actual provider/config access. Rollback discard draft.
