/** One room's durable work and unconfirmed directions. Only explicit actions dispatch. */
import { getLocale, t, type MessageKey } from './i18n';
import { callServerTool } from './transport';
import { H, ST, store, hasRunningRun } from './state';
import type { WorkDraft, WorkItem, WorkState } from './types';
import { accessLabel, confirmDialog, formatElapsed, mk, openModal } from './utils';

const states = {
  draft: 'work.held', pending: 'work.pending', forwarded: 'work.forwarded', acknowledged: 'work.acknowledged',
  running: 'work.running', waiting: 'work.waiting', blocked: 'work.blocked', review: 'work.review',
  completed: 'work.completed', failed: 'work.failed', cancelled: 'work.cancelled',
} as const;
const kinds = { request: 'work.request', job: 'work.job', decision: 'work.decision' } as const;
const checks: Record<string, MessageKey> = {
  active: 'work.scheduled', claimed: 'work.claimed', paused: 'work.paused', completed: 'work.completed',
  expired: 'work.expired', dispatching: 'work.dispatching', budget_limited: 'work.budget',
  policy_blocked: 'work.policy', needs_reconcile: 'work.reconcile', cancelled: 'work.cancelled',
};

const ended = (w: WorkItem) => !!w.draft_seen_seq || ['completed', 'failed', 'cancelled'].includes(w.state);
const seat = (id: string) => id === 'user' ? t('msg.you') : '@' + id;
const route = (w: WorkItem | WorkDraft) => seat(w.source) + ' → ' + seat(w.target);
const seats = () => ST.currentRoom?.seat_configs.filter(c => c.enabled).map(c => c.handle) ?? [];
const date = (seconds: number) => new Date(seconds * 1000).toLocaleString(getLocale());
const revision = (w: WorkItem) => w.item_id + ' · ' + t('work.revision', { n: w.revision });

export function openWorkCount(): number {
  return ST.workDrafts.length + (ST.workOpen >= 0 ? ST.workOpen : ST.workItems.filter(w => !ended(w)).length);
}

export function workButton(roomId: string, count = 0) {
  const button = mk('button', 'work-btn', t('work.open'));
  button.id = 'concile-work-btn';
  button.dataset.room = roomId;
  button.setAttribute('aria-haspopup', 'dialog');
  button.onclick = () => { if (ST.currentRoom?.room_id === roomId) openWork(); };
  if (count) button.append(mk('span', undefined, String(count)));
  return button;
}

function label(w: WorkItem, state: WorkState, action = false): string {
  if (action && state === w.state) return t('work.refresh', { state: t(states[state]) });
  if (action && w.state === 'draft') return t(state === 'pending' ? 'work.release' : 'work.discard');
  if (action && state === 'cancelled') return t('work.untrack');
  if (action && w.kind === 'job' && state === 'completed') return t('work.accept');
  if (w.kind === 'decision') {
    if (state === 'completed') return t(action ? 'interaction.approveBtn' : 'work.approved');
    if (state === 'failed') return t(action ? 'interaction.denyBtn' : 'work.denied');
  }
  if (state === 'pending' && w.forward_claimed) return t('work.unconfirmed');
  return t(states[state]);
}

function field(name: string, text: string, control: HTMLElement): HTMLLabelElement {
  const wrapper = mk('label', 'work-field', text);
  control.setAttribute('name', name);
  wrapper.append(control);
  return wrapper;
}

function options(select: HTMLSelectElement, values: string[], name: (id: string) => string) {
  const before = select.value;
  select.replaceChildren(...values.map(id => new Option(name(id), id)));
  if (values.includes(before)) select.value = before;
}

function saveButton(label: string) {
  const btn = mk('button', 'btn btn-primary', label);
  btn.type = 'submit';
  return btn;
}

