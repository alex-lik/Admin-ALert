import assert from 'node:assert/strict';
import { test } from 'node:test';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import * as client from '../src/api/client.ts';
import * as wire from '../src/api/alertWire.ts';

// Node's TypeScript loader requires suffixes; preserve the Expo/Metro module imports.
const clientURL = new URL('../src/api/client.ts', import.meta.url).href;
const wireURL = new URL('../src/api/alertWire.ts', import.meta.url).href;
const screenCode = readFileSync(new URL('../src/api/alertScreen.ts', import.meta.url), 'utf8');
const screenJS = stripTypeScriptTypes(screenCode, { mode: 'transform' })
  .replace(/from ['"]\.\/client['"]/g, 'from ' + JSON.stringify(clientURL))
  .replace(/from ['"]\.\/alertWire['"]/g, 'from ' + JSON.stringify(wireURL));
const screen = await import('data:text/javascript;base64,' + Buffer.from(screenJS).toString('base64'));

const ID = 'alt_0123456789abcdef', OTHER = 'alt_1111111111111111';
const TIME = '2026-12-31T11:00:00Z';
const API = 'https://example.invalid/api/v1';
const brief = (overrides = {}) => ({
  id: ID, project: { id: 'prj_test', name: 'Test project', is_vip: false },
  host: { id: 'hst_test', name: 'test-host' }, check: { key: 'disk', description: null },
  severity: 'warning', state: 'notifying', summary: 'Disk full', dedup_key: 'disk-test',
  profile: 'custom', occurrences: 2, first_seen_at: TIME, last_seen_at: TIME,
  next_action_at: TIME, acked_at: null, acked_by: null, ...overrides,
});
const detail = (overrides = {}) => ({ ...brief(), detail: 'test detail', runbook_url: null,
  snoozed_until: null, escalation_history: [
    { id: 'stp_test', step: 1, channel: 'push', target: null, at: TIME, outcome: 'skipped', note: null },
    { id: 'stp_test2', step: 2, channel: 'new-channel', target: 'test', at: TIME, outcome: 'new-outcome' },
  ], ...overrides });
const roster = () => [
  { role: 'primary', admin_id: 'self', admin_name: 'Self', starts_at: new Date(Date.now()-60_000).toISOString(), ends_at: '2099-01-01T00:00:00Z' },
  { role: 'backup', admin_id: 'target-test', admin_name: 'Test backup', starts_at: new Date(Date.now()-60_000).toISOString(), ends_at: '2099-01-01T00:00:00Z' },
];
const self = { admin_id: 'self' };
const target = () => wire.decodeReassignTargets(roster(), self)[0];
const json = (value, status = 200) => new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } });
function mock(fn, run) {
  const old = globalThis.fetch, oldURL = process.env.EXPO_PUBLIC_API_URL;
  const calls = [];
  globalThis.fetch = async (url, init) => { calls.push([url, init]); return fn(url, init, calls); };
  process.env.EXPO_PUBLIC_API_URL = API; client.setAccessToken('synthetic-token');
  return Promise.resolve().then(() => run(calls, client.getNotificationActionSession())).finally(() => {
    globalThis.fetch = old; client.setAccessToken(null);
    if (oldURL === undefined) delete process.env.EXPO_PUBLIC_API_URL;
    else process.env.EXPO_PUBLIC_API_URL = oldURL;
  });
}

test('maps exact backend snake_case brief and detailed history without fabricated facts', () => {
  const a = wire.decodeAlert(detail(), ID, true);
  assert.equal(a.project.name, 'Test project'); assert.equal(a.project.isVip, false);
  assert.equal(a.host.projectId, 'prj_test'); assert.equal(a.check.name, 'disk');
  assert.equal(a.profile, 'custom'); assert.equal(a.snoozedUntil, null);
  assert.equal(a.escalationHistory[0].outcome, 'skipped');
  assert.equal(a.escalationHistory[0].target, '—');
  assert.equal(a.escalationHistory[1].channel, 'unknown');
  assert.equal(a.escalationHistory[1].outcome, 'unknown');
  assert.equal(wire.decodeAlert(brief()).escalationHistory.length, 0);
});
test('rejects malformed identity, dates, enum and missing detail history', () => {
  for (const row of [detail({ id: OTHER }), detail({ state: 'invented' }), detail({ last_seen_at: 'bad' }),
    detail({ escalation_history: null }), detail({ project: { id: 'p', name: 'P', is_vip: 'false' } })]) {
    assert.throws(() => wire.decodeAlert(row, ID, true));
  }
  for (const id of ['demo', '../alert', 'alt_0123456789ABCDEF', [ID]]) assert.equal(wire.isAlertId(id), false);
});
test('uses server totals and flags impossible or duplicate list responses', () => {
  const d = wire.decodeOverview({ items: [brief()], total: 400, active_count: 300, critical_count: 21 });
  assert.deepEqual([d.items.length, d.total, d.active, d.critical], [1, 400, 300, 21]);
  for (const v of [{ items: [brief(), brief()], total: 2, active_count: 2, critical_count: 0 },
    { items: [], total: 0, active_count: 2, critical_count: 0 },
    { items: [], total: 1, active: 1, critical: 1 }]) assert.throws(() => wire.decodeOverview(v));
});
test('expired and resolved not active or transferable; ACKED only transferable', () => {
  for (const state of ['resolved', 'expired']) {
    assert.equal(wire.alertActive(state), false); assert.equal(wire.alertTransferable(state), false);
  }
  assert.equal(wire.alertActive('acked'), false); assert.equal(wire.alertTransferable('acked'), true);
  assert.equal(wire.alertActive('escalated'), true);
});
test('roster only current named other admin, never self, gaps or expired target', () => {
  assert.deepEqual(wire.decodeReassignTargets(roster(), self), [target()]);
  const gapped = [roster()[0], { role: 'backup', admin_id: null }];
  assert.deepEqual(wire.decodeReassignTargets(gapped, self), []);
  const old = roster(); old[1].starts_at = '2000-01-01'; old[1].ends_at = '2001-01-01';
  assert.deepEqual(wire.decodeReassignTargets(old, self), []);
  assert.throws(() => wire.decodeReassignTargets(roster(), {}));
  assert.equal(wire.sameTarget(target(), { ...target(), endsAt: TIME }), false);
});
test('strict action receipts match requested ID, action, state and timestamps', () => {
  const ack = { alert_id: ID, state: 'acked', acked_at: TIME, acked_by: 'Test' };
  const snooze = { alert_id: ID, minutes: 15, snoozed_until: TIME };
  const reassign = { alert_id: ID, state: 'notifying', reassigned_to: target().name, reassigned_by: 'Self', reopened: true };
  for (const [receipt, action] of [[ack, {kind:'ack'}], [snooze, {kind:'snooze-15'}], [reassign,{kind:'reassign',target:target()}]]) {
    assert.equal(wire.validatedReceipt(receipt, ID, action), true);
    assert.equal(wire.validatedReceipt({ ...receipt, alert_id: OTHER }, ID, action), false);
  }
  assert.equal(wire.validatedReceipt({ ...ack, acked_at: 'bad' }, ID, {kind:'ack'}), false);
  assert.equal(wire.validatedReceipt({ ...snooze, minutes: 30 }, ID, {kind:'snooze-15'}), false);
  assert.equal(wire.validatedReceipt({ ...reassign, reassigned_to: 'Other' }, ID, {kind:'reassign',target:target()}), false);
});
test('auth subscription changes opaque generation without persisting token', async () => {
  const sessions = [];
  const off = client.subscribeAuthSession(() => sessions.push(client.getNotificationActionSession()));
  client.setAccessToken('a'); client.setAccessToken('b'); client.setAccessToken(null); off();
  assert.equal(sessions.length, 3); assert.notEqual(sessions[0], sessions[1]); assert.equal(sessions[2], null);
});
test('real GETs require session, exact path and no redirects or fake fallback', async () => {
  await mock(url => json(url.endsWith('/alerts?limit=200')
    ? { items: [brief()], total: 1, active_count: 1, critical_count: 0 } : detail()), async (calls, session) => {
    assert.equal((await screen.fetchAlertOverview(session)).active, 1);
    assert.equal((await screen.fetchAlertDetail(ID, session)).summary, 'Disk full');
    assert.deepEqual(calls.map(([url]) => url), [API+'/alerts?limit=200', API+'/alerts/'+ID]);
    for (const [,request] of calls) {
      assert.equal(request.method, 'GET'); assert.equal(request.headers.Authorization, 'Bearer synthetic-token');
      assert.equal(request.redirect, 'error'); assert.ok(request.signal);
    }
    await assert.rejects(screen.fetchAlertDetail('../invalid', session));
    client.setAccessToken(null);
    await assert.rejects(screen.fetchAlertDetail(ID, session));
    assert.equal(calls.length, 2);
  });
});
test('insecure non-emulator base and invalid action never send request', async () => {
  await mock(() => assert.fail('no fetch'), async (calls,session) => {
    process.env.EXPO_PUBLIC_API_URL = 'http://example.invalid/api/v1';
    await assert.rejects(screen.fetchAlertOverview(session));
    assert.equal(await screen.submitAlertScreenAction(ID,{kind:'ack'},session), false);
    process.env.EXPO_PUBLIC_API_URL = API;
    assert.equal(await screen.submitAlertScreenAction(ID,{kind:'forged'},session), false);
    assert.equal(await screen.submitAlertScreenAction('demo',{kind:'ack'},session), false);
    await assert.rejects(client.alertScreenRequest('/unrelated',session));
    await assert.rejects(client.alertScreenRequest('/alerts/'+ID+'/ack',session));
    await assert.rejects(client.alertScreenRequest('/alerts/'+ID,session,{}));
    client.setAccessToken(null);
    await assert.rejects(client.alertScreenRequest('/alerts/'+ID,null));
    assert.equal(calls.length,0);
  });
});
test('ACK/Snooze explicit exact body and validated response only', async () => {
  await mock((url) => json(url.endsWith('/ack')
    ? { alert_id: ID, state:'acked', acked_at:TIME, acked_by:'Test' }
    : { alert_id:ID, minutes:15, snoozed_until:TIME }), async (calls,session) => {
    assert.equal(await screen.submitAlertScreenAction(ID,{kind:'ack'},session),true);
    assert.equal(await screen.submitAlertScreenAction(ID,{kind:'snooze-15'},session),true);
    assert.deepEqual(calls.map(([url,req])=>[url,req.method,JSON.parse(req.body)]),
      [[API+'/alerts/'+ID+'/ack','POST',{}],[API+'/alerts/'+ID+'/snooze','POST',{minutes:15}]]);
  });
});
test('unconfirmed/mismatched/network results never automatically replay', async () => {
  await mock(() => json({alert_id:OTHER,state:'acked',acked_at:TIME,acked_by:'Test'}),async(calls,session)=>{
    assert.equal(await screen.submitAlertScreenAction(ID,{kind:'ack'},session),false);
    assert.equal(calls.length,1);
  });
  await mock(()=>{ throw new Error('sensitive connection detail'); },async(calls,session)=>{
    assert.equal(await screen.submitAlertScreenAction(ID,{kind:'ack'},session),false);
    await assert.rejects(screen.fetchAlertDetail(ID,session),err=>!err.message.includes('sensitive'));
    assert.equal(calls.length,2);
  });
});
test('auth rotation while reading or mutating rejects late previous-session data', async () => {
  await mock(()=>{ client.setAccessToken('different'); return json(detail()); },async(calls,session)=>{
    await assert.rejects(screen.fetchAlertDetail(ID,session)); assert.equal(calls.length,1);
  });
  await mock(()=>{ client.setAccessToken('different'); return json({alert_id:ID,state:'acked',acked_at:TIME,acked_by:'Test'}); },async(calls,session)=>{
    assert.equal(await screen.submitAlertScreenAction(ID,{kind:'ack'},session),false); assert.equal(calls.length,1);
  });
});
test('concurrent screen actions on same alert/session send at most one POST', async () => {
  let finish;
  await mock(()=>new Promise(resolve=>{finish=resolve;}),async(calls,session)=>{
    const first=screen.submitAlertScreenAction(ID,{kind:'ack'},session);
    assert.equal(await screen.submitAlertScreenAction(ID,{kind:'snooze-15'},session),false);
    assert.equal(calls.length,1);
    finish(json({alert_id:ID,state:'acked',acked_at:TIME,acked_by:'Test'}));
    assert.equal(await first,true);
  });
});
test('transfer rechecks roster and uses exact selected ID; receipt is not delivery', async () => {
  await mock(url=>url.endsWith('/roster')?json(roster()):url.endsWith('/whoami')?json(self)
    :json({alert_id:ID,state:'notifying',reassigned_to:'Test backup',reassigned_by:'Self',reopened:true}),
    async(calls,session)=>{
      const choices=await screen.fetchReassignTargets(session);
      assert.equal(choices.length,1);
      assert.equal(await screen.submitAlertScreenAction(ID,{kind:'reassign',target:choices[0]},session),true);
      const posts=calls.filter(([,req])=>req.method==='POST');
      assert.equal(posts.length,1); assert.equal(posts[0][0],API+'/alerts/'+ID+'/reassign');
      assert.deepEqual(JSON.parse(posts[0][1].body),{admin_id:'target-test'});
    });
});
test('changed or missing target never POSTs', async () => {
  await mock(url=>json(url.endsWith('/roster')?[roster()[0],{...roster()[1],admin_id:'changed'}]:self),
    async(calls,session)=>{
      assert.equal(await screen.submitAlertScreenAction(ID,{kind:'reassign',target:target()},session),false);
      assert.equal(calls.length,2); assert.ok(calls.every(([,req])=>req.method==='GET'));
    });
});
test('404/409/HTML errors are honest and not raw response text', async () => {
  await mock(url => url.endsWith('/ack') ? json({detail:'sensitive'},409)
    : new Response('secret html',{status:502}),async(calls,session)=>{
      await assert.rejects(screen.fetchAlertDetail(ID,session),err=>!err.message.includes('secret'));
      assert.equal(await screen.submitAlertScreenAction(ID,{kind:'ack'},session),false); assert.equal(calls.length,2);
    });
});
