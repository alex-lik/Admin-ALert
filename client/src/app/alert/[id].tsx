/** Real alert screen. Native lock-screen launching and device acceptance remain separate. */
import { Stack, router, useLocalSearchParams } from 'expo-router';
import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { EscalationTimeline } from '../../components/AlertCard';
import { AppText, Badge, Button, Card, Divider, FieldRow, Screen, SectionHeader, StateBadge } from '../../components/ui';
import { getNotificationActionSession, subscribeAuthSession } from '../../api/client';
import { fetchAlertDetail, fetchReassignTargets, submitAlertScreenAction } from '../../api/alertScreen';
import { alertActive, alertTransferable, isAlertId, type ReassignTarget, type ScreenAction } from '../../api/alertWire';
import type { Alert } from '../../types/alert';
import { palette, spacing } from '../../theme';

export default function AlertDetailScreen() {
  const { id } = useLocalSearchParams<{ id: string | string[] }>();
  const session = useSyncExternalStore(subscribeAuthSession, getNotificationActionSession, () => null);
  if (!isAlertId(id)) return <Screen><AppText variant="heading">Алерт не найден</AppText></Screen>;
  if (session === null) return <Screen><AppText variant="heading">Войдите для просмотра алерта</AppText>
    <Button label="Войти" fullWidth onPress={() => router.push('/login')} /></Screen>;
  return <AuthenticatedDetail key={id + ':' + session} id={id} session={session} />;
}

