import { getLocale, localizedAccessBadge, t } from './i18n';
import { D, H, S } from './state';
import type { SeatConfig } from './types';

export function formatTime(ts: number): string {
  if (!ts) return '';
  try {
    return new Date(ts * 1000).toLocaleTimeString(getLocale(), { hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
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

export function showToast(message: string): void {
  if (!D.elToast) {
    D.elToast = document.createElement('div');
    D.elToast.className = 'concile-toast';
    document.body.appendChild(D.elToast);
  }
  D.elToast.textContent = message;
  D.elToast.classList.add('visible');
  if (S.toastTimer !== null) window.clearTimeout(S.toastTimer);
  S.toastTimer = window.setTimeout(() => {
    D.elToast?.classList.remove('visible');
  }, 2000);
}

export async function copyTextToClipboard(text: string): Promise<boolean> {
  if (!text) return false;
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fallback for restricted iframe contexts
  }
  try {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand('copy');
    ta.remove();
    return ok;
  } catch {
    return false;
  }
}


export function shortModelTag(cfg: SeatConfig): string {
  const m = (cfg.model || cfg.profile || cfg.provider || '').trim();
  if (!m) return cfg.provider;
  const parts = m.split(/[-_/]/).filter(Boolean);
  return parts.length >= 2 ? parts.slice(-1)[0] : m;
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
  return 'prov-hermes';
}

export function providerBadgeMeta(provider?: string): { icon: string; short: string; cls: string } {
  const p = (provider || '').toLowerCase();
  if (p === 'antigravity') return { icon: '✦', short: 'AGY', cls: 'prov-antigravity' };
  if (p === 'codex') return { icon: '◈', short: 'Codex', cls: 'prov-codex' };
  if (p === 'claude') return { icon: '✳', short: 'Claude', cls: 'prov-claude' };
  if (p === 'opencode') return { icon: '⌘', short: 'OpenCode', cls: 'prov-opencode' };
  if (p === 'pi') return { icon: 'π', short: 'Pi', cls: 'prov-pi' };
  if (p === 'hermes_acp') return { icon: '⚡⇄', short: 'Hermes ACP', cls: 'prov-hermes_acp' };
  if (p === 'acp') return { icon: '⇄', short: 'ACP', cls: 'prov-acp' };
  return { icon: '⚡', short: 'Hermes', cls: 'prov-hermes' };
}

export function accessLabel(provider: string, mode: string): string {
  return localizedAccessBadge(provider, mode);
}

export function resolvePreviewTargets(text: string, seats: SeatConfig[]): { targets: SeatConfig[]; isMention: boolean } {
  const enabled = seats.filter((s) => s.enabled);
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
          // Delay refresh past mouseup/click settlement (~180ms) and skip if focus moved to
          // another button/control inside the same panel (e.g. clicking Submit/Cancel in a banner).
          const related = ev.relatedTarget as Node | null;
          const delayMs = related && container.contains(related) ? 220 : 140;
          window.setTimeout(() => {
            if (!container.contains(document.activeElement)) {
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
  if (cmd === 'plan' && /^(on|off)$/i.test(rest)) return { cmd, sub: rest.toLowerCase() };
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

