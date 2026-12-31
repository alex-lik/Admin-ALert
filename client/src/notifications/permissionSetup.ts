/**
 * Pure permission-onboarding policy. A settings Activity resolving does NOT
 * grant permission; only a fresh read of an OS-backed value can do that.
 */
export const PermissionIds = ['notifications', 'dnd', 'fullScreen', 'battery', 'exactAlarm'] as const;
export type PermissionId = (typeof PermissionIds)[number];
export type Result = 'yes' | 'no' | 'unknown';
export type StepState = 'granted' | 'attention' | 'manual' | 'unknown' | 'notRequired';

export type ChannelEvidence = {
  blocked?: boolean;
  highImportance?: boolean;
  bypassDnd?: boolean;
};
export type Snapshot = {
  android: boolean;
  apiLevel: number | null;
  notifications: Result;
  exactAlarm: Result;
  batteryOptimized: Result;
  channels: readonly (ChannelEvidence | null)[];
};
export type Step = {
  id: PermissionId;
  state: StepState;
  title: string;
  reason: string;
};

export type PermissionPorts = {
  android: boolean;
  apiLevel: number | null;
  readNotificationSettings: () => Promise<{ notifications: Result; exactAlarm: Result }>;
  readBatteryOptimization: () => Promise<Result>;
  readCriticalChannels: () => Promise<readonly (ChannelEvidence | null)[]>;
  requestNotifications: () => Promise<void>;
  openNotificationSettings: () => Promise<void>;
  openDndSettings: () => Promise<void>;
  openSystemSettings: () => Promise<void>;
  openBatterySettings: () => Promise<void>;
  openAlarmSettings: () => Promise<void>;
  openAppSettings: () => Promise<void>;
};

export function emptySnapshot(android: boolean, apiLevel: number | null): Snapshot {
  return { android, apiLevel, notifications: 'unknown', exactAlarm: 'unknown',
    batteryOptimized: 'unknown', channels: [] };
}

async function safely<T>(read: () => Promise<T>, fallback: T): Promise<T> {
  try { return await read(); } catch { return fallback; }
}

export async function readSnapshot(ports: PermissionPorts): Promise<Snapshot> {
  const initial = emptySnapshot(ports.android, ports.apiLevel);
  if (!ports.android) return initial;
  const [notification, batteryOptimized, channels] = await Promise.all([
    safely(ports.readNotificationSettings, { notifications: 'unknown', exactAlarm: 'unknown' } as const),
    safely(ports.readBatteryOptimization, 'unknown' as Result),
    ports.apiLevel !== null && ports.apiLevel < 26
      ? Promise.resolve([])
      : safely(ports.readCriticalChannels, [] as readonly (ChannelEvidence | null)[]),
  ]);
  return { ...initial, ...notification, batteryOptimized, channels };
}

function observed(value: Result): StepState {
  return value === 'yes' ? 'granted' : value === 'no' ? 'attention' : 'unknown';
}

export function permissionSteps(snapshot: Snapshot): Step[] {
  if (!snapshot.android) return [];
  const api = snapshot.apiLevel;
  const noChannelApi = api !== null && api < 26;
  const channelsKnown = snapshot.channels.length === 2 &&
    snapshot.channels.every((channel) => channel !== null &&
      typeof channel.blocked === 'boolean' &&
      typeof channel.highImportance === 'boolean' &&
      typeof channel.bypassDnd === 'boolean');
  const channelProblem = snapshot.channels.some((channel) => channel !== null &&
    (channel.blocked === true || channel.highImportance === false || channel.bypassDnd === false));
  // The observed channel flags are not the global notification policy access.
  // Even two correctly configured channels cannot prove delivery through DND.
  const dndState: StepState = api !== null && api < 23 ? 'notRequired'
    : channelProblem ? 'attention' : noChannelApi || channelsKnown ? 'manual' : 'unknown';
  return [
    { id: 'notifications', state: observed(snapshot.notifications), title: 'Уведомления',
      reason: 'Разрешите Admin-ALert показывать уведомления. Если системный запрос больше не появляется, откройте настройки уведомлений.' },
    { id: 'dnd', state: dndState, title: 'Доступ к режиму «Не беспокоить»',
      reason: channelProblem
        ? 'Один из критичных каналов заблокирован, имеет низкую важность или не обходит DND. Проверьте системный доступ и оба критичных канала.'
        : 'Проверьте системный доступ Admin-ALert и разрешение обхода DND у каналов critical и critical-vip. Проверка канала не подтверждает системное разрешение.' },
    { id: 'fullScreen', state: api !== null && api < 34 ? 'notRequired' : 'manual',
      title: 'Полноэкранные уведомления',
      reason: api !== null && api < 34
        ? 'Отдельного переключателя Android 14 на этой версии нет. Показ поверх заблокированного экрана всё равно нужно проверить на устройстве.'
        : 'Откройте системные настройки → Приложения → Специальный доступ → Полноэкранные уведомления (название может отличаться) → Admin-ALert. Этот доступ проверяется вручную; его отсутствие не блокирует обычные уведомления.' },
    { id: 'battery', state: api !== null && api < 23 ? 'notRequired'
        : observed(snapshot.batteryOptimized === 'yes' ? 'no' : snapshot.batteryOptimized === 'no' ? 'yes' : 'unknown'),
      title: 'Оптимизация батареи',
      reason: 'Для дежурного канала при необходимости разрешите работу в фоне. Это может увеличить расход батареи; изменяйте только настройки Admin-ALert. Производитель устройства может иметь дополнительные ограничения.' },
    { id: 'exactAlarm', state: api !== null && api < 31 ? 'notRequired' : observed(snapshot.exactAlarm),
      title: 'Точные будильники',
      reason: 'Разрешение нужно для своевременных локальных напоминаний. На Android 12+ проверьте доступ «Будильники и напоминания»; обычным push это разрешение не заменяет.' },
  ];
}

export type ActionResult = 'requested' | 'opened' | 'fallback' | 'unavailable' | 'notRequired';
export type RequestMode = 'primary' | 'settings';

/** Opens a single user-selected step. No step auto-launches the next. */
export async function openStep(
  id: PermissionId, snapshot: Snapshot, ports: PermissionPorts, mode: RequestMode = 'primary',
): Promise<ActionResult> {
  // Require matching platform/version so stale facts cannot enable Android
  // special access on a different platform or unsupported version.
  if (!ports.android || !snapshot.android || ports.apiLevel !== snapshot.apiLevel) return 'notRequired';
  const step = permissionSteps(snapshot).find((candidate) => candidate.id === id);
  if (!step || step.state === 'notRequired') return 'notRequired';
  const api = snapshot.apiLevel;
  try {
    switch (id) {
      case 'notifications':
        if (mode === 'primary' && api !== null && api >= 33 && snapshot.notifications !== 'yes') {
          await ports.requestNotifications();
          return 'requested';
        }
        await ports.openNotificationSettings();
        return 'opened';
      case 'dnd':
        await ports.openDndSettings();
        return 'opened';
      case 'fullScreen':
        // RN Linking.sendIntent cannot carry the package: URI required by
        // ACTION_MANAGE_APP_USE_FULL_SCREEN_INTENT. Use a truthful manual path.
        await ports.openSystemSettings();
        return 'opened';
      case 'battery':
        await ports.openBatterySettings();
        return 'opened';
      case 'exactAlarm':
        if (api === null) return 'unavailable';
        await ports.openAlarmSettings();
        return 'opened';
    }
    return 'unavailable';
  } catch {
    try {
      await ports.openAppSettings();
      return 'fallback';
    } catch {
      return 'unavailable';
    }
  }
}
