import assert from 'node:assert/strict';
import { test } from 'node:test';
import { emptySnapshot, openStep, permissionSteps, readSnapshot } from '../src/notifications/permissionSetup.ts';

const channels = [
  { blocked: false, highImportance: true, bypassDnd: true },
  { blocked: false, highImportance: true, bypassDnd: true },
];
const states = (snapshot) => Object.fromEntries(permissionSteps(snapshot).map(({ id, state }) => [id, state]));
function fake(apiLevel = 34, android = true) {
  const calls = [];
  const action = (name) => async () => { calls.push(name); };
  const ports = {
    android, apiLevel,
    readNotificationSettings: async () => { calls.push('readNotification'); return { notifications: 'yes', exactAlarm: 'yes' }; },
    readBatteryOptimization: async () => { calls.push('readBattery'); return 'no'; },
    readCriticalChannels: async () => { calls.push('readChannels'); return channels; },
    requestNotifications: action('requestNotification'),
    openNotificationSettings: action('notificationSettings'),
    openDndSettings: action('dndSettings'),
    openSystemSettings: action('systemSettings'),
    openBatterySettings: action('batterySettings'),
    openAlarmSettings: action('alarmSettings'),
    openAppSettings: action('appSettings'),
  };
  return { calls, ports };
}

test('five ordered steps; DND and full-screen never marked granted by channel flags', async () => {
  const { ports } = fake();
  const snapshot = await readSnapshot(ports);
  assert.deepEqual(permissionSteps(snapshot).map(({ id }) => id), ['notifications', 'dnd', 'fullScreen', 'battery', 'exactAlarm']);
  assert.deepEqual(states(snapshot), { notifications: 'granted', dnd: 'manual', fullScreen: 'manual', battery: 'granted', exactAlarm: 'granted' });
});

test('missing facts are never green; malformed/partial channels stay unknown', () => {
  const snapshot = emptySnapshot(true, 34);
  assert.deepEqual(states(snapshot), { notifications: 'unknown', dnd: 'unknown', fullScreen: 'manual', battery: 'unknown', exactAlarm: 'unknown' });
  assert.equal(states({ ...snapshot, channels: [channels[0], null] }).dnd, 'unknown');
  assert.equal(states({ ...snapshot, channels: [channels[0]] }).dnd, 'unknown');
  assert.equal(states({ ...snapshot, channels: [{ ...channels[0], bypassDnd: undefined }, channels[1]] }).dnd, 'unknown');
});

test('blocked/low importance/no bypass critical or VIP channel flags need attention', () => {
  const snapshot = emptySnapshot(true, 34);
  for (const change of [{ blocked: true }, { highImportance: false }, { bypassDnd: false }]) {
    for (const i of [0, 1]) {
      const values = channels.map((item, j) => i === j ? { ...item, ...change } : item);
      assert.equal(states({ ...snapshot, channels: values }).dnd, 'attention');
    }
  }
});

test('observed notification/exact-alarm denial and battery optimization require attention', () => {
  const snapshot = { ...emptySnapshot(true, 34), notifications: 'no', batteryOptimized: 'yes', exactAlarm: 'no' };
  assert.equal(states(snapshot).notifications, 'attention');
  assert.equal(states(snapshot).battery, 'attention');
  assert.equal(states(snapshot).exactAlarm, 'attention');
});

test('pre-Android 12 and 14 separate settings are not required; no calls', async () => {
  const { ports, calls } = fake(30);
  const snapshot = await readSnapshot(ports);
  calls.length = 0;
  assert.equal(states(snapshot).exactAlarm, 'notRequired');
  assert.equal(states(snapshot).fullScreen, 'notRequired');
  assert.equal(await openStep('exactAlarm', snapshot, ports), 'notRequired');
  assert.equal(await openStep('fullScreen', snapshot, ports), 'notRequired');
  assert.deepEqual(calls, []);
});

test('pre-channel Android and non-Android never read unsupported APIs', async () => {
  const old = fake(25);
  assert.equal(states(await readSnapshot(old.ports)).dnd, 'manual');
  assert(!old.calls.includes('readChannels'));
  const other = fake(null, false);
  const snapshot = await readSnapshot(other.ports);
  assert.deepEqual(permissionSteps(snapshot), []);
  assert.equal(await openStep('notifications', snapshot, other.ports), 'notRequired');
  assert.deepEqual(other.calls, []);
});

