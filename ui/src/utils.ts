import { getLocale, localizedAccessBadge, t } from './i18n';
import { D, H, ST } from './state';
import type { ModelEntry, ProviderId, SeatConfig, SeatRunState } from './types';

export function mk<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  cls?: string,
  text?: string,
): HTMLElementTagNameMap[K] {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  if (tag === 'button') (el as HTMLButtonElement).type = 'button';
  return el;
}

/**
 * Native modal confirmation (`<dialog>` + `showModal()`): the browser provides focus containment,
 * inert page, `Esc` dismissal and focus return. Resolves `true` only for the explicit confirm button.
 */
export function confirmDialog(opts: { title: string; scope?: string; body?: string; confirmLabel: string; danger?: boolean }): Promise<boolean> {
  return new Promise((resolve) => {
    const dlg = mk('dialog', 'confirm-dialog');
    const titleId = `cd-${Math.random().toString(36).slice(2)}`;
    dlg.setAttribute('aria-labelledby', titleId);
    const h = mk('h1', 'confirm-title', opts.title);
    h.id = titleId;
    dlg.appendChild(h);
    if (opts.scope) dlg.append(mk('p', 'confirm-scope', opts.scope));
    if (opts.body) dlg.appendChild(mk('p', 'confirm-body', opts.body));
    const form = mk('form', 'confirm-actions');
    form.method = 'dialog';
    const cancel = mk('button', 'btn', t('confirm.cancel'));
    cancel.type = 'submit';
    cancel.value = 'cancel';
    cancel.autofocus = true;
    const ok = mk('button', `btn ${opts.danger ? 'btn-danger' : 'btn-primary'}`, opts.confirmLabel);
    ok.type = 'submit';
    ok.value = 'confirm';
    form.append(ok, cancel);
    dlg.appendChild(form);
    const opener = focusReturner(document.activeElement);
    dlg.addEventListener('close', () => {
      const confirmed = dlg.returnValue === 'confirm';
      dlg.returnValue = '';
      dlg.remove();
      opener();
      resolve(confirmed);
    }, { once: true });
    document.body.appendChild(dlg);
    if (typeof dlg.showModal === 'function') {
      dlg.showModal();
    } else {
      dlg.remove();
      resolve(window.confirm([opts.title, opts.scope, opts.body].filter(Boolean).join('\n\n')));
    }
  });
}

/**
 * Returns a function that puts the focus back on `el`, or on its replacement when a re-render rebuilt it (rows
 * of the sidebar and the transcript are rebuilt from state): by id, else by the nearest keyed ancestor
 * (`data-room-id`, `data-seq`) and the element's first class. The keyed ancestor is focused first, because
 * controls such as a row's ⋮ trigger are only displayed while their row has the focus.
 */
export function focusReturner(el: Element | null): () => void {
  if (!(el instanceof HTMLElement) || el === document.body) return () => {};
  const id = el.id;
  const keyed = el.closest<HTMLElement>('[data-room-id], [data-seq]');
  const keySel = keyed?.dataset.roomId !== undefined
    ? `[data-room-id="${CSS.escape(keyed.dataset.roomId)}"]`
    : keyed?.dataset.seq !== undefined ? `[data-seq="${CSS.escape(keyed.dataset.seq)}"]` : '';
  const cls = el.classList[0] ? `.${CSS.escape(el.classList[0])}` : '';
  return () => {
    if (el.isConnected) {
      el.focus();
      return;
    }
    if (id) {
      document.getElementById(id)?.focus();
      return;
    }
    const scope = keySel ? document.querySelector<HTMLElement>(keySel) : null;
    if (!scope) return;
    scope.focus({ preventScroll: true });
    if (keyed !== el && cls) scope.querySelector<HTMLElement>(cls)?.focus({ preventScroll: true });
  };
}

/**
 * Native modal dialog (`<dialog>` + `showModal()`: focus containment, inert page, `Esc`) with a labelled title,
 * a close button and focus return to the element that opened it. `build` fills the body; returns the dialog.
 * `close(then)` closes it; `then` runs after the focus went back to the opener (it is registered after the
 * focus-return listener), so a follow-up that moves the focus itself (search: jump to a message) keeps it.
 */