// Snapshot policies include plan mode and worktree restrictions. Never substitute configured access.
function paidScope(targets: string[], hint: string, kind: 'auto' | 'status' | 'check') {
  const room = ST.currentRoom!;
  const limit = room.auto_max_rounds ?? 12;
  return [hint, kind === 'auto' && (limit ? t('provider.autoRoundsOption', {n:limit}) : t('provider.autoRoundsUnlimited')),
    ...targets.map(h => {
      const policy = ST.effectiveSeatPolicies[h];
      const mode = policy?.effective_access_mode;
      const cfg = room.seat_configs.find(c => c.enabled && c.handle === h);
      if (!cfg || !['read-only', 'workspace-edit', 'full-access', 'turbo'].includes(mode)
          || policy.blocked !== false || policy.enforceable !== true || (kind === 'check' && mode !== 'read-only'))
        throw new Error(seat(h) + ' · ' + (policy?.reason || t('access.unavailable')));
      return seat(h) + ' · ' + (mode === 'read-only' ? t('access.readOnly') : accessLabel(cfg.provider, mode));
    })].filter(Boolean).join('\n');
}

function announce(el: HTMLElement, message: string) {
  el.textContent = message;
  el.tabIndex = -1;
  el.focus();
}

async function submit(btn: HTMLButtonElement, room: string, args: Record<string, unknown>,
  body?: string, title = btn.textContent || '', scope?: () => string) {
  if (btn.disabled) return false;
  const dialog = btn.closest('dialog');
  const host = dialog || btn.parentElement!;
  const error = btn.closest('.work-item,.work-draft,.work-create')?.querySelector<HTMLElement>('[role=alert]')
    || host.querySelector<HTMLElement>('[role=alert]');
  if (error) error.textContent = '';
  const status = host.querySelector<HTMLElement>('[role=status]');
  if (status) status.textContent = '';
  try {
    const rights = scope?.();
    if (body && !await confirmDialog({ title, body, scope: rights, confirmLabel: title })) return false;
    if (ST.currentRoom?.room_id !== room || (dialog && !dialog.open)) return false;
    if (!btn.isConnected || (args.work_team_digest && args.work_team_digest !== ST.workTeam?.digest)
        || (args.work_review_digest && args.work_review_digest !== ST.workReview?.digest)
        || (scope && ((args.action !== 'work_check' && hasRunningRun()) || scope() !== rights))) throw new Error(t('work.stale'));
    btn.disabled = true;
    await H.dispatch({ ...args, room_id: room });
    if (status && (scope || !btn.isConnected)) announce(status,
      scope && args.action !== 'work_check' ? t(args.action === 'work_review' ? 'work.sent' : 'work.started') : title + ' ✓');
    return true;
  } catch (err) {
    const line = error?.isConnected ? error : dialog?.querySelector<HTMLElement>('[role=alert]');
    if (line) announce(line, err instanceof Error ? err.message : String(err));
    else if (ST.currentRoom?.room_id === room) H.handleActionError(err);
    return false;
  } finally {
    btn.disabled = false;
  }
}

function alertLine() {
  const line = mk('div', 'work-error');
  line.setAttribute('role', 'alert');
  return line;
}

// Both paid actions require separate server-bound consent for the exact pause, scope and jobs.
export function syncReview(host: HTMLElement, seq?: number) {
  syncRound(host, seq, true);
  syncRound(host, seq, false);
}

function syncRound(host: HTMLElement, seq: number | undefined, team: boolean) {
  const room = ST.currentRoom;
  const offer = team ? ST.workTeam : ST.workReview;
  const cls = team ? 'work-team' : 'work-round';
  const prev = host.querySelector<HTMLButtonElement>('.' + cls);
  const jobs = ST.workItems.filter(w => offer?.items?.includes(w.item_id));
  if (!room || !offer || !/^[a-f0-9]{64}$/.test(offer.digest) || (seq != null && offer.pause_seq !== seq)
      || !jobs.length || jobs.length !== offer.items.length || !offer.targets?.length || hasRunningRun()) {
    prev?.remove();
    return;
  }
  if (prev?.dataset.version === offer.digest) return;
  const title = team ? t('work.team') : t('work.ask') + ' × ' + jobs.length;
  const btn = mk('button', 'btn ' + cls + (team ? ' btn-primary' : ''), title);
  btn.dataset.version = offer.digest;
  btn.setAttribute('aria-haspopup', 'dialog');
  btn.onclick = () => void submit(btn, room.room_id, team
    ? { action: 'work_team', work_team_digest: offer.digest }
    : { action: 'work_review', work_review_digest: offer.digest },
    jobs.map(w => [revision(w), route(w), t(states[w.state]), date(w.updated_at), w.reference, w.summary, w.detail]
      .filter(Boolean).join('\n')).join('\n\n'), title,
    () => paidScope(offer.targets, t(team ? 'work.teamHint' : 'work.askHint'), team ? 'auto' : 'status'));
  if (prev) prev.replaceWith(btn);
  else host.insertBefore(btn, host.querySelector(team ? '.work-round,.autopilot-pause-btn' : '.autopilot-pause-btn'));
}

