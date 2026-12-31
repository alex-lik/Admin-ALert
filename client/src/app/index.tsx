/**
 * Главный экран: список алертов (задача 3.2).
 *
 * Порядок в списке — не «по времени». Дежурному важнее то, что горит и на
 * него не ответили. Поэтому сортировка: активные → VIP → критичность →
 * время последнего срабатывания. Устранённые и подтверждённые уходят вниз.
 */

import { Link, Stack, router, useFocusEffect } from 'expo-router';
import { useCallback, useMemo, useState, useSyncExternalStore } from 'react';
import { Pressable, StyleSheet, View } from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';

import { AlertCard } from '../components/AlertCard';
import { AppText, Button, Card, EmptyState, Screen, SettingsIcon } from '../components/ui';
import { getNotificationActionSession, subscribeAuthSession } from '../api/client';
import { fetchAlertOverview } from '../api/alertScreen';
import { alertActive, type AlertOverview } from '../api/alertWire';
import { palette, radius, spacing } from '../theme';
import type { Alert } from '../types/alert';

type Filter = 'active' | 'acked' | 'all';

const FILTERS: { key: Filter; label: string }[] = [
  { key: 'active', label: 'Активные' },
  { key: 'acked', label: 'Закрытые' },
  { key: 'all', label: 'Все' },
];

/** Ранг важности: чем больше, тем выше в списке. */
function priority(alert: Alert): number {
  const active = alertActive(alert.state);
  if (!active) return -1;
  if (alert.project.isVip && alert.severity === 'critical') return 100;
  if (alert.severity === 'critical') return 80;
  if (alert.project.isVip) return 60;
  return 40;
}

function sortAlerts(alerts: Alert[]): Alert[] {
  return [...alerts].sort((a, b) => {
    const diff = priority(b) - priority(a);
    if (diff !== 0) return diff;
    return new Date(b.lastSeenAt).getTime() - new Date(a.lastSeenAt).getTime();
  });
}

export default function AlertsScreen() {
  const session = useSyncExternalStore(subscribeAuthSession, getNotificationActionSession, () => null);
  if (session === null) return <Screen>
    <AppText variant="heading">Войдите для просмотра алертов</AppText>
    <Button label="Войти" fullWidth onPress={() => router.push('/login')} />
  </Screen>;
  return <AuthenticatedAlerts key={session} session={session} />;
}

