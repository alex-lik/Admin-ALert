import { getNotificationActionSession, postNotificationAlertAction } from '../api/client';
import { createQuickActionController } from './actionState';

// Native lock-screen, killed-process, secure storage and server rollout gates
// are not accepted yet. Activate only in an approved isolated device build.
export const quickAlertActions = createQuickActionController({
  enabled: () => process.env.EXPO_PUBLIC_ALERT_QUICK_ACTIONS === '1',
  session: getNotificationActionSession,
  post: postNotificationAlertAction,
});