function createForm(room: string, body: HTMLElement, items: () => WorkItem[]) {
  const create = mk('details', 'work-create');
  const form = mk('form', 'work-form');
  const kind = mk('select');
  for (const [id, key] of Object.entries(kinds)) kind.add(new Option(t(key), id));
  const target = mk('select');
  const summary = mk('textarea');
  summary.required = true;
  const reference = mk('input');
  const resource = mk('input');
  resource.maxLength = 128;
  const due = mk('input');
  due.type = 'datetime-local';
  const dependency = mk('select');
  const save = saveButton(t('work.add'));
  const info = mk('div', 'work-meta', t('work.checkInfo'));
  const fields = (reset = false) => {
    const decision = kind.value === 'decision';
    info.hidden = kind.value !== 'job';
    target.disabled = decision;
    reference.required = decision;
    const targets = decision ? ['user'] : kind.value === 'job' ? ['user', ...seats()] : seats();
    // An unrelated poll must never silently reassign a pending request.
    const missing = !reset && target.options.length && !targets.includes(target.value);
    options(target, targets, seat);
    if (missing) target.selectedIndex = -1;
    target.required = true;
    const ids = ['', ...items().filter(w => !w.draft_seen_seq && !['failed','cancelled'].includes(w.state) && !broken(w)).map(w => w.item_id)];
    const invalid = dependency.value && !ids.includes(dependency.value);
    options(dependency, ids, id => {
      const item = items().find(w => w.item_id === id);
      return item ? id + ' · ' + item.summary.slice(0, 60) : id || '—';
    });
    if (invalid) {
      dependency.selectedIndex = -1;
      dependency.setCustomValidity(t('work.parentFailed'));
      dependency.onchange = () => dependency.setCustomValidity('');
    }
    if (reset) dependency.setCustomValidity('');
  };
  kind.onchange = () => fields(true);
  form.append(field('work_kind', t('work.kind'), kind), field('work_target', t('work.target'), target),
    field('work_summary', t('work.summary'), summary), field('work_reference', t('work.reference'), reference),
    field('work_due_at', t('work.due'), due), field('work_depends_on', t('work.depends'), dependency),
    field('work_resource', t('work.resource'), resource), save);
  form.onsubmit = async e => {
    e.preventDefault();
    if (await submit(save, room, {
      action: 'work_create', work_kind: kind.value, work_target: target.value, work_summary: summary.value,
      work_reference: reference.value, work_resource: resource.value.trim(), work_depends_on: dependency.value,
      ...(due.value ? { work_due_at: new Date(due.value).getTime() / 1000 } : {}),
    })) {
      form.reset();
      fields(true);
      create.open = false;
      create.querySelector('summary')?.focus();
    }
  };
  create.append(mk('summary', undefined, t('work.add')), form, info, alertLine());
  body.append(create);
  return fields;
}

function draftCard(room: string, draft: WorkDraft) {
  const card = mk('div', 'work-draft');
  const forward = mk('button', 'btn', t('work.forward'));
  const title = route(draft) + ' · ' + draft.signal;
  forward.onclick = () => void submit(forward, room, { action: 'work_forward', work_draft_id: draft.draft_id },
    [title, draft.reference, draft.summary, t('work.draft')].filter(Boolean).join('\n'));
  card.append(mk('strong', undefined, title), mk('div', 'work-meta', t('work.draft')),
    mk('p', undefined, [draft.reference, draft.summary].filter(Boolean).join('\n')), forward, alertLine());
  return card;
}

