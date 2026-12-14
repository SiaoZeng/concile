/**
 * Cost dashboard (plan 5E): tokens and cost of the current chat per seat and per provider instance, summed
 * from the normalized usage every reply event carries (`metadata.usage` input/output/total tokens,
 * `metadata.cost_usd` when `metadata.cost_reported`; see `SeatTurn._measure_usage`).
 *
 * No server storage: the sums cover the events of the loaded snapshot (the latest `event_limit` events), and
 * the dialog says so. Group strictly by the instance recorded at reply time. The empty key groups legacy
 * replies without that evidence, even if a seat with the same handle still exists.
 */
import { getLocale, t } from './i18n';
import { S, ST } from './state';
import type { ConcileEvent } from './types';
import { mk, openModal } from './utils';

export interface UsageRow {
  key: string;
  turns: number;
  inputTokens: number;
  outputTokens: number;
  totalTokens: number;
  missingSplit?: boolean;
  missingTotal?: boolean;
  costUsd: number;
  /** Replies whose provider reported no cost (their cost is unknown, not zero). */
  unpricedTurns: number;
}

export interface UsageSummary {
  bySeat: UsageRow[];
  byInstance: UsageRow[];
  total: UsageRow;
  /** Events the sums were computed from (the loaded history). */
  eventsScanned: number;
}

const REPLY_KINDS = new Set(['proposal', 'critique']);

const emptyRow = (key: string): UsageRow =>
  ({ key, turns: 0, inputTokens: 0, outputTokens: 0, totalTokens: 0, costUsd: 0, unpricedTurns: 0 });

const num = (v: unknown): number => {
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) && n > 0 ? n : 0;
};

/** Thread counters and the last context sample must never be charged as a turn. */
export function turnUsage(raw: Record<string, any>): Record<string, any> {
  return raw.token_scope === 'thread' ? { ...raw.turn_usage, total_tokens: raw.turn_tokens } : raw;
}

function addTo(row: UsageRow, raw: Record<string, unknown>, cost: number | null): void {
  row.turns += 1;
  const usage = turnUsage(raw);
  if (raw.token_scope === 'thread') {
    if (usage.input_tokens == null || usage.output_tokens == null) row.missingSplit = true;
    if (usage.total_tokens == null) row.missingTotal = true;
  }
  const input = num(usage.input_tokens);
  const output = num(usage.output_tokens);
  row.inputTokens += input;
  row.outputTokens += output;
  row.totalTokens += num(usage.total_tokens) || input + output;
  if (cost === null) row.unpricedTurns += 1;
  else row.costUsd += cost;
}

/** Sums the replies of `events` per seat and per instance; rows are sorted by cost, then tokens. */
export function aggregateUsage(events: readonly ConcileEvent[]): UsageSummary {
  const bySeat = new Map<string, UsageRow>();
  const byInstance = new Map<string, UsageRow>();
  const total = emptyRow('');
  const keyOf = (ev: ConcileEvent) => JSON.stringify([ev.metadata?.run_id, ev.metadata?.seat_handle || ev.author_seat]);
  const charged = new Set(events.filter(ev => REPLY_KINDS.has(ev.kind) && ev.metadata?.cost_reported).map(keyOf));
  for (const ev of events) {
    const meta = ev.metadata || {};
    if (ev.author_seat === 'user' || !meta.run_id) continue;
    if (!REPLY_KINDS.has(ev.kind)) {
      if (!meta.terminal_notice || !meta.cost_reported || charged.has(keyOf(ev))) continue;
      charged.add(keyOf(ev));
    }
    const usage = meta.usage && typeof meta.usage === 'object' ? (meta.usage as Record<string, unknown>) : {};
    const cost = meta.cost_reported === true && Number.isFinite(Number(meta.cost_usd)) ? Math.max(0, Number(meta.cost_usd)) : null;
    const instance = typeof meta.instance === 'string' ? meta.instance.trim() : '';
    for (const [map, key] of [[bySeat, meta.seat_handle || ev.author_seat], [byInstance, instance]] as const) {
      let row = map.get(key);
      if (!row) map.set(key, (row = emptyRow(key)));
      addTo(row, usage, cost);
    }
    addTo(total, usage, cost);
  }
  const sorted = (m: Map<string, UsageRow>) =>
    [...m.values()].sort((a, b) => b.costUsd - a.costUsd || b.totalTokens - a.totalTokens || a.key.localeCompare(b.key));
  return { bySeat: sorted(bySeat), byInstance: sorted(byInstance), total, eventsScanned: events.length };
}

function formatUsd(v: number): string {
  return new Intl.NumberFormat(getLocale(), {
    style: 'currency', currency: 'USD', minimumFractionDigits: 2, maximumFractionDigits: v > 0 && v < 1 ? 4 : 2,
  }).format(v);
}

