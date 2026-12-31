import assert from 'node:assert/strict';
import { test } from 'node:test';

import { createQuickActionController, isRealAlertId } from '../src/notifications/actionState.ts';
import {
  getNotificationActionSession,
  postNotificationAlertAction,
  setAccessToken,
} from '../src/api/client.ts';

const ID = 'alt_0123456789abcdef';
const OTHER = 'alt_1111111111111111';
const TIME = '2026-12-31T11:00:00Z';
const event = (stamp, action = 'ack', id = ID) => ({
  notificationId: `${id}:alert`, notificationType: 'alert',
  alertId: id, actionStamp: stamp, actionId: action,
});

function fixture() {
  const state = { enabled: true, session: 1, posts: [], cleanups: [], confirm: true };
  const controller = createQuickActionController({
    enabled: () => state.enabled,
    session: () => state.session,
    post: async (...args) => { state.posts.push(args); return state.confirm; },
  });
  const cleanup = async id => { state.cleanups.push(id); };
  return { state, controller, cleanup };
}

test('default-off, no session, resolved and diagnostic IDs do not bind', () => {
  const { state, controller } = fixture();
  state.enabled = false;
  assert.equal(controller.bind(ID, false), null);
  state.enabled = true; state.session = null;
  assert.equal(controller.bind(ID, false), null);
  state.session = 1;
  assert.equal(controller.bind(ID, true), null);
  for (const id of ['', 'alt_001', 'diag', '../alerts/abc', 'alt_0123456789ABCDEF']) {
    assert.equal(isRealAlertId(id), false);
    assert.equal(controller.bind(id, false), null);
  }
});

test('explicit ACK and fixed 15 minute Snooze clean up only their confirmed alert', async () => {
  const { state, controller, cleanup } = fixture();
  const stamp = controller.bind(ID, false);
  assert.equal(await controller.press(event(stamp), cleanup), 'confirmed');
  const other = controller.bind(OTHER, false);
  assert.equal(await controller.press(event(other, 'snooze-15', OTHER), cleanup), 'confirmed');
  assert.deepEqual(state.posts, [[ID, 'ack', 1], [OTHER, 'snooze-15', 1]]);
  assert.deepEqual(state.cleanups, [ID, OTHER]);
});

test('notification ID, type, action ID and stale stamps must match', async () => {
  const { state, controller, cleanup } = fixture();
  const stamp = controller.bind(ID, false);
  for (const change of [
    { notificationId: OTHER + ':alert' }, { notificationType: 'resolved' },
    { actionId: 'default' }, { actionId: 'snooze-999' },
    { actionStamp: 'wrong' }, { alertId: OTHER },
  ]) assert.equal(await controller.press({ ...event(stamp), ...change }, cleanup), 'ignored');
  assert.deepEqual(state.posts, []);
  assert.deepEqual(state.cleanups, []);
});

test('simultaneous foreground and headless press sends at most one request', async () => {
  let resolve;
  let sends = 0, cleaned = 0;
  const controller = createQuickActionController({
    enabled: () => true, session: () => 1,
    post: async () => { sends++; return new Promise(done => { resolve = done; }); },
  });
  const cleanup = async () => { cleaned++; };
  const stamp = controller.bind(ID, false);
  const first = controller.press(event(stamp), cleanup);
  assert.equal(await controller.press(event(stamp), cleanup), 'ignored');
  assert.equal(cleaned, 0);
  resolve(true);
  assert.equal(await first, 'confirmed');
  assert.equal(await controller.press(event(stamp), cleanup), 'ignored');
  assert.equal(sends, 1);
  assert.equal(cleaned, 1);
});

test('ambiguous response retains alert, never replays same press', async () => {
  const { state, controller, cleanup } = fixture();
  state.confirm = false;
  const stamp = controller.bind(ID, false);
  assert.equal(await controller.press(event(stamp), cleanup), 'not-confirmed');
  assert.equal(await controller.press(event(stamp), cleanup), 'ignored');
  assert.equal(state.posts.length, 1);
  assert.deepEqual(state.cleanups, []);
});

test('cold process, login rotation, replacement and resolved binding invalidate old press', async () => {
  const { state, controller, cleanup } = fixture();
  const old = controller.bind(ID, false);
  const cold = fixture();
  assert.equal(await cold.controller.press(event(old), cold.cleanup), 'ignored');
  state.session = 2;
  assert.equal(await controller.press(event(old), cleanup), 'ignored');
  const next = controller.bind(ID, false);
  const replacement = controller.bind(ID, false);
  assert.equal(await controller.press(event(next), cleanup), 'ignored');
  controller.bind(ID, true);
  assert.equal(await controller.press(event(replacement), cleanup), 'ignored');
  assert.deepEqual(state.posts, []);
});

test('auth rotation while awaiting server keeps current session notification', async () => {
  let session = 1;
  let resolve;
  const controller = createQuickActionController({
    enabled: () => true, session: () => session,
    post: async () => new Promise(done => { resolve = done; }),
  });
  const first = controller.press(event(controller.bind(ID, false)), async () => assert.fail('cleanup'));
  session = 2;
  resolve(true);
  assert.equal(await first, 'not-confirmed');
});

