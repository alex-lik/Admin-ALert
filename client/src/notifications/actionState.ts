/** Process-local binding of explicit quick actions to the current auth session.
 * No credentials, durable retry queue, or unauthenticated cancellation.
 */
export type QuickAlertAction = 'ack' | 'snooze-15';
export type ActionResult = 'ignored' | 'not-confirmed' | 'confirmed' | 'cleanup-failed';

type Press = {
  notificationId: unknown;
  alertId: unknown;
  notificationType: unknown;
  actionStamp: unknown;
  actionId: unknown;
};

type Ports = {
  enabled: () => boolean;
  session: () => number | null;
  post: (id: string, action: QuickAlertAction, session: number) => Promise<boolean>;
};

type Binding = { stamp: string; session: number; used: boolean };

export function isRealAlertId(value: unknown): value is string {
  // The server's new_id("alt") produces a 16-digit lower-case UUID fragment.
  // Never turn a test/demo ID, URL segment or arbitrary notification into a POST.
  return typeof value === 'string' && /^alt_[a-f0-9]{16}$/.test(value);
}

export function createQuickActionController(ports: Ports) {
  const bindings = new Map<string, Binding>();
  const inFlight = new Set<string>();
  let serial = 0;

  function bind(alertId: string, resolved: boolean): string | null {
    bindings.delete(alertId);
    const session = ports.session();
    if (!ports.enabled() || resolved || session === null || !isRealAlertId(alertId)) {
      return null;
    }
    // Local event correlation only, not an authentication credential. After a
    // cold restart the registry is empty, so old actions fail closed.
    const stamp = `${Date.now().toString(36)}-${++serial}`;
    if (bindings.size >= 256) {
      const oldest = bindings.keys().next().value;
      if (oldest !== undefined) bindings.delete(oldest);
    }
    bindings.set(alertId, { stamp, session, used: false });
    return stamp;
  }

  async function press(event: Press, cleanup: (alertId: string) => Promise<void>): Promise<ActionResult> {
    const { alertId, notificationId, notificationType, actionStamp, actionId } = event;
    if (!ports.enabled() || !isRealAlertId(alertId) || notificationType !== 'alert'
        || notificationId !== `${alertId}:alert`
        || (actionId !== 'ack' && actionId !== 'snooze-15')) {
      return 'ignored';
    }
    const binding = bindings.get(alertId);
    if (!binding || binding.used || binding.stamp !== actionStamp
        || binding.session !== ports.session() || inFlight.has(alertId)) {
      return 'ignored';
    }

    // Consume before awaiting. A lost response is ambiguous and never
    // automatically replayed, even when both event handlers see the press.
    binding.used = true;
    inFlight.add(alertId);
    try {
      let confirmed = false;
      try {
        confirmed = await ports.post(alertId, actionId, binding.session);
      } catch {
        return 'not-confirmed';
      }
      if (!confirmed || binding.session !== ports.session() || !ports.enabled()) {
        return 'not-confirmed';
      }
      // Server committed the exact action. Only now may local escalation stop.
      try {
        await cleanup(alertId);
        return 'confirmed';
      } catch {
        return 'cleanup-failed';
      }
    } finally {
      inFlight.delete(alertId);
    }
  }

  return { bind, press };
}