function usageTable(rows: UsageRow[], total: UsageRow, keyHeader: string, keyLabel: (k: string) => string): HTMLTableElement {
  const nf = new Intl.NumberFormat(getLocale());
  const table = mk('table', 'costs-table');
  const head = mk('tr');
  for (const h of [keyHeader, t('costs.turns'), t('costs.input'), t('costs.output'), t('costs.total'), t('costs.cost')]) {
    const th = mk('th', undefined, h);
    th.scope = 'col';
    head.appendChild(th);
  }
  table.createTHead().appendChild(head);
  const body = table.createTBody();
  const line = (row: UsageRow, label: string, cls?: string) => {
    const tr = mk('tr', cls);
    const th = mk('th', undefined, label);
    th.scope = 'row';
    const cost = row.turns === row.unpricedTurns ? '—' : formatUsd(row.costUsd);
    const costCell = mk('td', 'num', row.unpricedTurns && row.turns !== row.unpricedTurns ? `${cost}*` : cost);
    if (row.unpricedTurns) costCell.title = t('costs.unpriced', { count: row.unpricedTurns });
    const cell = (n: number, partial?: boolean) =>
      mk('td', 'num', partial ? n ? `≥${nf.format(n)}` : '—' : nf.format(n));
    tr.append(th, cell(row.turns), cell(row.inputTokens, row.missingSplit),
      cell(row.outputTokens, row.missingSplit), cell(row.totalTokens, row.missingTotal), costCell);
    return tr;
  };
  for (const row of rows) body.appendChild(line(row, keyLabel(row.key)));
  table.createTFoot().appendChild(line(total, t('costs.sum'), 'costs-sum'));
  return table;
}

/** WAI-ARIA tabs with a roving tabindex: arrows, Home and End move and activate. */
function buildTabs(container: HTMLElement, tabs: Array<{ id: string; label: string; panel: () => HTMLElement }>): void {
  const list = mk('div', 'tabs');
  list.setAttribute('role', 'tablist');
  const panel = mk('div', 'tab-panel');
  panel.setAttribute('role', 'tabpanel');
  panel.tabIndex = 0;
  const buttons = tabs.map((tab, i) => {
    const b = mk('button', 'tab', tab.label);
    b.type = 'button';
    b.id = `costs-tab-${tab.id}`;
    b.setAttribute('role', 'tab');
    b.setAttribute('aria-controls', 'costs-panel');
    b.onclick = () => select(i, false);
    return b;
  });
  panel.id = 'costs-panel';
  const select = (i: number, focus: boolean) => {
    buttons.forEach((b, j) => {
      b.setAttribute('aria-selected', String(i === j));
      b.tabIndex = i === j ? 0 : -1;
    });
    panel.setAttribute('aria-labelledby', buttons[i].id);
    panel.replaceChildren(tabs[i].panel());
    if (focus) buttons[i].focus();
  };
  list.addEventListener('keydown', (e) => {
    const cur = buttons.indexOf(document.activeElement as HTMLButtonElement);
    if (cur < 0) return;
    const n = buttons.length;
    const next = e.key === 'ArrowRight' ? (cur + 1) % n : e.key === 'ArrowLeft' ? (cur - 1 + n) % n
      : e.key === 'Home' ? 0 : e.key === 'End' ? n - 1 : -1;
    if (next < 0) return;
    e.preventDefault();
    select(next, true);
  });
  list.append(...buttons);
  container.append(list, panel);
  select(0, false);
}

export function openCostDashboard(): void {
  const room = ST.currentRoom;
  if (!room || document.querySelector('dialog.costs-dialog')) return;
  const summary = aggregateUsage(S.allEvents);
  const seatLabel = new Map((room.seat_configs || []).map((c) => [c.handle, c.label || c.handle]));
  const instanceLabel = new Map((ST.catalog?.providerInstances || []).map((i) => [i.instance_id, i.label || i.instance_id]));
  openModal({
    title: t('costs.title', { room: room.title }),
    className: 'costs-dialog',
    build: (body) => {
      body.appendChild(mk('p', 'costs-scope', t('costs.scope', { count: summary.eventsScanned })));
      if (!summary.total.turns) {
        body.appendChild(mk('p', 'costs-empty', t('costs.empty')));
        return;
      }
      buildTabs(body, [
        {
          id: 'seat',
          label: t('costs.bySeat'),
          panel: () => usageTable(summary.bySeat, summary.total, t('costs.seat'),
            (k) => (seatLabel.get(k) && seatLabel.get(k) !== k ? `@${k} · ${seatLabel.get(k)}` : `@${k}`)),
        },
        {
          id: 'instance',
          label: t('costs.byInstance'),
          panel: () => usageTable(summary.byInstance, summary.total, t('costs.instance'),
            (k) => k ? instanceLabel.get(k) || k : t('costs.unknownInstance')),
        },
      ]);
      if (summary.total.unpricedTurns) {
        body.appendChild(mk('p', 'costs-note', t('costs.unpriced', { count: summary.total.unpricedTurns })));
      }
    },
  });
}