function AuthenticatedDetail({ id, session }: { id: string; session: number }) {
  const insets = useSafeAreaInsets();
  const [alert, setAlert] = useState<Alert | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [targets, setTargets] = useState<ReassignTarget[] | null>(null);
  const generation = useRef(0);
  const lock = useRef(false);
  const alive = useRef(false);
  const current = () => alive.current && getNotificationActionSession() === session;

  const reload = async () => {
    const seq = ++generation.current;
    setLoading(true);
    setAlert(null);
    setTargets(null);
    setError('');
    try {
      const value = await fetchAlertDetail(id, session);
      if (current() && generation.current === seq) setAlert(value);
    } catch {
      if (current() && generation.current === seq) {
        setError('Не удалось получить состояние алерта. Обновите или войдите снова.');
      }
    } finally {
      if (current() && generation.current === seq) setLoading(false);
    }
  };
  useEffect(() => {
    alive.current = true;
    void reload();
    return () => { alive.current = false; generation.current += 1; };
  }, [id, session]);

  const openTargets = async () => {
    if (!alert || !alertTransferable(alert.state) || lock.current || !current()) return;
    lock.current = true; setBusy(true); setError(''); setTargets(null);
    try {
      const choices = await fetchReassignTargets(session);
      if (current()) setTargets(choices);
    } catch {
      if (current()) setError('Не удалось получить действующих дежурных.');
    } finally {
      lock.current = false;
      if (current()) setBusy(false);
    }
  };
  const act = async (action: ScreenAction) => {
    if (!alert || lock.current || !current()) return;
    if (action.kind === 'reassign' ? !alertTransferable(alert.state)
      : !alertActive(alert.state) || (action.kind === 'snooze-15' && alert.severity === 'critical')) return;
    if (action.kind === 'reassign' && !targets?.some((target) => target.id === action.target.id)) return;
    lock.current = true; setBusy(true); setTargets(null); setNotice(''); setError('');
    let confirmed = false;
    try {
      confirmed = await submitAlertScreenAction(id, action, session);
    } catch { /* ambiguous result; never replay */ }
    try {
      if (!current()) return;
      setNotice(confirmed
        ? action.kind === 'ack' ? 'Сервер подтвердил действие «Принял».'
          : action.kind === 'snooze-15' ? 'Сервер подтвердил откладывание.'
            : 'Сервер записал передачу. Доставка новому дежурному не подтверждена.'
        : 'Действие не подтверждено. Возможно, оно уже выполнено. Проверяем состояние без повтора.');
      // No synthetic ACK, snooze badge or assignee. Refresh the authoritative record.
      await reload();
    } finally {
      lock.current = false;
      if (current()) setBusy(false);
    }
  };

  if (!alert) return <Screen>
    {notice ? <AppText variant="body" color={palette.textSecondary}>{notice}</AppText> : null}
    <AppText variant="heading">{loading ? 'Загружаем состояние…' : 'Состояние алерта недоступно'}</AppText>
    {error ? <AppText color={palette.warning}>{error}</AppText> : null}
    <Button label="Обновить" fullWidth disabled={loading || busy} onPress={() => { if (!lock.current) void reload(); }} />
    <Button label="Войти снова" variant="outline" onPress={() => router.push('/login')} />
  </Screen>;

  const active = alertActive(alert.state), transferable = alertTransferable(alert.state);
  return <>
    <Stack.Screen options={{ title: 'Алерт', headerShown: false }} />
    <Screen contentStyle={{ paddingTop: insets.top + spacing.md, paddingBottom: insets.bottom + spacing.md }}>
      <Button label="К списку" variant="ghost" onPress={() => router.replace('/')} />
      <AppText variant="display">{alert.project.name}</AppText>
      <View style={styles.badges}>
        <StateBadge state={alert.state} severity={alert.severity} isVip={alert.project.isVip} />
        {alert.occurrences > 1 ? <Badge label={'повторов: ' + alert.occurrences}
          fg={palette.warning} bg={palette.warningSurface} border={palette.warningBorder} /> : null}
      </View>
      <AppText variant="title">{alert.summary}</AppText>
      {alert.detail ? <AppText variant="body" color={palette.textSecondary}>{alert.detail}</AppText> : null}
      {notice ? <Card><AppText variant="body">{notice}</AppText></Card> : null}
      {error ? <AppText color={palette.warning}>{error}</AppText> : null}
      {active ? <Button label="Принял" variant="primary" onPress={() => void act({ kind: 'ack' })}
        disabled={busy} style={styles.action} fullWidth /> : <Card>
        <AppText variant="heading">{alert.state === 'acked' ? 'Алерт подтверждён сервером'
          : alert.state === 'resolved' ? 'Проблема устранена' : 'Срок эскалации истёк'}</AppText>
      </Card>}
      {transferable ? <Button label="Передать" variant="outline" onPress={() => void openTargets()}
        disabled={busy} style={styles.action} fullWidth /> : null}
      {targets !== null ? <Card>
        <AppText variant="heading">Выберите действующего дежурного</AppText>
        <AppText variant="caption" color={palette.textSecondary}>Передача фиксируется сервером. Это не подтверждение доставки.</AppText>
        {targets.length === 0 ? <AppText>Другой действующий дежурный не найден.</AppText> : targets.map((target) =>
          <Button key={target.id} label={'Передать: ' + target.name + (target.role === 'primary' ? ' (основной)' : ' (запасной)')}
            variant="outline" disabled={busy} fullWidth style={styles.action}
            onPress={() => void act({ kind: 'reassign', target })} />)}
        <Button label="Отмена" variant="ghost" disabled={busy} onPress={() => setTargets(null)} />
      </Card> : null}
      {active && alert.severity !== 'critical' ? <Button label="Отложить 15 мин" variant="ghost"
        disabled={busy} fullWidth onPress={() => void act({ kind: 'snooze-15' })} /> : null}
      {alert.snoozedUntil && Date.parse(alert.snoozedUntil) > Date.now() ? <AppText color={palette.info}>Отложен до {formatTime(alert.snoozedUntil)}</AppText> : null}
      <Button label="Обновить состояние" variant="ghost" disabled={busy} onPress={() => { if (!lock.current) void reload(); }} />
        <SectionHeader title="Где случилось" />
        <Card>
          <FieldRow label="Проект" value={alert.project.name} />
          <FieldRow label="Хост" value={alert.host.name} mono />
          <FieldRow label="Проверка" value={alert.check.name} mono />
          <FieldRow label="Описание проверки" value={alert.check.description || '—'} />
          <Divider />
          <FieldRow label="Ключ дедупликации" value={alert.dedupKey} mono />
          <FieldRow label="Профиль эскалации" value={alert.profile} mono />
        </Card>

        <SectionHeader title="Время" />
        <Card>
          <FieldRow label="Первое срабатывание" value={formatTime(alert.firstSeenAt)} />
          <FieldRow label="Последнее" value={formatTime(alert.lastSeenAt)} />
          {alert.nextActionAt ? (
            <FieldRow
              label="Следующий шаг"
              value={formatTime(alert.nextActionAt)}
              valueColor={palette.warning}
            />
          ) : null}
          {alert.ackedAt ? (
            <FieldRow
              label="Подтверждён"
              value={`${formatTime(alert.ackedAt)}${alert.ackedBy ? ` · ${alert.ackedBy}` : ''}`}
              valueColor={palette.success}
            />
          ) : null}
        </Card>

        {alert.runbookUrl ? (
          <>
            <SectionHeader title="Runbook" />
            <Card>
              <AppText variant="mono" color={palette.info}>
                {alert.runbookUrl}
              </AppText>

            </Card>
          </>
        ) : null}

        <SectionHeader
          title="История эскалации"
          action={
            <AppText variant="captionMuted" color={palette.textMuted}>
              шагов: {alert.escalationHistory.length}
            </AppText>
          }
        />
        <Card>
          <EscalationTimeline steps={alert.escalationHistory} />
        </Card>

    </Screen>
  </>;
}

function formatTime(iso: string): string {
  return new Date(iso).toLocaleString('ru-RU', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' });
}

const styles = StyleSheet.create({
  badges: { flexDirection: 'row', gap: spacing.sm, flexWrap: 'wrap' },
  action: { minHeight: 64, paddingVertical: spacing.lg },
});
