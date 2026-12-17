import type { Room } from './types';
import { mk, providerClass } from './utils';

declare const __CONCILE_LOGO__: string;

// Older workers can serve the new bundle before they support room designs.
// Keep those selections locally, even in a sandbox without browser storage.
const localDesigns = new Map<string, string>();
export function roomDesign(room: Room, change?: Room['design']): NonNullable<Room['design']> {
  const key = 'concile.design.' + room.room_id;
  if (room.design === undefined && (change || !localDesigns.has(key))) {
    if (change) localDesigns.set(key, change);
    try {
      if (change) localStorage.setItem(key, change);
      else localDesigns.set(key, localStorage.getItem(key) || 'matte');
    } catch { /* In-memory selection only. */ }
  }
  const value = room.design ?? localDesigns.get(key);
  return value === 'metal' ? 'metal' : 'matte';
}

const paths: Record<string, string> = {
  "side": "M3 4h18v16H3z M9 4v16",
  "folder": "M3 5h6l2 2h10v12H3z",
  "search": "M17 10a7 7 0 1 1-14 0a7 7 0 0 1 14 0M15 15l6 6",
  "clip": "M8 12l7-7a4 4 0 0 1 6 6L11 21a6 6 0 0 1-8-8L14 2M7 15l9-9a1.5 1.5 0 0 1 2 2l-9 9a1.5 1.5 0 0 1-2-2",
  "cmd": "M3 5h18v14H3z M7 9l3 3-3 3m6 0h4",
  "chat": "M20 14a3 3 0 0 1-3 3H9l-5 4V7a3 3 0 0 1 3-3h10a3 3 0 0 1 3 3z",
  "split": "M3 4h18v16H3z M12 4v16",
  "sliders": "M3 7h5m4 0h9M3 17h11m4 0h3M12 7a2 2 0 1 0-4 0 2 2 0 1 0 4 0M18 17a2 2 0 1 0-4 0 2 2 0 1 0 4 0",
  "pulse": "M2 12h5l3-8 4 16 3-8h5",
  "bell": "M4 17h16l-2-4V9a6 6 0 0 0-12 0v4zM10 20h4",
  "back": "M20 12H4m6-6-6 6 6 6",
  "cost": "M3 20h18M6 16v-5m6 5V4m6 12V8"
};

export function icon(name: string): HTMLElement {
  const el = mk('span', 'glyph');
  el.setAttribute('aria-hidden', 'true');
  el.innerHTML = name === 'logo' ? __CONCILE_LOGO__ :
    `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"><path d="${paths[name]}"/></svg>`;
  return el;
}

// Order matches the offline icon strip in ui/assets/README.md.
const marks = ['antigravity', 'codex', 'claude', 'hermes', 'pi', 'opencode', 'acp'];

export function avatar(provider: string): HTMLElement {
  const el = mk('span', `avatar ${providerClass(provider)}`);
  el.setAttribute('aria-hidden', 'true');
  const id = provider.toLowerCase();
  const index = marks.indexOf(id === 'hermes_acp' ? 'hermes' : id);
  if (index < 0) {
    el.textContent = '⇄';
    return el;
  }
  const mark = mk('span', 'provider-mark');
  mark.style.backgroundSize = `${marks.length * 100}% 100%`;
  mark.style.backgroundPosition = `${100 * index / (marks.length - 1)}% center`;
  el.appendChild(mark);
  return el;
}
