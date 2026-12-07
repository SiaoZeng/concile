import { t } from './i18n';
import { app, S, ST, store } from './state';

export function extractAndStripUrlCapability(): string {
  try {
    const rawHash = (window.location.hash || '').replace(/^#/, '');
    if (!rawHash) return '';
    const params = new URLSearchParams(rawHash);
    const cap = (params.get('cap') || '').trim();
    if (cap) {
      // Immediately scrub the one-time capability from the URL fragment before any network call.
      window.history.replaceState(null, '', window.location.pathname + window.location.search);
    }
    return cap;
  } catch {
    return '';
  }
}

export async function exchangeHttpCapability(cap: string): Promise<boolean> {
  try {
    const resp = await fetch('/api/session/exchange', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ capability: cap }),
      cache: 'no-store',
      credentials: 'same-origin',
    });
    if (!resp.ok) return false;
    const exchanged = await resp.json();
    if (typeof exchanged.session_proof !== 'string' || !exchanged.session_proof) return false;
    S.sessionProof = exchanged.session_proof;
    try { sessionStorage.setItem('concile.webProof', S.sessionProof); } catch { /* available in memory until reload */ }
    return true;
  } catch {
    return false;
  }
}

export async function callServerTool(name: string, args: Record<string, any>, signal?: AbortSignal): Promise<any> {
  if (S.transportMode === 'http') {
    const resp = await fetch('/api/tool', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Concile-Proof': S.sessionProof },
      body: JSON.stringify({ name, arguments: args }),
      cache: 'no-store',
      credentials: 'same-origin',
      signal,
    });
    let data: any = null;
    try {
      data = await resp.json();
    } catch {
      data = null;
    }
    if (resp.status === 401) {
      if (S.pollTimer !== null) {
        window.clearTimeout(S.pollTimer);
        S.pollTimer = null;
      }
      store.set({ httpAuthRequired: true });
      const err: any = new Error(String(data?.error || t('auth.requiredTitle')));
      err.status = 401;
      throw err;
    }
    if (!resp.ok || data?.isError) {
      const msg = data?.structuredContent?.error || data?.error || `HTTP ${resp.status}`;
      throw Object.assign(new Error(String(msg)), {
        serverReplied: true, requestStatus: data?.structuredContent?.request_status,
      });
    }
    if (data === null) throw new TypeError(t('error.loadFailed'));
    if (ST.httpAuthRequired || ST.httpAuthError) store.set({ httpAuthRequired: false, httpAuthError: '' });
    return data;
  }
  // MCP Apps transport: normalize in-band tool errors (`isError`) into the same thrown shape as HTTP,
  // so every caller (polls, catalog, dispatch) handles failures identically. Abort signals cancel the
  // host request (the bridge emits `notifications/cancelled`).
  const res: any = await app.callServerTool({ name, arguments: args }, signal ? { signal } : undefined);
  if (res?.isError) {
    const sc = res.structuredContent;
    const msg = sc?.error || res.content?.find?.((c: any) => c?.type === 'text')?.text || t('error.loadFailed');
    throw Object.assign(new Error(String(msg)), { serverReplied: true, requestStatus: sc?.request_status });
  }
  return res;
}
