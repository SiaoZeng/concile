/**
 * Notifications (plan 5E): a turn ended, or a seat waits for the user (approval, input, handover).
 *
 * Driven by a store subscription (`selectNotifyState`), compared with `diffNotifications` (pure). Every notice is
 * shown in-app (toast + the polite live region) and, when the user enabled browser notifications with the bell
 * (permission is only requested from that click) and the page is hidden, as a system notification. A visible page
 * without focus (the app inside an MCP host's iframe while the user types in the host) gets the in-app notice only.
 */
import { t } from './i18n';
import { H, selectRunningRuns, selectWaitingInteractions, store, type AppState } from './state';
import { announce, showToast } from './utils';

const PREF_KEY = 'concile.notify';

export interface NotifyState {
  roomId: string;
  roomTitle: string;
  /** Rooms with a running turn, by id -> title (other rooms from the room list, this room from its runs). */
  running: Map<string, string>;
  /** Interactions of the current room that wait for the user, by id -> seat handle. */
  waiting: Map<string, string>;
}

export interface Notice {
  kind: 'turnEnd' | 'waiting';
  roomId: string;
  room: string;
  seat?: string;
}

export function selectNotifyState(s: Readonly<AppState>): NotifyState {
  const roomId = s.currentRoom?.room_id || '';
  const running = new Map<string, string>();
  for (const r of s.allRooms) {
    if (r.has_running && r.room_id !== roomId) running.set(r.room_id, r.title);
  }
  if (s.currentRoom && selectRunningRuns(s).length > 0) running.set(roomId, s.currentRoom.title);
  const waiting = new Map(selectWaitingInteractions(s).map((it) => [it.interaction_id, it.seat_handle || '']));
  return { roomId, roomTitle: s.currentRoom?.title || '', running, waiting };
}

const sameKeys = (a: Map<string, string>, b: Map<string, string>): boolean =>
  a.size === b.size && [...a.keys()].every((k) => b.has(k));

export function notifyStateEqual(a: NotifyState, b: NotifyState): boolean {
  return a.roomId === b.roomId && sameKeys(a.running, b.running) && sameKeys(a.waiting, b.waiting);
}

/** Notices for the step `prev` -> `next`; a room switch only re-baselines (its state was never observed). */
export function diffNotifications(prev: NotifyState, next: NotifyState): Notice[] {
  if (prev.roomId !== next.roomId) return [];
  const notices: Notice[] = [];
  for (const [roomId, room] of prev.running) {
    if (!next.running.has(roomId)) notices.push({ kind: 'turnEnd', roomId, room });
  }
  for (const [id, seat] of next.waiting) {
    if (!prev.waiting.has(id)) notices.push({ kind: 'waiting', roomId: next.roomId, room: next.roomTitle, seat });
  }
  return notices;
}

function readPref(): boolean {
  try {
    return localStorage.getItem(PREF_KEY) === 'on';
  } catch {
    return false; // storage blocked (sandboxed iframe): browser notifications stay off
  }
}

function writePref(on: boolean): void {
  try {
    localStorage.setItem(PREF_KEY, on ? 'on' : 'off');
  } catch {
    // Storage blocked: the choice holds for this page only.
  }
}

let browserEnabled = readPref();

export function browserNotificationsOn(): boolean {
  return browserEnabled && typeof Notification !== 'undefined' && Notification.permission === 'granted';
}

/** Bell click (a user gesture): asks for permission when needed; falls back to in-app notices when refused. */
export async function toggleBrowserNotifications(): Promise<boolean> {
  if (browserNotificationsOn()) {
    browserEnabled = false;
    writePref(false);
    showToast(t('notify.disabled'));
    return false;
  }
  let permission: NotificationPermission = 'denied';
  try {
    if (typeof Notification !== 'undefined') {
      permission = Notification.permission === 'default' ? await Notification.requestPermission() : Notification.permission;
    }
  } catch {
    permission = 'denied'; // the host frame forbids the permission prompt
  }
  browserEnabled = permission === 'granted';
  writePref(browserEnabled);
  showToast(t(browserEnabled ? 'notify.enabled' : 'notify.blocked'));
  return browserEnabled;
}

export function noticeText(n: Notice): string {
  return n.kind === 'turnEnd'
    ? t('notify.turnEnded', { room: n.room })
    : t('notify.waiting', { seat: n.seat || '?', room: n.room });
}

function deliver(n: Notice, currentRoomId: string): void {
  const text = noticeText(n);
  // A turn that ends in the chat on screen needs no toast (the transcript shows it); screen readers still hear it.
  if (n.kind === 'waiting' || n.roomId !== currentRoomId || document.hidden) showToast(text);
  announce(text, n.kind);
  if (!browserNotificationsOn() || !document.hidden) return;
  try {
    const note = new Notification(t('notify.title'), { body: text, tag: `concile-${n.kind}-${n.roomId}` });
    note.onclick = () => {
      window.focus();
      H.switchRoom(n.roomId);
      note.close();
    };
  } catch {
    // Constructor refused (e.g. needs a service worker on this platform): the in-app notice was shown.
  }
}

export function bindNotifications(): () => void {
  return store.subscribe(selectNotifyState, (next, prev) => {
    for (const n of diffNotifications(prev, next)) deliver(n, next.roomId);
  }, notifyStateEqual);
}
