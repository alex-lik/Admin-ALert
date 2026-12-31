/**
 * Клиент API (план: подключение приложения к серверу).
 *
 * Раньше интерфейс работал на `demoData`. Теперь источник данных — сервер,
 * а демо-данные остались только для тех мест, где сервер ещё ничего не
 * отдал (пустой список показывается честно пустым, а не выдуманным).
 *
 * Что здесь и зачем:
 * - один базовый адрес и один заголовок авторизации, а не размазанные по
 *   экранам `fetch` — иначе смена адреса или заголовка требует правок везде;
 * - `ApiError` с кодом и текстом от сервера: экрану нужно знать «нет сети» и
 *   «пароль неверный» — это разные сообщения, разбирать их по тексту
 *   невозможно;
 * - токен в памяти модуля. Это НЕ постоянное хранилище: перезапуск приложения
 *   его потеряет. Хранение в защищённом хранилище — отдельная задача плана,
 *   и пока её нет, вход приходится повторять после перезапуска.
 */

import { decodeAlert, decodeOverview, decodeReassignTargets, isAlertId, sameTarget, validatedReceipt, type ScreenAction, type ReassignTarget } from './alertWire';

const DEFAULT_API_URL = 'http://10.0.2.2:8080/api/v1';

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = 'ApiError';
  }

  /** Сеть недоступна — отличаем от ответа сервера с кодом. */
  get isNetwork() {
    return this.status === 0;
  }
}

let accessToken: string | null = null;
let authSessionVersion = 0;
const authListeners = new Set<() => void>();
export function subscribeAuthSession(listener: () => void): () => void {
  authListeners.add(listener);
  return () => { authListeners.delete(listener); };
}

export function setAccessToken(token: string | null): void {
  accessToken = token;
  authSessionVersion += 1;
  for (const listener of authListeners) listener();
}

export function getAccessToken(): string | null {
  return accessToken;
}

function apiBase(): string {
  return process.env.EXPO_PUBLIC_API_URL ?? DEFAULT_API_URL;
}

async function request<T>(
  path: string,
  init: { method?: string; body?: unknown; auth?: boolean; signal?: AbortSignal; redirect?: 'error' } = {},
): Promise<T> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' };
  if (init.auth !== false && accessToken) {
    headers.Authorization = `Bearer ${accessToken}`;
  }

  let response: Response;
  try {
    response = await fetch(`${apiBase()}${path}`, {
      method: init.method ?? 'GET',
      headers,
      body: init.body === undefined ? undefined : JSON.stringify(init.body),
      ...(init.signal ? { signal: init.signal } : {}),
      ...(init.redirect ? { redirect: init.redirect } : {}),
    });
  } catch (error) {
    // Сеть, DNS, сервер не поднят — всё это для пользователя одно и то же
    // сообщение, и различать их незачем: во всех трёх случаях ничего не
    // работает и повторять надо позже.
    throw new ApiError(0, `Сервер недоступен: ${error instanceof Error ? error.message : String(error)}`);
  }

  if (response.status === 204) {
    return undefined as T;
  }

  const text = await response.text();
  let payload: unknown = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      // Ответ без JSON (прокси, 502 от балансировщика). Текст показываем
      // как есть, но обрезанным: HTML-страница ошибки в UI неуместна.
      throw new ApiError(response.status, `Ответ сервера не распознан: ${text.slice(0, 200)}`);
    }
  }

  if (!response.ok) {
    throw new ApiError(response.status, extractMessage(payload, response.status));
  }

  return payload as T;
}

/** Достать человеческий текст ошибки из ответа FastAPI. */
function extractMessage(payload: unknown, status: number): string {
  if (payload && typeof payload === 'object' && 'detail' in payload) {
    const detail = (payload as { detail: unknown }).detail;
    if (typeof detail === 'string') {
      return detail;
    }
    // Валидация отдаёт detail списком объектов — берём первую же проблему,
    // она обычно единственная и самая понятная.
    if (Array.isArray(detail) && detail.length > 0) {
      const first = detail[0] as { msg?: string };
      if (first?.msg) {
        return first.msg.replace(/^Value error, /, '');
      }
    }
  }
  if (status === 401) {
    return 'Нет доступа или пароль неверный';
  }
  return `Ошибка сервера: ${status}`;
}

// ───────────────────────────── Аутентификация ─────────────────────────────

type TokenPair = {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in: number;
};

/**
 * Вход. Токен сохраняется в памяти модуля и уходит в заголовок следующих
 * запросов автоматически.
 */
export async function login(email: string, password: string): Promise<TokenPair> {
  const tokens = await request<TokenPair>('/auth/login', {
    method: 'POST',
    body: { email, password },
    auth: false,
  });
  setAccessToken(tokens.access_token);
  return tokens;
}

// ───────────────────────────── Telegram ─────────────────────────────