const broken = (w: WorkItem) => ['failed', 'cancelled'].includes(w.dependency_state || '');

function itemCard(w: WorkItem, jobs: WorkItem[]) {
  const card = mk('details', 'work-item');
  card.dataset.workState = w.state;
  card.dataset.workId = w.item_id;
  card.dataset.revision = String(w.revision);
  const review = w.kind === 'job' && w.state === 'review' && w.allowed_next?.includes('completed');
  const head = mk('summary');
  head.append(mk('span', 'work-status', w.draft_seen_seq ? t('work.seen', { n: w.draft_seen_seq })
    : review ? t('work.needs') : label(w, w.state)),
    mk('strong', undefined, t(kinds[w.kind])),
    mk('span', 'work-meta', route(w)), mk('span', 'work-summary', w.summary), mk('span', 'work-time'));
  if (w.match_id) head.append(mk('span', 'work-match',
    t(w.match_reason === 'location' ? 'work.matchLocation' : 'work.matchRef', { id: w.match_id })));
  const meta = [revision(w), w.reference && t('work.reference') + ' · ' + w.reference,
    w.depends_on && t('work.depends') + ' · ' + w.depends_on, w.resource && t('work.resource') + ' · ' + w.resource];
  card.append(head, mk('div', 'work-meta', meta.filter(Boolean).join(' · ')));
  if (w.detail) card.append(mk('p', undefined, w.detail));
  if (w.duplicate_of) card.append(mk('div', 'work-meta', t('work.link') + ' · ' + w.duplicate_of));
  if (ended(w) || !w.allowed_next?.length) return card;
  if (broken(w)) card.append(mk('p', 'work-error', t('work.parentFailed')));
  if (w.kind === 'job' && !w.check_status) card.append(mk('div', 'work-meta', t('work.noCheck')));

  if (w.kind === 'job' && ['running', 'waiting'].includes(w.state)) card.append(mk('p', undefined, t('work.watch')));
  const targets = w.resume_targets;
  const resume = review && typeof w.resume_digest === 'string' && w.resume_digest.trim() &&
    Array.isArray(targets) && targets.length && targets.every(id => typeof id === 'string' && id.trim())
    ? mk('button', 'btn work-resume', t('work.resume')) : null;
  if (review) card.append(mk('p', undefined, t('work.evidence') + (resume || ST.workTeam ? '' : ' ' + t('work.manual'))));

  const ids = { work_item_id: w.item_id, work_revision: w.revision };
  const context = [revision(w), route(w), w.reference, w.summary].filter(Boolean).join('\n');
  const draft = w.state === 'draft';
  const decision = w.kind === 'decision';
  const update = (btn: HTMLButtonElement, next: WorkState, reason = '') => {
    const start = btn === resume;
    const accept = review && next === 'completed';
    const confirm = draft || accept || decision || next === 'cancelled';
    void submit(btn, w.room_id, { action: 'work_update', ...ids, work_state: next, work_detail: reason,
      ...(start ? { work_resume_digest: w.resume_digest } : {}) },
      confirm ? [context, accept && w.detail, reason, accept && !start && t('work.only'),
        !draft && next === 'cancelled' && t('work.external')].filter(Boolean).join('\n') : undefined,
      start ? t('work.resume') : label(w, next, true),
      start ? () => paidScope(targets!, t('work.resumeHint'), 'auto') : undefined);
  };
  if (draft || review) {
    for (const value of (draft ? ['pending', 'cancelled'] : ['completed']) as WorkState[]) {
      if (!w.allowed_next.includes(value)) continue;
      const btn = mk('button', value === 'completed' ? 'btn btn-primary work-accept' : 'btn', label(w, value, true));
      btn.onclick = () => update(btn, value);
      card.append(btn);
    }
    if (resume) {
      resume.onclick = () => update(resume, 'completed');
      card.append(resume);
    }
  }
  const other = w.allowed_next.filter(next => !draft && !(review && next === 'completed'));
  const form = mk('form', 'work-form');
  if (other.length) {
    const state = mk('select');
    state.add(new Option('—', ''));
    state.required = true;
    for (const next of other) state.add(new Option(label(w, next, true), next));
    const detail = mk('textarea');
    const evidence = field('work_detail', t(decision ? 'work.reason' : 'work.detail'), detail);
    evidence.hidden = true;
    // Bind a reason to the selected decision. A different action must never inherit or drop it.
    detail.oninput = () => {
      state.disabled = !!detail.value;
      detail.setCustomValidity(detail.value && !detail.value.trim() ? t(decision ? 'work.reason' : 'work.detail') : '');
    };
    state.onchange = () => {
      detail.required = state.value === w.state || (decision && ['completed', 'failed'].includes(state.value));
      evidence.hidden = !detail.required && state.value !== 'review';
    };
    const save = saveButton(t('instance.save'));
    form.onsubmit = e => {
      e.preventDefault();
      update(save, state.value as WorkState, evidence.hidden ? '' : detail.value);
    };
    form.append(field('work_state', t('work.update'), state), evidence, save);
  }
  // The server checks the seat's effective policy. Never infer eligibility from a provider or mode label.
  if (!w.check_status && (w.check_now_eligible || (w.check_eligible && w.due_at))) {
    const check = mk('button', 'btn work-check', t(w.check_now_eligible ? 'work.now' : 'work.check'));
    check.onclick = () => {
      // Capture the choice at click time. A future confirmation can never turn into an immediate grant.
      const now = !!w.check_now_eligible || (w.due_at ?? Infinity) <= Date.now() / 1000;
      const hint = now ? t('work.nowHint', { seat: w.target }) : t('work.checkHint', { seat: w.target, at: date(w.due_at!) });
      void submit(check, w.room_id, { action: 'work_check', ...ids, work_check_now: now }, [context, w.detail].filter(Boolean).join('\n'), check.textContent!,
        () => paidScope([w.target], hint, 'check'));
    };
    card.append(check);
  }
  if (w.kind === 'job' && !w.resource && !w.depends_on && jobs.length > 1) {
    const choose = mk('button', 'btn work-choose', t('work.link'));
    choose.setAttribute('aria-expanded', 'false');
    const alternatives = mk('div');
    alternatives.hidden = true;
    const select = mk('select');
    choose.onclick = () => {
      if (!select.length) {
        for (const j of jobs) if (j.item_id !== w.item_id)
          select.add(new Option(j.item_id + ' · ' + j.summary.slice(0, 60), j.item_id));
        if (w.match_id) select.value = w.match_id;
        else if (select.length > 1) select.selectedIndex = -1;
      }
      link.disabled = !select.value;
      select.onchange = () => { link.disabled = !select.value; };
      alternatives.hidden = !alternatives.hidden;
      choose.setAttribute('aria-expanded', String(!alternatives.hidden));
      if (!alternatives.hidden) select.focus();
    };
    const link = mk('button', 'btn work-link', t('work.untrack'));
    link.onclick = () => {
      const other = jobs.find(j => j.item_id === select.value);
      if (other) void submit(link, w.room_id, { action: 'work_link', ...ids,
        work_duplicate_of: other.item_id, work_other_revision: other.revision },
        [context, t('work.linkHint'), revision(other), route(other), other.reference, other.summary].join('\n'));
    };
    alternatives.append(field('work_duplicate_of', t('work.job'), select), link);
    card.append(choose, alternatives);
  }
  if (review && other.length) {
    const more = mk('details');
    more.append(mk('summary', undefined, t('work.update')), form);
    card.append(more);
  } else if (other.length) card.append(form);
  card.append(alertLine());
  return card;
}

