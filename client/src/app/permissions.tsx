import { Stack } from 'expo-router';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AppState, StyleSheet, View } from 'react-native';

import { AppText, Button, Card, Chip, Screen } from '../components/ui';
import { androidPermissionPorts } from '../notifications/androidPermissionPorts';
import {
  emptySnapshot, openStep, permissionSteps, readSnapshot,
  type ActionResult, type PermissionId, type RequestMode, type StepState,
} from '../notifications/permissionSetup';
import { palette, spacing } from '../theme';

const LABEL: Record<StepState, string> = {
  granted: 'Разрешено', attention: 'Требует внимания', manual: 'Проверить вручную',
  unknown: 'Не подтверждено', notRequired: 'Отдельный доступ не нужен',
};
const ACTION: Record<ActionResult, string> = {
  requested: 'Системный запрос завершён. Проверяем фактическое разрешение.',
  opened: 'Настройки открыты. Вернитесь сюда после проверки.',
  fallback: 'Открыты общие настройки приложения. Нужный раздел найдите вручную.',
  unavailable: 'Открыть настройки автоматически не удалось. Используйте путь в инструкции.',
  notRequired: 'Этот отдельный доступ не нужен на данной версии.',
};

export default function PermissionsScreen() {
  const ports = useMemo(androidPermissionPorts, []);
  const [snapshot, setSnapshot] = useState(() => emptySnapshot(ports.android, ports.apiLevel));
  const [checking, setChecking] = useState(false);
  const [action, setAction] = useState<PermissionId | null>(null);
  const [notice, setNotice] = useState('');
  const mounted = useRef(false);
  const generation = useRef(0);
  const actionRunning = useRef(false);

  const refresh = useCallback(async () => {
    const current = ++generation.current;
    if (mounted.current) setChecking(true);
    try {
      const fresh = await readSnapshot(ports);
      if (mounted.current && current === generation.current) setSnapshot(fresh);
    } finally {
      if (mounted.current && current === generation.current) setChecking(false);
    }
  }, [ports]);

  useEffect(() => {
    mounted.current = true;
    void refresh();
    const listener = AppState.addEventListener('change', (state) => {
      if (state === 'active') void refresh();
    });
    return () => {
      mounted.current = false;
      ++generation.current;
      listener.remove();
    };
  }, [refresh]);

  const runStep = useCallback(async (id: PermissionId, mode: RequestMode = 'primary') => {
    if (actionRunning.current) return;
    actionRunning.current = true;
    setAction(id);
    setNotice('');
    try {
      const outcome = await openStep(id, snapshot, ports, mode);
      if (mounted.current) setNotice(ACTION[outcome]);
      if (mounted.current) await refresh();
    } finally {
      actionRunning.current = false;
      if (mounted.current) setAction(null);
    }
  }, [ports, refresh, snapshot]);

  return (
    <>
      <Stack.Screen options={{ title: 'Разрешения Android' }} />
      <Screen>
        <AppText variant="title">Настройка канала по шагам</AppText>
        {!ports.android ? (
          <AppText variant="body" color={palette.textSecondary}>
            Эти специальные разрешения относятся только к Android. Для iOS используйте системные настройки и диагностику.
          </AppText>
        ) : (
          <>
            <AppText variant="body" color={palette.textSecondary}>
              Пять проверок помогают не пропустить критичный алерт. Включайте только нужные вам разрешения.
              Можно вернуться позже: отказ не блокирует приложение.
            </AppText>
            <AppText variant="caption" color={palette.textMuted}>
              Открытие системного экрана не означает выдачу разрешения. Мы перечитываем доступы при возвращении.
              DND и полноэкранный режим проверяются также вручную, на реальном устройстве.
            </AppText>
            <Button label="Проверить снова" variant="outline" loading={checking} disabled={action !== null}
              onPress={() => { void refresh(); }} fullWidth />
            {notice ? <AppText variant="caption" color={palette.info}>{notice}</AppText> : null}
            {permissionSteps(snapshot).map((step, index) => (
              <Card key={step.id} style={styles.card}>
                <AppText variant="bodyStrong">{index + 1}. {step.title}</AppText>
                <View style={styles.status}>
                  <Chip label={LABEL[step.state]} tone={step.state === 'attention' ? 'critical'
                    : step.state === 'granted' ? 'accent' : 'neutral'} />
                </View>
                <AppText variant="caption" color={palette.textSecondary}>{step.reason}</AppText>
                {step.state !== 'notRequired' ? (
                  <Button label={step.id === 'notifications' && ports.apiLevel !== null && ports.apiLevel >= 33
                      && snapshot.notifications !== 'yes' ? 'Запросить разрешение' : 'Открыть настройки'}
                    variant="outline" disabled={action !== null || checking}
                    loading={action === step.id} onPress={() => { void runStep(step.id); }} fullWidth />
                ) : null}
                {step.id === 'notifications' && ports.apiLevel !== null && ports.apiLevel >= 33
                    && snapshot.notifications !== 'yes' ? (
                  <Button label="Настройки уведомлений" variant="ghost" disabled={action !== null || checking}
                    onPress={() => { void runStep(step.id, 'settings'); }} fullWidth />
                ) : null}
              </Card>
            ))}
            <AppText variant="caption" color={palette.textMuted}>
              Даже если проверяемые разрешения выданы, это не гарантия доставки FCM, звука или обхода ограничений производителя.
              После настройки проверьте тестовый алерт в диагностике.
            </AppText>
          </>
        )}
      </Screen>
    </>
  );
}

const styles = StyleSheet.create({
  card: { gap: spacing.sm },
  status: { alignSelf: 'flex-start' },
});
