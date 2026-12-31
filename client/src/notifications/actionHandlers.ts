import notifee, { EventType, type Event } from '@notifee/react-native';
import { quickAlertActions } from './actionRuntime';
import { cancelEscalation } from './channels';

/** Shared callback for foreground and background ACTION_PRESS events. */
export async function handleNotificationQuickAction(event: Event): Promise<void> {
  if (event.type !== EventType.ACTION_PRESS) return;
  const { notification, pressAction } = event.detail;
  const result = await quickAlertActions.press({
    notificationId: notification?.id,
    alertId: notification?.data?.alertId,
    notificationType: notification?.data?.type,
    actionStamp: notification?.data?.actionStamp,
    actionId: pressAction?.id,
  }, async (alertId) => {
    // The exact server receipt came first. Do not cancel resolved notices
    // or other alerts, and do not retry a confirmed action if cleanup fails.
    await Promise.all([
      cancelEscalation(alertId),
      notifee.cancelNotification(`${alertId}:alert`),
    ]);
  });
  if (result === 'not-confirmed') {
    console.warn('Действие не подтверждено сервером; откройте приложение и проверьте алерт.');
  } else if (result === 'cleanup-failed') {
    console.warn('Сервер подтвердил действие, локальное уведомление требует проверки.');
  }
}

export function subscribeToQuickActions(): () => void {
  return notifee.onForegroundEvent((event) => {
    void handleNotificationQuickAction(event);
  });
}