export function openModal(opts: {
  title: string;
  className: string;
  build: (body: HTMLElement, close: (then?: () => void) => void) => void;
}): HTMLDialogElement {
  const opener = focusReturner(document.activeElement);
  const dlg = mk('dialog', `modal ${opts.className}`);
  const titleId = `md-${Math.random().toString(36).slice(2)}`;
  dlg.setAttribute('aria-labelledby', titleId);
  const head = mk('div', 'modal-head');
  const h = mk('h1', 'modal-title', opts.title);
  h.id = titleId;
  const close = (then?: () => void) => {
    if (then) dlg.addEventListener('close', then, { once: true });
    dlg.close();
  };
  const x = mk('button', 'icon-btn modal-close', '×');
  x.setAttribute('aria-label', t('dialog.close'));
  x.onclick = () => close();
  head.append(h, x);
  const body = mk('div', 'modal-body');
  dlg.append(head, body);
  dlg.addEventListener('close', () => {
    dlg.remove();
    opener();
  }, { once: true });
  opts.build(body, close);
  document.body.appendChild(dlg);
  dlg.showModal();
  return dlg;
}

export function formatTime(ts: number): string {
  if (!ts) return '';
  try {
    return new Date(ts * 1000).toLocaleTimeString(getLocale(), { hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

/** Running counters in the live view keep ticking during unchanged long polls. */
export function formatElapsed(seconds: number): string {
  const n = Math.max(0, Math.floor(seconds));
  const hours = n >= 3600 ? t('time.hour', { n: Math.floor(n / 3600) }) + ' ' : '';
  return hours + t('time.min', { n: Math.floor(n / 60) % 60 }) + ' ' + t('time.seconds', { n: n % 60 });
}

export function formatRelativeAge(ts: number): string {
  if (!ts) return '';
  const diffSec = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diffSec < 60) return t('time.now');
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return t('time.min', { n: mins });
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return t('time.hour', { n: hrs });
  const days = Math.floor(hrs / 24);
  if (days < 30) return t('time.day', { n: days });
  return t('time.month', { n: Math.floor(days / 30) });
}

/** What an announcement is about, most urgent first: the order in which coalesced announcements are read. */
export const ANNOUNCE_ORDER = ['waiting', 'turnEnd', 'reply', 'seatStatus'] as const;
export type AnnounceKind = (typeof ANNOUNCE_ORDER)[number];

let pendingAnnouncements: Array<{ kind: AnnounceKind; text: string }> = [];

/**
 * Reads `message` to screen readers through the polite live region (status changes, new replies, notices).
 * Every announcement of one task (one applied snapshot announces a notice, its replies and the seat transitions
 * together) is coalesced in a microtask into one region update: most urgent first (`ANNOUNCE_ORDER`), each
 * message its own line, duplicates once, so a later message never overwrites "waiting for your decision".
 */
export function announce(message: string, kind: AnnounceKind): void {
  if (!message) return;
  if (!pendingAnnouncements.length) queueMicrotask(flushAnnouncements);
  pendingAnnouncements.push({ kind, text: message });
}

function flushAnnouncements(): void {
  const items = pendingAnnouncements;
  pendingAnnouncements = [];
  const region = D.elLiveRegion;
  if (!region) return;
  const rank = (k: AnnounceKind) => ANNOUNCE_ORDER.indexOf(k);
  const texts = [...new Set(items.sort((a, b) => rank(a.kind) - rank(b.kind)).map((it) => it.text))];
  // A repeat of the same text is changed by a no-break space so assistive tech announces it again.
  if (region.textContent === texts.join('')) texts[0] = `${texts[0]}\u00a0`;
  region.replaceChildren(...texts.map((text) => mk('div', undefined, text)));
}

const TOAST_MS = 2000;
const TOAST_MAX = 3;
const toasts: Array<{ key: string; el: HTMLDivElement; timer: number }> = [];

function dropToast(entry: (typeof toasts)[number]): void {
  window.clearTimeout(entry.timer);
  const idx = toasts.indexOf(entry);
  if (idx >= 0) toasts.splice(idx, 1);
  // The last line stays in place while the box fades out; the next toast replaces it.
  if (toasts.length) entry.el.remove();
  else D.elToast?.classList.remove('visible');
}

/**
 * Shows `message` for two seconds. Toasts stack (at most three, oldest dropped first), so several notices of one
 * snapshot (two approvals) are all shown; a toast with the same `key` (default: its text) is updated in place, so
 * progress (`roomio`) does not pile up.
 */
export function showToast(message: string, key: string = message): void {
  if (!message) return;
  if (!D.elToast) {
    D.elToast = mk('div', 'concile-toast');
    document.body.appendChild(D.elToast);
  }
  let entry = toasts.find((e) => e.key === key);
  if (entry) {
    window.clearTimeout(entry.timer);
    entry.el.textContent = message;
  } else {
    entry = { key, el: mk('div', undefined, message), timer: 0 };
    toasts.push(entry);
    while (toasts.length > TOAST_MAX) dropToast(toasts[0]);
    D.elToast.replaceChildren(...toasts.map((e) => e.el));
  }
  const shown = entry;
  shown.timer = window.setTimeout(() => dropToast(shown), TOAST_MS);
  D.elToast.classList.add('visible');
}

export async function copyTextToClipboard(text: string, container: HTMLElement = document.body): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback for restricted iframe contexts
  }
  // A modal makes the rest of the page inert, including a textarea appended to the body.
  const ta = document.createElement('textarea');
  try {
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    container.appendChild(ta);
    ta.select();
    return document.execCommand('copy');
  } catch {
    return false;
  } finally {
    ta.remove();
  }
}


export function stripModelPath(raw: string): string {
  const s = (raw || '').trim();
  if (!s) return '';
  if (s.startsWith('/') || s.includes('\\')) {
    const parts = s.replace(/\\/g, '/').split('/').filter(Boolean);
    return parts.length ? parts[parts.length - 1] : s;
  }
  return s;
}

const DEFAULT_AUTO_HANDLES = new Set([
  'antigravity', 'codex', 'claude', 'hermes', 'opencode', 'pi', 'acp', 'hermes_acp', 'hermes-acp', 'agent', 'seat',
]);
export const RESERVED_SEAT_HANDLES = new Set(['default', 'all', 'alle', 'everyone', 'user', 'system']);
const GEMINI_GENERIC_TIERS = new Set([
  'pro', 'flash', 'ultra', 'nano', 'high', 'low', 'medium', 'lite', 'mini', 'thinking', 'preview', 'latest',
]);
const MODEL_NOISE_RE = /-(?:latest|free|thinking|preview|nvfp4|fp8|bf16|fp16|uncensored|instruct|chat)$/;
const TERMINAL_SEAT_STATUSES = new Set(['completed', 'error', 'interrupted', 'cancelled', 'failed', 'stopped']);
const TERMINAL_GOAL_STATUSES = new Set(['completed', 'cancelled', 'failed']);

export function sanitizeHandleInput(raw: string): string {
  const cleaned = (raw || '')
    .trim()
    .replace(/^@+/, '')
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/\.{2,}/g, '.')
    .replace(/-{2,}/g, '-')
    .replace(/^[._-]+|[._-]+$/g, '');
  return cleaned.slice(0, 28).replace(/[._-]+$/, '');
}

