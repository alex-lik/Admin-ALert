# APNs active/resolved and Critical Alert eligibility

Task `task_OBPxYQQR6u`, owner dev baseline 56c6dff. Fixes two issues discovered
while drafting Apple entitlement justification (PR4, exact 36fef469).

## Delivered server contract

- Active iOS alert uses neutral, truthful “Активный инцидент”, not resolved.
  A resolved event with resolved state uses “Проблема устранена”; inconsistent,
  unknown or terminal active messages use neutral “Обновление алерта”.
- APNs banner and iOS data now contain minimal incident routing metadata plus
  neutral summary/detail, not raw project/host/check names, arbitrary free text,
  or raw dedup keys. Android data and collapse behavior unchanged. iOS client
  must open the authenticated incident view for details; native rendering and
  device acceptance remain to verify.
- Ordinary APNs sound uses interruption-level active (not an implicit
  Time Sensitive override). A Critical sound is the explicit critical
  interruption level only after selective approval. Unknown and revoked
  evidence fall back to ordinary delivery.
- Gate is flag **AND** explicit approved project+check allowlist and revision,
  active event/critical severity/active state **AND** a fresh trusted server-side
  evidence grant for the exact alert/project/check/admin/device/context.
  The grant must affirm approved incident (not test), current recipient,
  verified Apple entitlement, and verified per-device user authorization;
  missing/false/unknown/mismatched/expired/naive/excessively long grants deny.
  VIP name/severity/global config/push token/UI “settings opened” cannot
  establish Apple approval or consent. Reader errors degrade safely.
- Current Device schema and registration do not carry trusted iOS permission
  or build entitlement evidence. Therefore make_dispatcher intentionally
  supplies neither policy nor grant reader; **even legacy flag=true cannot
  emit Critical delivery from this factory**. No migration, new external
  route, implied consent or live device field is added by this slice.
  Synthetic injected positive grant in tests is not an enabled production path.

## Remaining gates before actual Critical use

A distinct approved server-owned policy source must bind project/check and
incident semantics (including exclusion of tests), verified entitlement for
the signed build, authorized current on-call recipient, exact device token
registration/identity, and the device's actual iOS criticalAlertSetting.
Store evidence expiry/revocation, require fresh read with current state, never
trust raw client booleans/labels, and design an additive migration only after
the approved data model. Invalidate on token/account/device/role change,
user revocation, policy revision, expiry; prove failure modes and no bypass
by replay. Owner/Apple approval, signed build, iOS user flow and native
provider acceptance are separate. Keep feature off until all gates pass.
Time Sensitive fallback, if wanted, requires its own user-aware policy.
The current delivery path uses a transient data envelope with minimal routing;
full authenticated details are not included in visible iOS notification text.
Already-delivered notifications and revocations between checks are not
transactionally retractable by this patch; end-to-end lifecycle remains gate.

## QA

Pure stdlib policy tests and actual dispatcher/FCM payload tests with
`httpx.MockTransport`, synthetic in-memory credential, no actual provider:
```sh
cd server
python -m unittest discover -s tests -p 'test_apns_*.py'
```

Existing native `test_push.py` has a mixed iOS/Android DB lookup regression
and ordinary/critical envelope changes. Run isolated async SQLite/PG and
the full suite before merge. Physical iOS/Focus/Silent/notification privacy
and Apple submission/approval remain outside this draft.

Rollback: review/revert isolated code; no production flag, DB or service
changes. Do not enable the old global flag in production; legacy rollback
would restore the wrong active title and overly broad critical behavior.