export type TelegramStatus = {
  bot_configured: boolean;
  chat_id: string | null;
  chat_reachable: boolean | null;
  detail: string | null;
};

export async function telegramStatus(): Promise<TelegramStatus> {
  return request<TelegramStatus>('/telegram/status');
}

/**
 * Привязать чат. Пустая строка снимает привязку.
 *
 * chat_id передаётся query-параметром, а не телом: значение приходит
 * руками из сообщения бота, и это короткая цифра без пробелов. Тело для
 * одного числа было бы лишним слоем, а так ссылку можно скопировать в
 * закладки.
 */
export async function telegramLink(chatId: string): Promise<void> {
  await request(`/telegram/link?chat_id=${encodeURIComponent(chatId)}`, { method: 'POST' });
}

// ───────────────────────────── Алерты ─────────────────────────────

type AlertListResponse = {
  items: unknown[];
  total: number;
  active: number;
  critical: number;
};

export async function fetchAlerts(params: {
  onlyActive?: boolean;
  state?: string;
  project?: string;
} = {}): Promise<AlertListResponse> {
  const query = new URLSearchParams();
  if (params.onlyActive) {
    query.set('only_active', 'true');
  }
  if (params.state) {
    query.set('state', params.state);
  }
  if (params.project) {
    query.set('project', params.project);
  }
  const suffix = query.toString();
  return request<AlertListResponse>(`/alerts${suffix ? `?${suffix}` : ''}`);
}

/** An opaque process-local auth generation, never included in a notification. */
export function getNotificationActionSession(): number | null {
  return accessToken ? authSessionVersion : null;
}

function notificationActionEndpointAllowed(): boolean {
  try {
    const url = new URL(apiBase());
    if (url.username || url.password || url.search || url.hash || !url.pathname.endsWith('/api/v1')) {
      return false;
    }
    // No bearer token over an unencrypted real endpoint. Preserve the explicit
    // emulator-only development lane used by the existing app.
    return url.protocol === 'https:'
      || (typeof __DEV__ !== 'undefined' && __DEV__ && url.protocol === 'http:'
        && ['10.0.2.2', '127.0.0.1', 'localhost'].includes(url.hostname));
  } catch {
    return false;
  }
}

/** One explicit push action, no automatic retry or optimistic local success. */
export async function postNotificationAlertAction(
  alertId: string,
  action: 'ack' | 'snooze-15',
  sessionVersion: number,
): Promise<boolean> {
  const currentSession = getNotificationActionSession();
  if (currentSession === null || !/^alt_[a-f0-9]{16}$/.test(alertId)
      || (action !== 'ack' && action !== 'snooze-15')
      || currentSession !== sessionVersion
      || !notificationActionEndpointAllowed()) {
    return false;
  }

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const receipt = await request<unknown>(`/alerts/${alertId}/${action === 'ack' ? 'ack' : 'snooze'}`, {
      method: 'POST',
      body: action === 'ack' ? {} : { minutes: 15 },
      signal: controller.signal,
      redirect: 'error',
    });
    if (controller.signal.aborted || getNotificationActionSession() !== sessionVersion
        || !receipt || typeof receipt !== 'object') return false;
    const value = receipt as Record<string, unknown>;
    if (value.alert_id !== alertId) return false;
    const timestamp = action === 'ack' ? value.acked_at : value.snoozed_until;
    if (typeof timestamp !== 'string' || !Number.isFinite(Date.parse(timestamp))) return false;
    return action === 'ack' ? value.state === 'acked' : value.minutes === 15;
  } catch {
    // The server might already have committed a lost response. Do not retry,
    // clear the alert or leak bearer/response details to background logs.
    return false;
  } finally {
    clearTimeout(timeout);
  }
}

/** Same session and transport policy as explicit notification actions. Never return stale data. */
async function alertScreenRequest(path: string, session: number, body?: unknown): Promise<unknown> {
  if (getNotificationActionSession() !== session || !notificationActionEndpointAllowed()) {
    throw new ApiError(401, 'Войдите в защищённый сеанс');
  }
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const value = await request<unknown>(path, {
      method: body === undefined ? 'GET' : 'POST', body, signal: controller.signal, redirect: 'error',
    });
    if (controller.signal.aborted || getNotificationActionSession() !== session) {
      throw new ApiError(401, 'Сеанс изменился');
    }
    return value;
  } catch (error) {
    // Do not echo proxy pages, response bodies or internal connection URLs.
    const status = error instanceof ApiError ? error.status : 0;
    throw new ApiError(status, status === 401 || status === 403
      ? 'Нет доступа' : status === 404 ? 'Алерт не найден'
        : status === 409 ? 'Состояние изменилось или действие недоступно'
          : 'Ответ не подтверждён');
  } finally { clearTimeout(timeout); }
}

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
  } catch { return false; }
}

/** Собирательный объект для вызовов из компонентов. */
export const api = {
  login,
  telegramStatus,
  telegramLink,
  fetchAlerts,
};