export function normalizeHandleToken(raw: string): string {
  return sanitizeHandleInput(raw) || 'seat';
}

export function matchesDerivedHandle(handle: string, base: string): boolean {
  const h = (handle || '').trim().toLowerCase();
  const b = (base || '').trim().toLowerCase();
  return Boolean(h && b) && (h === b || (h.startsWith(`${b}-`) && /^\d+$/.test(h.slice(b.length + 1))));
}

export function deriveModelHandleBase(
  provider: ProviderId,
  modelId: string,
  opts?: { profile?: string; resolvedModel?: string },
): string {
  let raw = (modelId || '').trim();
  if (raw === provider || raw === 'agy_acp') raw = '';
  if (!raw && provider === 'hermes') {
    raw = (opts?.resolvedModel || '').trim() || (opts?.profile && opts.profile !== 'default' ? opts.profile : 'hermes');
  }
  if (!raw) raw = provider === 'hermes_acp' ? 'hermes-acp' : provider;
  const seg = raw.replace(/\\/g, '/').split('/').filter(Boolean).pop() || raw;
  let slug = normalizeHandleToken(seg.replace(/:/g, '-'));
  const gemMatch = /^gemini-\d+(?:\.\d+)?-([a-z][a-z0-9-]+)$/.exec(slug);
  if (gemMatch && !GEMINI_GENERIC_TIERS.has(gemMatch[1].split('-')[0])) {
    slug = gemMatch[1];
  }
  while (MODEL_NOISE_RE.test(slug)) {
    const trimmed = slug.replace(MODEL_NOISE_RE, '');
    if (trimmed.length < 4) break;
    slug = trimmed;
  }
  if (slug.length > 24) {
    const cut = slug.slice(0, 24);
    const lastSep = Math.max(cut.lastIndexOf('-'), cut.lastIndexOf('.'));
    slug = (lastSep >= 8 ? cut.slice(0, lastSep) : cut).replace(/[._-]+$/, '');
  }
  const res = normalizeHandleToken(slug || provider);
  return RESERVED_SEAT_HANDLES.has(res) ? normalizeHandleToken(provider) : res;
}

