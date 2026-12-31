import notifee, {
  AndroidImportance,
  AndroidNotificationSetting,
  AuthorizationStatus,
} from '@notifee/react-native';
import { Linking, Platform } from 'react-native';

import { ChannelId } from './channels';
import type { ChannelEvidence, PermissionPorts, Result } from './permissionSetup';

/** No Firebase, token access, alerts or notification scheduling in this adapter. */
export function androidPermissionPorts(): PermissionPorts {
  const android = Platform.OS === 'android';
  const api = android ? Number(Platform.Version) : NaN;
  const apiLevel = Number.isInteger(api) && api > 0 ? api : null;
  return {
    android,
    apiLevel,
    async readNotificationSettings() {
      const actual = await notifee.getNotificationSettings();
      const notifications: Result = actual.authorizationStatus === AuthorizationStatus.AUTHORIZED ? 'yes'
        : actual.authorizationStatus === AuthorizationStatus.DENIED ? 'no' : 'unknown';
      const exactAlarm: Result = actual.android?.alarm === AndroidNotificationSetting.ENABLED ? 'yes'
        : actual.android?.alarm === AndroidNotificationSetting.DISABLED ? 'no' : 'unknown';
      return { notifications, exactAlarm };
    },
    async readBatteryOptimization() {
      const actual = await notifee.isBatteryOptimizationEnabled();
      return actual === true ? 'yes' : actual === false ? 'no' : 'unknown';
    },
    async readCriticalChannels() {
      return Promise.all([ChannelId.critical, ChannelId.criticalVip].map(async (id): Promise<ChannelEvidence | null> => {
        try {
          const channel = await notifee.getChannel(id);
          if (!channel) return null;
          return {
            blocked: channel.blocked,
            highImportance: typeof channel.importance === 'number'
              ? channel.importance >= AndroidImportance.HIGH : undefined,
            bypassDnd: channel.bypassDnd,
          };
        } catch { return null; }
      }));
    },
    requestNotifications: async () => { await notifee.requestPermission(); },
    openNotificationSettings: async () => { await notifee.openNotificationSettings(); },
    openDndSettings: async () => { await Linking.sendIntent('android.settings.NOTIFICATION_POLICY_ACCESS_SETTINGS'); },
    openSystemSettings: async () => { await Linking.sendIntent('android.settings.SETTINGS'); },
    openBatterySettings: async () => { await notifee.openBatteryOptimizationSettings(); },
    openAlarmSettings: async () => { await notifee.openAlarmPermissionSettings(); },
    openAppSettings: async () => { await Linking.openSettings(); },
  };
}