function updateTime(card: HTMLElement, w: WorkItem) {
  const time = card.querySelector<HTMLElement>('.work-time')!;
  const now = Date.now() / 1000;
  const due = w.state !== 'review' && !ended(w) && w.due_at;
  const past = Boolean(due && now >= due && !w.check_status);
  const parts = [t('work.changed', { at: date(w.updated_at) })];
  const job = w.kind === 'job';
  if (!ended(w)) parts.push(t(job ? 'work.recorded' : 'work.age', {
    duration: formatElapsed(now - (job ? w.updated_at : w.created_at)),
  }));
  if (w.check_status) {
    const state = Object.hasOwn(checks, w.check_status) ? t(checks[w.check_status]) : w.check_status;
    parts.push(t('work.checkStatus', {state}) + (due ? ' · ' + date(due) : ''));
  }
  else if (due) parts.push(t(past ? 'work.overdue' : 'work.due') + ' · ' + date(due));
  time.classList.toggle('past', past);
  time.textContent = parts.join(' · ');
  if (past && w.check_eligible) {
    const check = card.querySelector('.work-check');
    if (check && check.textContent !== t('work.now')) check.textContent = t('work.now');
  }
}

/** Reconcile by identity, keeping each unchanged card and in-progress edit intact through long polls. */
export function openWork(focusReview = false): void {
  const room = ST.currentRoom;
  if (!room) return;
  const roomId = room.room_id;
  let dispose: () => void;
  const dlg = openModal({
    title: t('work.open') + ' · ' + room.title, className: 'work-dialog',
    build(body, close) {
      body.append(mk('div', 'work-meta', t('work.external') + ' ' + t('work.verify')));
      const round = mk('div', 'work-actions');
      const status = mk('div', 'work-meta');
      status.setAttribute('role', 'status');
      round.append(status, alertLine());
      body.prepend(round);
      let extra: WorkItem[] = [];
      let pages = 0, generation = 0;
      const items = () => ST.workItems.concat(extra);
      const refreshFields = createForm(roomId, body, items);
      const list = mk('div', 'work-list');
      const archive = mk('details', 'work-archive');
      const summary = mk('summary');
      archive.append(summary);
      const empty = mk('p', 'work-meta', t('work.empty'));
      const more = mk('button', 'btn work-more', t('search.more'));
      const error = alertLine();
      body.append(list, empty, archive, more, error);
      let cards = new Map<string, HTMLElement>();
      const versions = new WeakMap<HTMLElement, string>();
      const tick = () => {
        for (const w of items()) {
          const card = cards.get(w.item_id);
          if (card && (!ended(w) || archive.open)) updateTime(card, w);
        }
      };
      const render = () => {
        if (ST.currentRoom?.room_id !== roomId) { close(); return; }
        syncReview(round);
        refreshFields();
        more.hidden = items().length >= ST.workTotal;
        const jobs = items().filter(w => w.kind === 'job' && !ended(w));
        const refs = jobs.map(w => w.item_id + w.revision).join(',');
        const next = new Map<string, HTMLElement>();
        const previous = new Map<HTMLElement, HTMLElement>();
        const put = (key: string, version: string, factory: () => HTMLElement, container: HTMLElement = list) => {
          const prev = cards.get(key);
          let card = prev;
          if (!card || versions.get(card) !== version) {
            card = factory();
            versions.set(card, version);
            if (prev && prev.parentElement === container) {
              const focused = prev.contains(document.activeElement);
              let restore = card.querySelector<HTMLElement>('summary');
              if (card instanceof HTMLDetailsElement && prev instanceof HTMLDetailsElement) {
                card.open = prev.open;
                // A check can become due or a dependency resolve while the user types evidence.
                if (prev.dataset.revision === card.dataset.revision) {
                  for (const el of card.querySelectorAll<HTMLSelectElement | HTMLTextAreaElement>('[name]')) {
                    const before = prev.querySelector<HTMLSelectElement | HTMLTextAreaElement>(`[name="${el.name}"]`);
                    if (!before) continue;
                    if (el.name === 'work_duplicate_of') {
                      if (!prev.querySelector('.work-choose[aria-expanded=true]')) continue;
                      card.querySelector<HTMLButtonElement>('.work-choose')?.click();
                    }
                    if (el.name === 'work_detail' && el.closest('label')?.hidden) continue;
                    el.value = before.value;
                    if (el instanceof HTMLTextAreaElement) el.dispatchEvent(new Event('input'));
                    if (el instanceof HTMLSelectElement) el.dispatchEvent(new Event('change'));
                    if (before === document.activeElement) restore = el;
                  }
                }
              }
              prev.replaceWith(card);
              if (focused) restore?.focus();
            } else {
              prev?.remove();
              const after = previous.get(container) || (container === archive ? summary : null);
              container.insertBefore(card, after ? after.nextSibling : container.firstChild);
            }
          }
          previous.set(container, card);
          next.set(key, card);
        };
        for (const draft of [...ST.workDrafts].reverse()) put(draft.draft_id, draft.draft_id, () => draftCard(roomId, draft));
        let closed = 0;
        for (const w of items()) {
          if (ended(w)) closed++;
          const key = JSON.stringify([w.revision, w.kind === 'job' ? refs : '', w.dependency_state, w.match_id,
            !!ST.workTeam, w.draft_seen_seq, w.resume_digest, w.resume_targets, w.check_eligible, w.check_now_eligible, w.check_status, w.allowed_next]);
          put(w.item_id, key, () => itemCard(w, jobs), ended(w) ? archive : list);
        }
        for (const [id, card] of cards) {
          // A newer revision may invalidate an edit. Keep its text available to copy, never resubmit it.
          const current = next.get(id);
          if (current === card) continue;
          const text = card.querySelector('textarea')?.value;
          if (text && !card.querySelector('[type=submit]:disabled') && !current?.querySelector('textarea')?.value) {
            const copy = mk('div', 'work-draft');
            copy.setAttribute('role', 'alert');
            copy.append(mk('strong', undefined, id + ' · ' + t('work.stale')), mk('p', undefined, text));
            round.after(copy);
          }
          if (!current) card.remove();
        }
        cards = next;
        empty.hidden = cards.size > closed || !more.hidden;
        archive.hidden = !closed;
        summary.textContent = t('work.history', { n: closed });
        tick();
      };
      render();
      const primary = round.querySelector('button');
      if (primary) primary.autofocus = true;
      else if (focusReview && !ST.workBlockers?.decision) {
        const first = items().find(w => w.state === 'review' && w.allowed_next?.includes('completed'));
        const card = first && cards.get(first.item_id);
        if (card instanceof HTMLDetailsElement) {
          card.open = true;
          card.querySelector('summary')?.setAttribute('autofocus', '');
        }
      }
      const load = async (count: number, reset: boolean) => {
        const token = ++generation;
        const next = reset ? [] : extra.slice();
        more.disabled = true;
        error.textContent = '';
        try {
          let n = reset ? 0 : pages;
          while (n < count && ST.workItems.length + next.length < ST.workTotal) {
            const res = await callServerTool('concile_app_state', {room_id: roomId, work_page: ++n});
            if (token !== generation || ST.currentRoom?.room_id !== roomId) return;
            const data = res.structuredContent;
            if (data?.room_id !== roomId || data.work_page !== n || data.work_stamp !== ST.workStamp ||
                data.work_total !== ST.workTotal || !data.work_items?.length) throw new Error(t('error.loadFailed'));
            next.push(...data.work_items);
          }
          extra = next;
          pages = n;
          render();
        } catch (e) {
          if (token === generation) {
            if (reset) { extra = []; pages = 0; render(); }
            error.textContent = String(e);
          }
        } finally {
          if (token === generation) more.disabled = false;
        }
      };
      more.onclick = () => void load(pages + 1, false);
      const stop = store.subscribe(s => JSON.stringify([s.currentRoom?.room_id, seats(), s.workDrafts,
        s.workReview, s.workTeam, hasRunningRun(), s.workItems, s.workStamp, s.workTotal]), () => {
        if (ST.currentRoom?.room_id === roomId && pages) void load(pages, true);
        else render();
      });
      const timer = window.setInterval(tick, 1000);
      dispose = () => { ++generation; stop(); window.clearInterval(timer); };
    },
  });
  dlg.addEventListener('close', () => dispose(), { once: true });
}
