/** Authenticated alert screen API. Existing notification API remains independently compatible. */
import { alertScreenRequest, ApiError, getNotificationActionSession } from './client';
import { decodeAlert, decodeOverview, decodeReassignTargets, isAlertId, sameTarget, validatedReceipt, type ScreenAction, type ReassignTarget } from './alertWire';

const screenMutations = new Set<string>();

export async function fetchAlertOverview(session: number) {
  return decodeOverview(await alertScreenRequest('/alerts?limit=200', session));
}
export async function fetchAlertDetail(id: string, session: number) {
  if (!isAlertId(id)) throw new ApiError(404, 'Алерт не найден');
  return decodeAlert(await alertScreenRequest('/alerts/' + id, session), id, true);
}
export async function fetchReassignTargets(session: number): Promise<ReassignTarget[]> {
  const [roster, self] = await Promise.all([
    alertScreenRequest('/oncall/roster', session), alertScreenRequest('/oncall/whoami', session),
  ]);
  if (getNotificationActionSession() !== session) throw new ApiError(401, 'Сеанс изменился');
  return decodeReassignTargets(roster, self);
}

export async function submitAlertScreenAction(id: string, action: ScreenAction, session: number): Promise<boolean> {
  if (!isAlertId(id) || getNotificationActionSession() !== session || !action
      || !['ack', 'snooze-15', 'reassign'].includes(action.kind)) return false;
  const key = session + ':' + id;
  if (screenMutations.has(key)) return false;
  screenMutations.add(key);
  // Never replay an ambiguous mutation. Re-read the exact selected roster entry before transfer.
  try {
    if (action.kind === 'reassign') {
      const fresh = await fetchReassignTargets(session);
      if (!action.target || !fresh.some((candidate) => sameTarget(candidate, action.target))) return false;
    }
    const target = action.kind === 'reassign' ? 'reassign' : action.kind === 'ack' ? 'ack' : 'snooze';
    const body = action.kind === 'reassign' ? { admin_id: action.target.id }
      : action.kind === 'ack' ? {} : { minutes: 15 };
    const receipt = await alertScreenRequest('/alerts/' + id + '/' + target, session, body);
    return getNotificationActionSession() === session && validatedReceipt(receipt, id, action);
  } catch { return false; } finally { screenMutations.delete(key); }
}