export function pickUniqueHandle(base: string, otherHandlesLower: Set<string>): string {
  const cleanBase = normalizeHandleToken(base);
  if (!otherHandlesLower.has(cleanBase)) return cleanBase;
  let n = 2;
  while (otherHandlesLower.has(`${cleanBase}-${n}`)) n++;
  return `${cleanBase}-${n}`;
}

export function isAutoDerivedHandle(cfg: SeatConfig, prevModel?: ModelEntry): boolean {
  if (cfg.custom_handle) return false;
  const raw = (cfg.handle || '').trim().toLowerCase();
  if (!raw || DEFAULT_AUTO_HANDLES.has(raw.replace(/-\d+$/, ''))) return true;
  const derived = deriveModelHandleBase(cfg.provider, cfg.model, {
    profile: cfg.profile,
    resolvedModel: prevModel?.resolvedModel,
  });
  return matchesDerivedHandle(raw, derived);
}

export function isSeatHandleLocked(handle: string): boolean {
  if (!handle) return false;
  if (ST.currentRoom?.worktree_enabled && ST.currentRoom.primary_writer === handle) return true;
  for (const run of ST.activeRuns) {
    const st = run?.seat_states?.[handle];
    if (st && !TERMINAL_SEAT_STATUSES.has(String(st.status || '').toLowerCase())) return true;
  }
  if (ST.roomGoals.some((g) => g.seat_handle === handle && !TERMINAL_GOAL_STATUSES.has(String(g.status || '').toLowerCase()))) {
    return true;
  }
  if (
    ST.roomWorkflows.some(
      (wf) =>
        !TERMINAL_GOAL_STATUSES.has(String(wf.status || '').toLowerCase()) &&
        (wf.builder_seat === handle ||
          wf.verifier_seat === handle ||
          (wf.steps || []).some((st) => (st.seat || st.seat_handle) === handle)),
    )
  ) {
    return true;
  }
  if (ST.roomWorktrees.some((w) => w.seat_handle === handle)) return true;
  if (ST.pendingInteractions.some((i) => i.seat_handle === handle)) return true;
  return false;
}