test('independent native probe failures remain unknown without discarding other evidence', async () => {
  const { ports } = fake();
  ports.readNotificationSettings = async () => { throw new Error('native failure'); };
  const snapshot = await readSnapshot(ports);
  assert.equal(states(snapshot).notifications, 'unknown');
  assert.equal(states(snapshot).exactAlarm, 'unknown');
  assert.equal(states(snapshot).battery, 'granted');
  assert.equal(states(snapshot).dnd, 'manual');
  ports.readBatteryOptimization = async () => { throw new Error('battery failure'); };
  ports.readCriticalChannels = async () => { throw new Error('channels failure'); };
  assert.deepEqual(states(await readSnapshot(ports)), states(emptySnapshot(true, 34)));
});

test('notification request on Android 13+, explicit secondary settings, no other action', async () => {
  const { ports, calls } = fake(33);
  const snapshot = { ...emptySnapshot(true, 33), notifications: 'no' };
  assert.equal(await openStep('notifications', snapshot, ports), 'requested');
  assert.deepEqual(calls, ['requestNotification']);
  assert.equal(states(snapshot).notifications, 'attention');
  assert.equal(await openStep('notifications', snapshot, ports, 'settings'), 'opened');
  assert.deepEqual(calls, ['requestNotification', 'notificationSettings']);
  assert.equal(await openStep('notifications', { ...snapshot, notifications: 'yes' }, ports), 'opened');
  assert.deepEqual(calls, ['requestNotification', 'notificationSettings', 'notificationSettings']);
});

test('Android 12 notification action goes to settings without runtime request', async () => {
  const { ports, calls } = fake(32);
  assert.equal(await openStep('notifications', emptySnapshot(true, 32), ports), 'opened');
  assert.deepEqual(calls, ['notificationSettings']);
});

test('special access routes are explicit and no action is treated as grant', async () => {
  const { ports, calls } = fake();
  const snapshot = emptySnapshot(true, 34);
  for (const id of ['dnd', 'fullScreen', 'battery', 'exactAlarm']) {
    assert.equal(await openStep(id, snapshot, ports), 'opened');
  }
  assert.deepEqual(calls, ['dndSettings', 'systemSettings', 'batterySettings', 'alarmSettings']);
  assert.deepEqual(states(snapshot), states(emptySnapshot(true, 34)));
});

test('unavailable system screen falls back once, then unavailable; no invented grant', async () => {
  const { ports, calls } = fake();
  const snapshot = emptySnapshot(true, 34);
  ports.openDndSettings = async () => { calls.push('dndFailed'); throw new Error('unsupported OEM'); };
  assert.equal(await openStep('dnd', snapshot, ports), 'fallback');
  assert.deepEqual(calls, ['dndFailed', 'appSettings']);
  ports.openAppSettings = async () => { calls.push('appFailed'); throw new Error('unsupported settings'); };
  assert.equal(await openStep('dnd', snapshot, ports), 'unavailable');
  assert.deepEqual(calls, ['dndFailed', 'appSettings', 'dndFailed', 'appFailed']);
  assert.equal(states(snapshot).dnd, 'unknown');
});

test('unknown API and stale platform/version cannot launch unsupported access', async () => {
  const { ports, calls } = fake(null);
  assert.equal(await openStep('exactAlarm', emptySnapshot(true, null), ports), 'unavailable');
  assert.equal(await openStep('exactAlarm', emptySnapshot(true, 34), ports), 'notRequired');
  assert.equal(await openStep('notifications', emptySnapshot(false, null), ports), 'notRequired');
  assert.deepEqual(calls, []);
});

test('returning from settings uses fresh observations; denial/revocation remains visible', async () => {
  const { ports } = fake();
  let settings = { notifications: 'no', exactAlarm: 'no' }, battery = 'yes';
  ports.readNotificationSettings = async () => settings;
  ports.readBatteryOptimization = async () => battery;
  const before = await readSnapshot(ports);
  await openStep('exactAlarm', before, ports);
  assert.equal(states(before).exactAlarm, 'attention');
  settings = { notifications: 'yes', exactAlarm: 'yes' };
  battery = 'no';
  const after = await readSnapshot(ports);
  assert.equal(states(after).notifications, 'granted');
  assert.equal(states(after).exactAlarm, 'granted');
  assert.equal(states(after).battery, 'granted');
  settings = { notifications: 'no', exactAlarm: 'no' };
  assert.equal(states(await readSnapshot(ports)).exactAlarm, 'attention');
});
