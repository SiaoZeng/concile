/** Read-only access to earlier room records. No model calls or state transitions. */
import { getLocale, t } from './i18n';
import { callServerTool } from './transport';
import { ST, store } from './state';
import type { WorkItem } from './types';
import { mk, openModal } from './utils';

const states = {
  draft: 'work.held', pending: 'work.pending', forwarded: 'work.forwarded', acknowledged: 'work.acknowledged',
  running: 'work.running', waiting: 'work.waiting', blocked: 'work.blocked', review: 'work.review',
  completed: 'work.completed', failed: 'work.failed', cancelled: 'work.cancelled',
} as const;
const kinds = { request: 'work.request', job: 'work.job', decision: 'work.decision' } as const;
const seat = (id: string) => id === 'user' ? t('msg.you') : '@' + id;
const date = (seconds: number) => new Date(seconds * 1000).toLocaleString(getLocale());

function record(item: WorkItem) {
  const card = mk('details');
  const state = item.kind === 'decision' && item.state === 'completed' ? 'work.approved'
    : item.kind === 'decision' && item.state === 'failed' ? 'work.denied' : states[item.state];
  const heading = mk('summary', undefined, [
    t(kinds[item.kind]), t(state), seat(item.source) + ' → ' + seat(item.target),
  ].join(' · '));
  heading.append(mk('span', 'work-summary', item.summary));
  card.append(heading, mk('p', 'work-meta', [
    item.item_id, t('work.revision', { n: item.revision }), t('work.changed', { at: date(item.updated_at) }),
    item.origin_seq && '#' + item.origin_seq,
  ].filter(Boolean).join(' · ')));
  for (const [key, value] of [
    ['work.reference', item.reference], ['work.resource', item.resource],
    ['work.due', item.due_at && date(item.due_at)], ['work.depends', item.depends_on],
    ['work.duplicate', item.duplicate_of],
  ] as const) {
    if (value) card.append(mk('p', undefined, t(key) + ' · ' + value));
  }
  if (item.detail) card.append(mk('p', 'work-detail', item.detail));
  return card;
}

// The offset counts whole records. A single record may span several MCP responses.
async function page(roomId: string, offset: number, signal: AbortSignal): Promise<WorkItem[]> {
  const fragments: string[] = [];
  let count = 1;
  for (let i = 0; i < count; ++i) {
    const { structuredContent: data } = await callServerTool('concile_app_state', {
      room_id: roomId, work_page: offset, ...(i && { work_chunk: i }),
    }, signal);
    if (data?.room_id !== roomId || data.work_page !== offset || data.work_stamp !== ST.workStamp ||
        data.work_total !== ST.workTotal) throw new Error(t('error.loadFailed'));
    if (!i && data.work_items?.length) return data.work_items;
    if (!i) count = data.work_chunk_count;
    if (!Number.isSafeInteger(count) || count < 1 || data.work_chunk_count !== count ||
        data.work_chunk !== i || typeof data.work_json_chunk !== 'string') throw new Error(t('error.loadFailed'));
    fragments.push(data.work_json_chunk);
  }
  return [JSON.parse(fragments.join(''))];
}

function showArchive(roomId: string) {
  const room = ST.currentRoom;
  if (room?.room_id !== roomId) return;
  const abort = new AbortController();
  const dlg = openModal({
    title: t('work.archive') + ' · ' + room.title, className: 'work-archive',
    build(body) {
      const list = mk('div');
      const more = mk('button', 'btn work-more', t('search.more'));
      const error = mk('div');
      error.setAttribute('role', 'alert');
      body.append(mk('p', 'work-meta', t('work.readOnly')), list, error, more);
      async function load() {
        const offset = list.childElementCount;
        more.disabled = true;
        error.textContent = '';
        list.setAttribute('aria-busy', 'true');
        try {
          const items = await page(roomId, offset, abort.signal);
          if (abort.signal.aborted || roomId !== ST.currentRoom?.room_id) return;
          if (!Array.isArray(items) || !items.length || items.some(item => item.room_id !== roomId) ||
              items.length + offset > ST.workTotal) throw new Error(t('error.loadFailed'));
          const cards = items.map(record);
          list.append(...cards);
          more.hidden = list.childElementCount >= ST.workTotal;
          if (offset) cards[0].querySelector('summary')?.focus();
        } catch (err) {
          if (!abort.signal.aborted) error.textContent = err instanceof Error ? err.message : String(err);
        } finally {
          list.removeAttribute('aria-busy');
          more.disabled = false;
        }
      }
      more.onclick = load;
      void load();
    },
  });
  const stop = store.subscribe(s => [s.currentRoom?.room_id, s.workStamp, s.workTotal].join('|'), () => dlg.close());
  dlg.addEventListener('close', () => { abort.abort(); stop(); }, { once: true });
}

export function archiveButton(roomId: string) {
  const button = mk('button', 'btn', t('work.archive'));
  button.id = 'concile-work-archive';
  button.dataset.ifocus = 'work-archive';
  button.setAttribute('aria-haspopup', 'dialog');
  button.onclick = () => showArchive(roomId);
  return button;
}