test('cleanup failure does not replay committed action', async () => {
  const { state, controller } = fixture();
  const stamp = controller.bind(ID, false);
  assert.equal(await controller.press(event(stamp), async () => { throw Error('fixture'); }), 'cleanup-failed');
  assert.equal(await controller.press(event(stamp), async () => assert.fail()), 'ignored');
  assert.equal(state.posts.length, 1);
});

test('binding registry is bounded and drops oldest entry', async () => {
  const { controller, cleanup } = fixture();
  const old = controller.bind(ID, false);
  for (let i = 0; i < 256; i++) controller.bind('alt_' + i.toString(16).padStart(16, '0'), false);
  assert.equal(await controller.press(event(old), cleanup), 'ignored');
});

function transport(t, reply) {
  const originalFetch = globalThis.fetch;
  const originalBase = process.env.EXPO_PUBLIC_API_URL;
  const calls = [];
  process.env.EXPO_PUBLIC_API_URL = 'https://synthetic.invalid/api/v1';
  setAccessToken('synthetic-access-token');
  globalThis.fetch = async (url, options) => {
    calls.push({ url, options });
    return typeof reply === 'function' ? reply(url, options) : Response.json(reply);
  };
  t.after(() => {
    globalThis.fetch = originalFetch;
    setAccessToken(null);
    if (originalBase === undefined) delete process.env.EXPO_PUBLIC_API_URL;
    else process.env.EXPO_PUBLIC_API_URL = originalBase;
  });
  return { calls, session: getNotificationActionSession() };
}

test('actual API client uses one authorized bounded ACK request with exact receipt', async t => {
  const { calls, session } = transport(t, { alert_id: ID, state: 'acked', acked_at: TIME });
  assert.equal(await postNotificationAlertAction(ID, 'ack', session), true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, `https://synthetic.invalid/api/v1/alerts/${ID}/ack`);
  assert.equal(calls[0].options.method, 'POST');
  assert.equal(calls[0].options.headers.Authorization, 'Bearer synthetic-access-token');
  assert.equal(calls[0].options.redirect, 'error');
  assert.ok(calls[0].options.signal instanceof AbortSignal);
  assert.equal(calls[0].options.body, '{}');
});

test('actual API client uses fixed 15 minute Snooze and checks receipt', async t => {
  const { calls, session } = transport(t, { alert_id: ID, minutes: 15, snoozed_until: TIME });
  assert.equal(await postNotificationAlertAction(ID, 'snooze-15', session), true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, `https://synthetic.invalid/api/v1/alerts/${ID}/snooze`);
  assert.deepEqual(JSON.parse(calls[0].options.body), { minutes: 15 });
});

test('wrong URL, missing auth, stale session and invalid action are not sent', async t => {
  const { calls, session } = transport(t, {});
  for (const url of [
    'http://synthetic.invalid/api/v1', 'https://user:pass@synthetic.invalid/api/v1',
    'https://synthetic.invalid/api/v1?x=1', 'https://synthetic.invalid/other',
  ]) {
    process.env.EXPO_PUBLIC_API_URL = url;
    assert.equal(await postNotificationAlertAction(ID, 'ack', session), false);
  }
  process.env.EXPO_PUBLIC_API_URL = 'https://synthetic.invalid/api/v1';
  assert.equal(await postNotificationAlertAction('alt_001', 'ack', session), false);
  assert.equal(await postNotificationAlertAction(ID, 'wrong', session), false);
  setAccessToken(null);
  assert.equal(await postNotificationAlertAction(ID, 'ack', session), false);
  assert.equal(await postNotificationAlertAction(ID, 'ack', null), false);
  setAccessToken('another-fixture');
  assert.equal(await postNotificationAlertAction(ID, 'ack', session), false);
  assert.deepEqual(calls, []);
});

test('wrong receipt, conflict, lost response or changed auth never pretend success', async t => {
  const replies = [
    () => Response.json({ alert_id: OTHER, state: 'acked', acked_at: TIME }),
    () => Response.json({ alert_id: ID, state: 'resolved', acked_at: TIME }),
    () => Response.json({ alert_id: ID, state: 'acked', acked_at: 'invalid' }),
    () => Response.json({ alert_id: ID, minutes: 30, snoozed_until: TIME }),
    () => Response.json({ detail: 'fixture conflict' }, { status: 409 }),
    () => { throw Error('synthetic network loss'); },
    () => { setAccessToken('rotated-fixture'); return Response.json({ alert_id: ID, state: 'acked', acked_at: TIME }); },
  ];
  const { calls, session } = transport(t, () => replies.shift()());
  const actions = ['ack','ack','ack','snooze-15','ack','ack','ack'];
  for (const action of actions) assert.equal(await postNotificationAlertAction(ID, action, session), false);
  assert.equal(calls.length, actions.length); // no hidden retries
});
