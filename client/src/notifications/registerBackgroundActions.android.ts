import notifee from '@notifee/react-native';
import { handleNotificationQuickAction } from './actionHandlers';

// Notifee permits only one background listener. Register it before Expo
// Router loads React; the same guarded handler serves foreground presses.
notifee.onBackgroundEvent(handleNotificationQuickAction);