function AuthenticatedAlerts({ session }: { session: number }) {
  const insets = useSafeAreaInsets();
  const [filter, setFilter] = useState<Filter>('active');
  const [overview, setOverview] = useState<AlertOverview | null>(null);
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);
  const [refresh, setRefresh] = useState(0);
  useFocusEffect(useCallback(() => {
    let alive = true;
    setLoading(true); setError(''); setOverview(null);
    void fetchAlertOverview(session).then((value) => {
      if (alive && getNotificationActionSession() === session) setOverview(value);
    }).catch(() => {
      if (alive && getNotificationActionSession() === session) setError('Не удалось получить список алертов.');
    }).finally(() => {
      if (alive && getNotificationActionSession() === session) setLoading(false);
    });
    return () => { alive = false; };
  }, [session, refresh]));
  const visible = useMemo(() => {
    const sorted = sortAlerts(overview?.items ?? []);
    if (filter === 'all') return sorted;
    return sorted.filter((a) => filter === 'active' ? alertActive(a.state) : !alertActive(a.state));
  }, [overview, filter]);
  return (
    <>
      <Stack.Screen options={{ title: 'Алерты', headerShown: false }} />
      <Screen contentStyle={[styles.screen, { paddingTop: insets.top + spacing.md }]}>
        <View style={styles.header}>
          <View style={styles.headerTop}>
            <View style={styles.headerTitles}>
              <AppText variant="display">Алерты</AppText>
              <AppText variant="caption" color={palette.textMuted}>
                Данные сервера
              </AppText>
            </View>
            <Link href="/settings" asChild>
              <Pressable
                accessibilityRole="button"
                accessibilityLabel="Настройки"
                style={({ pressed }) => [styles.iconButton, pressed && styles.iconButtonPressed]}
              >
                <SettingsIcon />
              </Pressable>
            </Link>
          </View>

          <View style={styles.stats}>
            <StatTile value={overview?.active ?? '—'} label="активных" tone={palette.text} />
            <StatTile value={overview?.critical ?? '—'} label="критичных" tone={palette.critical} />
            <StatTile value={overview?.total ?? '—'} label="всего" tone={palette.textSecondary} />
          </View>
        </View>

        <View style={styles.filters}>
          {FILTERS.map((item) => {
            const selected = filter === item.key;
            return (
              <Pressable
                key={item.key}
                onPress={() => setFilter(item.key)}
                accessibilityRole="button"
                accessibilityState={{ selected }}
                style={[styles.filterChip, selected && styles.filterChipActive]}
              >
                <AppText
                  variant="caption"
                  color={selected ? palette.textInverse : palette.textSecondary}
                >
                  {item.label}
                </AppText>
              </Pressable>
            );
          })}
        </View>

        {loading ? <AppText>Загружаем…</AppText> : error ? <AppText color={palette.warning}>{error}</AppText>
          : overview && visible.length === 0 ? (
          <EmptyState
            title={overview.total > overview.items.length ? 'Нет совпадений в загруженной части' : 'Алертов нет'}
            hint={
              filter === 'active'
                ? 'В загруженных данных нет активных алертов.'
                : 'Закрытых алертов пока не было.'
            }
          />
        ) : (
          visible.map((alert) => (
            <AlertCard
              key={alert.id}
              alert={alert}
              onPress={() => router.push({ pathname: '/alert/[id]', params: { id: alert.id } })}
            />
          ))
        )}

        {overview && overview.total > overview.items.length ? <AppText color={palette.textSecondary}>Показаны первые {overview.items.length} из {overview.total}. Это не полный список.</AppText> : null}
        <Button label="Обновить" variant="ghost" disabled={loading} onPress={() => setRefresh((n) => n + 1)} />
        {error ? <Button label="Войти снова" variant="outline" onPress={() => router.push('/login')} /> : null}
        <Link href="/diagnostics" asChild>
          <Pressable
            accessibilityRole="button"
            style={({ pressed }) => [styles.diagnosticsLink, pressed && { opacity: 0.7 }]}
          >
            <AppText variant="caption" color={palette.textMuted}>
              Диагностика канала →
            </AppText>
          </Pressable>
        </Link>
      </Screen>
    </>
  );
}

function StatTile({ value, label, tone }: { value: number | string; label: string; tone: string }) {
  return (
    <Card style={styles.statTile}>
      <AppText variant="title" color={tone}>
        {value}
      </AppText>
      <AppText variant="captionMuted" color={palette.textMuted}>
        {label}
      </AppText>
    </Card>
  );
}

const styles = StyleSheet.create({
  screen: { gap: 0 },
  header: { gap: spacing.lg, marginBottom: spacing.xs },
  headerTop: { flexDirection: 'row', alignItems: 'flex-start', justifyContent: 'space-between' },
  headerTitles: { gap: 2, flex: 1 },

  iconButton: {
    width: 44,
    height: 44,
    borderRadius: radius.md,
    alignItems: 'center',
    justifyContent: 'center',
    backgroundColor: palette.surface,
    borderWidth: 1,
    borderColor: palette.border,
  },
  iconButtonPressed: { opacity: 0.7 },

  stats: { flexDirection: 'row', gap: spacing.sm },
  statTile: { flex: 1, padding: spacing.md, gap: 2, borderRadius: radius.md },

  filters: { flexDirection: 'row', gap: spacing.sm, marginBottom: spacing.xs },
  filterChip: {
    paddingHorizontal: spacing.lg,
    paddingVertical: spacing.sm,
    borderRadius: radius.pill,
    borderWidth: 1,
    borderColor: palette.border,
    backgroundColor: palette.bgElevated,
  },
  filterChipActive: { backgroundColor: palette.text, borderColor: palette.text },

  diagnosticsLink: { alignItems: 'center', paddingVertical: spacing.lg },
});
