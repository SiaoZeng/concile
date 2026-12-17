import { summarizeSeatContext } from './composer';
import { getLocale, localizedSeatStatus, t } from './i18n';
import { D, H, S, ST } from './state';
import type { Room } from './types';
import { accessLabel, mk, providerBadgeMeta, stripModelPath } from './utils';
import { avatar, icon } from './visual';

let rail: HTMLElement;
let toggle: HTMLButtonElement;
let stop: HTMLButtonElement;
let summary: HTMLElement;
let wide: MediaQueryList;
let preference: boolean | undefined;
let last = '';

function visibility(): void {
  const open = preference ?? (wide.matches && ST.currentRoom?.layout !== 'split');
  rail.hidden = !open;
  toggle.setAttribute('aria-expanded', String(open));
}

export function mountActivity(main: HTMLElement): void {
  wide = matchMedia('(min-width: 1250px)');
  wide.addEventListener('change', visibility);
  const bar = mk('div', 'runbar');
  D.elRunMode = mk('div', 'run-mode');
  summary = mk('span', 'run-summary');
  stop = mk('button', 'btn btn-danger');
  stop.hidden = true;
  stop.onclick = () => {
    const room = ST.currentRoom;
    if (!room || S.stoppingRooms.has(room.room_id)) return;
    const pending = H.requestStop(room.room_id);
    updateActivity(room);
    void pending.finally(() => { if (ST.currentRoom) updateActivity(ST.currentRoom); });
  };
  toggle = mk('button', 'rail-toggle');
  toggle.setAttribute('aria-controls', 'activity');
  toggle.onclick = () => {
    preference = rail.hidden;
    visibility();
  };
  rail = mk('aside', 'rail');
  rail.id = 'activity';
  bar.append(D.elRunMode, summary, stop, toggle);
  main.append(bar, rail);
  visibility();
}

export function updateActivity(room: Room): void {
  if (!rail) return;
  visibility();
  const runs = ST.activeRuns.filter(r => r.status === 'running');
  const live = runs.flatMap(r => Object.entries(r.seat_states || {}))
    .filter(([, s]) => ['queued','running','streaming'].includes(s.status));
  const waiting = live.filter(([, s]) => s.status === 'queued').map(([h]) => '@' + h);
  const queued = waiting.length;
  const stopping = S.stoppingRooms.has(room.room_id);
  const seats = room.seat_configs.filter(c => c.enabled || live.some(([h]) => h === c.handle));
  const rows = seats.map(c => {
    const states = live.filter(([h]) => h === c.handle).map(([, s]) => s);
    const current = states.find(s => s.status !== 'queued') ?? states[0];
    const policy = ST.effectiveSeatPolicies[c.handle];
    const usage = ST.seatSessions.find(s => s.seat_handle === c.handle)?.last_usage;
    const effective = current?.effective_access_mode || (!current && policy?.enforceable &&
      policy.configured_access_mode === c.access_mode && !policy.blocked && policy.effective_access_mode);
    return {
      handle: c.handle, provider: current?.provider || c.provider, model: current?.model || c.model,
      status: current ? stopping ? t('msg.statusStopping') : localizedSeatStatus(current.status) : t('shell.idle'),
      effort: current?.effort || c.effort,
      access: effective ? accessLabel(current?.provider || c.provider, effective) :
        (!current && policy?.blocked ? t('work.blocked') : '—'),
      context: summarizeSeatContext(usage, Number(usage?.modelContextWindow ?? usage?.context_window ?? 0)),
    };
  });
  const key = JSON.stringify([getLocale(), rows, live.length, waiting, runs.length, stopping]);
  if (key === last) return;
  last = key;
  const title = t('shell.activity');
  toggle.setAttribute('aria-label', title);
  toggle.replaceChildren(icon('pulse'), mk('span', '', title));
  rail.setAttribute('aria-label', title);
  summary.textContent = runs.length ? t('shell.running', { n: live.length - queued, q: queued }) : t('shell.idle');
  stop.hidden = !runs.length;
  stop.disabled = stopping;
  stop.textContent = stopping ? t('composer.stopping') : t('composer.stop');
  rail.replaceChildren(mk('h2', '', title));
  for (const row of rows) {
    const box = mk('section');
    const name = mk('strong', '', `@${row.handle}`);
    name.prepend(avatar(row.provider));
    box.append(mk('b', '', row.status), name, mk('div', 'model', stripModelPath(row.model || '')),
      mk('b', '', row.effort), mk('div', '', providerBadgeMeta(row.provider).short));
    if (row.context) {
      box.append(mk('div', row.context.level, row.context.label));
      if (row.context.percent !== undefined) {
        const meter = mk('progress');
        meter.max = 100;
        meter.value = row.context.percent;
        meter.setAttribute('aria-label', row.context.label);
        box.append(meter);
      }
    }
    rail.append(box);
  }
  const queue = mk('section');
  const count = mk('h3', '', t('shell.waiting'));
  count.prepend(mk('span', '', String(queued)));
  queue.append(count, mk('div', '', waiting.join(', ') || t('shell.emptyQueue')));
  const access = mk('section', 'access-list');
  access.append(mk('strong', '', t('shell.access')));
  for (const row of rows) {
    const line = mk('div', '', '@' + row.handle);
    line.append(mk('span', '', row.access));
    access.append(line);
  }
  rail.append(queue, access);
}
