/**
 * Message search (plan 5E over the 5A `search` action): a modal with a query box, an optional
 * "this chat only" scope, paged results (`has_more`), highlighted snippets and jump-to-message.
 *
 * Snippets are server text: they are split at the highlight markers (U+0002 open, U+0003 close) into
 * text nodes and `<mark>` elements and never parsed as HTML.
 */
import { t } from './i18n';
import { D, H, S, ST, store } from './state';
import type { SearchHit, SearchPage } from './types';
import { formatRelativeAge, mk, openModal, showToast } from './utils';

const PAGE_SIZE = 20;
const DEBOUNCE_MS = 300;

export interface SnippetPart {
  text: string;
  hit: boolean;
}

/** Splits `snippet` at the markers; stray or unbalanced markers are dropped, never rendered. */
export function splitSnippet(snippet: string, open = '\u0002', close = '\u0003'): SnippetPart[] {
  const parts: SnippetPart[] = [];
  let hit = false;
  let buf = '';
  const flush = () => {
    if (buf) parts.push({ text: buf, hit });
    buf = '';
  };
  for (const ch of snippet) {
    if (ch === open || ch === close) {
      flush();
      hit = ch === open;
    } else {
      buf += ch;
    }
  }
  flush();
  return parts;
}

function snippetNode(snippet: string, page: SearchPage): HTMLElement {
  const el = mk('span', 'search-snippet');
  for (const part of splitSnippet(snippet, page.highlight?.open, page.highlight?.close)) {
    el.append(part.hit ? mk('mark', undefined, part.text) : document.createTextNode(part.text));
  }
  return el;
}

/** Scrolls to the committed message `seq` and focuses it; tells the user when it is not in the loaded history. */
export function revealEvent(seq: number): boolean {
  const el = D.elHistoryZone?.querySelector<HTMLElement>(`[data-seq="${seq}"]`);
  if (!el) {
    showToast(t('search.notLoaded'));
    return false;
  }
  S.scrollCtrl?.setFollowing(false);
  el.tabIndex = -1;
  el.scrollIntoView({ block: 'center' });
  el.focus({ preventScroll: true });
  el.classList.add('search-flash');
  window.setTimeout(() => el.classList.remove('search-flash'), 2000);
  return true;
}

/** A hit in another room: switch there and reveal the message once that room's snapshot is applied. */
function jumpTo(hit: SearchHit): void {
  if (ST.currentRoom?.room_id === hit.room_id) {
    revealEvent(hit.seq);
    return;
  }
  const off = store.subscribe((s) => s.currentRoom?.room_id, (roomId) => {
    if (roomId !== hit.room_id) return;
    off();
    window.requestAnimationFrame(() => revealEvent(hit.seq));
  });
  H.switchRoom(hit.room_id);
}

export function openSearch(): void {
  if (document.querySelector('dialog.search-dialog')) return;
  openModal({
    title: t('search.title'),
    className: 'search-dialog',
    build: (body, close) => {
      const form = mk('form', 'search-form');
      form.setAttribute('role', 'search');
      const input = mk('input', 'search-input');
      input.type = 'search';
      input.placeholder = t('search.placeholder');
      input.setAttribute('aria-label', t('search.title'));
      input.maxLength = 256;
      const scopeLabel = mk('label', 'search-scope');
      const scope = mk('input');
      scope.type = 'checkbox';
      scope.checked = Boolean(ST.currentRoom);
      scope.disabled = !ST.currentRoom;
      scopeLabel.append(scope, ` ${t('search.scopeRoom')}`);
      form.append(input, scopeLabel);
      const status = mk('p', 'search-status');
      status.setAttribute('role', 'status');
      status.setAttribute('aria-live', 'polite');
      const list = mk('ul', 'search-results');
      list.setAttribute('aria-label', t('search.title'));
      const more = mk('button', 'btn search-more', t('search.more'));
      more.hidden = true;
      body.append(form, status, list, more);

      let seq = 0;
      let timer: number | null = null;
      let shown = 0;
      const run = async (offset: number) => {
        const query = input.value.trim();
        const mine = ++seq;
        if (!query) {
          list.replaceChildren();
          status.textContent = '';
          more.hidden = true;
          return;
        }
        status.textContent = t('search.searching');
        more.disabled = true;
        try {
          const page = (await H.dispatch({
            action: 'search',
            query,
            limit: PAGE_SIZE,
            offset,
            ...(scope.checked && ST.currentRoom ? { room_id: ST.currentRoom.room_id } : {}),
          })) as SearchPage;
          if (mine !== seq) return;
          if (offset === 0) {
            list.replaceChildren();
            shown = 0;
          }
          for (const hit of page.hits || []) list.appendChild(hitItem(hit, page, close));
          shown += (page.hits || []).length;
          status.textContent = shown ? t('search.resultsCount', { count: shown }) : t('search.noHits');
          more.hidden = !page.has_more;
          more.disabled = false;
          more.onclick = () => void run(offset + PAGE_SIZE);
        } catch (err: any) {
          if (mine !== seq) return;
          status.textContent = String(err?.message || err);
          more.hidden = true;
        }
      };
      form.onsubmit = (e) => {
        e.preventDefault();
        if (timer !== null) window.clearTimeout(timer);
        void run(0);
      };
      input.oninput = () => {
        if (timer !== null) window.clearTimeout(timer);
        timer = window.setTimeout(() => void run(0), DEBOUNCE_MS);
      };
      scope.onchange = () => void run(0);
      // Arrow keys move between the query box and the hits.
      body.addEventListener('keydown', (e) => {
        if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return;
        const items = [input, ...Array.from(list.querySelectorAll<HTMLButtonElement>('button.search-hit'))];
        const idx = items.indexOf(document.activeElement as HTMLButtonElement);
        if (idx < 0) return;
        e.preventDefault();
        items[Math.max(0, Math.min(items.length - 1, idx + (e.key === 'ArrowDown' ? 1 : -1)))]?.focus();
      });
      queueMicrotask(() => input.focus());
    },
  });
}

function hitItem(hit: SearchHit, page: SearchPage, close: () => void): HTMLLIElement {
  const li = mk('li');
  const btn = mk('button', 'search-hit');
  const meta = mk('span', 'search-hit-meta', t('search.hitMeta', {
    room: hit.room_title || hit.room_id,
    seat: hit.author_seat,
    age: formatRelativeAge(hit.created_at),
  }));
  btn.append(meta, snippetNode(hit.snippet, page));
  btn.onclick = () => {
    close();
    jumpTo(hit);
  };
  li.appendChild(btn);
  return li;
}

/** Global shortcut: Ctrl+K / Cmd+K opens the search. */
export function bindSearchShortcut(): void {
  document.addEventListener('keydown', (e) => {
    if ((e.ctrlKey || e.metaKey) && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      openSearch();
    }
  });
}