export function formatBytes(bytes: number): string {
  const n = Math.max(0, Number(bytes) || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

export function providerClass(provider?: string, handle?: string): string {
  const p = (provider || handle || '').toLowerCase();
  if (p === 'claude' || p.includes('claude')) return 'prov-claude';
  if (p.includes('antigravity') || p.includes('gemini')) return 'prov-antigravity';
  if (p.includes('codex') || p.includes('gpt')) return 'prov-codex';
  if (p === 'opencode' || p.includes('opencode')) return 'prov-opencode';
  if (p === 'pi' || p.startsWith('pi-') || p.startsWith('pi_')) return 'prov-pi';
  if (p === 'hermes_acp') return 'prov-hermes_acp';
  if (p === 'acp' || p.startsWith('acp-') || p.startsWith('acp_')) return 'prov-acp';
  if (p === 'hermes') return 'prov-hermes';
  return 'prov-other';
}

const providerLabels = new Map([
  ['antigravity', 'AGY'], ['codex', 'Codex'], ['claude', 'Claude'], ['hermes', 'Hermes'],
  ['opencode', 'OpenCode'], ['pi', 'Pi'], ['hermes_acp', 'Hermes ACP'], ['acp', 'ACP'],
  ['openai_http', 'HTTP'],
]);

export function providerBadgeMeta(provider?: string): { short: string; cls: string } {
  const id = (provider || '').toLowerCase();
  return { short: providerLabels.get(id) || provider || '', cls: providerClass(id) };
}

export function accessLabel(provider: string, mode: string): string {
  return localizedAccessBadge(provider, mode);
}

/** Match route_send for composer sends, which have no explicit API targets. */
export function resolvePreviewTargets(raw: string, seats: SeatConfig[], command?: string, group = false): { targets: SeatConfig[]; isMention: boolean } {
  const text = command === 'discuss' ? '' : command === 'goal' || command === 'btw' ? raw.split('/')[0] : raw;
  const enabled = seats.filter((s) => s.enabled);
  // Group messages select exact handles only in the opening address. Keep slash and legacy parsing intact.
  if (group) {
    let rest = text.trimStart();
    if (!rest.startsWith('@')) return { targets: enabled, isMention: false };
    const chosen = new Set<string>();
    while (rest.startsWith('@')) {
      const prefix = rest.match(/^@([\w.-]+)[:,]?(?=\s|$)[ \t]*/);
      if (!prefix) return { targets: [], isMention: true };
      chosen.add(prefix[1].toLowerCase());
      rest = rest.slice(prefix[0].length);
    }
    const targets = chosen.size === 1 && chosen.has('all') ? enabled : [...chosen].map(name =>
      enabled.find(s => name !== 'user' && name !== 'all' && s.handle === name));
    return { targets: rest.trim() && targets.every(s => !!s) ? targets : [], isMention: true };
  }
  const matches = Array.from(text.matchAll(/(?<![A-Za-z0-9_])@([A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63})/g)).map((m) =>
    m[1].toLowerCase(),
  );
  if (!matches.length) return { targets: enabled, isMention: false };
  const selected = new Map<string, SeatConfig>();
  const aliases: Record<string, string> = { agy: 'antigravity', gemini: 'antigravity', gpt: 'codex', chatgpt: 'codex', openai: 'codex' };
  for (const mention of matches) {
    const token = mention.replace(/\.+$/, '');
    if (['all', 'alle', 'everyone', '全部', '所有'].includes(token)) {
      enabled.forEach(seat => selected.set(seat.handle, seat));
      continue;
    }
    const exact = seats.find(seat => seat.handle.toLowerCase() === token);
    let hits = exact ? [exact] : seats.filter(seat => seat.provider === (aliases[token] || token));
    if (!hits.length) {
      hits = seats.filter(seat => {
        const fields = [seat.model, seat.label, seat.profile].join(' ').toLowerCase();
        return fields.split(/[^a-z0-9.]+/).includes(token) || (token.length >= 3 && fields.includes(token));
      });
    }
    const active = hits.filter(seat => seat.enabled);
    if (active.length !== 1) return { targets: [], isMention: true };
    selected.set(active[0].handle, active[0]);
  }
  return { targets: [...selected.values()], isMention: true };
}


const HTML_ENTITIES: Record<string, string> = {
  '&quot;': '"', '&#34;': '"', '&apos;': "'", '&#39;': "'", '&#x27;': "'",
  '&lt;': '<', '&gt;': '>', '&#x2f;': '/', '&#x2F;': '/', '&amp;': '&',
};

export function decodeHtmlEntities(raw: string): string {
  return raw && raw.includes('&')
    ? raw.replace(/&(?:quot|#34|apos|#39|#x27|amp|lt|gt|#x2[fF]);/g, (e) => HTML_ENTITIES[e] ?? e)
    : raw;
}

export function seatSupportsLiveSteer(handle: string, provider?: string): boolean {
  const steerCmd = (ST.catalog?.slashCommands || []).find((c) => c.name === 'steer');
  const cap = steerCmd?.seat_capabilities?.[handle];
  if (cap !== undefined) return cap.available !== false;
  return provider === 'codex' || provider === 'pi';
}

/** A catalog capability is not a live prompt. AGY binds before session/prompt and may fall back to stream-json. */
export function turnReadyForLiveSteer(handle: string, st: SeatRunState): boolean {
  const provider = st.provider || handle;
  const streaming = st.status === 'streaming' && !!st.thread_id && st.slash !== 'btw';
  if (provider === 'antigravity' || provider === 'agy') return streaming && st.transport === 'agy_acp_stdio';
  // For custom ACP instances the bound transport identifies the actual adapter.
  if (st.transport === 'acp_stdio:agy_acp') return streaming;
  if (provider === 'acp' || provider === 'agy_acp') return !!st.transport?.startsWith('acp_stdio:');
  return true;
}

export function deferPanelRefreshOnBlur(container: HTMLElement | null, refreshFn: () => void): boolean {
  const activeEl = document.activeElement as HTMLElement | null;
  if (
    activeEl &&
    container &&
    container.contains(activeEl) &&
    (activeEl.tagName === 'INPUT' || activeEl.tagName === 'SELECT' || activeEl.tagName === 'TEXTAREA')
  ) {
    if (!activeEl.dataset.concileBlurDeferred) {
      activeEl.dataset.concileBlurDeferred = '1';
      activeEl.addEventListener(
        'blur',
        (ev: FocusEvent) => {
          delete activeEl.dataset.concileBlurDeferred;
          // Delay refresh past mouseup/click settlement (~180ms) and skip only if focus moved to
          // another editable control inside the same panel; non-editable buttons must not drop the refresh.
          const related = ev.relatedTarget as Node | null;
          const delayMs = related && container.contains(related) ? 220 : 140;
          window.setTimeout(() => {
            if (!container.contains(document.activeElement)) {
              refreshFn();
            } else if (!deferPanelRefreshOnBlur(container, refreshFn)) {
              refreshFn();
            }
          }, delayMs);
        },
        { once: true },
      );
    }
    return true;
  }
  return false;
}


export function formatHandoverStep(openStep: any): string {
  if (!openStep) return '—';
  if (typeof openStep === 'string') return openStep;
  if (typeof openStep === 'object') {
    const idx = typeof openStep.index === 'number' ? `#${openStep.index + 1} ` : '';
    const title = String(openStep.title || openStep.name || '').trim();
    const st = String(openStep.status || '').trim();
    return `${idx}${title || 'step'}${st ? ` (${st})` : ''}`.trim();
  }
  return String(openStep);
}

export function formatRemainingBudget(budget: any): string {
  if (!budget || typeof budget !== 'object') return t('interaction.budgetUnlimited');
  const parts: string[] = [];
  if (budget.tokens !== null && budget.tokens !== undefined) {
    parts.push(t('telemetry.tokens', { count: Number(budget.tokens).toLocaleString() }));
  }
  if (budget.usd !== null && budget.usd !== undefined) {
    parts.push(`$${Number(budget.usd).toFixed(2)}`);
  }
  if (budget.seconds !== null && budget.seconds !== undefined) {
    parts.push(`${Math.round(Number(budget.seconds))}s`);
  }
  return parts.length > 0 ? parts.join(' · ') : t('interaction.budgetUnlimited');
}

export function formatTargetPolicy(policy: any): string {
  if (!policy) return '—';
  if (typeof policy === 'string') return policy;
  if (typeof policy === 'object') {
    const mode = String(policy.effective_access_mode || policy.access_mode || 'unknown');
    const hash = String(policy.policy_hash || '').slice(0, 8);
    return hash ? `${mode} (${hash})` : mode;
  }
  return String(policy);
}


export function parseLeadingSlashQuery(text: string): { prefix: string; query: string } | null {
  // Match `/` at start OR right after one or more `@mention ` tokens, before a second space completes args.
  const m = text.match(
    /^((?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*)\/([a-z0-9_:-]*(?:\s+[a-z0-9_:-]*)?)$/i,
  );
  if (!m) return null;
  const query = m[2];
  // Once user typed `/goal something` (where something is not a prefix of a multi-word command), hide popup so Enter sends!
  if (query.includes(' ')) {
    const lower = query.toLowerCase();
    const anyMulti = H.getSlashCatalog().some((c) => c.name.includes(' ') && c.name.toLowerCase().startsWith(lower));
    if (!anyMulti) return null;
  }
  return { prefix: m[1], query };
}

export function detectActiveSlash(text: string): { cmd: string; sub: string } | null {
  const m = text
    .trim()
    .match(/^(?:@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}\s+)*\/([a-z][a-z0-9_:-]*)(?:\s+([\s\S]*))?$/i);
  if (!m) return null;
  const cmd = m[1].toLowerCase();
  const rest = (m[2] || '').trim();
  if (cmd === 'plan') {
    const cleanPlanArg = rest
      .replace(/@[A-Za-z0-9\u4e00-\u9fff][A-Za-z0-9\u4e00-\u9fff._-]{0,63}/g, '')
      .trim()
      .toLowerCase();
    if (cleanPlanArg === 'on' || cleanPlanArg === 'off') return { cmd, sub: cleanPlanArg };
  }
  if (cmd === 'goal') {
    if (!rest || rest.toLowerCase() === 'status') return { cmd, sub: 'status' };
    const head = rest.split(/\s+/, 1)[0].toLowerCase();
    if (head === '--') return { cmd, sub: '' };
    if (head === 'clear' && rest.toLowerCase() === 'clear') return { cmd, sub: 'clear' };
    if (head === 'pause' && rest.toLowerCase() === 'pause') return { cmd, sub: 'pause' };
    if (head === 'resume') return { cmd, sub: 'resume' };
    if (head === 'budget') return { cmd, sub: 'budget' };
    return { cmd, sub: '' };
  }
  return { cmd, sub: '' };
}


export function slashProviderBadgeClass(badge: string): string {
  const low = badge.toLowerCase();
  if (low.includes('agy') || low.includes('antigravity')) return ' agy';
  if (low.includes('codex')) return ' codex';
  if (low.includes('claude')) return ' claude';
  if (low.includes('opencode')) return ' opencode';
  if (low.includes('acp')) return ' acp';
  if (low === 'pi' || low.startsWith('pi ')) return ' pi';
  return '';
}


export function safeRandomUuid(): string {
  const c = globalThis.crypto as Crypto | undefined;
  if (c?.randomUUID) return c.randomUUID();
  if (c?.getRandomValues) {
    const b = new Uint8Array(16);
    c.getRandomValues(b);
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    const h = Array.from(b, (v) => v.toString(16).padStart(2, '0')).join('');
    return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
  }
  return `req_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}

export async function safeDigestHex(input: string): Promise<string> {
  const c = globalThis.crypto as Crypto | undefined;
  if (c?.subtle?.digest) {
    const digest = await c.subtle.digest('SHA-256', new TextEncoder().encode(input));
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
  }
  let h1 = 0xdeadbeef ^ input.length;
  let h2 = 0x41c6ce57 ^ input.length;
  for (let i = 0; i < input.length; i++) {
    const ch = input.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return `${(h1 >>> 0).toString(16).padStart(8, '0')}${(h2 >>> 0).toString(16).padStart(8, '0')}`;
}

