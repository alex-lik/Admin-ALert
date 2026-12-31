/** Runtime boundary for the existing authenticated alert API. No demo fallback. */
import type { Alert, AlertState, EscalationStep, Severity } from '../types/alert';

export type AlertOverview = { items: Alert[]; total: number; active: number; critical: number };
export type ReassignTarget = { id: string; name: string; role: 'primary' | 'backup'; endsAt: string };
export type ScreenAction = { kind: 'ack' } | { kind: 'snooze-15' } | { kind: 'reassign'; target: ReassignTarget };

const STATES: readonly AlertState[] = ['triggered', 'notifying', 'acked', 'escalated', 'resolved', 'expired'];
const CHANNELS: readonly EscalationStep['channel'][] = ['push', 'telegram', 'call', 'snooze', 'reassign'];
const OUTCOMES: readonly EscalationStep['outcome'][] = ['delivered', 'acked', 'no_answer', 'busy', 'failed', 'skipped'];
const invalid = (): never => { throw new Error('Некорректный ответ сервера'); };

export function isAlertId(value: unknown): value is string {
  return typeof value === 'string' && /^alt_[a-f0-9]{16}$/.test(value);
}
function isAdminId(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= 64 && !/[\u0000-\u001f\u007f]/.test(value);
}
function object(value: unknown): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return invalid();
  return value as Record<string, unknown>;
}
function string(value: unknown): string {
  if (typeof value !== 'string') return invalid();
  return value;
}
function nullable(value: unknown): string | undefined {
  return value === null || value === undefined ? undefined : string(value);
}
function count(value: unknown): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) return invalid();
  return value;
}
function date(value: unknown): string {
  const result = string(value);
  if (!Number.isFinite(Date.parse(result))) return invalid();
  return result;
}
function maybeDate(value: unknown): string | null {
  return value === null || value === undefined ? null : date(value);
}
function state(value: unknown): AlertState {
  if (!STATES.includes(value as AlertState)) return invalid();
  return value as AlertState;
}
export function alertActive(value: AlertState): boolean {
  return value === 'triggered' || value === 'notifying' || value === 'escalated';
}
export function alertTransferable(value: AlertState): boolean {
  return alertActive(value) || value === 'acked';
}
function step(value: unknown): EscalationStep {
  const row = object(value), channel = string(row.channel), outcome = string(row.outcome);
  return {
    id: string(row.id), step: count(row.step), at: date(row.at),
    channel: CHANNELS.includes(channel as EscalationStep['channel'])
      ? channel as EscalationStep['channel'] : 'unknown',
    outcome: OUTCOMES.includes(outcome as EscalationStep['outcome'])
      ? outcome as EscalationStep['outcome'] : 'unknown',
    target: nullable(row.target) ?? '—', note: nullable(row.note),
  };
}
export function decodeAlert(value: unknown, expectedId?: string, detail = false): Alert {
  const row = object(value), project = object(row.project), host = object(row.host), check = object(row.check);
  if (!isAlertId(row.id) || (expectedId !== undefined && row.id !== expectedId)) return invalid();
  if (typeof project.is_vip !== 'boolean' || (row.severity !== 'warning' && row.severity !== 'critical')) {
    return invalid();
  }
  if (detail && !Array.isArray(row.escalation_history)) return invalid();
  const history = Array.isArray(row.escalation_history) ? row.escalation_history.map(step) : [];
  return {
    id: row.id,
    project: { id: string(project.id), name: string(project.name), isVip: project.is_vip },
    host: { id: string(host.id), name: string(host.name), projectId: string(project.id) },
    check: { id: string(check.key), name: string(check.key), description: nullable(check.description) ?? '' },
    severity: row.severity as Severity, state: state(row.state), summary: string(row.summary),
    detail: nullable(row.detail), runbookUrl: nullable(row.runbook_url), dedupKey: string(row.dedup_key),
    profile: string(row.profile), occurrences: count(row.occurrences),
    firstSeenAt: date(row.first_seen_at), lastSeenAt: date(row.last_seen_at),
    nextActionAt: maybeDate(row.next_action_at), ackedAt: maybeDate(row.acked_at) ?? undefined,
    ackedBy: nullable(row.acked_by), snoozedUntil: maybeDate(row.snoozed_until),
    escalationHistory: history,
  };
}
export function decodeOverview(value: unknown): AlertOverview {
  const row = object(value);
  if (!Array.isArray(row.items) || row.items.length > 200) return invalid();
  const items = row.items.map((item) => decodeAlert(item));
  const total = count(row.total), active = count(row.active_count), critical = count(row.critical_count);
  if (new Set(items.map((item) => item.id)).size !== items.length || items.length > total
      || (total > 0 && items.length === 0) || critical > active || active > total) return invalid();
  return { items, total, active, critical };
}

/** Current roster only; ignore gaps, expired shifts and self, never synthesize a target. */
export function decodeReassignTargets(roster: unknown, whoami: unknown, now = Date.now()): ReassignTarget[] {
  const self = object(whoami).admin_id;
  if (!isAdminId(self) || !Array.isArray(roster) || roster.length > 2) return invalid();
  const targets: ReassignTarget[] = [];
  for (const value of roster) {
    const row = object(value);
    if (row.role !== 'primary' && row.role !== 'backup') return invalid();
    if (row.admin_id === null) continue; // explicit schedule gap
    if (!isAdminId(row.admin_id) || typeof row.admin_name !== 'string' || !row.admin_name.trim()) return invalid();
    const begins = date(row.starts_at), ends = date(row.ends_at);
    if (Date.parse(begins) >= Date.parse(ends)) return invalid();
    if (row.admin_id === self || Date.parse(begins) > now || Date.parse(ends) <= now) continue;
    if (!targets.some((target) => target.id === row.admin_id)) {
      targets.push({ id: row.admin_id, name: row.admin_name, role: row.role, endsAt: ends });
    }
  }
  return targets;
}
export function sameTarget(a: ReassignTarget, b: ReassignTarget): boolean {
  return a.id === b.id && a.name === b.name && a.role === b.role && a.endsAt === b.endsAt;
}
export function validatedReceipt(value: unknown, alertId: string, action: ScreenAction): boolean {
  if (!isAlertId(alertId)) return false;
  try {
    const row = object(value);
    if (row.alert_id !== alertId) return false;
    switch (action.kind) {
      case 'ack': return row.state === 'acked' && !!date(row.acked_at) && !!string(row.acked_by).trim();
      case 'snooze-15': return row.minutes === 15 && !!date(row.snoozed_until);
      case 'reassign':
        return isAdminId(action.target.id) && row.reassigned_to === action.target.name
          && !!string(row.reassigned_by).trim() && typeof row.reopened === 'boolean'
          && alertActive(state(row.state)) && (!row.reopened || row.state === 'notifying');
      default: return false;
    }
  } catch { return false; }
}
