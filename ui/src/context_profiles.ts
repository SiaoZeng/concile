import { t } from './i18n';
import { mk } from './utils';

const LIMIT = 2_147_483_647;
const MAX_PROFILES = 64;
const ranges = { window_tokens: [1, LIMIT], compact_percent: [1, 100], active_tokens: [0, LIMIT] } as const;
type Setting = keyof typeof ranges;
const settings = Object.keys(ranges) as Setting[];
export type ContextRow = { model: string } & Partial<Record<Setting, string>>;

export function contextRows(value: unknown): ContextRow[] {
  const rows: ContextRow[] = [{ model: '*' }];
  if (!value || typeof value !== 'object') return rows;
  for (const [model, profile] of Object.entries(value)) {
    const row: ContextRow = model === '*' ? rows[0] : { model };
    for (const key of settings) {
      if (profile?.[key] != null) row[key] = String(profile[key]);
    }
    if (model !== '*') rows.push(row);
  }
  return rows;
}

// Empty settings inherit independently. An explicit zero disables an inherited active-token cap.
export function saveContextRows(rows: ContextRow[]) {
  const profiles = new Map<string, Partial<Record<Setting, number>>>();
  for (const [index, row] of rows.entries()) {
    const model = index ? row.model.trim() : '*';
    const focus = `ctx:${index}:model`;
    const profile: Partial<Record<Setting, number>> = {};
    for (const key of settings) {
      const value = row[key]?.trim();
      if (!value) continue;
      const [min, max] = ranges[key];
      if (!/^\d+$/.test(value) || Number(value) < min || Number(value) > max) {
        return { error: t('instance.ctxRange', { min, max }), focus: `ctx:${index}:${key}` };
      }
      profile[key] = Number(value);
    }
    if (!Object.keys(profile).length) continue;
    if (!model || [...model].length > 256 || /[\s\p{C}]/u.test(model) || profiles.has(model)
      || (index && model === '*') || ['__proto__', 'constructor', 'prototype'].includes(model)) {
      return { error: t('instance.ctxInvalid'), focus };
    }
    if (profiles.size >= MAX_PROFILES) return { error: t('instance.ctxLimit', { max: MAX_PROFILES }), focus };
    profiles.set(model, profile);
  }
  return { profiles: Object.fromEntries(profiles) };
}

export function contextEditor(
  rows: ContextRow[], codex: boolean, models: string[], title: string, help: string,
  invalid: string, redraw: (focus: string) => void,
): HTMLElement {
  const section = mk('fieldset', 'context-profiles');
  const hints = mk('datalist');
  hints.id = 'context-models';
  for (const id of new Set(models)) {
    if (id) hints.append(new Option(id, id));
  }
  const note = t(codex ? 'instance.ctxCodexHint' : 'instance.ctxAgyHint');
  section.append(mk('legend', '', title), mk('div', 'seat-policy-note', `${note} ${help}`), hints);
  const labels = {
    window_tokens: t(codex ? 'instance.ctxWindow' : 'instance.ctxBudget'),
    compact_percent: t('instance.ctxPercent'),
    active_tokens: t('instance.ctxActive'),
  };
  const defaults = { window_tokens: t('instance.ctxAuto'), compact_percent: '75', active_tokens: '0' };
  const inherited: { key: Setting; control: HTMLInputElement }[] = [];
  const refresh = () => {
    for (const { key, control } of inherited) control.placeholder = rows[0][key]?.trim() || defaults[key];
  };
  rows.forEach((row, i) => {
    const group = mk('fieldset', 'context-group');
    group.append(mk('legend', '', i ? t('instance.ctxOverride', { n: i }) : t('instance.ctxDefault')));
    const input = (key: keyof ContextRow, label: string) => {
      const wrap = mk('label', 'seat-cfg-field');
      const control = mk('input', 'cfg-select');
      control.value = row[key] || '';
      control.autocomplete = 'off';
      control.spellcheck = false;
      control.dataset.ifocus = `ctx:${i}:${key}`;
      if (invalid === control.dataset.ifocus) {
        control.setAttribute('aria-invalid', 'true');
        control.setAttribute('aria-describedby', 'inst-error');
      }
      control.oninput = () => {
        row[key] = control.value;
        if (!i) refresh();
      };
      wrap.append(mk('span', '', label), control);
      group.append(wrap);
      return control;
    };
    if (i) {
      input('model', t('instance.ctxModel')).setAttribute('list', hints.id);
      const remove = mk('button', 'btn btn-xs', t('instance.ctxRemove'));
      remove.onclick = () => {
        rows.splice(i, 1);
        redraw(rows[i] ? `ctx:${i}:model` : 'ctx:add');
      };
      group.append(remove);
    }
    for (const key of settings) {
      const control = input(key, labels[key]);
      control.inputMode = 'numeric';
      if (i) inherited.push({ key, control });
      else control.placeholder = defaults[key];
    }
    section.append(group);
  });
  refresh();
  const add = mk('button', 'btn btn-xs', t('instance.ctxAdd'));
  add.dataset.ifocus = 'ctx:add';
  add.disabled = rows.length > MAX_PROFILES;
  add.onclick = () => {
    rows.push({ model: '' });
    redraw(`ctx:${rows.length - 1}:model`);
  };
  section.append(add);
  return section;
}
