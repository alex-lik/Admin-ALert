# Android quick actions — 3.20 guarded draft

Visor `task_7_Iv2Tmes7`; exact server contract on owner dev
`56c6dffab666b2a63cee3b972c95dba906206616`.

## Behaviour

- Disabled by default. `EXPO_PUBLIC_ALERT_QUICK_ACTIONS=1` is an isolated
  device-test build gate, not permission to enable production. iOS/web do
  not register the Android background callback.
- The Android notification adds **Принял** and **Отложить 15 мин** for
  a real active `alt_<16 lowercase hex>` ID only when there is a current
  in-memory authenticated session. No demo/test, resolved, stale,
  invalid-route or anonymous quick actions.
- The app entry registers exactly one Notifee background callback before
  Expo Router; the foreground subscription uses the same controller.
  Local correlation is bound to the current auth generation and notification
  stamp; the registry is bounded and not persisted. It never stores a bearer
  token in notification data. Duplicate presses and lost responses cannot
  trigger an automatic replay.
- Requests use the existing authenticated API contract, exact ID, ACK or
  fixed 15-minute Snooze, HTTPS (explicit emulator-only dev exception),
  redirect-error mode and an 8-second abort signal. A successful response
  must confirm the same alert ID, ACK state/timestamp or exact Snooze
  minutes/timestamp, and unchanged auth session. Only then cancel that
  alert's existing local escalation timers/active notification. A failure
  or uncertain response leaves the notification/timers alone; a confirmed
  server action with local cleanup error is not replayed.
- No new dependency, data model, auth storage, server/provider change,
  demo-screen mutation or real notification was introduced.

Official references:
[Expo SDK 57](https://docs.expo.dev/versions/v57.0.0/),
[Expo Router custom entry](https://docs.expo.dev/router/installation/),
[Notifee events](https://notifee.app/react-native/docs/events/),
[Android interaction](https://notifee.app/react-native/docs/android/interaction/).

## Offline and native acceptance

```bash
cd client
node --experimental-transform-types --test tests/notification-actions.test.mjs
```

The test suite exercises the actual pure action controller and actual
API-client function with a mock `fetch`, synthetic alert IDs, no native
module/device or real endpoint. It tests duplicate foreground/background
press, stale/account-switched/cold context, local cleanup failure, rejected
HTTP/URL, wrong receipt, bounded registry, and exact POST contract.

**Not a completed killed-process feature.** The current client stores
access tokens in module memory. A cold headless JS context has neither
the authenticated session nor the local correlation binding, so a press
cannot silently change the server or dismiss an unconfirmed alert. Open
the app, authenticate and verify the alert. Secure session storage and
durable verified action identity (task 3.3), login/account revocation,
and actual device-level native callbacks must be reviewed before full
background acceptance. Do not put a token or persistent unscoped
action capability in a notification payload.

Before enabling in a non-isolated build, explicitly test Android
unlocked/locked screen policy and require an approved action-authentication
model (do not rely on notification visibility as authentication); retained
process and killed process; login/logout/account switch; network loss
after commit; 401/409/redirect/timeout; simultaneous press; resolved replay;
native cancellation, timer reappearance after Snooze, and server lifecycle
PR6/PR8 integration. Verify request redirect/abort behavior on the actual
React Native runtime. Test foreground and background with a synthetic
dedicated backend and no production FCM/APNs/AMI. A native build/typecheck,
device tests and secure storage integration remain **Review**. Rollback:
leave this draft unmerged or keep the flag absent; no runtime deployment.
